"""
Tools MCP para gestão de convites:
- criar_convite
- listar_convites (com paginação real no banco e filtro por status)
- obter_convite
- atualizar_convite
"""
import math
from datetime import datetime
from typing import Any, Dict

from fastapi import HTTPException, status
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from models.models import User, UserInvite
from routes.invites import (
    CreateInviteRequest,
    UpdateInviteRequest,
    create_invite,
    get_invite_by_token,
    update_invite_by_token,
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
    if status_filter:
        if status_filter == "used":
            q = q.filter(UserInvite.is_used == True)
        elif status_filter == "expired":
            q = q.filter(UserInvite.is_used == False, UserInvite.expires_at.isnot(None), UserInvite.expires_at < now)
        elif status_filter == "active":
            q = q.filter(
                UserInvite.is_used == False,
                or_(UserInvite.expires_at.is_(None), UserInvite.expires_at >= now),
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Status inválido. Use 'active', 'used' ou 'expired'.",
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
        if inv.is_used:
            invite_status = "used"
        elif inv.expires_at and inv.expires_at < now:
            invite_status = "expired"
        else:
            invite_status = "active"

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
            "status": invite_status,
            "invite_path": f"/cadastro?token={inv.token}",
        })

    total_pages = max(1, math.ceil(total / limit)) if total else 0
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": total_pages}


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
