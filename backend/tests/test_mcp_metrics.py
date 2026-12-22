"""Testes das tools MCP de métricas (retenção, custo, produto) e da revogação de convites."""
import json
import os
import uuid
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from database import SessionLocal
from main import app
from models.models import Analise, AstroProfile, User, UserInvite
from routes.auth import create_token, hash_password
from services.mcp.rate_limit import mcp_rate_limiter

client = TestClient(app)
KEY = "mcp-test-key-metricas-2026"


@pytest.fixture(autouse=True)
def mcp_env():
    mcp_rate_limiter.reset()
    old = {k: os.environ.get(k) for k in ("MCP_API_KEY", "MCP_RATE_LIMIT_READ_PER_MIN", "MCP_RATE_LIMIT_GLOBAL_PER_MIN")}
    os.environ["MCP_API_KEY"] = KEY
    os.environ["MCP_RATE_LIMIT_READ_PER_MIN"] = "500"
    os.environ["MCP_RATE_LIMIT_GLOBAL_PER_MIN"] = "500"
    yield
    mcp_rate_limiter.reset()
    for k, v in old.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def call(name: str, args: dict = None):
    res = client.post(
        "/mcp",
        headers={"X-API-Key": KEY},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}},
    )
    assert res.status_code == 200, res.text
    body = res.json()["result"]
    return json.loads(body["content"][0]["text"]), body["isError"]


@pytest.fixture
def created():
    """Rastreia o que o teste criou e limpa no final."""
    bag = {"users": [], "invites": []}
    yield bag
    db = SessionLocal()
    try:
        for uid in bag["users"]:
            db.query(Analise).filter(Analise.user_id == uid).delete()
            db.query(AstroProfile).filter(AstroProfile.owner_user_id == uid).delete()
            db.query(User).filter(User.id == uid).delete()
        for iid in bag["invites"]:
            db.query(UserInvite).filter(UserInvite.id == iid).delete()
        db.commit()
    finally:
        db.close()


def make_user(bag, **kw) -> str:
    db = SessionLocal()
    try:
        u = User(
            name=kw.pop("name", "Aluno Métrica"),
            email=kw.pop("email", f"metrica_{uuid.uuid4().hex[:10]}@teste.com"),
            password_hash=hash_password(kw.pop("password", "SenhaForte@2026")),
            role=kw.pop("role", "client"),
            **kw,
        )
        db.add(u)
        db.commit()
        bag["users"].append(str(u.id))
        return str(u.id)
    finally:
        db.close()


def make_analise(user_id: str, created_at: datetime, cost: float = 0.01, contexto: dict = None, sintese: str = "Síntese IA", profile_id=None):
    db = SessionLocal()
    try:
        a = Analise(
            user_id=user_id,
            profile_id=profile_id,
            data_alvo=date.today(),
            contexto=contexto or {},
            sintese=sintese,
            textos={"Sol": "texto do sol"},
            total_tokens=1000,
            cost_usd=cost,
            status="ok",
            created_at=created_at,
        )
        db.add(a)
        db.commit()
        return str(a.id)
    finally:
        db.close()


def make_invite(bag, created_at: datetime = None, expires_at: datetime = None) -> UserInvite:
    db = SessionLocal()
    try:
        inv = UserInvite(token=f"tok_{uuid.uuid4().hex}", role="client", validity_type="never", expires_at=expires_at)
        if created_at:
            inv.created_at = created_at
        db.add(inv)
        db.commit()
        db.refresh(inv)
        bag["invites"].append(inv.id)
        return inv
    finally:
        db.close()


# --- convites -----------------------------------------------------------------

def test_revogar_convites_dry_run_e_confirmado(created):
    inv = make_invite(created)
    data, err = call("revogar_convites", {"tokens": [inv.token]})
    assert not err and data["dry_run"] is True and data["total"] == 1 and data["revogados"] == 0
    assert client.get(f"/auth/invite/{inv.token}").status_code == 200

    data, err = call("revogar_convites", {"tokens": [inv.token], "dry_run": False, "motivo": "limpeza"})
    assert not err and data["revogados"] == 1
    res = client.get(f"/auth/invite/{inv.token}")
    assert res.status_code == 400 and "cancelado" in res.json()["detail"]

    listed, _ = call("listar_convites", {"status": "revoked", "limit": 100})
    match = [i for i in listed["items"] if i["token"] == inv.token]
    assert match and match[0]["revoked_reason"] == "limpeza"


def test_revogar_convites_exige_selecao():
    data, err = call("revogar_convites", {})
    assert err


def test_convite_antigo_sem_validade_e_revogado_automaticamente(created):
    old = make_invite(created, created_at=datetime.utcnow() - timedelta(days=40))
    new = make_invite(created)
    assert client.get(f"/auth/invite/{old.token}").status_code == 400
    assert client.get(f"/auth/invite/{new.token}").status_code == 200

    active, _ = call("listar_convites", {"status": "active", "limit": 100})
    tokens = {i["token"] for i in active["items"]}
    assert new.token in tokens and old.token not in tokens

    revoked, _ = call("listar_convites", {"status": "revoked", "limit": 100})
    item = next(i for i in revoked["items"] if i["token"] == old.token)
    assert item["auto_revoked"] is True and item["status"] == "revoked"


def test_auto_revogacao_pode_ser_desligada(created, monkeypatch):
    monkeypatch.setenv("INVITE_AUTO_REVOKE_DAYS", "0")
    old = make_invite(created, created_at=datetime.utcnow() - timedelta(days=40))
    assert client.get(f"/auth/invite/{old.token}").status_code == 200


# --- acesso / suspensão ---------------------------------------------------------

def test_login_grava_last_seen_e_conta_suspensa_bloqueia(created):
    email = f"seen_{uuid.uuid4().hex[:8]}@teste.com"
    uid = make_user(created, email=email)
    res = client.post("/auth/login", json={"email": email, "password": "SenhaForte@2026"})
    assert res.status_code == 200
    token = res.json()["token"]

    user, _ = call("obter_usuario", {"user_id": uid})
    assert user["last_seen_at"] is not None

    data, err = call("suspender_usuario", {"user_id": uid, "motivo": "chargeback Hotmart"})
    assert not err and data["is_active"] is False and data["suspension_reason"] == "chargeback Hotmart"
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.post("/auth/login", json={"email": email, "password": "SenhaForte@2026"}).status_code == 403

    data, err = call("reativar_usuario", {"user_id": uid})
    assert not err and data["is_active"] is True and data["suspended_at"] is None
    assert client.get("/auth/me", headers={"Authorization": f"Bearer {token}"}).status_code == 200


# --- retenção -------------------------------------------------------------------

def test_listar_usuarios_inativos(created):
    now = datetime.utcnow()
    inactive = make_user(created, created_at=now - timedelta(days=20))
    active = make_user(created, created_at=now - timedelta(days=20))
    make_analise(active, now - timedelta(days=1))

    data, err = call("listar_usuarios_inativos", {"dias": 19, "limit": 100})
    assert not err
    ids = {i["user_id"] for i in data["items"]}
    assert inactive in ids and active not in ids
    item = next(i for i in data["items"] if i["user_id"] == inactive)
    assert item["dias_sem_uso"] >= 19 and item["nunca_gerou_leitura"] is True

    filtered, _ = call("listar_usuarios", {"inativo_ha_dias": 19, "limit": 100, "search": "Aluno Métrica"})
    ids2 = {i["id"] for i in filtered["items"]}
    assert inactive in ids2 and active not in ids2


def test_uso_por_periodo_e_custo_ia(created):
    uid = make_user(created)
    now = datetime.utcnow()
    make_analise(uid, now - timedelta(days=2), cost=0.10)
    make_analise(uid, now - timedelta(days=1), cost=0.30)

    data, err = call("uso_por_periodo", {"user_id": uid, "agrupar": "dia"})
    assert not err
    assert data["totais"]["requisicoes"] == 2
    assert len(data["series"]) == 30
    assert sum(s["requisicoes"] for s in data["series"]) == 2

    data, err = call("custo_ia", {"user_id": uid})
    assert not err
    assert data["totais"]["custo_usd"] == pytest.approx(0.40)
    assert data["items"][0]["user_id"] == uid
    assert data["items"][0]["custo_medio_por_requisicao_usd"] == pytest.approx(0.20)

    data, err = call("custo_ia", {"agrupar": "semana"})
    assert not err and "series" in data


def test_usuarios_no_limite(created):
    now = datetime.utcnow()
    at_limit = make_user(created, daily_request_limit=2, request_limit_mode="strict")
    below = make_user(created, daily_request_limit=10, request_limit_mode="strict")
    total_hit = make_user(created, max_total_requests=1, request_limit_mode="strict")
    for _ in range(2):
        make_analise(at_limit, now)
    make_analise(below, now)
    make_analise(total_hit, now - timedelta(days=3))

    data, err = call("usuarios_no_limite", {"limit": 500})
    assert not err
    by_id = {i["user_id"]: i for i in data["items"]}
    assert "limite_diario_atingido_hoje" in by_id[at_limit]["sinais"]
    assert "limite_total_atingido" in by_id[total_hit]["sinais"]
    assert below not in by_id


def test_retencao_por_coorte(created):
    now = datetime.utcnow()
    uid = make_user(created, created_at=now - timedelta(days=15))
    make_analise(uid, now - timedelta(days=14))
    data, err = call("retencao_por_coorte", {"semanas": 3})
    assert not err
    assert data["geral"]["usuarios"] >= 1
    assert len(data["geral"]["semanas"]) == 3


# --- produto --------------------------------------------------------------------

def test_listar_perguntas_e_uso_por_area(created):
    email = f"perg_{uuid.uuid4().hex[:8]}@teste.com"
    uid = make_user(created, email=email, name="Maria Pergunta")
    now = datetime.utcnow()
    make_analise(uid, now, contexto={"area": "carreira", "pergunta": "Devo mudar de emprego?", "tipo": "dia"}, sintese="Sim, momento bom.")
    make_analise(uid, now, contexto={"area": "carreira", "pergunta": "", "tipo": "dia"})

    data, err = call("listar_perguntas_alunos", {"user_id": uid})
    assert not err and data["total"] == 1
    item = data["items"][0]
    assert item["pergunta"] == "Devo mudar de emprego?"
    assert item["aluno"]["email"] == email and item["aluno"]["name"] == "Maria Pergunta"
    assert item["resposta"]["sintese_ia"] == "Sim, momento bom."
    assert item["area_rotulo"] == "Carreira e trabalho"

    data, _ = call("listar_perguntas_alunos", {"user_id": uid, "incluir_resposta": False, "somente_com_pergunta": False})
    assert data["total"] == 2 and "resposta" not in data["items"][0]

    data, err = call("uso_por_area", {})
    assert not err
    carreira = next(i for i in data["items"] if i["area"] == "carreira")
    assert carreira["requisicoes"] >= 2 and carreira["com_pergunta"] >= 1


def test_resumo_perfis_extras(created):
    uid = make_user(created, allow_multiple_profiles=True, max_extra_profiles=5)
    db = SessionLocal()
    try:
        for i in range(2):
            db.add(AstroProfile(owner_user_id=uid, name=f"Filho {i}", relationship_label="filho", birth_date=date(2010, 1, 1), birth_city="SP"))
        db.commit()
    finally:
        db.close()
    data, err = call("resumo_perfis_extras", {"top": 200})
    assert not err
    assert data["alunos_com_permissao"] >= 1
    top = next(i for i in data["top_usuarios"] if i["user_id"] == uid)
    assert top["perfis_criados"] == 2


def test_listar_usuarios_sem_vencimento(created):
    no_exp = make_user(created)
    with_exp = make_user(created, access_expires_at=datetime.utcnow() + timedelta(days=30))
    data, err = call("listar_usuarios", {"sem_vencimento": True, "limit": 100, "search": "Aluno Métrica"})
    assert not err
    ids = {i["id"] for i in data["items"]}
    assert no_exp in ids and with_exp not in ids


def test_listar_leituras_inclui_leituras_sem_pergunta(created):
    email = f"leit_{uuid.uuid4().hex[:8]}@teste.com"
    uid = make_user(created, email=email)
    now = datetime.utcnow()
    make_analise(uid, now - timedelta(hours=2), contexto={"area": "carreira", "pergunta": "E o emprego?"})
    padrao = make_analise(uid, now, contexto={"tipo": "dia"}, sintese="Leitura padrão do dia.")

    data, err = call("listar_leituras", {"email": email})
    assert not err and data["total"] == 2
    first = data["items"][0]
    assert first["analise_id"] == padrao and first["tem_pergunta"] is False
    assert first["resposta"]["sintese_ia"] == "Leitura padrão do dia."
    assert first["aluno"]["email"] == email

    data, _ = call("listar_leituras", {"email": email, "com_pergunta": False})
    assert data["total"] == 1
    data, _ = call("listar_leituras", {"email": email, "com_pergunta": True, "incluir_conteudo": False})
    assert data["total"] == 1 and "resposta" not in data["items"][0]

    one, err = call("obter_leitura", {"analise_id": padrao})
    assert not err and one["resposta"]["interpretacoes_por_planeta"] == {"Sol": "texto do sol"}
    _, err = call("obter_leitura", {"analise_id": str(uuid.uuid4())})
    assert err
