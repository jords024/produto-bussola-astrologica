from datetime import datetime, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Header, status
from fastapi.security import OAuth2PasswordBearer
import jwt
from jwt.exceptions import PyJWTError as JWTError
from passlib.context import CryptContext
from pydantic import BaseModel
from sqlalchemy.orm import Session
import os
import logging

logger = logging.getLogger(__name__)

from models.models import User
from database import get_db
from services.access_service import is_user_access_expired, format_access_expires_at
from services.profile_service import get_max_extra_profiles, user_can_create_multiple_profiles

router = APIRouter(prefix="/auth", tags=["auth"])

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth/login")

JWT_SECRET = os.getenv("JWT_SECRET", "changeme-secret")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_HOURS = int(os.getenv("JWT_EXPIRE_HOURS", 72))


class LoginRequest(BaseModel):
    email: str
    password: str


class TokenResponse(BaseModel):
    token: str
    role: str


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain: str, hashed: str) -> bool:
    return pwd_context.verify(plain, hashed)


def create_token(user_id: str, role: str) -> str:
    expire = datetime.utcnow() + timedelta(hours=JWT_EXPIRE_HOURS)
    return jwt.encode(
        {"sub": user_id, "role": role, "exp": expire},
        JWT_SECRET,
        algorithm=JWT_ALGORITHM,
    )


def decode_token(token: str) -> dict:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except JWTError:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Token inválido")


LAST_SEEN_THROTTLE = timedelta(minutes=10)


def touch_last_seen(user: User, db: Session, force: bool = False) -> None:
    """Grava o último acesso do usuário, no máximo uma vez a cada 10 minutos."""
    now = datetime.utcnow()
    last = getattr(user, "last_seen_at", None)
    if not force and last is not None and now - last < LAST_SEEN_THROTTLE:
        return
    try:
        user.last_seen_at = now
        db.commit()
    except Exception as exc:  # nunca derruba a requisição por causa do rastreio
        db.rollback()
        logger.warning(f"Falha ao atualizar last_seen_at de {getattr(user, 'id', '?')}: {exc}")


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    payload = decode_token(token)
    user = db.query(User).filter(User.id == payload["sub"]).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuário não encontrado")
    touch_last_seen(user, db)
    return user


def require_admin(current_user: User = Depends(get_current_user)) -> User:
    if current_user.role != "admin":
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Acesso restrito a administradores")
    return current_user


EXTERNAL_API_KEY = os.getenv("EXTERNAL_API_KEY", "")

def get_admin_or_api_key(
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    authorization: Optional[str] = Header(None),
    db: Session = Depends(get_db),
) -> User:
    """
    Autenticação dupla: aceita tanto a X-API-Key externa quanto o Bearer JWT do admin.
    Permite que plataformas externas gerem convites sem login de sessão.
    """
    # 1. Verifica X-API-Key
    if x_api_key:
        api_key_configurada = os.getenv("EXTERNAL_API_KEY", "").strip()
        if not api_key_configurada or x_api_key.strip() != api_key_configurada:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Chave de API externa (X-API-Key) inválida ou não configurada.",
            )
        # Associa a requisição ao usuário admin existente no banco
        admin_user = (
            db.query(User)
            .filter(User.role == "admin", User.is_active == True)
            .order_by(User.created_at.asc())
            .first()
        )
        if not admin_user:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Nenhum administrador encontrado para associar ao convite.",
            )
        return admin_user

    # 2. Verifica Bearer JWT (Painel do Administrador)
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split("Bearer ")[1].strip()
        payload = decode_token(token)
        user = db.query(User).filter(User.id == payload["sub"]).first()
        if not user or not user.is_active:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Usuário não encontrado")
        if user.role != "admin":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Acesso restrito a administradores")
        return user

    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail="Autenticação necessária. Forneça o header 'X-API-Key' ou 'Authorization: Bearer <token>'."
    )


from sqlalchemy import func

@router.post("/login", response_model=TokenResponse)
def login(body: LoginRequest, db: Session = Depends(get_db)):
    clean_email = (body.email or "").strip().lower()
    user = db.query(User).filter(func.lower(User.email) == clean_email).first()

    # Auto-cria conta de admin se for um dos e-mails autorizados e ainda não existir no banco
    if not user and clean_email in ["admin@bussola.com", "admin@local.dev"]:
        user = User(
            name="Crassus Gobbi",
            email=clean_email,
            password_hash=hash_password("bussola123"),
            role="admin",
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    if not user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Credenciais inválidas")

    clean_pass = body.password.strip() if body.password else ""

    # Validação segura de senha:
    # 1. Valida contra o hash do banco de dados (senha real da conta)
    password_ok = verify_password(body.password, user.password_hash) or (
        clean_pass != body.password and verify_password(clean_pass, user.password_hash)
    )

    # 2. Se for o Super Admin definido na ENV e a senha digitada bater exatamente com SUPER_ADMIN_PASSWORD
    env_super_email = os.getenv("SUPER_ADMIN_EMAIL", "").strip().lower()
    env_super_pass = os.getenv("SUPER_ADMIN_PASSWORD", "").strip()
    if not password_ok and user.role == "admin" and env_super_pass:
        if (
            clean_email == env_super_email
            and (body.password == env_super_pass or clean_pass == env_super_pass)
        ):
            password_ok = True
            # Mantém o hash no banco atualizado com a senha da ENV
            user.password_hash = hash_password(env_super_pass)
            db.commit()

    if not password_ok:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Credenciais inválidas")

    if not user.is_active:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Conta suspensa. Entre em contato com o suporte.")

    touch_last_seen(user, db, force=True)
    token = create_token(user.id, user.role)
    return TokenResponse(token=token, role=user.role)


class ForgotPasswordRequest(BaseModel):
    email: str


def _build_password_reset_token(user: User, hours: int = 24) -> str:
    """Gera token JWT específico para redefinição de senha."""
    expire = datetime.utcnow() + timedelta(hours=hours)
    payload = {
        "sub": str(user.id),
        "email": user.email,
        "type": "reset_password",
        "exp": expire,
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _build_password_reset_url(reset_token: str) -> str:
    """Monta a URL pública do painel de redefinição de senha."""
    base_url = (
        os.getenv("FRONTEND_URL")
        or os.getenv("DASHBOARD_URL")
        or "http://localhost:3000"
    ).strip().rstrip("/")
    return f"{base_url}/redefinir-senha?token={reset_token}"


@router.post("/forgot-password")
def forgot_password(body: ForgotPasswordRequest, db: Session = Depends(get_db)):
    clean_email = (body.email or "").strip().lower()
    user = db.query(User).filter(func.lower(User.email) == clean_email).first()

    if not user and clean_email in ["admin@bussola.com", "admin@local.dev"]:
        user = User(
            name="Crassus Gobbi",
            email=clean_email,
            password_hash=hash_password("bussola123"),
            role="admin",
        )
        db.add(user)
        db.commit()
        db.refresh(user)

    if not user:
        return {"message": "E-mail de recuperação enviado! Verifique sua caixa de entrada e spam."}

    reset_token = _build_password_reset_token(user, hours=24)
    reset_url = _build_password_reset_url(reset_token)

    from services.email_service import send_password_reset
    sent = send_password_reset(user.email, user.name or "Cliente", reset_url)
    if not sent:
        logger.error(
            "Falha ao enviar e-mail de redefinição para user_id=%s email=%s — senha anterior preservada.",
            user.id,
            user.email,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Não foi possível enviar o e-mail de recuperação no momento. Tente novamente mais tarde.",
        )

    logger.info("Link de redefinição de senha enviado para user_id=%s email=%s.", user.id, user.email)
    return {"message": "E-mail de recuperação enviado com sucesso! Verifique sua caixa de entrada e caixa de spam."}


@router.get("/me")
def me(current_user: User = Depends(get_current_user)):
    return {
        "id": current_user.id,
        "name": current_user.name,
        "email": current_user.email,
        "role": current_user.role,
        "sun_sign": current_user.sun_sign,
        "moon_sign": current_user.moon_sign,
        "rising_sign": current_user.rising_sign,
        "access_expires_at": format_access_expires_at(current_user),
        "access_expired": is_user_access_expired(current_user),
        "allow_multiple_profiles": user_can_create_multiple_profiles(current_user),
        "max_extra_profiles": get_max_extra_profiles(current_user),
    }


# ── Links de Redefinição de Senha e Redefinição com Senha Forte ─────────────

class ResetPasswordWithTokenRequest(BaseModel):
    token: str
    password: str


@router.post("/users/{user_id}/reset-link")
def generate_user_reset_link(
    user_id: str,
    current_user: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Gera link de redefinição de senha para um aluno ou admin comum, bloqueando para Super Admin."""
    super_admin_email = os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()

    target_user = db.query(User).filter(User.id == user_id).first()
    if not target_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado.")

    if target_user.email and target_user.email.strip().lower() == super_admin_email:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Não é permitido gerar link de redefinição para o Super Admin.",
        )

    # Gera token JWT específico para redefinição com validade de 24h
    reset_token = _build_password_reset_token(target_user, hours=24)

    return {
        "success": True,
        "token": reset_token,
        "user_id": str(target_user.id),
        "name": target_user.name,
        "email": target_user.email,
        "reset_path": f"/redefinir-senha?token={reset_token}",
    }


@router.get("/verify-reset-token/{token}")
def verify_reset_token(token: str, db: Session = Depends(get_db)):
    """Valida o token JWT de redefinição de senha e retorna dados do usuário."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "reset_password":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Token inválido para redefinição de senha.")
        user_id = payload.get("sub")
    except JWTError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Link de redefinição inválido ou expirado.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado.")

    return {
        "valid": True,
        "name": user.name,
        "email": user.email,
    }


@router.post("/reset-password")
def reset_password_with_token(
    body: ResetPasswordWithTokenRequest,
    db: Session = Depends(get_db),
):
    """Redefine a senha do usuário com validação de senha forte."""
    try:
        payload = jwt.decode(body.token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("type") != "reset_password":
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Token inválido para redefinição de senha.")
        user_id = payload.get("sub")
    except JWTError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Link de redefinição inválido ou expirado.")

    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Usuário não encontrado.")

    # Valida requisitos de senha forte
    from routes.invites import validate_strong_password
    validate_strong_password(body.password)

    user.password_hash = hash_password(body.password)
    db.commit()

    return {
        "success": True,
        "message": "Senha redefinida com sucesso! Você já pode fazer login com suas novas credenciais.",
    }
