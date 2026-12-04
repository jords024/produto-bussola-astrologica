"""
Revogação de convites.

- Revogação manual: `revoked_at` preenchido (painel/MCP).
- Revogação automática: convite nunca usado, sem data de expiração própria
  (validade "nunca"), criado há mais de INVITE_AUTO_REVOKE_DAYS dias (padrão 30).
  É calculada na hora da consulta, então vale também para convites antigos sem
  precisar de job agendado. INVITE_AUTO_REVOKE_DAYS=0 desliga a regra.
"""
import os
from datetime import datetime, timedelta
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import and_, or_

from models.models import UserInvite

DEFAULT_AUTO_REVOKE_DAYS = 30


def get_auto_revoke_days() -> int:
    raw = os.getenv("INVITE_AUTO_REVOKE_DAYS", "").strip()
    if not raw:
        return DEFAULT_AUTO_REVOKE_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_AUTO_REVOKE_DAYS


def auto_revoke_cutoff(now: Optional[datetime] = None) -> Optional[datetime]:
    days = get_auto_revoke_days()
    if days <= 0:
        return None
    return (now or datetime.utcnow()) - timedelta(days=days)


def is_invite_auto_revoked(invite: UserInvite, now: Optional[datetime] = None) -> bool:
    cutoff = auto_revoke_cutoff(now)
    if cutoff is None or invite.is_used or invite.expires_at is not None or not invite.created_at:
        return False
    return invite.created_at < cutoff


def is_invite_revoked(invite: UserInvite, now: Optional[datetime] = None) -> bool:
    if invite.is_used:
        return False
    return invite.revoked_at is not None or is_invite_auto_revoked(invite, now)


def compute_invite_status(invite: UserInvite, now: Optional[datetime] = None) -> str:
    """used | revoked | expired | active"""
    now = now or datetime.utcnow()
    if invite.is_used:
        return "used"
    if is_invite_revoked(invite, now):
        return "revoked"
    if invite.expires_at and invite.expires_at < now:
        return "expired"
    return "active"


def revocation_info(invite: UserInvite, now: Optional[datetime] = None) -> dict:
    """Campos extras de revogação para serialização."""
    auto = invite.revoked_at is None and is_invite_auto_revoked(invite, now)
    return {
        "revoked_at": invite.revoked_at.isoformat() + "Z" if invite.revoked_at else None,
        "revoked_reason": invite.revoked_reason
        if invite.revoked_at
        else (f"Revogado automaticamente: sem uso há mais de {get_auto_revoke_days()} dias." if auto else None),
        "auto_revoked": auto,
    }


def ensure_invite_not_revoked(invite: UserInvite) -> None:
    if is_invite_revoked(invite):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Este link de convite foi cancelado. Solicite um novo convite ao suporte.",
        )


def revoked_sql_filter(now: Optional[datetime] = None):
    """Filtro SQL para convites revogados (manual ou automático)."""
    cutoff = auto_revoke_cutoff(now)
    manual = and_(UserInvite.is_used == False, UserInvite.revoked_at.isnot(None))  # noqa: E712
    if cutoff is None:
        return manual
    auto = and_(
        UserInvite.is_used == False,  # noqa: E712
        UserInvite.expires_at.is_(None),
        UserInvite.created_at < cutoff,
    )
    return or_(manual, auto)
