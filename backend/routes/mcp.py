"""
Router FastAPI para o servidor MCP (Streamable HTTP JSON-RPC 2.0) em /mcp
e rotas administrativas em /admin/mcp para visualizar o link do MCP e gerenciar tokens de acesso.
"""
import logging
import math
import os
import secrets
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc
from sqlalchemy.orm import Session

from database import get_db
from models.models import McpToken, User
from routes.auth import require_admin
from services.mcp import (
    MCP_PROTOCOL_VERSION,
    MCP_SERVER_NAME,
    MCP_SERVER_VERSION,
    McpRateLimitExceeded,
    get_category_limit_per_min,
    get_client_ip,
    get_global_limit_per_min,
    handle_mcp_request,
    hash_mcp_token,
    list_mcp_tools,
    list_mcp_tools_with_category,
    mcp_rate_limiter,
    require_mcp_auth,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/mcp", tags=["mcp"])
admin_router = APIRouter(prefix="/admin/mcp", tags=["admin-mcp"])


def _rate_limit_response(retry_after: int, detail: str) -> JSONResponse:
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": detail},
        headers={"Retry-After": str(retry_after)},
    )


def _serialize_mcp_token(token: McpToken) -> dict:
    return {
        "id": str(token.id),
        "name": token.name,
        "token_prefix": token.token_prefix,
        "is_active": bool(token.is_active),
        "created_at": f"{token.created_at.isoformat()}Z" if token.created_at else None,
        "last_used_at": f"{token.last_used_at.isoformat()}Z" if token.last_used_at else None,
    }


@router.get("")
def mcp_status(
    request: Request,
    admin_user: User = Depends(require_mcp_auth),
):
    """Endpoint de diagnóstico autenticado do servidor MCP."""
    client_ip = get_client_ip(request)
    allowed, retry_after = mcp_rate_limiter.check("global", client_ip, get_global_limit_per_min())
    if not allowed:
        return _rate_limit_response(
            retry_after,
            f"Limite de requisições do MCP excedido. Tente novamente em {retry_after}s.",
        )

    return {
        "status": "ok",
        "service": MCP_SERVER_NAME,
        "version": MCP_SERVER_VERSION,
        "protocol": MCP_PROTOCOL_VERSION,
        "tools_count": len(list_mcp_tools()),
    }


@router.post("")
async def mcp_endpoint(
    request: Request,
    admin_user: User = Depends(require_mcp_auth),
    db: Session = Depends(get_db),
):
    """Endpoint principal Streamable HTTP (JSON-RPC 2.0) do servidor MCP."""
    client_ip = get_client_ip(request)
    allowed, retry_after = mcp_rate_limiter.check("global", client_ip, get_global_limit_per_min())
    if not allowed:
        logger.warning(f"[MCP] Rate limit global excedido para IP {client_ip}.")
        return _rate_limit_response(
            retry_after,
            f"Limite de requisições do MCP excedido. Tente novamente em {retry_after}s.",
        )

    try:
        payload = await request.json()
    except Exception:
        return JSONResponse(
            status_code=status.HTTP_400_BAD_REQUEST,
            content={"detail": "Corpo JSON inválido na requisição MCP."},
        )

    try:
        response_data = handle_mcp_request(payload, db=db, admin_user=admin_user, client_ip=client_ip)
    except McpRateLimitExceeded as exc:
        return _rate_limit_response(
            exc.retry_after,
            f"Limite de requisições da categoria '{exc.category}' excedido. Tente novamente em {exc.retry_after}s.",
        )

    if response_data is None:
        return Response(status_code=status.HTTP_202_ACCEPTED)

    return JSONResponse(status_code=status.HTTP_200_OK, content=response_data)


# ── Painel Administrativo (/admin/mcp) ────────────────────────────────────────

class CreateMcpTokenRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120, description="Identificação da interface/cliente")


def _resolve_public_base_url(request: Request) -> str:
    """Resolve a URL pública do backend respeitando headers de proxy reverso (Traefik/Nginx)."""
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    forwarded_host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()

    if forwarded_host:
        scheme = forwarded_proto or request.url.scheme
        host_lower = forwarded_host.lower()
        is_local = (
            host_lower.startswith("localhost")
            or host_lower.startswith("127.0.0.1")
            or host_lower.startswith("testserver")
        )
        if scheme == "http" and not is_local:
            scheme = "https"
        return f"{scheme}://{forwarded_host}".rstrip("/")

    return str(request.base_url).rstrip("/")


@admin_router.get("/info")
def get_admin_mcp_info(
    request: Request,
    admin_user: User = Depends(require_admin),
):
    """Retorna URL do servidor MCP, limites de taxa e catálogo de tools para o painel."""
    base_url = _resolve_public_base_url(request)
    return {
        "mcp_url": f"{base_url}/mcp",
        "server_name": MCP_SERVER_NAME,
        "server_version": MCP_SERVER_VERSION,
        "protocol_version": MCP_PROTOCOL_VERSION,
        "has_env_api_key": bool(os.getenv("MCP_API_KEY", "").strip()),
        "rate_limits": {
            "global_per_min": get_global_limit_per_min(),
            "read_per_min": get_category_limit_per_min("read"),
            "write_per_min": get_category_limit_per_min("write"),
            "batch_per_min": get_category_limit_per_min("batch"),
        },
        "tools": list_mcp_tools_with_category(),
    }


@admin_router.get("/tokens")
def list_admin_mcp_tokens(
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    admin_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Lista os tokens MCP cadastrados com paginação real no banco."""
    q = db.query(McpToken)
    total = q.count()
    rows = (
        q.order_by(desc(McpToken.created_at), desc(McpToken.id))
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )
    total_pages = max(1, math.ceil(total / limit)) if total else 0
    return {
        "items": [_serialize_mcp_token(row) for row in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
    }


@admin_router.post("/tokens", status_code=status.HTTP_201_CREATED)
def create_admin_mcp_token(
    body: CreateMcpTokenRequest,
    admin_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Gera um novo token MCP e retorna o valor completo apenas nesta criação."""
    clean_name = body.name.strip()
    if len(clean_name) < 2:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Informe um nome com pelo menos 2 caracteres para o token.",
        )

    raw_token = f"mcp_live_{secrets.token_urlsafe(32)}"
    token_record = McpToken(
        name=clean_name,
        token_hash=hash_mcp_token(raw_token),
        token_prefix=f"{raw_token[:16]}...",
        is_active=True,
        created_by_id=admin_user.id,
    )
    db.add(token_record)
    db.commit()
    db.refresh(token_record)

    logger.info(f"[MCP] Novo token '{clean_name}' ({token_record.token_prefix}) gerado por '{admin_user.email}'.")
    return {
        "success": True,
        "message": "Token MCP gerado com sucesso! Copie-o agora, pois não será exibido novamente.",
        "token": raw_token,
        "item": _serialize_mcp_token(token_record),
    }


@admin_router.patch("/tokens/{token_id}/toggle")
def toggle_admin_mcp_token(
    token_id: str,
    admin_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Ativa ou desativa um token MCP sem excluí-lo."""
    token_record = db.query(McpToken).filter(McpToken.id == token_id).first()
    if not token_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token MCP não encontrado.")

    token_record.is_active = not bool(token_record.is_active)
    db.commit()
    db.refresh(token_record)

    estado = "ativado" if token_record.is_active else "desativado"
    logger.info(f"[MCP] Token '{token_record.name}' {estado} por '{admin_user.email}'.")
    return {
        "success": True,
        "message": f"Token {estado} com sucesso.",
        "item": _serialize_mcp_token(token_record),
    }


@admin_router.delete("/tokens/{token_id}")
def delete_admin_mcp_token(
    token_id: str,
    admin_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Exclui permanentemente um token MCP."""
    token_record = db.query(McpToken).filter(McpToken.id == token_id).first()
    if not token_record:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token MCP não encontrado.")

    token_name = token_record.name
    db.delete(token_record)
    db.commit()

    logger.info(f"[MCP] Token '{token_name}' excluído por '{admin_user.email}'.")
    return {"success": True, "message": "Token MCP excluído com sucesso."}
