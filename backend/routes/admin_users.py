import os
import uuid
import logging
from datetime import date
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import func, cast, Date
from sqlalchemy.orm import Session

from models.models import User
from database import get_db
from routes.auth import require_admin, hash_password
from routes.invites import validate_strong_password
from services.access_service import resolve_access_expires_at
from services.profile_service import (
    apply_multiple_profiles_config,
    delete_user_with_relations,
    serialize_panel_user,
)
from services.request_limit_service import apply_request_limits_config, count_all_users_ai_requests

router = APIRouter()
logger = logging.getLogger(__name__)


class CreatePanelUserRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    whatsapp: Optional[str] = None
    role: str = "client"
    access_days: Optional[int] = None
    access_expires_at: Optional[str] = None
    allow_multiple_profiles: Optional[bool] = False
    max_extra_profiles: Optional[int] = None
    unlimited_extra_profiles: Optional[bool] = False
    daily_request_limit: Optional[int] = None
    max_total_requests: Optional[int] = None
    unlimited_daily_requests: Optional[bool] = False
    unlimited_total_requests: Optional[bool] = False
    request_limit_mode: Optional[str] = None


class UpdatePanelUserRequest(BaseModel):
    name: Optional[str] = None
    email: Optional[EmailStr] = None
    whatsapp: Optional[str] = None
    role: Optional[str] = None
    is_active: Optional[bool] = None
    access_days: Optional[int] = None
    access_expires_at: Optional[str] = None
    clear_expiration: Optional[bool] = False
    allow_multiple_profiles: Optional[bool] = None
    max_extra_profiles: Optional[int] = None
    unlimited_extra_profiles: Optional[bool] = False
    daily_request_limit: Optional[int] = None
    max_total_requests: Optional[int] = None
    unlimited_daily_requests: Optional[bool] = False
    unlimited_total_requests: Optional[bool] = False
    request_limit_mode: Optional[str] = None


class BatchDeleteUsersRequest(BaseModel):
    ids: List[str]


@router.get("/users")
def list_panel_users(
    search: Optional[str] = Query(None),
    role: Optional[str] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    sort_order: str = Query("desc", pattern="^(asc|desc)$"),
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Lista todos os usuários do sistema identificando super administradores."""
    super_admin_email = os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()

    q = db.query(User)
    if role:
        q = q.filter(User.role == role)
    if search:
        like = f"%{search.strip()}%"
        q = q.filter(
            (User.name.ilike(like)) | (User.email.ilike(like)) | (User.whatsapp.ilike(like))
        )
    if start_date:
        q = q.filter(cast(User.created_at, Date) >= start_date)
    if end_date:
        q = q.filter(cast(User.created_at, Date) <= end_date)

    usage_by_user = count_all_users_ai_requests(db)

    order_col = User.created_at.asc() if sort_order == "asc" else User.created_at.desc()
    users = q.order_by(order_col).all()
    items = []
    for u in users:
        is_super = (u.email.strip().lower() == super_admin_email) if u.email else False
        is_cur = (str(u.id) == str(current_user.id))
        usage = usage_by_user.get(str(u.id), {})
        items.append(
            serialize_panel_user(
                u,
                is_super=is_super,
                is_current=is_cur,
                include_birth_summary=True,
                daily_used=usage.get("daily_used", 0),
                total_used=usage.get("total_used", 0),
            )
        )

    # Super admin no topo
    items.sort(key=lambda x: (not x["is_super_admin"],))

    return {"items": items, "total": len(items)}


@router.post("/users", status_code=status.HTTP_201_CREATED)
def create_panel_user(
    body: CreatePanelUserRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Cria manualmente um novo usuário (aluno ou admin) já ativo e verificado."""
    clean_name = body.name.strip()
    if not clean_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe o nome do usuário.")
    validate_strong_password(body.password)

    clean_role = (body.role or "client").strip().lower()
    if clean_role not in ("client", "internal_client", "admin"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Papel inválido. Use 'client', 'internal_client' ou 'admin'.")

    clean_email = str(body.email).strip().lower()
    if db.query(User).filter(func.lower(User.email) == clean_email).first():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Já existe um usuário cadastrado com este e-mail.")

    clean_whatsapp = (body.whatsapp.strip() or None) if body.whatsapp else None
    expires_at_dt = resolve_access_expires_at(clean_role, body.access_days, body.access_expires_at)
    new_user = User(
        id=str(uuid.uuid4()),
        name=clean_name,
        email=clean_email,
        whatsapp=clean_whatsapp,
        password_hash=hash_password(body.password),
        role=clean_role,
        is_active=True,
        access_expires_at=expires_at_dt,
    )
    apply_multiple_profiles_config(
        new_user, clean_role, body.allow_multiple_profiles, body.max_extra_profiles, bool(body.unlimited_extra_profiles)
    )
    apply_request_limits_config(
        new_user, clean_role, body.daily_request_limit, body.max_total_requests,
        bool(body.unlimited_daily_requests), bool(body.unlimited_total_requests),
        set(body.model_fields_set), body.request_limit_mode,
    )
    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    logger.info(f"Usuário '{new_user.email}' ({new_user.role}) criado manualmente por '{current_user.email}'.")
    user_payload = serialize_panel_user(new_user)
    user_payload["created_at"] = new_user.created_at.isoformat() if new_user.created_at else None
    return {"success": True, "message": "Usuário criado com sucesso.", "user": user_payload}


@router.put("/users/{user_id}")
def update_panel_user(
    user_id: str,
    body: UpdatePanelUserRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Atualiza as informações de um usuário do painel, impedindo edição do Super Admin."""
    super_admin_email = os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado.")

    if user.email and user.email.strip().lower() == super_admin_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Não é permitido alterar as credenciais ou papel do Super Admin.",
        )

    if body.email:
        clean_email = str(body.email).strip().lower()
        conflict = db.query(User).filter(func.lower(User.email) == clean_email, User.id != user_id).first()
        if conflict:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Este e-mail já está sendo utilizado por outro usuário.",
            )
        user.email = clean_email

    if body.name is not None:
        user.name = body.name.strip()
    if body.whatsapp is not None:
        user.whatsapp = body.whatsapp.strip() or None
    if body.role is not None:
        clean_update_role = body.role.strip().lower()
        if clean_update_role not in ("client", "internal_client", "admin"):
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Papel inválido. Use 'client', 'internal_client' ou 'admin'.")
        user.role = clean_update_role
    if body.is_active is not None:
        user.is_active = body.is_active

    effective_role = (body.role.strip() if body.role is not None else user.role)
    if effective_role == "admin" or body.clear_expiration:
        user.access_expires_at = None
    elif body.access_days is not None or body.access_expires_at is not None:
        user.access_expires_at = resolve_access_expires_at(effective_role, body.access_days, body.access_expires_at)

    apply_multiple_profiles_config(
        user, effective_role, body.allow_multiple_profiles, body.max_extra_profiles, bool(body.unlimited_extra_profiles)
    )
    apply_request_limits_config(
        user, effective_role, body.daily_request_limit, body.max_total_requests,
        bool(body.unlimited_daily_requests), bool(body.unlimited_total_requests),
        set(body.model_fields_set), body.request_limit_mode,
    )

    db.commit()
    db.refresh(user)

    is_super = (user.email.strip().lower() == super_admin_email) if user.email else False
    is_cur = (str(user.id) == str(current_user.id))

    return {
        "success": True,
        "message": "Usuário atualizado com sucesso.",
        "user": serialize_panel_user(user, is_super=is_super, is_current=is_cur),
    }


def _delete_user_with_relations(db: Session, target_user: User) -> None:
    delete_user_with_relations(db, target_user)


@router.delete("/users/batch")
@router.post("/users/batch-delete")
def delete_panel_users_batch(
    body: BatchDeleteUsersRequest,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Exclui múltiplos usuários em lote, protegendo o Super Admin e o próprio usuário logado."""
    if not body.ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Nenhum usuário informado para exclusão.",
        )

    super_admin_email = os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()

    super_admin_protected = False
    deleted_count = 0

    try:
        for uid in body.ids:
            # Não deleta o próprio admin logado
            if str(uid) == str(current_user.id):
                super_admin_protected = True
                continue

            target_user = db.query(User).filter(User.id == uid).first()
            if not target_user:
                continue

            if target_user.email and target_user.email.strip().lower() == super_admin_email:
                super_admin_protected = True
                continue

            _delete_user_with_relations(db, target_user)
            deleted_count += 1

        db.commit()
    except Exception as e:
        db.rollback()
        logger.error(f"Erro ao excluir usuários em lote: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Erro ao excluir usuários: {str(e)}",
        )

    return {
        "success": True,
        "deleted_count": deleted_count,
        "super_admin_protected": super_admin_protected,
        "message": f"{deleted_count} usuário(s) excluído(s) com sucesso.",
    }
