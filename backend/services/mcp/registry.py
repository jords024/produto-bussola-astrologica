"""
Registro central de tools e dispatcher JSON-RPC 2.0 do servidor MCP (Streamable HTTP).
"""
import json
import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.orm import Session

from models.models import User
from services.mcp.rate_limit import get_category_limit_per_min, mcp_rate_limiter
from services.mcp.tools_invites import (
    tool_atualizar_convite,
    tool_criar_convite,
    tool_listar_convites,
    tool_obter_convite,
)
from services.mcp.tools_users import (
    tool_atualizar_acesso_perfis_em_lote,
    tool_atualizar_limites_em_lote,
    tool_atualizar_limites_usuario,
    tool_atualizar_usuario,
    tool_consultar_limites_usuario,
    tool_criar_usuario,
    tool_gerar_link_redefinicao_senha,
    tool_listar_usuarios,
    tool_obter_usuario,
)

logger = logging.getLogger(__name__)

MCP_PROTOCOL_VERSION = "2025-03-26"
MCP_SERVER_NAME = "bussola-astrologica-mcp"
MCP_SERVER_VERSION = "1.0.0"


class McpRateLimitExceeded(Exception):
    """Levantada quando o rate limit de uma categoria de tool é atingido."""

    def __init__(self, retry_after: int, category: str) -> None:
        self.retry_after = retry_after
        self.category = category
        super().__init__(f"Rate limit excedido para categoria '{category}'. Tente novamente em {retry_after}s.")


@dataclass(frozen=True)
class McpToolDef:
    name: str
    description: str
    category: str  # read | write | batch
    input_schema: Dict[str, Any]
    handler: Callable[[Dict[str, Any], Session, User], Dict[str, Any]]


_TOOLS: List[McpToolDef] = [
    McpToolDef(
        name="criar_usuario",
        description=(
            "Cria automaticamente uma conta de usuário já ativa e verificada. "
            "Basta informar name e email; senha forte automática, link de redefinição (24h) "
            "e permissões padrão (vitalício ou configuráveis) são aplicados automaticamente."
        ),
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Nome completo do usuário."},
                "email": {"type": "string", "description": "E-mail único de acesso."},
                "whatsapp": {"type": "string", "description": "WhatsApp opcional."},
                "role": {"type": "string", "enum": ["client", "internal_client", "admin"], "default": "client"},
                "is_active": {"type": "boolean", "default": True, "description": "Define se a conta nasce ativa."},
                "password": {"type": "string", "description": "Opcional; se omitida, gera senha forte automática."},
                "generate_reset_link": {"type": "boolean", "default": True, "description": "Gera link de redefinição de senha (24h)."},
                "send_welcome_email": {"type": "boolean", "default": False, "description": "Dispara e-mail de boas-vindas com os dados de acesso."},
                "access_days": {"type": "integer", "description": "Dias de acesso após criação (omita para vitalício/padrão)."},
                "access_expires_at": {"type": "string", "description": "Data limite YYYY-MM-DD opcional."},
                "allow_multiple_profiles": {"type": "boolean", "description": "Habilita múltiplos perfis extras."},
                "max_extra_profiles": {"type": "integer", "description": "Máximo de perfis extras."},
                "unlimited_extra_profiles": {"type": "boolean", "description": "Perfis extras ilimitados."},
                "daily_request_limit": {"type": "integer", "description": "Limite diário de leituras IA."},
                "max_total_requests": {"type": "integer", "description": "Franquia máxima total de leituras IA."},
                "unlimited_daily_requests": {"type": "boolean"},
                "unlimited_total_requests": {"type": "boolean"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
                "ai_model_max_limit": {"type": "string", "description": "Sobrescrita do modelo IA na fase de franquia."},
                "ai_model_daily_limit": {"type": "string", "description": "Sobrescrita do modelo IA na fase diária."},
            },
            "required": ["name", "email"],
            "additionalProperties": False,
        },
        handler=tool_criar_usuario,
    ),
    McpToolDef(
        name="listar_usuarios",
        description="Lista usuários do sistema com paginação real no banco, filtros e consumo de IA.",
        category="read",
        input_schema={
            "type": "object",
            "properties": {
                "search": {"type": "string", "description": "Busca por nome, e-mail ou WhatsApp."},
                "role": {"type": "string", "enum": ["client", "internal_client", "admin"]},
                "start_date": {"type": "string", "description": "Data inicial YYYY-MM-DD."},
                "end_date": {"type": "string", "description": "Data final YYYY-MM-DD."},
                "sort_order": {"type": "string", "enum": ["asc", "desc"], "default": "desc"},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        handler=tool_listar_usuarios,
    ),
    McpToolDef(
        name="obter_usuario",
        description="Consulta detalhes completos de um usuário por user_id ou email.",
        category="read",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "email": {"type": "string"},
            },
            "additionalProperties": False,
        },
        handler=tool_obter_usuario,
    ),
    McpToolDef(
        name="atualizar_usuario",
        description="Atualiza dados, status (is_active para ativar/desativar), acesso, múltiplos perfis e limites de um usuário.",
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "email": {"type": "string"},
                "new_email": {"type": "string"},
                "name": {"type": "string"},
                "whatsapp": {"type": "string"},
                "role": {"type": "string", "enum": ["client", "internal_client", "admin"]},
                "is_active": {"type": "boolean"},
                "password": {"type": "string", "description": "Nova senha forte opcional."},
                "regenerate_password": {"type": "boolean", "default": False, "description": "Gera uma nova senha forte automática."},
                "generate_reset_link": {"type": "boolean", "default": False, "description": "Retorna link de redefinição de senha (24h)."},
                "send_welcome_email": {"type": "boolean", "default": False, "description": "Dispara e-mail de boas-vindas (exige password ou regenerate_password=true)."},
                "access_days": {"type": "integer"},
                "access_expires_at": {"type": "string"},
                "clear_expiration": {"type": "boolean"},
                "allow_multiple_profiles": {"type": "boolean"},
                "max_extra_profiles": {"type": "integer"},
                "unlimited_extra_profiles": {"type": "boolean"},
                "daily_request_limit": {"type": "integer"},
                "max_total_requests": {"type": "integer"},
                "unlimited_daily_requests": {"type": "boolean"},
                "unlimited_total_requests": {"type": "boolean"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
                "ai_model_max_limit": {"type": "string"},
                "ai_model_daily_limit": {"type": "string"},
            },
            "additionalProperties": False,
        },
        handler=tool_atualizar_usuario,
    ),
    McpToolDef(
        name="consultar_limites_usuario",
        description="Consulta uso atual de IA (diário e total), limites e modelos efetivos de um usuário.",
        category="read",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "email": {"type": "string"},
            },
            "additionalProperties": False,
        },
        handler=tool_consultar_limites_usuario,
    ),
    McpToolDef(
        name="atualizar_limites_usuario",
        description="Atualiza limites de requisições de IA e sobrescrita de modelos de um usuário por email ou user_id.",
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "email": {"type": "string"},
                "daily_request_limit": {"type": ["integer", "null"]},
                "max_total_requests": {"type": ["integer", "null"]},
                "unlimited_daily_requests": {"type": "boolean"},
                "unlimited_total_requests": {"type": "boolean"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
                "ai_model_max_limit": {"type": ["string", "null"]},
                "ai_model_daily_limit": {"type": ["string", "null"]},
            },
            "additionalProperties": False,
        },
        handler=tool_atualizar_limites_usuario,
    ),
    McpToolDef(
        name="atualizar_limites_em_lote",
        description="Atualiza limites de IA para múltiplos usuários selecionados (ignora admins).",
        category="batch",
        input_schema={
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "daily_request_limit": {"type": ["integer", "null"]},
                "max_total_requests": {"type": ["integer", "null"]},
                "unlimited_daily_requests": {"type": "boolean"},
                "unlimited_total_requests": {"type": "boolean"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
            },
            "required": ["ids"],
            "additionalProperties": False,
        },
        handler=tool_atualizar_limites_em_lote,
    ),
    McpToolDef(
        name="atualizar_acesso_perfis_em_lote",
        description="Atualiza expiração de acesso e/ou múltiplos perfis para múltiplos usuários selecionados.",
        category="batch",
        input_schema={
            "type": "object",
            "properties": {
                "ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "update_access": {"type": "boolean"},
                "access_days": {"type": "integer"},
                "access_expires_at": {"type": "string"},
                "clear_expiration": {"type": "boolean"},
                "update_multiple_profiles": {"type": "boolean"},
                "allow_multiple_profiles": {"type": "boolean"},
                "max_extra_profiles": {"type": "integer"},
                "unlimited_extra_profiles": {"type": "boolean"},
            },
            "required": ["ids"],
            "additionalProperties": False,
        },
        handler=tool_atualizar_acesso_perfis_em_lote,
    ),
    McpToolDef(
        name="gerar_link_redefinicao_senha",
        description="Gera link JWT válido por 24h para um usuário definir ou redefinir sua senha.",
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "user_id": {"type": "string"},
                "email": {"type": "string"},
            },
            "additionalProperties": False,
        },
        handler=tool_gerar_link_redefinicao_senha,
    ),
    McpToolDef(
        name="criar_convite",
        description="Gera um novo link de convite (/cadastro?token=...) com acesso, limites e múltiplos perfis.",
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "role": {"type": "string", "enum": ["client", "admin"], "default": "client"},
                "validity_type": {"type": "string", "enum": ["never", "24h", "48h", "72h"], "default": "never"},
                "access_days": {"type": "integer"},
                "daily_request_limit": {"type": "integer"},
                "max_total_requests": {"type": "integer"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
                "allow_multiple_profiles": {"type": "boolean"},
                "max_extra_profiles": {"type": "integer"},
            },
            "additionalProperties": False,
        },
        handler=tool_criar_convite,
    ),
    McpToolDef(
        name="listar_convites",
        description="Lista convites gerados com paginação e filtro opcional por status (active, used, expired).",
        category="read",
        input_schema={
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["active", "used", "expired"]},
                "page": {"type": "integer", "minimum": 1, "default": 1},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            },
            "additionalProperties": False,
        },
        handler=tool_listar_convites,
    ),
    McpToolDef(
        name="obter_convite",
        description="Consulta status e permissões de um convite específico pelo token.",
        category="read",
        input_schema={
            "type": "object",
            "properties": {"token": {"type": "string"}},
            "required": ["token"],
            "additionalProperties": False,
        },
        handler=tool_obter_convite,
    ),
    McpToolDef(
        name="atualizar_convite",
        description="Atualiza permissões e limites de um convite pelo token (ou da conta vinculada caso já usado).",
        category="write",
        input_schema={
            "type": "object",
            "properties": {
                "token": {"type": "string"},
                "allow_multiple_profiles": {"type": "boolean"},
                "max_extra_profiles": {"type": "integer"},
                "access_days": {"type": "integer"},
                "request_limit_mode": {"type": "string", "enum": ["strict", "quota_then_daily"]},
                "max_total_requests": {"type": "integer"},
                "daily_request_limit": {"type": "integer"},
                "email": {"type": "string"},
                "upgrade_only": {"type": "boolean"},
            },
            "required": ["token"],
            "additionalProperties": False,
        },
        handler=tool_atualizar_convite,
    ),
]

_TOOL_MAP: Dict[str, McpToolDef] = {t.name: t for t in _TOOLS}


def list_mcp_tools() -> List[Dict[str, Any]]:
    """Retorna a lista de tools no formato esperado pelo protocolo MCP."""
    return [
        {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.input_schema,
        }
        for t in _TOOLS
    ]


def list_mcp_tools_with_category() -> List[Dict[str, str]]:
    """Retorna resumo das tools com categoria para exibição no painel administrativo."""
    return [
        {
            "name": t.name,
            "description": t.description,
            "category": t.category,
        }
        for t in _TOOLS
    ]


def call_mcp_tool(
    name: str,
    arguments: Optional[Dict[str, Any]],
    db: Session,
    admin_user: User,
    client_ip: str,
) -> Dict[str, Any]:
    """Executa uma tool MCP aplicando rate limit por categoria e auditoria."""
    tool = _TOOL_MAP.get(name)
    if not tool:
        return {
            "content": [{"type": "text", "text": json.dumps({"error": f"Tool '{name}' não encontrada."}, ensure_ascii=False)}],
            "isError": True,
        }

    limit = get_category_limit_per_min(tool.category)
    allowed, retry_after = mcp_rate_limiter.check(f"tool:{tool.category}", client_ip, limit)
    if not allowed:
        logger.warning(f"[MCP] Rate limit excedido na categoria '{tool.category}' (tool={name}, ip={client_ip}).")
        raise McpRateLimitExceeded(retry_after=retry_after, category=tool.category)

    started = time.monotonic()
    safe_args = arguments if isinstance(arguments, dict) else {}
    try:
        result = tool.handler(safe_args, db, admin_user)
        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.info(f"[MCP] Tool '{name}' executada com sucesso em {elapsed_ms}ms (ip={client_ip}).")
        return {
            "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}],
            "isError": False,
        }
    except HTTPException as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        logger.warning(f"[MCP] Erro de validação/negócio na tool '{name}' ({exc.status_code}) em {elapsed_ms}ms: {exc.detail}")
        return {
            "content": [{"type": "text", "text": json.dumps({"error": exc.detail, "status_code": exc.status_code}, ensure_ascii=False)}],
            "isError": True,
        }
    except ValidationError as exc:
        logger.warning(f"[MCP] Erro de schema na tool '{name}': {exc.errors()}")
        return {
            "content": [{"type": "text", "text": json.dumps({"error": "Parâmetros inválidos.", "details": exc.errors()}, ensure_ascii=False)}],
            "isError": True,
        }
    except Exception as exc:
        db.rollback()
        logger.error(f"[MCP] Erro inesperado ao executar tool '{name}': {exc}", exc_info=True)
        return {
            "content": [{"type": "text", "text": json.dumps({"error": "Erro interno ao executar a tool MCP."}, ensure_ascii=False)}],
            "isError": True,
        }


def _jsonrpc_error(req_id: Any, code: int, message: str) -> Dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def handle_mcp_request(
    payload: Dict[str, Any],
    db: Session,
    admin_user: User,
    client_ip: str,
) -> Optional[Dict[str, Any]]:
    """Processa uma mensagem JSON-RPC 2.0 do protocolo MCP. Retorna None para notificações."""
    if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not payload.get("method"):
        return _jsonrpc_error(payload.get("id") if isinstance(payload, dict) else None, -32600, "Requisição JSON-RPC 2.0 inválida.")

    method = str(payload["method"])
    req_id = payload.get("id")
    params = payload.get("params") or {}

    if method == "notifications/initialized" or (req_id is None and method.startswith("notifications/")):
        return None

    if method == "initialize":
        result = {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": MCP_SERVER_NAME, "version": MCP_SERVER_VERSION},
        }
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": list_mcp_tools()}}

    if method == "tools/call":
        tool_name = params.get("name") if isinstance(params, dict) else None
        if not tool_name or not isinstance(tool_name, str):
            return _jsonrpc_error(req_id, -32602, "Parâmetro 'name' da tool é obrigatório.")
        tool_args = params.get("arguments") if isinstance(params, dict) else {}
        result = call_mcp_tool(tool_name, tool_args, db, admin_user, client_ip)
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    return _jsonrpc_error(req_id, -32601, f"Método MCP não suportado: '{method}'.")
