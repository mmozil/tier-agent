"""Fila de atenção — "Precisa de você".

Junta em um lugar tudo que demanda um humano: conversas aguardando atendimento,
conversas sem atendente atribuído e leads/alertas não lidos. Resolve o gap de UX
(antes espalhado entre sino, inbox e leads).

21/12/2026 (CCDA) — calibrada. Os números eram o TAMANHO DA LISTA, cortada em 100: «Não atribuídas»
mostrava 100 com 851 de verdade, e 836 delas já tinham sido respondidas (pela IA ou pela equipe) — só
não tinham dono marcado. Agora conta no banco, sem teto, e «precisa de você» é a conversa em que o
CONTATO falou por último (nota interna não conta como resposta). O total continua na resposta.
"""

import logging
import re
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import CurrentUser, get_current_user
from core.db import get_db
from models import TaAgent, TaConversation, TaMessageLog, TaNotification
from services import visao_conversas as visao

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/attention", tags=["attention"])

_ATTN_CATEGORIES = ("lead", "handoff", "sla", "mention", "error")
# quem conta como «falou por último» — a nota interna da equipe não é resposta ao contato
_FALAS = ("user", "agent", "assistant")
_LISTA_MAX = 100
_RECENTE = timedelta(days=7)


def esperando_resposta():
    """Expressão: o contato falou por último nesta conversa (ninguém respondeu ainda)."""
    ultima = (
        select(TaMessageLog.role)
        .where(TaMessageLog.conversation_id == TaConversation.id, TaMessageLog.role.in_(_FALAS))
        .order_by(TaMessageLog.id.desc())
        .limit(1)
        .correlate(TaConversation)
        .scalar_subquery()
    )
    return ultima == "user"


async def _contar(db: AsyncSession, filtros: list, pendente, recente) -> tuple[int, int, int]:
    """(total, esperando resposta, esperando resposta dos últimos 7 dias) — no banco, sem teto."""
    q = select(
        func.count(),
        func.count().filter(pendente),
        func.count().filter(and_(pendente, recente)),
    ).select_from(TaConversation).where(*filtros)
    total, pend, rec = (await db.execute(q)).one()
    return int(total or 0), int(pend or 0), int(rec or 0)


def _phone(external_id: str | None) -> str | None:
    if not external_id:
        return None
    d = re.sub(r"\D", "", external_id.split("@")[0])
    return d or None


async def _tenant_agent_ids(db: AsyncSession, tenant_id: int) -> list[int]:
    rows = (await db.execute(select(TaAgent.id).where(TaAgent.tenant_id == tenant_id))).all()
    return [r[0] for r in rows]


@router.get("")
async def attention_queue(
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Tudo que precisa de um humano agora, em 3 buckets + contadores."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")

    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids:
        return {"counts": {"aguardando": 0, "nao_atribuidas": 0, "alertas": 0, "total": 0,
                           "aguardando_total": 0, "nao_atribuidas_total": 0,
                           "aguardando_7d": 0, "nao_atribuidas_7d": 0},
                "aguardando": [], "nao_atribuidas": [], "alertas": []}

    now = datetime.utcnow()
    nao_snoozed = or_(TaConversation.snoozed_until.is_(None), TaConversation.snoozed_until <= now)
    # 🚨 Pente fino (30/10/2026): esta fila não tinha filtro NENHUM — mostrava conversa de
    # qualquer número. Mesma régua da lista de conversas e do sino.
    so_as_que_ve = await visao.filtro_para(db, user)
    from routes.notifications import _so_o_que_ve

    avisos_que_ve = await _so_o_que_ve(db, user)

    pendente = esperando_resposta()
    recente = TaConversation.last_message_at >= now - _RECENTE

    # 1. Aguardando humano — em handed_off (humano conduz) E o contato falou por último
    f_aguardando = [
        TaConversation.agent_id.in_(agent_ids),
        TaConversation.status == "handed_off",
        nao_snoozed,
        so_as_que_ve,
    ]
    aguardando_rows = (
        await db.execute(
            select(TaConversation)
            .where(*f_aguardando, pendente)
            .order_by(TaConversation.last_message_at.desc().nulls_last())
            .limit(_LISTA_MAX)
        )
    ).scalars().all()

    # 2. Não atribuídas — ativas, sem atendente E o contato falou por último (a IA não respondeu)
    f_nao_atrib = [
        TaConversation.agent_id.in_(agent_ids),
        TaConversation.status == "active",
        TaConversation.assigned_member_id.is_(None),
        nao_snoozed,
        so_as_que_ve,
    ]
    nao_atrib_rows = (
        await db.execute(
            select(TaConversation)
            .where(*f_nao_atrib, pendente)
            .order_by(TaConversation.last_message_at.desc().nulls_last())
            .limit(_LISTA_MAX)
        )
    ).scalars().all()
    ag_total, ag_pend, ag_7d = await _contar(db, f_aguardando, pendente, recente)
    na_total, na_pend, na_7d = await _contar(db, f_nao_atrib, pendente, recente)

    # 3. Leads / alertas — notificações não lidas (lead, handoff, sla, mention, error)
    f_alertas = [
        TaNotification.tenant_id == user.tenant_id,
        TaNotification.status == "unread",
        TaNotification.category.in_(_ATTN_CATEGORIES),
        *avisos_que_ve,
    ]
    alerta_rows = (
        await db.execute(
            select(TaNotification)
            .where(*f_alertas)
            .order_by(TaNotification.created_at.desc())
            .limit(_LISTA_MAX)
        )
    ).scalars().all()
    n_alertas = int((await db.execute(select(func.count()).select_from(TaNotification).where(*f_alertas))).scalar() or 0)

    # Segunda conferência, independente da consulta (31/10/2026).
    aguardando_rows = await visao.conferir_saida(db, user, aguardando_rows, "fila: aguardando")
    nao_atrib_rows = await visao.conferir_saida(db, user, nao_atrib_rows, "fila: não atribuídas")
    alerta_rows = await visao.conferir_avisos(db, user, alerta_rows, "fila: alertas")

    def conv_item(c: TaConversation) -> dict:
        return {
            "conversation_id": c.id,
            "agent_id": c.agent_id,
            "contato": c.contact_name or _phone(c.external_id),
            "telefone": _phone(c.external_id),
            # 🚨 31/10/2026: `TaConversation` não tem `last_preview` (é campo da resposta da
            # lista, calculado lá). Lido aqui, a fila inteira dava 500 desde 05/06 sempre que
            # havia algo nela — o teste de ponta a ponta achou. Sem prévia até ter uma de verdade.
            "preview": None,
            "last_message_at": c.last_message_at.isoformat() if c.last_message_at else None,
            "tags": c.tags or [],
        }

    def notif_item(n: TaNotification) -> dict:
        return {
            "notification_id": n.id,
            "category": n.category,
            "conversation_id": n.conversation_id,
            # o contato e o telefone moram no payload do aviso (handoff/lead), não em coluna
            "contato": (n.payload_json or {}).get("contato"),
            "telefone": (n.payload_json or {}).get("telefone"),
            "title": n.title,
            "body": n.body,
            "created_at": n.created_at.isoformat() if n.created_at else None,
        }

    aguardando = [conv_item(c) for c in aguardando_rows]
    nao_atribuidas = [conv_item(c) for c in nao_atrib_rows]
    alertas = [notif_item(n) for n in alerta_rows]

    return {
        "counts": {
            # o que espera resposta (é o que «precisa de você»)
            "aguardando": ag_pend,
            "nao_atribuidas": na_pend,
            "alertas": n_alertas,
            "total": ag_pend + na_pend + n_alertas,
            # o universo, para a tela dizer «de quantas»
            "aguardando_total": ag_total,
            "nao_atribuidas_total": na_total,
            "aguardando_7d": ag_7d,
            "nao_atribuidas_7d": na_7d,
        },
        "aguardando": aguardando,
        "nao_atribuidas": nao_atribuidas,
        "alertas": alertas,
    }
