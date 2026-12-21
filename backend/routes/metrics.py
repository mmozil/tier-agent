"""Métricas de uso/custo do tenant — pra dashboard /admin/metricas.

Agrega TaMessageLog + TaUsageDaily + TaPlaybookExecution/StepLog em endpoints
prontos pra consumo direto pelo frontend (sem agregar no client).
"""

import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import desc, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger("metrics")

from services import visao_conversas as visao
from core.auth import CurrentUser, get_current_user, require_gestor
from core.db import get_db
from models import (
    TaAgent,
    TaConversation,
    TaMessageLog,
    TaPlaybook,
    TaPlaybookExecution,
    TaPlaybookStepLog,
    TaUsageDaily,
)

router = APIRouter(prefix="/metrics", tags=["metrics"])


# ─── Schemas
class OverviewResponse(BaseModel):
    period_days: int
    messages_total: int
    tokens_in_total: int
    tokens_out_total: int
    cost_cents_total: int
    cost_brl_total: float
    avg_latency_ms: float
    agents_count: int
    conversations_count: int
    playbook_executions_count: int


class DailyPoint(BaseModel):
    day: str  # YYYY-MM-DD
    messages: int
    tokens_in: int
    tokens_out: int
    cost_cents: int


class ByAgentRow(BaseModel):
    agent_id: int
    agent_nome: str
    messages: int
    cost_cents: int
    avg_latency_ms: float
    # 21/12/2026 — custo real da IA em US$ (exato do OpenRouter + estimado onde não há), ver services/gasto.py
    custo_usd: float | None = None
    estimado_usd: float | None = None
    sem_preco: bool = False  # parte do custo veio de modelo sem preço conhecido: o valor é um piso


class ByModelRow(BaseModel):
    model: str
    messages: int
    tokens_in: int
    tokens_out: int
    cost_cents: int


class TopConversationRow(BaseModel):
    conversation_id: int
    agent_id: int
    contact_name: str | None
    external_id: str
    cost_cents: int
    msg_count: int
    custo_usd: float | None = None
    estimado_usd: float | None = None
    sem_preco: bool = False  # parte do custo veio de modelo sem preço conhecido: o valor é um piso


# ─── Helpers
async def _ensure_tenant(user: CurrentUser) -> int:
    if not user.tenant_id:
        raise HTTPException(403, "Usuário sem tenant")
    return user.tenant_id


def _period_start(days: int) -> datetime:
    return datetime.utcnow() - timedelta(days=days)


def _period_start_str(days: int) -> str:
    return _period_start(days).strftime("%Y-%m-%d")


# ─── Endpoints
@router.get("/overview", response_model=OverviewResponse, dependencies=[Depends(require_gestor)])
async def overview(
    days: int = Query(30, ge=1, le=365),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """KPIs principais do tenant nos últimos N dias."""
    tenant_id = await _ensure_tenant(user)
    since = _period_start(days)
    since_day = since.strftime("%Y-%m-%d")

    try:
        return await _overview_query(db, tenant_id, days, since, since_day)
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/overview degradou pra zero: %s", e)
        return OverviewResponse(
            period_days=days,
            messages_total=0,
            tokens_in_total=0,
            tokens_out_total=0,
            cost_cents_total=0,
            cost_brl_total=0.0,
            avg_latency_ms=0.0,
            agents_count=0,
            conversations_count=0,
            playbook_executions_count=0,
        )


async def _overview_query(db, tenant_id, days, since, since_day) -> "OverviewResponse":
    # Totais via TaUsageDaily (mais barato que sumar TaMessageLog)
    totals = (
        await db.execute(
            select(
                func.coalesce(func.sum(TaUsageDaily.messages), 0),
                func.coalesce(func.sum(TaUsageDaily.tokens_in), 0),
                func.coalesce(func.sum(TaUsageDaily.tokens_out), 0),
                func.coalesce(func.sum(TaUsageDaily.cost_cents), 0),
            ).where(TaUsageDaily.tenant_id == tenant_id, TaUsageDaily.day >= since_day)
        )
    ).one()

    msgs_total, tin, tout, cost = totals

    # Avg latency (via TaMessageLog — não cabe em UsageDaily)
    avg_lat = (
        await db.execute(
            select(func.coalesce(func.avg(TaMessageLog.latency_ms), 0))
            .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
            .join(TaAgent, TaAgent.id == TaConversation.agent_id)
            .where(
                TaAgent.tenant_id == tenant_id,
                TaMessageLog.created_at >= since,
                TaMessageLog.role == "assistant",
                TaMessageLog.latency_ms > 0,
            )
        )
    ).scalar_one()

    agents_count = (
        await db.execute(
            select(func.count(TaAgent.id)).where(TaAgent.tenant_id == tenant_id)
        )
    ).scalar_one()

    conv_count = (
        await db.execute(
            select(func.count(TaConversation.id))
            .join(TaAgent, TaAgent.id == TaConversation.agent_id)
            .where(TaAgent.tenant_id == tenant_id, TaConversation.started_at >= since)
        )
    ).scalar_one()

    exec_count = (
        await db.execute(
            select(func.count(TaPlaybookExecution.id))
            .join(TaAgent, TaAgent.id == TaPlaybookExecution.agent_id)
            .where(TaAgent.tenant_id == tenant_id, TaPlaybookExecution.started_at >= since)
        )
    ).scalar_one()

    return OverviewResponse(
        period_days=days,
        messages_total=int(msgs_total or 0),
        tokens_in_total=int(tin or 0),
        tokens_out_total=int(tout or 0),
        cost_cents_total=int(cost or 0),
        cost_brl_total=round((int(cost or 0)) / 100, 2),
        avg_latency_ms=float(avg_lat or 0),
        agents_count=int(agents_count or 0),
        conversations_count=int(conv_count or 0),
        playbook_executions_count=int(exec_count or 0),
    )


@router.get("/daily", response_model=list[DailyPoint], dependencies=[Depends(require_gestor)])
async def daily(
    days: int = Query(30, ge=1, le=180),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Série diária pra gráfico de área."""
    tenant_id = await _ensure_tenant(user)
    since_day = _period_start_str(days)

    try:
        rows = (
            await db.execute(
                select(
                    TaUsageDaily.day,
                    TaUsageDaily.messages,
                    TaUsageDaily.tokens_in,
                    TaUsageDaily.tokens_out,
                    TaUsageDaily.cost_cents,
                )
                .where(TaUsageDaily.tenant_id == tenant_id, TaUsageDaily.day >= since_day)
                .order_by(TaUsageDaily.day.asc())
            )
        ).all()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/daily degradou pra vazio: %s", e)
        return []

    return [
        DailyPoint(
            day=str(r[0]),
            messages=int(r[1] or 0),
            tokens_in=int(r[2] or 0),
            tokens_out=int(r[3] or 0),
            cost_cents=int(r[4] or 0),
        )
        for r in rows
    ]


@router.get("/by-agent", response_model=list[ByAgentRow], dependencies=[Depends(require_gestor)])
async def by_agent(
    days: int = Query(30, ge=1, le=365),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Breakdown por agente."""
    tenant_id = await _ensure_tenant(user)
    since = _period_start(days)

    try:
        rows = (
            await db.execute(
                select(
                    TaAgent.id,
                    TaAgent.nome,
                    func.count(TaMessageLog.id),
                    func.coalesce(func.sum(TaMessageLog.cost_cents), 0),
                    func.coalesce(func.avg(TaMessageLog.latency_ms), 0),
                )
                .join(TaConversation, TaConversation.agent_id == TaAgent.id)
                .join(TaMessageLog, TaMessageLog.conversation_id == TaConversation.id)
                .where(
                    TaAgent.tenant_id == tenant_id,
                    TaMessageLog.created_at >= since,
                    TaMessageLog.role == "assistant",
                )
                .group_by(TaAgent.id, TaAgent.nome)
                .order_by(desc(func.coalesce(func.sum(TaMessageLog.cost_cents), 0)))
            )
        ).all()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/by-agent degradou pra vazio: %s", e)
        return []

    saida = [
        ByAgentRow(
            agent_id=int(r[0]),
            agent_nome=str(r[1]),
            messages=int(r[2] or 0),
            cost_cents=int(r[3] or 0),
            avg_latency_ms=float(r[4] or 0),
        )
        for r in rows
    ]
    # 21/12/2026 — o custo de verdade (o cost_cents é 0 quando o provedor não tem preço cadastrado)
    try:
        from services import gasto as _gasto

        custos = await _gasto.custo_agrupado(db, tenant_id, since, "agente")
        for a in saida:
            c = custos.get(a.agent_id) or {}
            a.custo_usd, a.estimado_usd = c.get("custo_usd"), c.get("estimado_usd")
            a.sem_preco = bool(c.get("sem_preco"))
        saida.sort(key=lambda a: -(a.custo_usd or 0))
    except Exception:  # noqa: BLE001
        await db.rollback()
        logger.warning("metrics/by-agent: custo real indisponível", exc_info=True)
    return saida


@router.get("/by-model", response_model=list[ByModelRow], dependencies=[Depends(require_gestor)])
async def by_model(
    days: int = Query(30, ge=1, le=365),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Breakdown por modelo LLM usado."""
    tenant_id = await _ensure_tenant(user)
    since = _period_start(days)

    try:
        rows = (
            await db.execute(
                select(
                    TaMessageLog.model_used,
                    func.count(TaMessageLog.id),
                    func.coalesce(func.sum(TaMessageLog.tokens_in), 0),
                    func.coalesce(func.sum(TaMessageLog.tokens_out), 0),
                    func.coalesce(func.sum(TaMessageLog.cost_cents), 0),
                )
                .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
                .join(TaAgent, TaAgent.id == TaConversation.agent_id)
                .where(
                    TaAgent.tenant_id == tenant_id,
                    TaMessageLog.created_at >= since,
                    TaMessageLog.role == "assistant",
                    TaMessageLog.model_used.is_not(None),
                )
                .group_by(TaMessageLog.model_used)
                .order_by(desc(func.coalesce(func.sum(TaMessageLog.cost_cents), 0)))
            )
        ).all()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/by-model degradou pra vazio: %s", e)
        return []

    return [
        ByModelRow(
            model=str(r[0] or "?"),
            messages=int(r[1] or 0),
            tokens_in=int(r[2] or 0),
            tokens_out=int(r[3] or 0),
            cost_cents=int(r[4] or 0),
        )
        for r in rows
    ]


class AbVariantRow(BaseModel):
    playbook_id: int
    node_id: str
    variant: str
    runs: int
    avg_latency_ms: float
    total_cost_cents: int


@router.get("/ab-tests", response_model=list[AbVariantRow], dependencies=[Depends(require_gestor)])
async def ab_tests(
    days: int = Query(30, ge=1, le=365),
    playbook_id: int | None = None,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Performance por variant de A/B testing em llm_step nodes."""
    tenant_id = await _ensure_tenant(user)
    since = _period_start(days)

    # output_json->>'variant' como discriminator
    stmt = select(
        TaPlaybookExecution.playbook_id,
        TaPlaybookStepLog.node_id,
        # 31/10/2026: `.astext` só existe no JSON do dialeto postgres; a coluna é JSON genérico
        # e a rota dava 500. `.as_string()` gera o mesmo `->>'variant'`.
        TaPlaybookStepLog.output_json["variant"].as_string().label("variant"),
        func.count(TaPlaybookStepLog.id),
        func.coalesce(func.avg(TaPlaybookStepLog.latency_ms), 0),
        func.coalesce(func.sum(TaPlaybookStepLog.cost_cents), 0),
    ).select_from(
        TaPlaybookStepLog.__table__.join(
            TaPlaybookExecution.__table__,
            TaPlaybookExecution.id == TaPlaybookStepLog.execution_id,
        ).join(TaAgent.__table__, TaAgent.id == TaPlaybookExecution.agent_id)
    ).where(
        TaAgent.tenant_id == tenant_id,
        TaPlaybookStepLog.node_type == "llm_step",
        TaPlaybookStepLog.created_at >= since,
        TaPlaybookStepLog.output_json["variant"].as_string().is_not(None),
    ).group_by(
        TaPlaybookExecution.playbook_id,
        TaPlaybookStepLog.node_id,
        TaPlaybookStepLog.output_json["variant"].as_string(),
    ).order_by(
        TaPlaybookExecution.playbook_id, TaPlaybookStepLog.node_id, desc(func.count(TaPlaybookStepLog.id))
    )
    if playbook_id is not None:
        stmt = stmt.where(TaPlaybookExecution.playbook_id == playbook_id)

    try:
        rows = (await db.execute(stmt)).all()
    except SQLAlchemyError as e:
        # A/B testing é feature recente — tabela/coluna pode não existir no tenant.
        # Analytics read-only degradam pra vazio, nunca derrubam a página de Métricas.
        await db.rollback()
        logger.warning("metrics/ab-tests degradou pra vazio: %s", e)
        return []
    return [
        AbVariantRow(
            playbook_id=int(r[0]),
            node_id=str(r[1]),
            variant=str(r[2]),
            runs=int(r[3]),
            avg_latency_ms=float(r[4] or 0),
            total_cost_cents=int(r[5] or 0),
        )
        for r in rows
    ]


@router.get("/top-conversations", response_model=list[TopConversationRow])
async def top_conversations(
    days: int = Query(30, ge=1, le=365),
    limit: int = Query(10, ge=1, le=50),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Top N conversas mais caras."""
    tenant_id = await _ensure_tenant(user)
    # Pente fino do incidente da M7 (30/10/2026): mostra conversa de qualquer número.
    visao.exigir_gestor(user, "ver as conversas em destaque")
    since = _period_start(days)

    # 21/12/2026 — «mais caras» pelo custo REAL (exato do OpenRouter + estimado onde não há). Pelo
    # cost_cents (0 quando o provedor não tem preço) a ordem saía qualquer uma.
    try:
        from services import gasto as _gasto

        custos = await _gasto.custo_agrupado(db, tenant_id, since, "conversa")
    except Exception:  # noqa: BLE001
        await db.rollback()
        logger.warning("metrics/top-conversations: custo real indisponível", exc_info=True)
        custos = {}
    if custos:
        top = sorted(custos.items(), key=lambda kv: -kv[1]["custo_usd"])[:limit]
        convs = {
            c.id: c
            for c in (
                await db.execute(
                    select(TaConversation)
                    .join(TaAgent, TaAgent.id == TaConversation.agent_id)
                    .where(TaConversation.id.in_([k for k, _ in top]), TaAgent.tenant_id == tenant_id)
                )
            ).scalars().all()
        }
        return [
            TopConversationRow(
                conversation_id=i,
                agent_id=int(convs[i].agent_id),
                contact_name=convs[i].contact_name,
                external_id=str(convs[i].external_id or "?"),
                cost_cents=0,
                msg_count=int(convs[i].msg_count or 0),
                custo_usd=c["custo_usd"],
                estimado_usd=c["estimado_usd"],
                sem_preco=bool(c.get("sem_preco")),
            )
            for i, c in top
            if i in convs
        ]

    try:
        rows = (
            await db.execute(
                select(
                    TaConversation.id,
                    TaConversation.agent_id,
                    TaConversation.contact_name,
                    TaConversation.external_id,
                    func.coalesce(func.sum(TaMessageLog.cost_cents), 0),
                    TaConversation.msg_count,
                )
                .join(TaMessageLog, TaMessageLog.conversation_id == TaConversation.id)
                .join(TaAgent, TaAgent.id == TaConversation.agent_id)
                .where(TaAgent.tenant_id == tenant_id, TaMessageLog.created_at >= since)
                .group_by(
                    TaConversation.id,
                    TaConversation.agent_id,
                    TaConversation.contact_name,
                    TaConversation.external_id,
                    TaConversation.msg_count,
                )
                .order_by(desc(func.coalesce(func.sum(TaMessageLog.cost_cents), 0)))
                .limit(limit)
            )
        ).all()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/top-conversations degradou pra vazio: %s", e)
        return []

    return [
        TopConversationRow(
            conversation_id=int(r[0]),
            agent_id=int(r[1]),
            contact_name=r[2],
            external_id=str(r[3] or "?"),
            cost_cents=int(r[4] or 0),
            msg_count=int(r[5] or 0),
        )
        for r in rows
    ]


# ─── Gasto real, puxado das APIs que a conta usa (21/12/2026, CCDA) ─────────
# A tela mostrava custo R$ 0 (provedor sem preço → cost_calculator devolve 0) enquanto o OpenRouter
# informava US$ 22,17 em dezembro. Ver services/gasto.py para de onde vem cada número.
@router.get("/gasto", dependencies=[Depends(require_gestor)])
async def gasto(
    days: int = Query(30, ge=1, le=90),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """IA (OpenRouter, US$) e WhatsApp oficial (Meta, R$) no período, por dia — separados, sem conversão."""
    from services import gasto as _gasto

    tenant_id = await _ensure_tenant(user)
    return await _gasto.gasto_da_conta(db, tenant_id, days)


@router.get("/chamadas", dependencies=[Depends(require_gestor)])
async def chamadas(
    limit: int = Query(50, ge=1, le=200),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """As últimas respostas da IA, uma por linha — modelo, tokens, custo e tempo (como os logs do OpenRouter).

    Custo exato quando o OpenRouter informou (`custo_usd`); senão estimado por tokens × preço do modelo."""
    from services import gasto as _gasto

    tenant_id = await _ensure_tenant(user)
    try:
        rows = (
            await db.execute(
                select(
                    TaMessageLog.id,
                    TaMessageLog.created_at,
                    TaMessageLog.model_used,
                    TaMessageLog.tokens_in,
                    TaMessageLog.tokens_out,
                    TaMessageLog.custo_usd,
                    TaMessageLog.gasto_json,
                    TaMessageLog.latency_ms,
                    TaConversation.id,
                    TaConversation.contact_name,
                )
                .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
                .join(TaAgent, TaAgent.id == TaConversation.agent_id)
                .where(
                    TaAgent.tenant_id == tenant_id,
                    TaMessageLog.role == "assistant",
                    TaMessageLog.tokens_in > 0,
                )
                .order_by(desc(TaMessageLog.id))
                .limit(limit)
            )
        ).all()
    except SQLAlchemyError as e:
        await db.rollback()
        logger.warning("metrics/chamadas degradou pra vazio: %s", e)
        return []
    precos = await _gasto.precos_openrouter()
    saida = []
    for r in rows:
        g = r[6] or {}
        tin, tout = int(g.get("tokens_in") or r[3] or 0), int(g.get("tokens_out") or r[4] or 0)
        custo, exato = r[5], r[5] is not None
        if not exato:
            p = _gasto.preco_do_modelo(precos, r[2])
            custo = round(int(r[3] or 0) * p[0] + int(r[4] or 0) * p[1], 6) if p else None
        saida.append({
            "id": r[0],
            "quando": (r[1].isoformat() + "+00:00") if r[1] else None,
            "modelo": r[2],
            "tokens_in": tin,
            "tokens_out": tout,
            "chamadas": int(g.get("chamadas") or 1),
            "custo_usd": custo,
            "exato": exato,
            "latency_ms": int(r[7] or 0),
            "conversation_id": r[8],
            "contato": r[9],
        })
    return saida
