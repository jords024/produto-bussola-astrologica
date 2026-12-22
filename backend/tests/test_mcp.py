import json
import os
import uuid
import pytest
from fastapi.testclient import TestClient

from main import app
from database import SessionLocal
from models.models import McpToken, User, UserInvite
from routes.auth import create_token
from routes.invites import validate_strong_password
from services.mcp.rate_limit import mcp_rate_limiter

client = TestClient(app)
TEST_MCP_KEY = "mcp-test-key-super-segura-2026"


@pytest.fixture(autouse=True)
def setup_mcp_env():
    mcp_rate_limiter.reset()
    old_values = {
        k: os.environ.get(k)
        for k in (
            "MCP_API_KEY",
            "MCP_RATE_LIMIT_GLOBAL_PER_MIN",
            "MCP_RATE_LIMIT_READ_PER_MIN",
            "MCP_RATE_LIMIT_WRITE_PER_MIN",
            "MCP_RATE_LIMIT_BATCH_PER_MIN",
        )
    }
    os.environ["MCP_API_KEY"] = TEST_MCP_KEY
    os.environ["MCP_RATE_LIMIT_GLOBAL_PER_MIN"] = "60"
    os.environ["MCP_RATE_LIMIT_READ_PER_MIN"] = "60"
    os.environ["MCP_RATE_LIMIT_WRITE_PER_MIN"] = "20"
    os.environ["MCP_RATE_LIMIT_BATCH_PER_MIN"] = "10"
    yield
    mcp_rate_limiter.reset()
    for k, val in old_values.items():
        if val is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = val


def _mcp_headers(use_bearer: bool = False) -> dict:
    if use_bearer:
        return {"Authorization": f"Bearer {TEST_MCP_KEY}"}
    return {"X-API-Key": TEST_MCP_KEY}


def _rpc(method: str, params: dict = None, req_id: int = 1, headers: dict = None):
    payload = {"jsonrpc": "2.0", "method": method}
    if params is not None:
        payload["params"] = params
    if req_id is not None:
        payload["id"] = req_id
    return client.post("/mcp", headers=headers or _mcp_headers(), json=payload)


def _call_tool(name: str, arguments: dict = None, headers: dict = None):
    res = _rpc("tools/call", {"name": name, "arguments": arguments or {}}, headers=headers)
    return res


def _parse_tool_result(res) -> tuple[dict, bool]:
    body = res.json()["result"]
    text = body["content"][0]["text"]
    return json.loads(text), body["isError"]


def _cleanup_user_by_email(email: str):
    db = SessionLocal()
    try:
        u = db.query(User).filter(User.email == email).first()
        if u:
            db.delete(u)
            db.commit()
    finally:
        db.close()


def _cleanup_invite_by_token(token: str):
    db = SessionLocal()
    try:
        inv = db.query(UserInvite).filter(UserInvite.token == token).first()
        if inv:
            db.delete(inv)
            db.commit()
    finally:
        db.close()


# ── Autenticação ──────────────────────────────────────────────────────────────

def test_mcp_auth_sem_credencial():
    res = client.get("/mcp")
    assert res.status_code == 401


def test_mcp_auth_chave_invalida():
    res = _rpc("ping", headers={"X-API-Key": "chave-errada"})
    assert res.status_code == 401


def test_mcp_auth_desabilitado_sem_env():
    os.environ.pop("MCP_API_KEY", None)
    res = _rpc("ping", headers={"X-API-Key": "qualquer"})
    assert res.status_code == 503


def test_mcp_auth_valida_bearer_e_x_api_key():
    r1 = client.get("/mcp", headers=_mcp_headers(use_bearer=True))
    assert r1.status_code == 200
    assert r1.json()["tools_count"] == 26

    r2 = _rpc("ping", headers=_mcp_headers(use_bearer=False))
    assert r2.status_code == 200
    assert r2.json()["result"] == {}


# ── Protocolo MCP ─────────────────────────────────────────────────────────────

def test_mcp_protocolo_initialize_e_tools_list():
    init_res = _rpc("initialize", {"clientInfo": {"name": "test", "version": "1.0"}})
    assert init_res.status_code == 200
    assert init_res.json()["result"]["protocolVersion"] == "2025-03-26"

    notif_res = client.post(
        "/mcp",
        headers=_mcp_headers(),
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
    )
    assert notif_res.status_code == 202

    list_res = _rpc("tools/list")
    assert list_res.status_code == 200
    tools = list_res.json()["result"]["tools"]
    names = {t["name"] for t in tools}
    assert len(tools) == 26
    assert "criar_usuario" in names
    assert "deletar_usuario" not in names
    assert "excluir_usuario" not in names

    bad_method = _rpc("metodo/inexistente")
    assert bad_method.status_code == 200
    assert bad_method.json()["error"]["code"] == -32601


# ── Rate Limit ────────────────────────────────────────────────────────────────

def test_mcp_rate_limit_global_e_categoria():
    os.environ["MCP_RATE_LIMIT_GLOBAL_PER_MIN"] = "2"
    assert _rpc("ping").status_code == 200
    assert _rpc("ping").status_code == 200
    blocked = _rpc("ping")
    assert blocked.status_code == 429
    assert "Retry-After" in blocked.headers

    mcp_rate_limiter.reset()
    os.environ["MCP_RATE_LIMIT_GLOBAL_PER_MIN"] = "60"
    os.environ["MCP_RATE_LIMIT_READ_PER_MIN"] = "1"
    assert _call_tool("listar_usuarios", {"limit": 5}).status_code == 200
    blocked_cat = _call_tool("listar_usuarios", {"limit": 5})
    assert blocked_cat.status_code == 429
    assert "Retry-After" in blocked_cat.headers


# ── Gestão de Usuários ────────────────────────────────────────────────────────

def test_mcp_criar_usuario_automatico_e_duplicado():
    email = f"mcp.auto.{uuid.uuid4().hex[:8]}@teste.com"
    try:
        res = _call_tool("criar_usuario", {"name": "Maria Automática", "email": email})
        assert res.status_code == 200
        data, is_err = _parse_tool_result(res)
        assert is_err is False
        assert data["success"] is True
        assert data["password_auto_generated"] is True
        assert data["user"]["email"] == email
        assert data["user"]["is_active"] is True
        assert data["user"]["role"] == "client"
        assert "/redefinir-senha?token=" in data["reset_url"]
        assert "/login" in data["login_url"]
        validate_strong_password(data["generated_password"])

        # E-mail duplicado deve retornar erro sem sobrescrever
        dup_res = _call_tool("criar_usuario", {"name": "Maria 2", "email": email})
        dup_data, dup_err = _parse_tool_result(dup_res)
        assert dup_err is True
        assert "Já existe" in dup_data["error"]
    finally:
        _cleanup_user_by_email(email)


def test_mcp_criar_usuario_completo_e_gestao_completa():
    email = f"mcp.full.{uuid.uuid4().hex[:8]}@teste.com"
    try:
        res = _call_tool(
            "criar_usuario",
            {
                "name": "Carlos Completo",
                "email": email,
                "whatsapp": "11999998888",
                "role": "client",
                "access_days": 30,
                "allow_multiple_profiles": True,
                "max_extra_profiles": 4,
                "daily_request_limit": 5,
                "max_total_requests": 40,
                "request_limit_mode": "quota_then_daily",
                "ai_model_max_limit": "gpt-5.6-sol",
                "ai_model_daily_limit": "gpt-4o-mini",
            },
        )
        created, is_err = _parse_tool_result(res)
        assert is_err is False
        user_id = created["user"]["id"]
        assert created["user"]["allow_multiple_profiles"] is True
        assert created["user"]["max_extra_profiles"] == 4
        assert created["user"]["daily_request_limit"] == 5
        assert created["user"]["max_total_requests"] == 40
        assert created["user"]["request_limit_mode"] == "quota_then_daily"

        # obter_usuario
        get_data, get_err = _parse_tool_result(_call_tool("obter_usuario", {"email": email}))
        assert get_err is False
        assert get_data["id"] == user_id
        assert get_data["effective_max_model"] == "gpt-5.6-sol"

        # listar_usuarios
        list_data, list_err = _parse_tool_result(_call_tool("listar_usuarios", {"search": email, "page": 1, "limit": 10}))
        assert list_err is False
        assert list_data["total"] == 1
        assert list_data["items"][0]["email"] == email

        # atualizar_usuario (desativar e ajustar perfis)
        upd_data, upd_err = _parse_tool_result(
            _call_tool("atualizar_usuario", {"user_id": user_id, "is_active": False, "max_extra_profiles": 8})
        )
        assert upd_err is False
        assert upd_data["user"]["is_active"] is False
        assert upd_data["user"]["max_extra_profiles"] == 8

        # consultar_limites_usuario & atualizar_limites_usuario
        lim_data, lim_err = _parse_tool_result(_call_tool("consultar_limites_usuario", {"email": email}))
        assert lim_err is False
        assert lim_data["daily_request_limit"] == 5

        upd_lim, upd_lim_err = _parse_tool_result(
            _call_tool("atualizar_limites_usuario", {"email": email, "daily_request_limit": 12, "max_total_requests": 100})
        )
        assert upd_lim_err is False
        assert upd_lim["daily_request_limit"] == 12
        assert upd_lim["max_total_requests"] == 100

        # lote: limites e acesso/perfis
        b1, b1_err = _parse_tool_result(
            _call_tool("atualizar_limites_em_lote", {"ids": [user_id], "daily_request_limit": 9})
        )
        assert b1_err is False
        assert b1["updated_count"] == 1

        b2, b2_err = _parse_tool_result(
            _call_tool(
                "atualizar_acesso_perfis_em_lote",
                {"ids": [user_id], "update_access": True, "access_days": 60, "update_multiple_profiles": True, "allow_multiple_profiles": False},
            )
        )
        assert b2_err is False
        assert b2["updated_count"] == 1

        # gerar_link_redefinicao_senha
        rst, rst_err = _parse_tool_result(_call_tool("gerar_link_redefinicao_senha", {"email": email}))
        assert rst_err is False
        assert "/redefinir-senha?token=" in rst["reset_url"]
    finally:
        _cleanup_user_by_email(email)


def test_mcp_protege_super_admin():
    super_email = os.getenv("SUPER_ADMIN_EMAIL", "admin@bussola.com").strip().lower()
    upd_data, upd_err = _parse_tool_result(_call_tool("atualizar_usuario", {"email": super_email, "is_active": False}))
    assert upd_err is True
    assert "Super Admin" in upd_data["error"]

    rst_data, rst_err = _parse_tool_result(_call_tool("gerar_link_redefinicao_senha", {"email": super_email}))
    assert rst_err is True
    assert "Super Admin" in rst_data["error"]


# ── Convites ──────────────────────────────────────────────────────────────────

def test_mcp_convites_fluxo_completo():
    created_token = None
    try:
        c_data, c_err = _parse_tool_result(
            _call_tool(
                "criar_convite",
                {
                    "role": "client",
                    "validity_type": "24h",
                    "access_days": 45,
                    "daily_request_limit": 3,
                    "allow_multiple_profiles": True,
                    "max_extra_profiles": 2,
                },
            )
        )
        assert c_err is False
        created_token = c_data["token"]
        assert c_data["access_days"] == 45

        g_data, g_err = _parse_tool_result(_call_tool("obter_convite", {"token": created_token}))
        assert g_err is False
        assert g_data["token"] == created_token

        u_data, u_err = _parse_tool_result(
            _call_tool("atualizar_convite", {"token": created_token, "daily_request_limit": 7, "max_extra_profiles": 5})
        )
        assert u_err is False
        assert u_data["daily_request_limit"] == 7

        l_data, l_err = _parse_tool_result(_call_tool("listar_convites", {"status": "active", "page": 1, "limit": 20}))
        assert l_err is False
        assert l_data["total"] >= 1
    finally:
        if created_token:
            _cleanup_invite_by_token(created_token)


def test_mcp_opcoes_flexiveis_criacao_e_atualizacao(monkeypatch):
    email = f"mcp.flex.{uuid.uuid4().hex[:8]}@teste.com"
    envios = []

    def fake_send_boas_vindas(to_email, name, password, sun_sign):
        envios.append({"to": to_email, "name": name, "password": password, "sun_sign": sun_sign})
        return True

    monkeypatch.setattr("services.mcp.tools_users.send_boas_vindas", fake_send_boas_vindas)

    try:
        # Criação com is_active=False, generate_reset_link=False, send_welcome_email=True
        c_res = _call_tool(
            "criar_usuario",
            {
                "name": "Ana Flexível",
                "email": email,
                "is_active": False,
                "generate_reset_link": False,
                "send_welcome_email": True,
            },
        )
        c_data, c_err = _parse_tool_result(c_res)
        assert c_err is False
        assert c_data["user"]["is_active"] is False
        assert c_data["welcome_email_sent"] is True
        assert "reset_url" not in c_data
        assert len(envios) == 1

        # Atualização pedindo send_welcome_email sem senha deve retornar erro
        err_res = _call_tool("atualizar_usuario", {"email": email, "send_welcome_email": True})
        err_data, is_err = _parse_tool_result(err_res)
        assert is_err is True
        assert "regenerate_password" in err_data["error"]

        # Atualização com regenerate_password=True, generate_reset_link=True, send_welcome_email=True
        u_res = _call_tool(
            "atualizar_usuario",
            {
                "email": email,
                "is_active": True,
                "regenerate_password": True,
                "generate_reset_link": True,
                "send_welcome_email": True,
            },
        )
        u_data, u_err = _parse_tool_result(u_res)
        assert u_err is False
        assert u_data["user"]["is_active"] is True
        assert u_data["password_auto_generated"] is True
        validate_strong_password(u_data["generated_password"])
        assert "/redefinir-senha?token=" in u_data["reset_url"]
        assert u_data["welcome_email_sent"] is True
        assert len(envios) == 2
    finally:
        _cleanup_user_by_email(email)


def test_mcp_admin_tokens_e_autenticacao_no_endpoint():
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.role == "admin", User.is_active == True).first()
        assert admin is not None
        admin_jwt = create_token(str(admin.id), admin.role)
    finally:
        db.close()

    admin_headers = {"Authorization": f"Bearer {admin_jwt}"}
    created_id = None
    try:
        # 1. GET /admin/mcp/info
        info_res = client.get("/admin/mcp/info", headers=admin_headers)
        assert info_res.status_code == 200
        info = info_res.json()
        assert info["mcp_url"].endswith("/mcp")
        assert len(info["tools"]) == 26

        # 2. POST /admin/mcp/tokens
        create_res = client.post("/admin/mcp/tokens", headers=admin_headers, json={"name": "Claude Teste"})
        assert create_res.status_code == 201
        created = create_res.json()
        raw_token = created["token"]
        created_id = created["item"]["id"]
        assert raw_token.startswith("mcp_live_")

        # 3. Autenticar no /mcp usando o token gerado (mesmo sem MCP_API_KEY no env)
        os.environ.pop("MCP_API_KEY", None)
        ping_res = client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {raw_token}"},
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        )
        assert ping_res.status_code == 200
        assert ping_res.json()["result"] == {}

        # 4. GET /admin/mcp/tokens deve mostrar last_used_at preenchido
        list_res = client.get("/admin/mcp/tokens", headers=admin_headers)
        assert list_res.status_code == 200
        matched = [t for t in list_res.json()["items"] if t["id"] == created_id]
        assert len(matched) == 1
        assert matched[0]["last_used_at"] is not None

        # 5. Toggle desativa e bloqueia no /mcp
        tog_res = client.patch(f"/admin/mcp/tokens/{created_id}/toggle", headers=admin_headers)
        assert tog_res.status_code == 200
        assert tog_res.json()["item"]["is_active"] is False

        blocked_res = client.post(
            "/mcp",
            headers={"X-API-Key": raw_token},
            json={"jsonrpc": "2.0", "id": 2, "method": "ping"},
        )
        assert blocked_res.status_code in (401, 503)

        # 6. Delete remove o token
        del_res = client.delete(f"/admin/mcp/tokens/{created_id}", headers=admin_headers)
        assert del_res.status_code == 200
        created_id = None
    finally:
        if created_id:
            db = SessionLocal()
            try:
                tok = db.query(McpToken).filter(McpToken.id == created_id).first()
                if tok:
                    db.delete(tok)
                    db.commit()
            finally:
                db.close()


def test_mcp_admin_info_respeita_x_forwarded_proto_https():
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.role == "admin", User.is_active == True).first()
        assert admin is not None
        admin_jwt = create_token(str(admin.id), admin.role)
    finally:
        db.close()

    res = client.get(
        "/admin/mcp/info",
        headers={
            "Authorization": f"Bearer {admin_jwt}",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "bussolaappback.aryaraj.shop",
        },
    )
    assert res.status_code == 200
    assert res.json()["mcp_url"] == "https://bussolaappback.aryaraj.shop/mcp"
