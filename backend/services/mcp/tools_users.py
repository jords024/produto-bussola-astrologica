"""
Tools MCP para gestão de usuários:
- criar_usuario (criação automática completa com defaults configuráveis e link de senha)
- listar_usuarios (com paginação real no banco e filtros)
- obter_usuario
- atualizar_usuario (inclui ativar/desativar, sem exclusão definitiva)
- consultar_limites_usuario / atualizar_limites_usuario
- atualizar_limites_em_lote / atualizar_acesso_perfis_em_lote
- gerar_link_redefinicao_senha
"""
import logging
import math
import os
import secrets
import string
import uuid
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional

import jwt
from fastapi import HTTPException, status
from pydantic import BaseModel, EmailStr
from sqlalchemy import Date, cast, func
from sqlalchemy.orm import Session

from models.models import Analise, AstroProfile, User
from routes.auth import JWT_ALGORITHM, JWT_SECRET, hash_password
from routes.invites import validate_strong_password
from routes.request_limits import (
    BatchUpdateAccessProfilesBody,
    BatchUpdateUserRequestLimitsBody,
    UpdateUserRequestLimitsBody,
    batch_update_access_and_profiles,
    batch_update_user_request_limits,
    get_user_request_limits,
    update_user_request_limits,
)
from services.access_service import resolve_access_expires_at
from services.ai_model_config_service import normalize_optional_model_id, resolve_reading_model_for_user
from services.email_service import send_boas_vindas
from services.profile_service import apply_multiple_profiles_config, serialize_panel_user
from services.request_limit_service import apply_request_limits_config, count_all_users_ai_requests, count_user_ai_requests

logger = logging.getLogger(__name__)

_PASSWORD_SPECIALS = "!@#$%^&*-_+="


def _super_admin_email() -> str:
    return os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()


def _base_frontend_url() -> str:
    url = os.getenv("FRONTEND_URL") or os.getenv("DASHBOARD_URL") or "https://bussolaastrologica.com.br"
    return url.rstrip("/")


def _env_optional_int(name: str) -> Optional[int]:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        val = int(raw)
        return val if val > 0 else None
    except ValueError:
        return None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "sim", "yes", "on")


def _load_user_creation_defaults() -> Dict[str, Any]:
    """Lê os defaults configuráveis no .env para a criação automática de usuários."""
    mode = os.getenv("MCP_DEFAULT_REQUEST_LIMIT_MODE", "strict").strip().lower() or "strict"
    if mode not in ("strict", "quota_then_daily"):
        mode = "strict"
    return {
        "access_days": _env_optional_int("MCP_DEFAULT_ACCESS_DAYS"),
        "allow_multiple_profiles": _env_bool("MCP_DEFAULT_ALLOW_MULTIPLE_PROFILES", False),
        "max_extra_profiles": _env_optional_int("MCP_DEFAULT_MAX_EXTRA_PROFILES"),
        "daily_request_limit": _env_optional_int("MCP_DEFAULT_DAILY_REQUEST_LIMIT"),
        "max_total_requests": _env_optional_int("MCP_DEFAULT_MAX_TOTAL_REQUESTS"),
        "request_limit_mode": mode,
    }


def _generate_strong_password(length: int = 16) -> str:
    """Gera senha aleatória forte compatível com validate_strong_password."""
    length = max(12, length)
    chars = [
        secrets.choice(string.ascii_uppercase),
        secrets.choice(string.ascii_lowercase),
        secrets.choice(string.digits),
        secrets.choice(_PASSWORD_SPECIALS),
    ]
    alphabet = string.ascii_letters + string.digits + _PASSWORD_SPECIALS
    chars.extend(secrets.choice(alphabet) for _ in range(length - 4))
    secrets.SystemRandom().shuffle(chars)
    pwd = "".join(chars)
    validate_strong_password(pwd)
    return pwd


def _build_reset_link_payload(user: User) -> Dict[str, str]:
    """Gera token e URLs de redefinição de senha válidos por 24h."""
    expire = datetime.utcnow() + timedelta(hours=24)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "type": "reset_password",
        "exp": expire,
    }
    reset_token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    reset_path = f"/redefinir-senha?token={reset_token}"
    base = _base_frontend_url()
    return {
        "reset_token": reset_token,
        "reset_path": reset_path,
        "reset_url": f"{base}{reset_path}",
        "login_url": f"{base}/login",
    }


def _resolve_user(db: Session, user_id: Optional[str] = None, email: Optional[str] = None) -> User:
    clean_id = (user_id or "").strip()
    clean_email = (email or "").strip().lower()
    if not clean_id and not clean_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Informe 'user_id' ou 'email' do usuário.",
        )

    user = None
    if clean_id:
        user = db.query(User).filter(User.id == clean_id).first()
    elif clean_email:
        user = db.query(User).filter(func.lower(User.email) == clean_email).first()

    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado.")
    return user


def _iso_or_none(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _activity_fields(user: User, last_ai: Optional[datetime]) -> Dict[str, Any]:
    return {
        "last_seen_at": _iso_or_none(getattr(user, "last_seen_at", None)),
        "ultima_analise_em": _iso_or_none(last_ai),
        "suspended_at": _iso_or_none(getattr(user, "suspended_at", None)),
        "suspension_reason": getattr(user, "suspension_reason", None),
    }


def _assert_not_super_admin(user: User, action_msg: str) -> None:
    if user.email and user.email.strip().lower() == _super_admin_email():
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=action_msg)


class _EmailCheckModel(BaseModel):
    email: EmailStr


def tool_criar_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Cria uma conta já ativa com senha automática/link de redefinição e permissões configuradas."""
    raw_name = (args.get("name") or "").strip()
    if not raw_name:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe o nome do usuário ('name').")

    raw_email = (args.get("email") or "").strip().lower()
    if not raw_email:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Informe o e-mail do usuário ('email').")
    try:
        clean_email = str(_EmailCheckModel(email=raw_email).email).strip().lower()
    except Exception:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="E-mail inválido.")

    if db.query(User).filter(func.lower(User.email) == clean_email).first():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Já existe um usuário cadastrado com este e-mail.",
        )

    clean_role = (args.get("role") or "client").strip().lower()
    if clean_role not in ("client", "internal_client", "admin"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Papel inválido. Use 'client', 'internal_client' ou 'admin'.",
        )

    raw_password = args.get("password")
    auto_generated = not (isinstance(raw_password, str) and raw_password.strip())
    final_password = _generate_strong_password() if auto_generated else raw_password.strip()
    validate_strong_password(final_password)

    defaults = _load_user_creation_defaults()

    access_days = args.get("access_days") if "access_days" in args else defaults["access_days"]
    access_expires_at = args.get("access_expires_at")
    allow_multiple = (
        args.get("allow_multiple_profiles")
        if "allow_multiple_profiles" in args
        else defaults["allow_multiple_profiles"]
    )
    max_extra = (
        args.get("max_extra_profiles")
        if "max_extra_profiles" in args
        else defaults["max_extra_profiles"]
    )
    unlimited_extra = bool(args.get("unlimited_extra_profiles", False))

    daily_limit = (
        args.get("daily_request_limit")
        if "daily_request_limit" in args
        else defaults["daily_request_limit"]
    )
    max_total = (
        args.get("max_total_requests")
        if "max_total_requests" in args
        else defaults["max_total_requests"]
    )
    unlimited_daily = bool(args.get("unlimited_daily_requests", False))
    unlimited_total = bool(args.get("unlimited_total_requests", False))
    limit_mode = (
        args.get("request_limit_mode")
        if "request_limit_mode" in args
        else defaults["request_limit_mode"]
    )

    ai_max_model = normalize_optional_model_id(args.get("ai_model_max_limit"), "modelo do limite máximo") if "ai_model_max_limit" in args else None
    ai_daily_model = normalize_optional_model_id(args.get("ai_model_daily_limit"), "modelo do limite por dia") if "ai_model_daily_limit" in args else None

    clean_whatsapp = (str(args.get("whatsapp")).strip() or None) if args.get("whatsapp") else None
    expires_at_dt = resolve_access_expires_at(clean_role, access_days, access_expires_at)
    is_active = True if "is_active" not in args or args["is_active"] is None else bool(args["is_active"])
    generate_reset_link = True if "generate_reset_link" not in args or args["generate_reset_link"] is None else bool(args["generate_reset_link"])
    send_welcome_email = bool(args.get("send_welcome_email", False))

    new_user = User(
        id=str(uuid.uuid4()),
        name=raw_name,
        email=clean_email,
        whatsapp=clean_whatsapp,
        password_hash=hash_password(final_password),
        role=clean_role,
        is_active=is_active,
        access_expires_at=expires_at_dt,
        ai_model_max_limit=ai_max_model if clean_role != "admin" else None,
        ai_model_daily_limit=ai_daily_model if clean_role != "admin" else None,
    )
    apply_multiple_profiles_config(new_user, clean_role, allow_multiple, max_extra, unlimited_extra)

    provided_limit_fields = {"request_limit_mode"}
    if daily_limit is not None or unlimited_daily or "daily_request_limit" in args:
        provided_limit_fields.add("daily_request_limit")
    if max_total is not None or unlimited_total or "max_total_requests" in args:
        provided_limit_fields.add("max_total_requests")

    apply_request_limits_config(
        new_user,
        clean_role,
        daily_limit,
        max_total,
        unlimited_daily,
        unlimited_total,
        provided_limit_fields,
        limit_mode,
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)

    welcome_email_sent: Optional[bool] = None
    if send_welcome_email:
        sent = bool(
            send_boas_vindas(
                to_email=new_user.email,
                name=new_user.name,
                password=final_password,
                sun_sign=new_user.sun_sign or "Bússola Astrológica",
            )
        )
        new_user.email_status = "sent" if sent else "failed"
        new_user.email_sent_at = datetime.utcnow() if sent else None
        db.commit()
        db.refresh(new_user)
        welcome_email_sent = sent

    user_payload = serialize_panel_user(new_user)
    user_payload["created_at"] = new_user.created_at.isoformat() if new_user.created_at else None

    logger.info(f"[MCP] Usuário criado automaticamente: email='{new_user.email}', role='{new_user.role}', por='{admin_user.email}'.")

    result: Dict[str, Any] = {
        "success": True,
        "message": "Usuário criado automaticamente com sucesso.",
        "user": user_payload,
        "password_auto_generated": auto_generated,
        "login_url": f"{_base_frontend_url()}/login",
    }
    if generate_reset_link:
        reset_info = _build_reset_link_payload(new_user)
        result["reset_path"] = reset_info["reset_path"]
        result["reset_url"] = reset_info["reset_url"]
    if send_welcome_email:
        result["welcome_email_sent"] = welcome_email_sent
    if auto_generated:
        result["generated_password"] = final_password
    return result


def tool_listar_usuarios(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Lista usuários com paginação real no banco e filtros."""
    page = max(1, int(args.get("page") or 1))
    limit = min(100, max(1, int(args.get("limit") or 20)))
    sort_order = (args.get("sort_order") or "desc").strip().lower()
    if sort_order not in ("asc", "desc"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="sort_order deve ser 'asc' ou 'desc'.")

    q = db.query(User)
    role = (args.get("role") or "").strip().lower()
    if role:
        q = q.filter(User.role == role)

    if bool(args.get("sem_vencimento", False)):
        q = q.filter(User.access_expires_at.is_(None), User.role != "admin")

    if args.get("inativo_ha_dias") is not None:
        try:
            inactive_days = max(1, int(args.get("inativo_ha_dias")))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="'inativo_ha_dias' deve ser um número inteiro.")
        cutoff = datetime.utcnow() - timedelta(days=inactive_days)
        recent_ai = (
            db.query(Analise.id)
            .filter(Analise.user_id == User.id, Analise.status == "ok", Analise.created_at >= cutoff)
            .exists()
        )
        q = q.filter(func.coalesce(User.last_seen_at, User.created_at) < cutoff, ~recent_ai)

    search = (args.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        q = q.filter((User.name.ilike(like)) | (User.email.ilike(like)) | (User.whatsapp.ilike(like)))

    for field_name, is_start in (("start_date", True), ("end_date", False)):
        raw_dt = (args.get(field_name) or "").strip()
        if raw_dt:
            try:
                parsed = date.fromisoformat(raw_dt)
            except ValueError:
                raise HTTPException(status_code=400, detail=f"Data inválida em '{field_name}'. Use YYYY-MM-DD.")
            if is_start:
                q = q.filter(cast(User.created_at, Date) >= parsed)
            else:
                q = q.filter(cast(User.created_at, Date) <= parsed)

    total = q.count()
    order_cols = (User.created_at.asc(), User.id.asc()) if sort_order == "asc" else (User.created_at.desc(), User.id.desc())
    users = q.order_by(*order_cols).offset((page - 1) * limit).limit(limit).all()

    usage_by_user = count_all_users_ai_requests(db)
    super_email = _super_admin_email()
    page_ids = [str(u.id) for u in users]
    last_ai_by_user = (
        dict(
            (str(uid), dt)
            for uid, dt in db.query(Analise.user_id, func.max(Analise.created_at))
            .filter(Analise.status == "ok", Analise.user_id.in_(page_ids))
            .group_by(Analise.user_id)
            .all()
        )
        if page_ids
        else {}
    )

    items = []
    for u in users:
        is_super = (u.email.strip().lower() == super_email) if u.email else False
        usage = usage_by_user.get(str(u.id), {})
        item = serialize_panel_user(
            u,
            is_super=is_super,
            is_current=(str(u.id) == str(admin_user.id)),
            include_birth_summary=True,
            daily_used=usage.get("daily_used", 0),
            total_used=usage.get("total_used", 0),
        )
        item.update(_activity_fields(u, last_ai_by_user.get(str(u.id))))
        items.append(item)

    total_pages = max(1, math.ceil(total / limit)) if total else 0
    return {"items": items, "total": total, "page": page, "limit": limit, "total_pages": total_pages}


def tool_obter_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Obtém detalhes completos de um usuário por user_id ou email."""
    user = _resolve_user(db, user_id=args.get("user_id"), email=args.get("email"))
    usage = count_user_ai_requests(user, db)
    model_info = resolve_reading_model_for_user(user, db)
    extra_profiles_count = db.query(func.count(AstroProfile.id)).filter(AstroProfile.owner_user_id == user.id).scalar() or 0
    is_super = (user.email.strip().lower() == _super_admin_email()) if user.email else False

    payload = serialize_panel_user(
        user,
        is_super=is_super,
        is_current=(str(user.id) == str(admin_user.id)),
        include_birth_summary=True,
        daily_used=usage["daily_used"],
        total_used=usage["total_used"],
    )
    payload["extra_profiles_count"] = int(extra_profiles_count)
    last_ai = (
        db.query(func.max(Analise.created_at))
        .filter(Analise.user_id == user.id, Analise.status == "ok")
        .scalar()
    )
    payload.update(_activity_fields(user, last_ai))
    payload["active_ai_model"] = model_info["model"]
    payload["active_ai_phase"] = model_info["phase"]
    payload["effective_max_model"] = model_info["effective_max_model"]
    payload["effective_daily_model"] = model_info["effective_daily_model"]
    return payload


def tool_atualizar_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Atualiza dados, status (is_active), acesso, múltiplos perfis e limites de um usuário."""
    user = _resolve_user(db, user_id=args.get("user_id"), email=args.get("email"))
    _assert_not_super_admin(user, "Não é permitido alterar as credenciais ou papel do Super Admin.")

    if "new_email" in args and args["new_email"]:
        try:
            clean_email = str(_EmailCheckModel(email=str(args["new_email"]).strip().lower()).email).strip().lower()
        except Exception:
            raise HTTPException(status_code=400, detail="Novo e-mail inválido.")
        conflict = db.query(User).filter(func.lower(User.email) == clean_email, User.id != user.id).first()
        if conflict:
            raise HTTPException(status_code=400, detail="Este e-mail já está sendo utilizado por outro usuário.")
        user.email = clean_email

    if "name" in args and args["name"] is not None:
        clean_name = str(args["name"]).strip()
        if not clean_name:
            raise HTTPException(status_code=400, detail="O nome não pode ficar vazio.")
        user.name = clean_name

    if "whatsapp" in args:
        user.whatsapp = (str(args["whatsapp"]).strip() or None) if args["whatsapp"] is not None else None

    if "role" in args and args["role"] is not None:
        clean_role = str(args["role"]).strip().lower()
        if clean_role not in ("client", "internal_client", "admin"):
            raise HTTPException(status_code=400, detail="Papel inválido. Use 'client', 'internal_client' ou 'admin'.")
        user.role = clean_role

    if "is_active" in args and args["is_active"] is not None:
        new_active = bool(args["is_active"])
        if user.is_active and not new_active:
            user.suspended_at = datetime.utcnow()
        elif new_active:
            user.suspended_at = None
            user.suspension_reason = None
        user.is_active = new_active

    effective_role = user.role
    if effective_role == "admin" or bool(args.get("clear_expiration", False)):
        user.access_expires_at = None
    elif args.get("access_days") is not None or args.get("access_expires_at") is not None:
        user.access_expires_at = resolve_access_expires_at(effective_role, args.get("access_days"), args.get("access_expires_at"))

    apply_multiple_profiles_config(
        user,
        effective_role,
        args.get("allow_multiple_profiles"),
        args.get("max_extra_profiles"),
        bool(args.get("unlimited_extra_profiles", False)),
    )

    limit_keys = {"daily_request_limit", "max_total_requests", "unlimited_daily_requests", "unlimited_total_requests", "request_limit_mode"}
    provided_limit_fields = {k for k in limit_keys if k in args}
    if provided_limit_fields:
        apply_request_limits_config(
            user,
            effective_role,
            args.get("daily_request_limit"),
            args.get("max_total_requests"),
            bool(args.get("unlimited_daily_requests", False)),
            bool(args.get("unlimited_total_requests", False)),
            provided_limit_fields,
            args.get("request_limit_mode"),
        )

    if "ai_model_max_limit" in args:
        user.ai_model_max_limit = normalize_optional_model_id(args.get("ai_model_max_limit"), "modelo do limite máximo")
    if "ai_model_daily_limit" in args:
        user.ai_model_daily_limit = normalize_optional_model_id(args.get("ai_model_daily_limit"), "modelo do limite por dia")

    raw_new_password = args.get("password")
    regenerate_password = bool(args.get("regenerate_password", False))
    send_welcome_email = bool(args.get("send_welcome_email", False))
    generate_reset_link = bool(args.get("generate_reset_link", False))

    password_to_send: Optional[str] = None
    password_auto_generated = False
    if isinstance(raw_new_password, str) and raw_new_password.strip():
        password_to_send = raw_new_password.strip()
        validate_strong_password(password_to_send)
        user.password_hash = hash_password(password_to_send)
    elif regenerate_password:
        password_to_send = _generate_strong_password()
        password_auto_generated = True
        user.password_hash = hash_password(password_to_send)
    elif send_welcome_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Para enviar o e-mail de boas-vindas na atualização, informe 'password' ou defina 'regenerate_password=true'.",
        )

    db.commit()
    db.refresh(user)

    welcome_email_sent: Optional[bool] = None
    if send_welcome_email and password_to_send:
        sent = bool(
            send_boas_vindas(
                to_email=user.email,
                name=user.name,
                password=password_to_send,
                sun_sign=user.sun_sign or "Bússola Astrológica",
            )
        )
        user.email_status = "sent" if sent else "failed"
        user.email_sent_at = datetime.utcnow() if sent else None
        db.commit()
        db.refresh(user)
        welcome_email_sent = sent

    logger.info(f"[MCP] Usuário atualizado: email='{user.email}' por='{admin_user.email}'.")
    result: Dict[str, Any] = {
        "success": True,
        "message": "Usuário atualizado com sucesso.",
        "user": serialize_panel_user(user),
    }
    if password_auto_generated and password_to_send:
        result["password_auto_generated"] = True
        result["generated_password"] = password_to_send
    if generate_reset_link:
        reset_info = _build_reset_link_payload(user)
        result["reset_path"] = reset_info["reset_path"]
        result["reset_url"] = reset_info["reset_url"]
        result["login_url"] = reset_info["login_url"]
    if send_welcome_email:
        result["welcome_email_sent"] = welcome_email_sent
    return result


def tool_consultar_limites_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    return get_user_request_limits(
        email=args.get("email"),
        user_id=args.get("user_id"),
        current_user=admin_user,
        db=db,
    )


def tool_atualizar_limites_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    allowed_fields = {
        "email", "user_id", "daily_request_limit", "max_total_requests",
        "unlimited_daily_requests", "unlimited_total_requests",
        "request_limit_mode", "ai_model_max_limit", "ai_model_daily_limit",
    }
    payload = {k: v for k, v in args.items() if k in allowed_fields}
    body = UpdateUserRequestLimitsBody(**payload)
    return update_user_request_limits(body=body, current_user=admin_user, db=db)


def tool_atualizar_limites_em_lote(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    allowed_fields = {
        "ids", "daily_request_limit", "max_total_requests",
        "unlimited_daily_requests", "unlimited_total_requests", "request_limit_mode",
    }
    payload = {k: v for k, v in args.items() if k in allowed_fields}
    body = BatchUpdateUserRequestLimitsBody(**payload)
    return batch_update_user_request_limits(body=body, current_user=admin_user, db=db)


def tool_atualizar_acesso_perfis_em_lote(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    allowed_fields = {
        "ids", "update_access", "access_days", "access_expires_at", "clear_expiration",
        "update_multiple_profiles", "allow_multiple_profiles", "max_extra_profiles", "unlimited_extra_profiles",
    }
    payload = {k: v for k, v in args.items() if k in allowed_fields}
    body = BatchUpdateAccessProfilesBody(**payload)
    return batch_update_access_and_profiles(body=body, current_user=admin_user, db=db)


def tool_gerar_link_redefinicao_senha(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    user = _resolve_user(db, user_id=args.get("user_id"), email=args.get("email"))
    _assert_not_super_admin(user, "Não é permitido gerar link de redefinição para o Super Admin.")
    reset_info = _build_reset_link_payload(user)
    logger.info(f"[MCP] Link de redefinição gerado para '{user.email}' por '{admin_user.email}'.")
    return {
        "success": True,
        "user_id": str(user.id),
        "name": user.name,
        "email": user.email,
        "token": reset_info["reset_token"],
        "reset_path": reset_info["reset_path"],
        "reset_url": reset_info["reset_url"],
    }
