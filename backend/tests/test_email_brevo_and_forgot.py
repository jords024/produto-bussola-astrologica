import os
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from fastapi.testclient import TestClient

from database import SessionLocal
from main import app
from models.models import User
from routes.auth import hash_password, verify_password
from services.email_service import send_boas_vindas, send_password_reset


@patch("services.brevo_service.requests.post")
def test_send_password_reset_uses_brevo_with_button_link(mock_post):
    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_post.return_value = mock_response

    reset_url = "https://bussolaappfront.example.com/redefinir-senha?token=jwt-token-123"
    env = {
        "BREVO_API_KEY": "xkeysib-mock-key",
        "BREVO_SENDER_NAME": "Bussola App",
        "BREVO_SENDER_EMAIL": "noreply@bussola.test",
    }
    with patch.dict(os.environ, env, clear=False):
        result = send_password_reset("aluno@bussola.test", "Maria Silva", reset_url)

    assert result is True
    assert mock_post.called
    args, kwargs = mock_post.call_args
    assert "api.brevo.com" in args[0]
    assert kwargs["headers"]["api-key"] == "xkeysib-mock-key"
    assert kwargs["json"]["sender"] == {"name": "Bussola App", "email": "noreply@bussola.test"}
    assert kwargs["json"]["to"][0]["email"] == "aluno@bussola.test"
    html = kwargs["json"]["htmlContent"]
    assert reset_url in html
    assert "Redefinir Minha Senha" in html
    assert "Sua nova senha de acesso" not in html


def test_send_password_reset_without_brevo_key_returns_false():
    with patch.dict(os.environ, {"BREVO_API_KEY": ""}, clear=False):
        result = send_password_reset(
            "aluno@bussola.test",
            "Maria",
            "https://bussolaappfront.example.com/redefinir-senha?token=abc",
        )
    assert result is False


@patch("services.brevo_service.requests.post")
def test_send_password_reset_handles_brevo_error(mock_post):
    mock_response = MagicMock()
    mock_response.status_code = 401
    mock_response.text = "Unauthorized"
    mock_post.return_value = mock_response

    with patch.dict(os.environ, {"BREVO_API_KEY": "xkeysib-invalid"}, clear=False):
        result = send_password_reset(
            "aluno@bussola.test",
            "Maria",
            "https://bussolaappfront.example.com/redefinir-senha?token=abc",
        )
    assert result is False


@patch("services.brevo_service.requests.post")
def test_send_boas_vindas_uses_brevo_success(mock_post):
    mock_response = MagicMock()
    mock_response.status_code = 201
    mock_post.return_value = mock_response

    env = {
        "BREVO_API_KEY": "xkeysib-mock-key",
        "BREVO_SENDER_NAME": "Bussola App",
        "BREVO_SENDER_EMAIL": "noreply@bussola.test",
        "DASHBOARD_URL": "https://bussolaappfront.example.com",
    }
    with patch.dict(os.environ, env, clear=False):
        result = send_boas_vindas("novo@bussola.test", "João Souza", "Senha@123!", "Áries")

    assert result is True
    assert mock_post.called
    args, kwargs = mock_post.call_args
    assert "api.brevo.com" in args[0]
    assert kwargs["json"]["to"][0]["email"] == "novo@bussola.test"
    assert "Senha@123!" in kwargs["json"]["htmlContent"]
    assert "Áries" in kwargs["json"]["htmlContent"]
    assert "João" in kwargs["json"]["subject"]


def test_send_boas_vindas_without_brevo_key_returns_false():
    with patch.dict(os.environ, {"BREVO_API_KEY": ""}, clear=False):
        result = send_boas_vindas("novo@bussola.test", "João", "Senha@123!", "Leão")
    assert result is False


def _ensure_test_user(email: str, raw_password: str) -> str:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user:
            user.password_hash = hash_password(raw_password)
            db.commit()
            return user.id
        user = User(
            name="Aluno Teste",
            email=email,
            password_hash=hash_password(raw_password),
            role="client",
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        return user.id
    finally:
        db.close()


def _cleanup_test_user(email: str) -> None:
    db = SessionLocal()
    try:
        user = db.query(User).filter(User.email == email).first()
        if user:
            db.delete(user)
            db.commit()
    finally:
        db.close()


def test_forgot_password_preserves_old_password_when_email_fails():
    email = "regressao_falha_brevo@bussola.test"
    old_password = "SenhaAntiga@123!"
    _ensure_test_user(email, old_password)

    client = TestClient(app)
    try:
        with patch("services.email_service.send_password_reset", return_value=False):
            response = client.post("/auth/forgot-password", json={"email": email})

        assert response.status_code == 503
        assert "detail" in response.json()

        db = SessionLocal()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            assert verify_password(old_password, user.password_hash) is True
        finally:
            db.close()
    finally:
        _cleanup_test_user(email)


def test_forgot_password_sends_valid_reset_link_without_changing_password():
    email = "regressao_link_brevo@bussola.test"
    old_password = "SenhaAntiga@123!"
    _ensure_test_user(email, old_password)
    captured = {}

    def fake_send(to_email: str, name: str, reset_url: str) -> bool:
        captured["email"] = to_email
        captured["reset_url"] = reset_url
        return True

    env = {"FRONTEND_URL": "", "DASHBOARD_URL": "https://bussolaappfront.example.com"}
    client = TestClient(app)
    try:
        with patch.dict(os.environ, env, clear=False):
            with patch("services.email_service.send_password_reset", side_effect=fake_send):
                response = client.post("/auth/forgot-password", json={"email": email})

        assert response.status_code == 200
        assert captured["email"] == email
        assert captured["reset_url"].startswith("https://bussolaappfront.example.com/redefinir-senha?token=")

        # Senha atual deve continuar funcionando até o usuário redefinir no painel
        db = SessionLocal()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            assert verify_password(old_password, user.password_hash) is True
        finally:
            db.close()

        # Token enviado no botão deve ser aceito por /auth/verify-reset-token/{token}
        token = parse_qs(urlparse(captured["reset_url"]).query)["token"][0]
        verify_res = client.get(f"/auth/verify-reset-token/{token}")
        assert verify_res.status_code == 200
        assert verify_res.json()["valid"] is True
        assert verify_res.json()["email"] == email

        # Usuário troca a senha no painel via /auth/reset-password
        new_password = "NovaSenhaForte@456!"
        reset_res = client.post(
            "/auth/reset-password",
            json={"token": token, "password": new_password},
        )
        assert reset_res.status_code == 200

        db = SessionLocal()
        try:
            user = db.query(User).filter(User.email == email).first()
            assert user is not None
            assert verify_password(new_password, user.password_hash) is True
            assert verify_password(old_password, user.password_hash) is False
        finally:
            db.close()
    finally:
        _cleanup_test_user(email)


def test_forgot_password_unknown_email_returns_generic_200():
    client = TestClient(app)
    with patch("services.email_service.send_password_reset") as mock_send:
        response = client.post(
            "/auth/forgot-password",
            json={"email": "naoexiste_xyz_123@bussola.test"},
        )
    assert response.status_code == 200
    assert not mock_send.called
