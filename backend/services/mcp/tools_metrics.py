"""
Tools MCP de métricas de negócio (retenção, upsell, custo e produto):
- listar_usuarios_inativos
- uso_por_periodo
- retencao_por_coorte
- usuarios_no_limite
- custo_ia
- listar_perguntas_alunos
- listar_leituras / obter_leitura (todas as leituras, com ou sem pergunta, conteúdo completo)
- uso_por_area
- resumo_perfis_extras
- suspender_usuario / reativar_usuario

Todas as datas de entrada (YYYY-MM-DD) e agrupamentos por dia usam o horário de Brasília (UTC-3).
Uso de IA = linhas de `analises` com status "ok" (mesma base que consome a cota dos alunos).
"""
import math
from collections import defaultdict
from datetime import date, datetime, timedelta
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from fastapi import HTTPException, status
from sqlalchemy import and_, case, exists, func, or_
from sqlalchemy.orm import Session

from models.models import Analise, AstroProfile, User
from routes.financeiro import USD_TO_BRL
from services.mcp.tools_users import _assert_not_super_admin, _resolve_user
from services.request_limit_service import count_all_users_ai_requests
from services.transit_service import AREAS

BRT_OFFSET = timedelta(hours=3)
MAX_RANGE_DAYS = 400


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _today_brt() -> date:
    return (datetime.utcnow() - BRT_OFFSET).date()


def _brt_date(dt_utc: datetime) -> date:
    return (dt_utc - BRT_OFFSET).date()


def _day_start_utc(d: date) -> datetime:
    return datetime(d.year, d.month, d.day) + BRT_OFFSET


def _parse_day(raw: Any, field: str) -> Optional[date]:
    text = (str(raw).strip() if raw is not None else "")
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"Data inválida em '{field}'. Use YYYY-MM-DD.")


def _resolve_range(args: Dict[str, Any], default_days: int = 30) -> Tuple[date, date, datetime, datetime]:
    d_end = _parse_day(args.get("data_fim"), "data_fim") or _today_brt()
    d_start = _parse_day(args.get("data_inicio"), "data_inicio") or (d_end - timedelta(days=default_days - 1))
    if d_start > d_end:
        raise HTTPException(status_code=400, detail="'data_inicio' não pode ser depois de 'data_fim'.")
    if (d_end - d_start).days > MAX_RANGE_DAYS:
        raise HTTPException(status_code=400, detail=f"Período máximo de {MAX_RANGE_DAYS} dias.")
    return d_start, d_end, _day_start_utc(d_start), _day_start_utc(d_end + timedelta(days=1))


def _int_arg(args: Dict[str, Any], name: str, default: int, min_v: int, max_v: int) -> int:
    raw = args.get(name)
    if raw is None or raw == "":
        return default
    try:
        val = int(raw)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail=f"'{name}' deve ser um número inteiro.")
    return max(min_v, min(max_v, val))


def _role_filter(column, args: Dict[str, Any]):
    """Por padrão exclui administradores das métricas. role='todos' inclui todos."""
    role = (args.get("role") or "").strip().lower()
    if role == "todos":
        return None
    if role in ("client", "internal_client", "admin"):
        return column == role
    if role:
        raise HTTPException(status_code=400, detail="role inválido. Use 'client', 'internal_client', 'admin' ou 'todos'.")
    return column != "admin"


def _period_key(d: date, agrupar: str) -> str:
    if agrupar == "semana":
        return (d - timedelta(days=d.weekday())).isoformat()
    if agrupar == "mes":
        return d.replace(day=1).isoformat()
    return d.isoformat()


def _row_cost(prompt: Any, completion: Any, total: Any, cost: Any, contexto: Any) -> Tuple[int, float]:
    """Tokens e custo USD de uma análise, com fallback legado em contexto['openai_cost']."""
    tokens = int(total or 0) or (int(prompt or 0) + int(completion or 0))
    cost_usd = float(cost or 0.0)
    if cost_usd == 0.0 and isinstance(contexto, dict):
        legacy = contexto.get("openai_cost")
        if isinstance(legacy, dict):
            tokens = int(legacy.get("total_tokens", 0) or 0) or tokens
            cost_usd = float(legacy.get("cost_usd", 0.0) or 0.0)
    return tokens, cost_usd


def _load_usage_rows(
    db: Session,
    start_utc: datetime,
    end_utc: datetime,
    args: Dict[str, Any],
    user: Optional[User] = None,
) -> List[Dict[str, Any]]:
    """Carrega gerações de IA no período (sem textos pesados) já com custo calculado."""
    q = (
        db.query(
            Analise.user_id,
            Analise.created_at,
            Analise.status,
            Analise.prompt_tokens,
            Analise.completion_tokens,
            Analise.total_tokens,
            Analise.cost_usd,
            Analise.contexto,
        )
        .join(User, User.id == Analise.user_id)
        .filter(Analise.created_at >= start_utc, Analise.created_at < end_utc)
    )
    rf = _role_filter(User.role, args)
    if rf is not None:
        q = q.filter(rf)
    if user is not None:
        q = q.filter(Analise.user_id == user.id)

    rows = []
    for uid, created_at, st, p_tok, c_tok, t_tok, cost, ctx in q.all():
        tokens, cost_usd = _row_cost(p_tok, c_tok, t_tok, cost, ctx)
        rows.append({
            "user_id": str(uid),
            "created_at": created_at,
            "ok": st == "ok",
            "tokens": tokens,
            "cost_usd": cost_usd,
        })
    return rows


def _new_bucket() -> Dict[str, Any]:
    return {"requisicoes": 0, "users": set(), "tokens": 0, "custo_usd": 0.0}


def _add(bucket: Dict[str, Any], row: Dict[str, Any]) -> None:
    if row["ok"]:
        bucket["requisicoes"] += 1
        bucket["users"].add(row["user_id"])
    bucket["tokens"] += row["tokens"]
    bucket["custo_usd"] += row["cost_usd"]


def _finish(bucket: Dict[str, Any]) -> Dict[str, Any]:
    reqs = bucket["requisicoes"]
    cost = bucket["custo_usd"]
    return {
        "requisicoes": reqs,
        "usuarios_ativos": len(bucket["users"]),
        "tokens": bucket["tokens"],
        "custo_usd": round(cost, 4),
        "custo_brl": round(cost * USD_TO_BRL, 4),
        "custo_medio_por_requisicao_usd": round(cost / reqs, 6) if reqs else 0.0,
    }


def _series(rows: List[Dict[str, Any]], d_start: date, d_end: date, agrupar: str) -> List[Dict[str, Any]]:
    buckets: Dict[str, Dict[str, Any]] = {}
    d = d_start
    while d <= d_end:  # preenche períodos sem uso com zero (bom para gráficos)
        buckets.setdefault(_period_key(d, agrupar), _new_bucket())
        d += timedelta(days=1)
    for row in rows:
        key = _period_key(_brt_date(row["created_at"]), agrupar)
        _add(buckets.setdefault(key, _new_bucket()), row)
    return [{"periodo": k, **_finish(v)} for k, v in sorted(buckets.items())]


def _users_map(db: Session, ids: Iterable[str]) -> Dict[str, User]:
    ids = [i for i in set(ids) if i]
    if not ids:
        return {}
    return {str(u.id): u for u in db.query(User).filter(User.id.in_(ids)).all()}


def _user_brief(u: Optional[User]) -> Dict[str, Any]:
    if not u:
        return {"user_id": None, "name": None, "email": None}
    return {
        "user_id": str(u.id),
        "name": u.name,
        "email": u.email,
        "whatsapp": u.whatsapp,
        "role": u.role,
    }


def _last_ai_by_user(db: Session, ids: List[str]) -> Dict[str, datetime]:
    if not ids:
        return {}
    rows = (
        db.query(Analise.user_id, func.max(Analise.created_at))
        .filter(Analise.status == "ok", Analise.user_id.in_(ids))
        .group_by(Analise.user_id)
        .all()
    )
    return {str(uid): dt for uid, dt in rows}


def _usage_windows(db: Session, ids: List[str]) -> Dict[str, Dict[str, int]]:
    """Uso nos últimos 7 e 30 dias e total por usuário."""
    if not ids:
        return {}
    now = datetime.utcnow()
    c7 = now - timedelta(days=7)
    c30 = now - timedelta(days=30)
    rows = (
        db.query(
            Analise.user_id,
            func.sum(case((Analise.created_at >= c7, 1), else_=0)),
            func.sum(case((Analise.created_at >= c30, 1), else_=0)),
            func.count(Analise.id),
        )
        .filter(Analise.status == "ok", Analise.user_id.in_(ids))
        .group_by(Analise.user_id)
        .all()
    )
    return {str(uid): {"uso_7d": int(a or 0), "uso_30d": int(b or 0), "uso_total": int(c or 0)} for uid, a, b, c in rows}


def _paginate(args: Dict[str, Any], default_limit: int = 20, max_limit: int = 100) -> Tuple[int, int]:
    page = _int_arg(args, "page", 1, 1, 1_000_000)
    limit = _int_arg(args, "limit", default_limit, 1, max_limit)
    return page, limit


# ---------------------------------------------------------------------------
# Retenção e upsell
# ---------------------------------------------------------------------------

def tool_listar_usuarios_inativos(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    dias = _int_arg(args, "dias", 7, 1, 3650)
    criterio = (args.get("criterio") or "acesso").strip().lower()
    if criterio not in ("acesso", "ia"):
        raise HTTPException(status_code=400, detail="criterio deve ser 'acesso' ou 'ia'.")
    page, limit = _paginate(args)
    now = datetime.utcnow()
    cutoff = now - timedelta(days=dias)

    last_ai = (
        db.query(Analise.user_id.label("uid"), func.max(Analise.created_at).label("last_ai"))
        .filter(Analise.status == "ok")
        .group_by(Analise.user_id)
        .subquery()
    )
    ai_activity = func.coalesce(last_ai.c.last_ai, User.created_at)
    if criterio == "ia":
        activity = ai_activity
    else:
        activity = func.greatest(func.coalesce(User.last_seen_at, User.created_at), ai_activity)

    q = db.query(User, last_ai.c.last_ai, activity.label("ultima_atividade")).outerjoin(last_ai, last_ai.c.uid == User.id)
    q = q.filter(activity < cutoff)
    rf = _role_filter(User.role, args)
    if rf is not None:
        q = q.filter(rf)
    if not bool(args.get("incluir_suspensos", False)):
        q = q.filter(User.is_active == True)  # noqa: E712
    if not bool(args.get("incluir_expirados", False)):
        q = q.filter(or_(User.access_expires_at.is_(None), User.access_expires_at > now))

    total = q.count()
    rows = q.order_by(activity.desc(), User.id.asc()).offset((page - 1) * limit).limit(limit).all()
    usage = _usage_windows(db, [str(u.id) for u, _, _ in rows])

    items = []
    for u, last_ai_at, last_activity in rows:
        uw = usage.get(str(u.id), {"uso_7d": 0, "uso_30d": 0, "uso_total": 0})
        items.append({
            **_user_brief(u),
            "created_at": _iso(u.created_at),
            "last_seen_at": _iso(u.last_seen_at),
            "ultima_analise_em": _iso(last_ai_at),
            "ultima_atividade_em": _iso(last_activity),
            "dias_sem_uso": (now - last_activity).days if last_activity else None,
            **uw,
            "nunca_gerou_leitura": uw["uso_total"] == 0,
            "access_expires_at": _iso(u.access_expires_at),
            "is_active": bool(u.is_active),
        })

    return {
        "criterio": criterio,
        "dias": dias,
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": math.ceil(total / limit) if total else 0,
        "observacao": "last_seen_at só é registrado a partir desta versão; antes disso vale a última leitura gerada ou o cadastro.",
    }


def tool_uso_por_periodo(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    agrupar = (args.get("agrupar") or "dia").strip().lower()
    if agrupar not in ("dia", "semana", "mes", "usuario"):
        raise HTTPException(status_code=400, detail="agrupar deve ser 'dia', 'semana', 'mes' ou 'usuario'.")
    d_start, d_end, start_utc, end_utc = _resolve_range(args)
    user = _resolve_user(db, args.get("user_id"), args.get("email")) if (args.get("user_id") or args.get("email")) else None
    rows = _load_usage_rows(db, start_utc, end_utc, args, user)

    total_bucket = _new_bucket()
    for r in rows:
        _add(total_bucket, r)
    totais = _finish(total_bucket)
    totais["media_requisicoes_por_usuario_ativo"] = (
        round(totais["requisicoes"] / totais["usuarios_ativos"], 2) if totais["usuarios_ativos"] else 0.0
    )

    result: Dict[str, Any] = {
        "periodo": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "agrupar": agrupar,
        "totais": totais,
    }
    if user is not None:
        result["usuario"] = _user_brief(user)

    if agrupar == "usuario":
        top = _int_arg(args, "top", 50, 1, 500)
        per_user: Dict[str, Dict[str, Any]] = defaultdict(_new_bucket)
        for r in rows:
            _add(per_user[r["user_id"]], r)
        users = _users_map(db, per_user.keys())
        items = [{**_user_brief(users.get(uid)), **_finish(b)} for uid, b in per_user.items()]
        items.sort(key=lambda x: (-x["requisicoes"], -x["custo_usd"]))
        result["items"] = items[:top]
        result["total_usuarios"] = len(items)
    else:
        result["series"] = _series(rows, d_start, d_end, agrupar)
    return result


def tool_retencao_por_coorte(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    semanas = _int_arg(args, "semanas", 4, 1, 12)
    d_end = _parse_day(args.get("cadastro_fim"), "cadastro_fim") or _today_brt()
    d_start = _parse_day(args.get("cadastro_inicio"), "cadastro_inicio") or (d_end - timedelta(days=89))
    if d_start > d_end:
        raise HTTPException(status_code=400, detail="'cadastro_inicio' não pode ser depois de 'cadastro_fim'.")
    now = datetime.utcnow()

    uq = db.query(User).filter(User.created_at >= _day_start_utc(d_start), User.created_at < _day_start_utc(d_end + timedelta(days=1)))
    rf = _role_filter(User.role, args)
    if rf is not None:
        uq = uq.filter(rf)
    users = uq.all()
    ids = [str(u.id) for u in users]

    activity: Dict[str, List[datetime]] = defaultdict(list)
    if ids:
        for uid, created_at in (
            db.query(Analise.user_id, Analise.created_at)
            .filter(Analise.status == "ok", Analise.user_id.in_(ids))
            .all()
        ):
            activity[str(uid)].append(created_at)

    def empty_weeks():
        return [{"elegiveis": 0, "ativos": 0} for _ in range(semanas)]

    cohorts: Dict[str, Dict[str, Any]] = {}
    overall = {"usuarios": 0, "ativaram": 0, "weeks": empty_weeks()}
    for u in users:
        key = _period_key(_brt_date(u.created_at), "semana")
        c = cohorts.setdefault(key, {"usuarios": 0, "ativaram": 0, "weeks": empty_weeks()})
        events = activity.get(str(u.id), [])
        for bucket in (c, overall):
            bucket["usuarios"] += 1
            if events:
                bucket["ativaram"] += 1
        for n in range(semanas):
            w_start = u.created_at + timedelta(days=7 * n)
            w_end = w_start + timedelta(days=7)
            if w_end > now:
                break  # semana ainda não terminou para este usuário
            active = any(w_start <= e < w_end for e in events)
            for bucket in (c, overall):
                bucket["weeks"][n]["elegiveis"] += 1
                if active:
                    bucket["weeks"][n]["ativos"] += 1

    def render(b: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "usuarios": b["usuarios"],
            "ativaram": b["ativaram"],
            "pct_ativaram": round(100 * b["ativaram"] / b["usuarios"], 1) if b["usuarios"] else 0.0,
            "semanas": [
                {
                    "semana": i + 1,
                    "elegiveis": w["elegiveis"],
                    "ativos": w["ativos"],
                    "pct": round(100 * w["ativos"] / w["elegiveis"], 1) if w["elegiveis"] else None,
                }
                for i, w in enumerate(b["weeks"])
            ],
        }

    return {
        "cadastro": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "semanas": semanas,
        "definicao": "Semana N = dias 7*(N-1) a 7*N após o cadastro. Ativo = gerou ao menos uma leitura com IA na semana. "
                     "Só entram no denominador ('elegiveis') usuários cuja semana já terminou.",
        "geral": render(overall),
        "coortes": [{"coorte_semana": k, **render(v)} for k, v in sorted(cohorts.items())],
    }


def tool_usuarios_no_limite(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    tipo = (args.get("tipo") or "ambos").strip().lower()
    if tipo not in ("diario", "total", "ambos"):
        raise HTTPException(status_code=400, detail="tipo deve ser 'diario', 'total' ou 'ambos'.")
    perto_de_pct = _int_arg(args, "perto_de_pct", 100, 1, 100)
    dias_historico = _int_arg(args, "dias_historico", 30, 0, 365)
    limit = _int_arg(args, "limit", 100, 1, 500)
    now = datetime.utcnow()

    q = db.query(User).filter(
        User.is_active == True,  # noqa: E712
        or_(User.daily_request_limit > 0, User.max_total_requests > 0),
    )
    rf = _role_filter(User.role, args)
    q = q.filter(User.role != "admin") if rf is None else q.filter(rf, User.role != "admin")
    users = q.all()
    ids = [str(u.id) for u in users]
    usage = count_all_users_ai_requests(db)
    last_ai = _last_ai_by_user(db, ids)

    per_day: Dict[str, Dict[date, int]] = defaultdict(lambda: defaultdict(int))
    if ids and dias_historico > 0:
        since = _day_start_utc(_today_brt() - timedelta(days=dias_historico - 1))
        for uid, created_at in (
            db.query(Analise.user_id, Analise.created_at)
            .filter(Analise.status == "ok", Analise.user_id.in_(ids), Analise.created_at >= since)
            .all()
        ):
            per_day[str(uid)][_brt_date(created_at)] += 1

    items = []
    for u in users:
        uid = str(u.id)
        used = usage.get(uid, {"daily_used": 0, "total_used": 0})
        mode = (u.request_limit_mode or "strict").strip().lower()
        daily_limit = u.daily_request_limit if (u.daily_request_limit or 0) > 0 else None
        max_total = u.max_total_requests if (u.max_total_requests or 0) > 0 else None

        total_pct = round(100 * used["total_used"] / max_total, 1) if max_total else None
        franquia_consumida = bool(max_total and used["total_used"] >= max_total)
        daily_applies = daily_limit is not None and (mode != "quota_then_daily" or max_total is None or franquia_consumida)
        daily_pct = round(100 * used["daily_used"] / daily_limit, 1) if daily_applies else None
        dias_no_limite = (
            sum(1 for cnt in per_day.get(uid, {}).values() if cnt >= daily_limit) if daily_limit else 0
        )

        flags = []
        if daily_pct is not None and daily_pct >= 100:
            flags.append("limite_diario_atingido_hoje")
        if franquia_consumida:
            flags.append("franquia_consumida" if mode == "quota_then_daily" else "limite_total_atingido")
        if dias_no_limite:
            flags.append("bateu_limite_diario_no_historico")

        hit_daily = (daily_pct is not None and daily_pct >= perto_de_pct) or dias_no_limite > 0
        hit_total = total_pct is not None and total_pct >= perto_de_pct
        if not ((tipo in ("diario", "ambos") and hit_daily) or (tipo in ("total", "ambos") and hit_total)):
            continue

        items.append({
            **_user_brief(u),
            "request_limit_mode": mode,
            "uso_hoje": used["daily_used"],
            "daily_request_limit": daily_limit,
            "pct_diario": daily_pct,
            "uso_total": used["total_used"],
            "max_total_requests": max_total,
            "pct_total": total_pct,
            f"dias_no_limite_diario_{dias_historico}d": dias_no_limite,
            "sinais": flags,
            "ultima_analise_em": _iso(last_ai.get(uid)),
            "last_seen_at": _iso(u.last_seen_at),
            "allow_multiple_profiles": bool(u.allow_multiple_profiles),
            "max_extra_profiles": u.max_extra_profiles,
            "access_expires_at": _iso(u.access_expires_at),
        })

    items.sort(
        key=lambda x: (
            -(1 if "limite_diario_atingido_hoje" in x["sinais"] else 0),
            -(x["pct_total"] or 0),
            -x[f"dias_no_limite_diario_{dias_historico}d"],
            -(x["pct_diario"] or 0),
        )
    )
    return {
        "tipo": tipo,
        "perto_de_pct": perto_de_pct,
        "dias_historico": dias_historico,
        "total": len(items),
        "items": items[:limit],
        "observacao": "Tentativas bloqueadas por limite não são registradas; o histórico compara o uso de cada dia com o limite diário atual.",
    }


# ---------------------------------------------------------------------------
# Margem e controle de custo
# ---------------------------------------------------------------------------

def tool_custo_ia(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    agrupar = (args.get("agrupar") or "usuario").strip().lower()
    if agrupar not in ("usuario", "dia", "semana", "mes"):
        raise HTTPException(status_code=400, detail="agrupar deve ser 'usuario', 'dia', 'semana' ou 'mes'.")
    ordenar = (args.get("ordenar") or "custo").strip().lower()
    if ordenar not in ("custo", "requisicoes"):
        raise HTTPException(status_code=400, detail="ordenar deve ser 'custo' ou 'requisicoes'.")
    top = _int_arg(args, "top", 20, 1, 500)
    d_start, d_end, start_utc, end_utc = _resolve_range(args)
    user = _resolve_user(db, args.get("user_id"), args.get("email")) if (args.get("user_id") or args.get("email")) else None
    rows = _load_usage_rows(db, start_utc, end_utc, args, user)

    total_bucket = _new_bucket()
    for r in rows:
        _add(total_bucket, r)
    totais = _finish(total_bucket)
    n_days = (d_end - d_start).days + 1
    ativos = totais["usuarios_ativos"]
    totais.update({
        "dias_no_periodo": n_days,
        "custo_medio_por_aluno_ativo_usd": round(totais["custo_usd"] / ativos, 4) if ativos else 0.0,
        "custo_medio_por_aluno_ativo_brl": round(totais["custo_brl"] / ativos, 4) if ativos else 0.0,
        "projecao_30d_usd": round(totais["custo_usd"] / n_days * 30, 2),
        "projecao_30d_brl": round(totais["custo_brl"] / n_days * 30, 2),
        "cotacao_usd_brl": USD_TO_BRL,
    })

    result: Dict[str, Any] = {
        "periodo": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "agrupar": agrupar,
        "totais": totais,
        "observacao": "Custo das leituras com IA (tabela analises). Não inclui a geração única do mapa natal.",
    }
    if agrupar != "usuario":
        result["series"] = _series(rows, d_start, d_end, agrupar)
        return result

    per_user: Dict[str, Dict[str, Any]] = defaultdict(_new_bucket)
    for r in rows:
        _add(per_user[r["user_id"]], r)
    users = _users_map(db, per_user.keys())
    items = []
    for uid, b in per_user.items():
        u = users.get(uid)
        fin = _finish(b)
        fin.pop("usuarios_ativos", None)
        items.append({
            **_user_brief(u),
            **fin,
            "custo_por_dia_usd": round(fin["custo_usd"] / n_days, 4),
            "daily_request_limit": u.daily_request_limit if u else None,
            "max_total_requests": u.max_total_requests if u else None,
            "request_limit_mode": (u.request_limit_mode if u else None) or "strict",
        })
    sort_field = "custo_usd" if ordenar == "custo" else "requisicoes"
    items.sort(key=lambda x: -x[sort_field])
    result["items"] = items[:top]
    result["total_usuarios"] = len(items)
    return result


def _set_suspension(args: Dict[str, Any], db: Session, admin_user: User, suspend: bool) -> Dict[str, Any]:
    user = _resolve_user(db, args.get("user_id"), args.get("email"))
    if suspend:
        _assert_not_super_admin(user, "Não é permitido suspender o Super Admin.")
        if str(user.id) == str(admin_user.id):
            raise HTTPException(status_code=400, detail="Não é permitido suspender a própria conta.")
        user.is_active = False
        user.suspended_at = datetime.utcnow()
        user.suspension_reason = (args.get("motivo") or "").strip() or None
    else:
        user.is_active = True
        user.suspended_at = None
        user.suspension_reason = None
    db.commit()
    db.refresh(user)
    return {
        **_user_brief(user),
        "is_active": bool(user.is_active),
        "suspended_at": _iso(user.suspended_at),
        "suspension_reason": user.suspension_reason,
        "mensagem": "Conta suspensa: o acesso foi cortado imediatamente." if suspend else "Conta reativada.",
    }


def tool_suspender_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    return _set_suspension(args, db, admin_user, suspend=True)


def tool_reativar_usuario(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    return _set_suspension(args, db, admin_user, suspend=False)


# ---------------------------------------------------------------------------
# Produto e criativos
# ---------------------------------------------------------------------------

def _area_label(area: Optional[str]) -> Optional[str]:
    if not area:
        return None
    meta = AREAS.get(area)
    return meta["rotulo"] if meta else area


def tool_listar_perguntas_alunos(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    d_start, d_end, start_utc, end_utc = _resolve_range(args)
    page, limit = _paginate(args, default_limit=20, max_limit=50)
    somente_com_pergunta = True if args.get("somente_com_pergunta") is None else bool(args.get("somente_com_pergunta"))
    incluir_resposta = True if args.get("incluir_resposta") is None else bool(args.get("incluir_resposta"))

    pergunta_col = Analise.contexto["pergunta"].astext
    area_col = Analise.contexto["area"].astext

    q = (
        db.query(Analise, User)
        .join(User, User.id == Analise.user_id)
        .filter(Analise.status == "ok", Analise.created_at >= start_utc, Analise.created_at < end_utc)
    )
    rf = _role_filter(User.role, args)
    if rf is not None:
        q = q.filter(rf)
    if somente_com_pergunta:
        q = q.filter(pergunta_col.isnot(None), func.length(func.trim(pergunta_col)) > 0)
    area = (args.get("area") or "").strip().lower()
    if area:
        q = q.filter(area_col == area)
    busca = (args.get("busca") or "").strip()
    if busca:
        like = f"%{busca}%"
        q = q.filter(or_(pergunta_col.ilike(like), Analise.sintese.ilike(like)))
    if args.get("user_id") or args.get("email"):
        target = _resolve_user(db, args.get("user_id"), args.get("email"))
        q = q.filter(Analise.user_id == target.id)

    total = q.count()
    rows = q.order_by(Analise.created_at.desc(), Analise.id.asc()).offset((page - 1) * limit).limit(limit).all()

    profile_ids = [a.profile_id for a, _ in rows if a.profile_id]
    profiles = (
        {str(p.id): p for p in db.query(AstroProfile).filter(AstroProfile.id.in_(profile_ids)).all()}
        if profile_ids else {}
    )

    items = []
    for a, u in rows:
        ctx = a.contexto if isinstance(a.contexto, dict) else {}
        prof = profiles.get(str(a.profile_id)) if a.profile_id else None
        item = {
            "analise_id": str(a.id),
            "criado_em": _iso(a.created_at),
            "data_leitura": a.data_alvo.isoformat() if a.data_alvo else None,
            "data_fim": ctx.get("data_fim"),
            "tipo": ctx.get("tipo") or "dia",
            "area": ctx.get("area"),
            "area_rotulo": _area_label(ctx.get("area")),
            "pergunta": ctx.get("pergunta"),
            "aluno": {"user_id": str(u.id), "name": u.name, "email": u.email},
            "perfil": (
                {"profile_id": str(prof.id), "nome": prof.name, "relacao": prof.relationship_label}
                if prof else None
            ),
        }
        if incluir_resposta:
            item["resposta"] = {
                "sintese_ia": a.sintese,
                "interpretacoes_por_planeta": a.textos or {},
            }
        items.append(item)

    return {
        "periodo": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": math.ceil(total / limit) if total else 0,
        "aviso": "Contém dados pessoais e perguntas íntimas dos alunos. Use para pesquisa interna e anonimize antes de publicar em anúncios.",
    }


def tool_uso_por_area(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    d_start, d_end, start_utc, end_utc = _resolve_range(args)
    area_col = func.coalesce(func.nullif(Analise.contexto["area"].astext, ""), "sem_area")
    tipo_col = func.coalesce(func.nullif(Analise.contexto["tipo"].astext, ""), "dia")
    pergunta_col = Analise.contexto["pergunta"].astext
    has_q = case((func.length(func.trim(func.coalesce(pergunta_col, ""))) > 0, 1), else_=0)

    q = (
        db.query(
            area_col.label("area"),
            tipo_col.label("tipo"),
            func.count(Analise.id),
            func.count(func.distinct(Analise.user_id)),
            func.sum(has_q),
            func.sum(case((Analise.profile_id.isnot(None), 1), else_=0)),
        )
        .join(User, User.id == Analise.user_id)
        .filter(Analise.status == "ok", Analise.created_at >= start_utc, Analise.created_at < end_utc)
    )
    rf = _role_filter(User.role, args)
    if rf is not None:
        q = q.filter(rf)
    rows = q.group_by(area_col, tipo_col).all()

    by_area: Dict[str, Dict[str, Any]] = {}
    total_reqs = 0
    for area, tipo, reqs, alunos, com_pergunta, para_perfil in rows:
        b = by_area.setdefault(area, {
            "area": area,
            "area_rotulo": _area_label(area) if area != "sem_area" else "Sem área escolhida",
            "requisicoes": 0,
            "alunos": 0,
            "com_pergunta": 0,
            "para_perfis_extras": 0,
            "por_tipo": {},
        })
        b["requisicoes"] += int(reqs or 0)
        b["alunos"] = max(b["alunos"], int(alunos or 0))  # aproximação quando há mais de um tipo
        b["com_pergunta"] += int(com_pergunta or 0)
        b["para_perfis_extras"] += int(para_perfil or 0)
        b["por_tipo"][tipo] = b["por_tipo"].get(tipo, 0) + int(reqs or 0)
        total_reqs += int(reqs or 0)

    # contagem exata de alunos distintos por área
    distinct_q = (
        db.query(area_col, func.count(func.distinct(Analise.user_id)))
        .join(User, User.id == Analise.user_id)
        .filter(Analise.status == "ok", Analise.created_at >= start_utc, Analise.created_at < end_utc)
    )
    if rf is not None:
        distinct_q = distinct_q.filter(rf)
    for area, alunos in distinct_q.group_by(area_col).all():
        if area in by_area:
            by_area[area]["alunos"] = int(alunos or 0)

    items = sorted(by_area.values(), key=lambda x: -x["requisicoes"])
    for it in items:
        it["pct"] = round(100 * it["requisicoes"] / total_reqs, 1) if total_reqs else 0.0
    return {
        "periodo": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "total_requisicoes": total_reqs,
        "items": items,
    }


def tool_resumo_perfis_extras(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    dias = _int_arg(args, "dias", 30, 1, 3650)
    top = _int_arg(args, "top", 20, 1, 200)
    since = datetime.utcnow() - timedelta(days=dias)

    base = db.query(User).filter(User.role != "admin")
    total_alunos = base.count()
    permitted = base.filter(User.allow_multiple_profiles == True).all()  # noqa: E712
    permitted_ids = {str(u.id) for u in permitted}

    counts = dict(
        (str(uid), int(c))
        for uid, c in db.query(AstroProfile.owner_user_id, func.count(AstroProfile.id))
        .join(User, User.id == AstroProfile.owner_user_id)
        .filter(User.role != "admin")
        .group_by(AstroProfile.owner_user_id)
        .all()
    )

    dist = {"0": 0, "1": 0, "2-3": 0, "4+": 0}
    for uid in permitted_ids:
        c = counts.get(uid, 0)
        dist["0" if c == 0 else "1" if c == 1 else "2-3" if c <= 3 else "4+"] += 1

    relacoes = [
        {"relacao": (label or "").strip() or "sem rótulo", "perfis": int(c)}
        for label, c in db.query(AstroProfile.relationship_label, func.count(AstroProfile.id))
        .group_by(AstroProfile.relationship_label)
        .order_by(func.count(AstroProfile.id).desc())
        .limit(15)
        .all()
    ]

    analises_q = (
        db.query(
            func.sum(case((Analise.profile_id.isnot(None), 1), else_=0)),
            func.sum(case((Analise.profile_id.is_(None), 1), else_=0)),
        )
        .join(User, User.id == Analise.user_id)
        .filter(Analise.status == "ok", Analise.created_at >= since, User.role != "admin")
        .one()
    )
    para_perfis = int(analises_q[0] or 0)
    proprias = int(analises_q[1] or 0)

    per_user_analises = dict(
        (str(uid), int(c))
        for uid, c in db.query(Analise.user_id, func.count(Analise.id))
        .filter(Analise.status == "ok", Analise.profile_id.isnot(None), Analise.created_at >= since)
        .group_by(Analise.user_id)
        .all()
    )
    top_ids = sorted(counts.keys(), key=lambda k: -counts[k])[:top]
    users = _users_map(db, top_ids)
    top_users = [
        {
            **_user_brief(users.get(uid)),
            "perfis_criados": counts[uid],
            "max_extra_profiles": users[uid].max_extra_profiles if uid in users else None,
            "allow_multiple_profiles": bool(users[uid].allow_multiple_profiles) if uid in users else None,
            f"leituras_para_perfis_{dias}d": per_user_analises.get(uid, 0),
        }
        for uid in top_ids
    ]

    usam = sum(1 for uid in permitted_ids if counts.get(uid, 0) > 0)
    return {
        "total_alunos": total_alunos,
        "alunos_com_permissao": len(permitted_ids),
        "alunos_com_permissao_que_criaram_perfil": usam,
        "pct_adocao": round(100 * usam / len(permitted_ids), 1) if permitted_ids else 0.0,
        "total_perfis_extras": sum(counts.values()),
        "distribuicao_perfis_por_aluno_com_permissao": dist,
        "relacoes_mais_comuns": relacoes,
        f"leituras_{dias}d": {
            "para_perfis_extras": para_perfis,
            "para_o_proprio_aluno": proprias,
            "pct_para_perfis_extras": round(100 * para_perfis / (para_perfis + proprias), 1) if (para_perfis + proprias) else 0.0,
        },
        "top_usuarios": top_users,
    }


def _serialize_leitura(a: Analise, u: Optional[User], prof: Optional[AstroProfile], completo: bool) -> Dict[str, Any]:
    ctx = a.contexto if isinstance(a.contexto, dict) else {}
    tokens, cost_usd = _row_cost(a.prompt_tokens, a.completion_tokens, a.total_tokens, a.cost_usd, ctx)
    pergunta = (ctx.get("pergunta") or "").strip() or None
    item: Dict[str, Any] = {
        "analise_id": str(a.id),
        "criado_em": _iso(a.created_at),
        "criado_em_brasilia": (a.created_at - BRT_OFFSET).strftime("%Y-%m-%d %H:%M") if a.created_at else None,
        "status": a.status,
        "data_leitura": a.data_alvo.isoformat() if a.data_alvo else None,
        "data_fim": ctx.get("data_fim"),
        "tipo": ctx.get("tipo") or "dia",
        "area": ctx.get("area"),
        "area_rotulo": _area_label(ctx.get("area")),
        "pergunta": pergunta,
        "tem_pergunta": pergunta is not None,
        "aluno": {"user_id": str(u.id), "name": u.name, "email": u.email} if u else None,
        "perfil": (
            {"profile_id": str(prof.id), "nome": prof.name, "relacao": prof.relationship_label}
            if prof else None
        ),
        "tokens": tokens,
        "custo_usd": round(cost_usd, 6),
    }
    if completo:
        item["resposta"] = {
            "sintese_ia": a.sintese,
            "interpretacoes_por_planeta": a.textos or {},
            "posicoes": a.posicoes or [],
            "movimentos_periodo": ctx.get("movimentos_periodo") or [],
        }
    return item


def _profiles_for(db: Session, analises: Iterable[Analise]) -> Dict[str, AstroProfile]:
    ids = [a.profile_id for a in analises if a.profile_id]
    if not ids:
        return {}
    return {str(p.id): p for p in db.query(AstroProfile).filter(AstroProfile.id.in_(ids)).all()}


def tool_listar_leituras(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    """Todas as leituras (com ou sem pergunta escrita), mais recentes primeiro."""
    d_start, d_end, start_utc, end_utc = _resolve_range(args)
    page, limit = _paginate(args, default_limit=20, max_limit=50)
    incluir_conteudo = True if args.get("incluir_conteudo") is None else bool(args.get("incluir_conteudo"))
    com_pergunta = args.get("com_pergunta")  # None = todas | True = só com pergunta | False = só sem pergunta
    status_f = (args.get("status") or "ok").strip().lower()
    if status_f not in ("ok", "sem_ia", "erro", "todos"):
        raise HTTPException(status_code=400, detail="status deve ser 'ok', 'sem_ia', 'erro' ou 'todos'.")

    pergunta_col = Analise.contexto["pergunta"].astext
    has_q = and_(pergunta_col.isnot(None), func.length(func.trim(pergunta_col)) > 0)

    q = (
        db.query(Analise, User)
        .outerjoin(User, User.id == Analise.user_id)
        .filter(Analise.created_at >= start_utc, Analise.created_at < end_utc)
    )
    if status_f != "todos":
        q = q.filter(Analise.status == status_f)
    rf = _role_filter(User.role, args)
    if rf is not None:
        q = q.filter(rf)
    if com_pergunta is True:
        q = q.filter(has_q)
    elif com_pergunta is False:
        q = q.filter(~has_q)
    area = (args.get("area") or "").strip().lower()
    if area:
        q = q.filter(Analise.contexto["area"].astext == area)
    busca = (args.get("busca") or "").strip()
    if busca:
        like = f"%{busca}%"
        q = q.filter(or_(pergunta_col.ilike(like), Analise.sintese.ilike(like)))
    if args.get("user_id") or args.get("email"):
        target = _resolve_user(db, args.get("user_id"), args.get("email"))
        q = q.filter(Analise.user_id == target.id)

    total = q.count()
    rows = q.order_by(Analise.created_at.desc(), Analise.id.asc()).offset((page - 1) * limit).limit(limit).all()
    profiles = _profiles_for(db, (a for a, _ in rows))
    items = [
        _serialize_leitura(a, u, profiles.get(str(a.profile_id)) if a.profile_id else None, incluir_conteudo)
        for a, u in rows
    ]
    return {
        "periodo": {"inicio": d_start.isoformat(), "fim": d_end.isoformat()},
        "items": items,
        "total": total,
        "page": page,
        "limit": limit,
        "total_pages": math.ceil(total / limit) if total else 0,
        "aviso": "Contém dados pessoais dos alunos. Anonimize antes de publicar em anúncios.",
    }


def tool_obter_leitura(args: Dict[str, Any], db: Session, admin_user: User) -> Dict[str, Any]:
    analise_id = (args.get("analise_id") or "").strip()
    if not analise_id:
        raise HTTPException(status_code=400, detail="Informe 'analise_id'.")
    try:
        a = db.query(Analise).filter(Analise.id == analise_id).first()
    except Exception:
        db.rollback()
        a = None
    if not a:
        raise HTTPException(status_code=404, detail="Leitura não encontrada.")
    u = db.query(User).filter(User.id == a.user_id).first() if a.user_id else None
    prof = db.query(AstroProfile).filter(AstroProfile.id == a.profile_id).first() if a.profile_id else None
    return _serialize_leitura(a, u, prof, completo=True)
