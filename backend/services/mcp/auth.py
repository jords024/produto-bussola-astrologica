"""
Autenticação dedicada para o servidor MCP via MCP_API_KEY (env) ou tokens gerados no painel (mcp_tokens).
Aceita 'Authorization: Bearer <chave>' ou 'X-API-Key: <chave>' com comparação em tempo constante.
"""
import hashlib
import hmac
import logging
import os
from datetime import datetime
from typing import Optional

from fastapi import Depends, Header, HTTPException, Request, status
from sqlalchemy.orm import Session

from database import get_db
from models.models import McpToken, User

logger = logging.getLogger(__name__)


def hash_mcp_token(raw_token: str) -> str:
    """Gera o hash SHA-256 hexadecimal do token MCP para armazenamento seguro."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _extract_provided_key(
    x_api_key: Optional[str],
    authorization: Optional[str],
) -> Optional[str]:
    """Extrai a chave enviada no header X-API-Key ou Authorization Bearer."""
    if x_api_key and x_api_key.strip():
        return x_api_key.strip()
    if authorization:
        parts = authorization.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    return None


def require_mcp_auth(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> User:
    """
    Valida a chave contra MCP_API_KEY ou contra tokens ativos da tabela `mcp_tokens` (fail-closed)
    e resolve o administrador ativo associado às operações de auditoria.
    """
    expected_key = os.getenv("MCP_API_KEY", "").strip()
    has_db_tokens = db.query(McpToken.id).filter(McpToken.is_active == True).first() is not None

    if not expected_key and not has_db_tokens:
        logger.warning("Tentativa de acesso ao MCP sem MCP_API_KEY nem tokens ativos no painel.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MCP desabilitado: configure MCP_API_KEY ou gere um token na aba Servidor MCP do painel.",
        )

    provided_key = _extract_provided_key(x_api_key, authorization)
    if not provided_key:
        logger.warning(f"Autenticação MCP ausente em {request.method} {request.url.path}.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticação MCP inválida ou ausente. Envie 'Authorization: Bearer <token>' ou 'X-API-Key'.",
        )

    is_env_valid = bool(expected_key) and hmac.compare_digest(provided_key, expected_key)
    matched_db_token: Optional[McpToken] = None
    if not is_env_valid:
        token_hash = hash_mcp_token(provided_key)
        matched_db_token = (
            db.query(McpToken)
            .filter(McpToken.token_hash == token_hash, McpToken.is_active == True)
            .first()
        )

    if not is_env_valid and not matched_db_token:
        logger.warning(f"Falha de autenticação MCP em {request.method} {request.url.path}.")
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticação MCP inválida ou ausente. Envie 'Authorization: Bearer <token>' ou 'X-API-Key'.",
        )

    if matched_db_token:
        matched_db_token.last_used_at = datetime.utcnow()
        db.commit()

    admin_user = (
        db.query(User)
        .filter(User.role == "admin", User.is_active == True)
        .order_by(User.created_at.asc())
        .first()
    )
    if not admin_user:
        logger.error("Nenhum administrador ativo encontrado no banco para associar à sessão MCP.")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Nenhum administrador ativo encontrado para associar ao MCP.",
        )
    return admin_user
