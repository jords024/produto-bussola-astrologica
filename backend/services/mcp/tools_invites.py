"""
Tools MCP para gestão de convites:
- criar_convite
- listar_convites (com paginação real no banco e filtro por status)
- obter_convite
- atualizar_convite
- revogar_convites (revogação manual em lote, com simulação)
"""
import math
from datetime import datetime, timedelta
from typing import Any, Dict, List

from fastapi import HTTPException, status
from sqlalchemy import and_, desc, not_, or_
from sqlalchemy.orm import Session

from models.models import User, UserInvite
from routes.invites import (
    CreateInviteRequest,
    UpdateInviteRequest,
    create_invite,
    get_invite_by_token,
    update_invite_by_token,
)
from services.invite_revocation_service import (
    compute_invite_status,
    get_auto_revoke_days,
    revocation_info,
    revoked_sql_filter,
)


def tool_criar_convite(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    allowed_fields = {
        "role",
        "validity_type",
        "access_days",
        "daily_request_limit",
        "max_total_requests",
        "request_limit_mode",
        "allow_multiple_profiles",
        "max_extra_profiles",
    }
    payload = {k: v for k, v in args.items() if k in allowed_fields}
    if "role" not in payload:
        payload["role"] = "client"
    body = CreateInviteRequest(**payload)
    return create_invite(body=body, current_user=admin_user, db=db)


def tool_listar_convites(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    page = max(1, int(args.get("page") or 1))
    limit = min(100, max(1, int(args.get("limit") or 20)))
    status_filter = (args.get("status") or "").strip().lower()
    now = datetime.utcnow()

    q = db.query(UserInvite)
    revoked = revoked_sql_filter(now)
    if status_filter:
        if status_filter == "used":
            q = q.filter(UserInvite.is_used == True)
        elif status_filter == "revoked":
            q = q.filter(revoked)
        elif status_filter == "expired":
            q = q.filter(
                UserInvite.is_used == False,
                UserInvite.expires_at.isnot(None),
                UserInvite.expires_at < now,
                not_(revoked),
            )
        elif status_filter == "active":
            q = q.filter(
                UserInvite.is_used == False,
                or_(UserInvite.expires_at.is_(None), UserInvite.expires_at >= now),
                not_(revoked),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Status inválido. Use 'active', 'used', 'expired' ou 'revoked'.",
            )

    total = q.count()
    invites = (
        q.order_by(desc(UserInvite.created_at), desc(UserInvite.id))
        .offset((page - 1) * limit)
        .limit(limit)
        .all()
    )

    items = []
    for inv in invites:
        items.append({
            "id": inv.id,
            "token": inv.token,
            "role": inv.role,
            "role_label": "Administrador" if inv.role == "admin" else "Aluno",
            "validity_type": inv.validity_type,
            "expires_at": inv.expires_at.isoformat() + "Z" if inv.expires_at else None,
            "access_days": inv.access_days,
            "daily_request_limit": inv.daily_request_limit,
            "max_total_requests": inv.max_total_requests,
            "request_limit_mode": inv.request_limit_mode or "strict",
            "allow_multiple_profiles": bool(inv.allow_multiple_profiles),
            "max_extra_profiles": inv.max_extra_profiles,
            "created_at": inv.created_at.isoformat() + "Z",
            "is_used": inv.is_used,
            "used_at": inv.used_at.isoformat() + "Z" if inv.used_at else None,
            "status": compute_invite_status(inv, now),
            **revocation_info(inv, now),
            "invite_path": f"/cadastro?token={inv.token}",
        })

    total_pages = max(1, math.ceil(total / limit)) if total else 0
    return {
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": total_pages,
        "auto_revoke_days": get_auto_revoke_days(),
    }


def tool_obter_convite(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    token = (args.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe o 'token' do convite.")
    return get_invite_by_token(token=token, current_user=admin_user, db=db)


def tool_atualizar_convite(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    token = (args.get("token") or "").strip()
    if not token:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe o 'token' do convite.")

    allowed_fields = {
        "allow_multiple_profiles",
        "max_extra_profiles",
        "access_days",
        "request_limit_mode",
        "max_total_requests",
        "daily_request_limit",
        "email",
        "upgrade_only",
    }
    payload = {k: v for k, v in args.items() if k in allowed_fields}
    body = UpdateInviteRequest(**payload)
    return update_invite_by_token(token=token, body=body, current_user=admin_user, db=db)


def tool_revogar_convites(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Revoga convites não usados por id/token ou por idade. Por padrão só simula (dry_run=true)."""
    ids: List[str] = [str(x).strip() for x in (args.get("ids") or []) if str(x).strip()]
    tokens: List[str] = [str(x).strip() for x in (args.get("tokens") or []) if str(x).strip()]
    older_than_days = args.get("criados_ha_mais_de_dias")
    dry_run = True if args.get("dry_run") is None else bool(args.get("dry_run"))
    reason = (args.get("motivo") or "").strip() or "Revogado via MCP."
    now = datetime.utcnow()

    if not ids and not tokens and older_than_days is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Informe 'ids', 'tokens' ou 'criados_ha_mais_de_dias'.",
        )

    q = db.query(UserInvite).filter(UserInvite.revoked_at.is_(None))
    selectors = []
    if ids:
        selectors.append(UserInvite.id.in_(ids))
    if tokens:
        selectors.append(UserInvite.token.in_(tokens))
    if selectors:
        q = q.filter(or_(*selectors))
    if older_than_days is not None:
        try:
            days = int(older_than_days)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="'criados_ha_mais_de_dias' deve ser um número inteiro.")
        if days < 0:
            raise HTTPException(status_code=400, detail="'criados_ha_mais_de_dias' não pode ser negativo.")
        q = q.filter(UserInvite.created_at < now - timedelta(days=days))

    candidates = q.order_by(UserInvite.created_at.asc()).all()
    to_revoke = [inv for inv in candidates if not inv.is_used]
    ignored_used = [inv.token for inv in candidates if inv.is_used]

    items = [
        {
            "id": inv.id,
            "token": inv.token,
            "created_at": inv.created_at.isoformat() + "Z" if inv.created_at else None,
            "status_anterior": compute_invite_status(inv, now),
        }
        for inv in to_revoke
    ]

    if not dry_run:
        for inv in to_revoke:
            inv.revoked_at = now
            inv.revoked_reason = reason
        db.commit()

    return {
        "dry_run": dry_run,
        "total": len(items),
        "revogados": 0 if dry_run else len(items),
        "ignorados_ja_usados": ignored_used,
        "motivo": reason,
        "convites": items,
        "mensagem": (
            f"Simulação: {len(items)} convite(s) seriam revogados. Envie dry_run=false para confirmar."
            if dry_run
            else f"{len(items)} convite(s) revogado(s)."
        ),
    }
