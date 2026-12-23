"""Inbox de conversas — o dono do tenant vê as conversas do agente e o histórico.

Permite assumir (pausar a IA), devolver pra IA e resolver uma conversa.
"""

import asyncio
import json
import logging
import mimetypes
import os
import re
import unicodedata
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete as sa_delete
from sqlalchemy import case, exists, func, or_, select, text
from sqlalchemy import update as sa_update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from core.auth import CurrentUser, get_current_user
from core.db import get_db
from core.encryption import decrypt
from models import TaAgent, TaConnector, TaConversation, TaMessageLog
from services import conversa_fixada, engine_client, filtro_conversas, nome_agenda, nome_crm
from services import visao_conversas as visao
from services.connectors import registry
from services.connectors.base import ConnectorAttachment, ConnectorConfig, OutboundMessage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/conversations", tags=["conversations"])


class ConversationOut(BaseModel):
    id: int
    agent_id: int
    agent_nome: str | None = None
    connector_kind: str | None = None
    external_id: str
    contact_name: str | None = None
    status: str
    msg_count: int
    last_message_at: datetime | None = None
    last_preview: str | None = None
    tags: list[str] = []
    assigned_to: str | None = None
    assigned_member_id: int | None = None
    csat_state: str = "none"
    csat_score: int | None = None
    snoozed_until: datetime | None = None
    priority: str = "none"
    team_id: int | None = None
    crm_opportunity_id: int | None = None  # "Enviar para CRM": op criada no ERP (marcador "já enviado")
    # Etapa 1 do caminho A (09/09/2026): por qual NÚMERO a conversa entrou.
    connector_id: int | None = None
    canal_rotulo: str | None = None  # telefone ou rótulo do número; None = conversa antiga sem número
    canal_modo: str | None = None  # agente | registro
    # 09/11/2026 (M7): a linha diz quando a conversa foi criada e quem responde por ela —
    # a atribuída, ou a pessoa do número por onde entrou (`services.filtro_conversas`).
    started_at: datetime | None = None
    responsavel_member_id: int | None = None
    responsavel_origem: str | None = None  # atribuida | numero
    # 09/11/2026 (M7): nome do contato no CRM, pelo número. O `contact_name` é o apelido do WhatsApp
    # e vem vazio em quem nunca escreveu primeiro (`services.nome_crm`).
    crm_nome: str | None = None
    # 09/11/2026 (M7): nome salvo na agenda do celular do número (`services.nome_agenda`) e o
    # telefone por trás de um código oculto (`@lid`), quando o WhatsApp já o revelou.
    agenda_nome: str | None = None
    telefone_oculto: str | None = None
    # 13/11/2026 (CCDA): mensagens do contato que ninguém da equipe viu ainda (ver `visto_equipe_em`).
    nao_lidas: int = 0
    # 16/11/2026 (CCDA): desde quando a família espera resposta — falou por último e ninguém
    # respondeu depois (nem a IA, nem a equipe). None = não está esperando. Ver `_aguardando_desde`.
    aguardando_desde: datetime | None = None
    # 02/12/2026 — fixada no topo por QUEM está vendo (cada pessoa fixa as suas, como no WhatsApp).
    fixada: bool = False

    model_config = {"from_attributes": True}

    # Dados antigos podem ter NULL em campos str obrigatórios (ex.: csat_state) — sem isto
    # UMA conversa com csat_state NULL derruba a LISTA inteira com 500 (mascarado de CORS).
    @field_validator("csat_state", "external_id", "status", "priority", mode="before")
    @classmethod
    def _none_to_default(cls, v, info):
        if v is None:
            return {"csat_state": "none", "external_id": "", "status": "active", "priority": "none"}.get(
                info.field_name, ""
            )
        return v


class MessageOut(BaseModel):
    id: int
    role: str
    content: str | None = None
    model_used: str | None = None
    created_at: datetime
    attachments_json: list | None = None  # [{kind, url, mime}] — mídia da mensagem (R2)
    member_id: int | None = None  # Etapa 2: qual pessoa mandou (mensagem humana)
    # 21/10/2026 — reação: com chave do WhatsApp dá para reagir; reações {"nosso", "contato"}
    wa_message_id: str | None = None
    reacoes_json: dict | None = None
    # 21/10/2026 — edição: o balão mostra «Editada». Quem pode editar a tela decide
    # (mensagem própria, com chave, texto, até 15 min); a rota confere de novo.
    wa_from_me: bool | None = None
    editada_em: datetime | None = None
    # 13/11/2026 — tiques do número oficial: enviada · entregue · lida · falhou (+ o motivo em português)
    entrega: str | None = None
    entrega_erro: str | None = None
    # 09/12/2026 — responder citando: o balão que esta mensagem cita
    # {"wa_id", "texto", "message_id"?, "role"?, "member_id"?}
    citacao_json: dict | None = None
    # 09/12/2026 — apagada para todos (o texto fica para a equipe) e encaminhada pelo painel
    apagada_em: datetime | None = None
    apagada_por: dict | None = None
    encaminhada: bool | None = None
    # 18/12/2026 — a resposta da IA como saiu no canal: a tela desenha um balão por item (igual ao WhatsApp)
    # Solto de propósito: um item fora do padrão (carga manual, reconstrução) não derruba a conversa; a tela filtra
    baloes_json: list | None = None

    @field_validator("baloes_json", mode="before")
    @classmethod
    def _baloes_so_lista(cls, v):
        return v if isinstance(v, list) else None

    model_config = {"from_attributes": True}


async def _tenant_agent_ids(db: AsyncSession, tenant_id: int) -> list[int]:
    rows = (await db.execute(select(TaAgent.id).where(TaAgent.tenant_id == tenant_id))).all()
    return [r[0] for r in rows]


async def _rotulos_dos_numeros(
    db: AsyncSession, agent_ids: list[int]
) -> tuple[dict[int, tuple[str | None, str]], dict[int, int | None]]:
    """({conector: (telefone ou rótulo, modo)}, {conector: pessoa dona}) dos números do tenant.
    Um decrypt por conector, uma vez por listagem. Rótulo é luxo: com erro, a lista sai sem ele."""
    canal: dict[int, tuple[str | None, str]] = {}
    dono: dict[int, int | None] = {}
    try:
        for k in (await db.execute(select(TaConnector).where(TaConnector.agent_id.in_(agent_ids)))).scalars().all():
            try:
                cfg = json.loads(decrypt(k.config_json_enc))
            except Exception:  # noqa: BLE001
                cfg = {}
            rotulo = cfg.get("phone") or cfg.get("display_phone") or cfg.get("label") or f"#{k.id}"
            canal[k.id] = (str(rotulo), getattr(k, "modo", None) or "agente")
            dono[k.id] = getattr(k, "member_id", None)
    except Exception:  # noqa: BLE001
        return {}, {}
    return canal, dono


async def _condicoes_da_lista(
    db: AsyncSession,
    user: CurrentUser,
    agent_ids: list[int],
    *,
    scope: str | None,
    de: date | None,
    ate: date | None,
    responsavel: int | None,
) -> list:
    """O que toda leitura da lista respeita: a conta, quem enxerga o quê, o período, a pessoa e a aba.
    A lista, a busca e os números da lateral partem daqui, para nunca discordarem."""
    try:
        criada_de, criada_ate = filtro_conversas.janela_utc(de, ate)
    except ValueError as e:
        raise HTTPException(400, str(e)) from None
    # Etapa 2 do caminho A (09/09/2026): atendente só vê as conversas dos SEUS números e
    # as atribuídas a ela; dono/admin veem todas. O filtro é do servidor, não do cliente.
    cond = [TaConversation.agent_id.in_(agent_ids), await visao.filtro_para(db, user)]
    if criada_de is not None:
        cond.append(TaConversation.started_at >= criada_de)
    if criada_ate is not None:
        cond.append(TaConversation.started_at < criada_ate)
    # O filtro por pessoa só existe para quem vê a conta inteira. O atendente já está preso às
    # conversas dele pela linha acima; o parâmetro é ignorado em vez de virar outra porta.
    if responsavel is not None and visao.ve_tudo(user.role):
        cond.append(filtro_conversas.condicao_responsavel(responsavel, agent_ids))
    now = datetime.utcnow()
    if scope == "unassigned":
        cond.append(TaConversation.assigned_member_id.is_(None))
    elif scope == "mine" and user.member_id:
        cond.append(TaConversation.assigned_member_id == user.member_id)
    if scope == "snoozed":
        cond += [TaConversation.snoozed_until.isnot(None), TaConversation.snoozed_until > now]
    else:
        # esconde adiadas das demais visões até a hora chegar
        cond.append(or_(TaConversation.snoozed_until.is_(None), TaConversation.snoozed_until <= now))
    return cond


def _sem_acento(s: str | None) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


# Teto de conversas em que a busca procura o nome (as mais recentes de quem pergunta).
_BUSCA_MAX = 6000
_NOMES_POR_VEZ = 300  # o CRM responde até 300 números por pedido


async def _ids_da_busca(db: AsyncSession, user: CurrentUser, cond: list, termo: str) -> list[int]:
    """Busca por nome ou telefone em TODAS as conversas que a pessoa enxerga (25/11/2026). Antes a tela
    procurava só nas 200 carregadas. O nome que a tela mostra vem do CRM e da agenda do celular, que não
    ficam no banco do Agent: por isso compara aqui, com a mesma regra da linha."""
    linhas = (
        await db.execute(
            select(
                TaConversation.id,
                TaConversation.connector_id,
                TaConversation.external_id,
                TaConversation.contact_name,
                TaConversation.crm_opportunity_id,
            )
            .where(*cond)
            .order_by(TaConversation.last_message_at.desc().nulls_last(), TaConversation.id.desc())
            .limit(_BUSCA_MAX)
        )
    ).all()
    itens = [
        SimpleNamespace(
            id=r[0],
            connector_id=r[1],
            external_id=r[2] or "",
            contact_name=r[3],
            card=r[4],
            crm_nome=None,
            agenda_nome=None,
            telefone_oculto=None,
        )
        for r in linhas
    ]
    for k in range(0, len(itens), _NOMES_POR_VEZ):
        lote = itens[k : k + _NOMES_POR_VEZ]
        nomes = await nome_crm.nomes_do_crm(user.tenant_id, [o.external_id for o in lote])
        for o in lote:
            o.crm_nome = nomes.get(o.external_id)
    await _completar_com_agenda(db, user.tenant_id, itens)
    # 11/12/2026 (M7): «4265» é o número do CARD, e o telefone do card pode não ser o do WhatsApp — quem sabe é o CRM.
    cards = await nome_crm.cards_da_busca(user.tenant_id, termo, [o.card for o in itens])

    procura = _sem_acento(termo)
    digitos = re.sub(r"[^0-9]", "", termo)
    so_numero = len(digitos) >= 4 and not re.search(r"[A-Za-z]", termo)
    achadas: list[int] = []
    for o in itens:
        nome = _sem_acento(
            f"{o.crm_nome or ''} {o.agenda_nome or ''} {o.contact_name or ''} {o.telefone_oculto or ''} {o.external_id}"
        )
        if (procura and procura in nome) or (so_numero and _casa_telefone(digitos, o)) or (o.card in cards):
            achadas.append(o.id)
    return achadas


def _casa_telefone(digitos: str, o) -> bool:
    """O que a pessoa digitou está no telefone desta conversa? (11/12/2026, M7)

    O WhatsApp grava muito celular SEM o 9 (55 13 9164-9306) e quem procura digita COM o 9, como está no
    CRM: eram 48 conversas da M7 que a busca jurava não existir. Compara com as duas formas. E o telefone do
    código oculto é comparado à parte: colado no código, as pontas dos dois formavam números que não existem."""
    termos = {digitos, digitos.lstrip("0")} if len(digitos) >= 10 else {digitos}  # «013 99164-9306»
    for bruto in (o.external_id.split("@")[0], o.telefone_oculto or ""):
        fone = re.sub(r"[^0-9]", "", bruto)
        if fone and any(t in v for t in termos for v in _variantes_do_numero(fone)):
            return True
    return False


@router.get("/resumo", response_model=dict)
async def resumo_da_lista(
    scope: str | None = None,
    de: date | None = None,
    ate: date | None = None,
    responsavel: int | None = Query(None, ge=0),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Os números e os contadores da lateral (25/11/2026, CCDA), sobre TODAS as conversas que a pessoa
    enxerga. A tela contava só as 200 carregadas: número sem conversa recente sumia da lateral, e
    «Aguardando resposta» dizia 7 quando eram 194.

    Declarada ANTES de `/{conversation_id}`: senão «resumo» cairia na rota do id e daria 422."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    # 02/12/2026 — o relógio do SERVIDOR quando a tela carregou: o «marcar como lidas» só marca o que chegou até
    # aqui. Tomado ANTES das consultas: o que chegar durante elas fica não lido (erra para o lado seguro).
    agora = datetime.utcnow().isoformat()
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids:
        return {**filtro_conversas.agrupar_resumo([], {}, {}), "agora": agora}
    cond = await _condicoes_da_lista(db, user, agent_ids, scope=scope, de=de, ate=ate, responsavel=responsavel)
    m = (
        select(
            TaMessageLog.conversation_id.label("cid"),
            func.max(case((TaMessageLog.role == "user", TaMessageLog.created_at))).label("dele"),
            func.max(case((TaMessageLog.role.in_(PAPEIS_QUE_RESPONDEM), TaMessageLog.created_at))).label("nossa"),
        )
        .where(TaMessageLog.conversation_id.in_(select(TaConversation.id).where(*cond)))
        .group_by(TaMessageLog.conversation_id)
        .subquery()
    )
    linhas = (
        await db.execute(
            select(
                TaConversation.agent_id,
                TaConversation.connector_id,
                TaConversation.connector_kind,
                TaConversation.team_id,
                TaConversation.tags,
                TaConversation.status,
                TaConversation.assigned_member_id,
                TaConversation.visto_equipe_em,
                m.c.dele,
                m.c.nossa,
            )
            .outerjoin(m, m.c.cid == TaConversation.id)
            .where(*cond)
        )
    ).all()
    canal_por_conector, _ = await _rotulos_dos_numeros(db, agent_ids)
    nomes = (await db.execute(select(TaAgent.id, TaAgent.nome).where(TaAgent.id.in_(agent_ids)))).all()
    return {**filtro_conversas.agrupar_resumo(linhas, canal_por_conector, dict(tuple(n) for n in nomes)), "agora": agora}


async def _condicoes_do_filtro(
    db: AsyncSession,
    user: CurrentUser,
    agent_ids: list[int],
    canal_por_conector: dict,
    *,
    scope: str | None,
    de: date | None,
    ate: date | None,
    responsavel: int | None,
    agent_id: int | None,
    status: str | None,
    numero: str | None,
    canal: str | None,
    agente: str | None,
    time_id: int | None,
    fila: str | None,
    leitura: str | None,
    contato: str | None,
    tag: str | None,
    view: str | None,
    busca: str | None,
) -> list | None:
    """Tudo que escolhe QUAIS conversas a lista mostra — sem a página e sem o pino. A lista e o «Marcar todas
    como lidas» partem daqui (02/12/2026), para a ação valer exatamente para o que a tela está mostrando.
    None = não há conversa nenhuma (pasta de menções de quem não é membro da equipe)."""
    cond = await _condicoes_da_lista(db, user, agent_ids, scope=scope, de=de, ate=ate, responsavel=responsavel)
    if agent_id is not None:
        if agent_id not in agent_ids:
            raise HTTPException(403, "Agente de outro tenant")
        cond.append(TaConversation.agent_id == agent_id)
    if status:
        cond.append(TaConversation.status == status)
    if numero:
        # o mesmo rótulo que a linha mostra; um número pode ter mais de um cadastro
        ids = [k for k, (rotulo, _modo) in canal_por_conector.items() if rotulo == numero]
        cond.append(TaConversation.connector_id.in_(ids))
    if canal == "outro":
        cond.append(or_(TaConversation.connector_kind.is_(None), TaConversation.connector_kind == ""))
    elif canal:
        cond.append(TaConversation.connector_kind == canal)
    if agente:
        cond.append(
            TaConversation.agent_id.in_(select(TaAgent.id).where(TaAgent.id.in_(agent_ids), TaAgent.nome == agente))
        )
    if time_id is not None:
        cond.append(TaConversation.team_id == time_id)
    if fila:
        cond.append(filtro_conversas.condicao_fila(fila))
    if leitura and leitura != fila:
        cond.append(filtro_conversas.condicao_fila(leitura))
    if contato:
        cond.append(TaConversation.external_id == contato)
    # 12/11/2026 — etiqueta escolhida na lateral: o filtro é do SERVIDOR. Antes a tela filtrava só
    # as 200 conversas carregadas, e a conversa mais antiga com a etiqueta não aparecia.
    if tag and tag.strip():
        cond.append(
            text("ta_conversation.tags @> CAST(:tag_json AS jsonb)").bindparams(
                tag_json=json.dumps([tag.strip().lower()])
            )
        )

    # Folders Chatwoot — Menções: conversas em que fui marcado numa nota interna
    # (TaNotification category="mention"). Participantes: atribuídas a mim OU marcado.
    if view in ("mentions", "participating"):
        if not user.member_id:
            return None
        from models import TaNotification

        marcado = select(TaNotification.conversation_id).where(
            TaNotification.target_member_id == user.member_id,
            TaNotification.conversation_id.isnot(None),
        )
        if view == "mentions":
            marcado = marcado.where(TaNotification.category == "mention")
            cond.append(TaConversation.id.in_(marcado))
        else:  # participating
            cond.append(
                or_(
                    TaConversation.assigned_member_id == user.member_id,
                    TaConversation.id.in_(marcado),
                )
            )
    if busca and len(busca.strip()) >= 2:
        cond.append(TaConversation.id.in_(await _ids_da_busca(db, user, cond, busca.strip())))
    return cond


@router.get("", response_model=list[ConversationOut])
async def list_conversations(
    agent_id: int | None = None,
    status: str | None = None,
    tag: str | None = None,
    scope: str | None = None,  # "mine" | "unassigned" | None (todas)
    view: str | None = None,  # "mentions" | "participating" (folders Chatwoot)
    # 09/11/2026 (M7): dia em que a conversa foi CRIADA, no fuso do Brasil (AAAA-MM-DD)…
    de: date | None = None,
    ate: date | None = None,
    # …e quem responde por ela (id da pessoa; 0 = sem responsável). Só vale para quem vê tudo.
    responsavel: int | None = Query(None, ge=0),
    # 25/11/2026 (CCDA): os filtros da lateral são do SERVIDOR. A tela filtrava só as 200 carregadas.
    numero: str | None = Query(None, max_length=80),
    canal: str | None = Query(None, max_length=32),
    agente: str | None = Query(None, max_length=160),
    time_id: int | None = Query(None, alias="time"),
    fila: Literal["nao_lidas", "lidas", "aguardando", "nao_atendidas"] | None = None,
    # 02/12/2026 — os botões de cima da lista (Tudo · Não lidas · Lidas · Aguardando), como no WhatsApp. Somam
    # com a lateral: o número escolhido + «Não lidas» mostra exatamente as que a bolinha do número conta.
    leitura: Literal["nao_lidas", "lidas", "aguardando"] | None = None,
    contato: str | None = Query(None, max_length=255),
    busca: str | None = Query(None, max_length=80),
    # página seguinte: a última conversa já mostrada
    antes_de: datetime | None = None,
    antes_id: int | None = None,
    limit: int = Query(100, ge=1, le=300),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids:
        return []

    # Rótulo do número por conector (telefone ou label), para a linha e para o filtro por número.
    canal_por_conector, dono_por_conector = await _rotulos_dos_numeros(db, agent_ids)
    cond = await _condicoes_do_filtro(
        db, user, agent_ids, canal_por_conector,
        scope=scope, de=de, ate=ate, responsavel=responsavel, agent_id=agent_id, status=status, numero=numero,
        canal=canal, agente=agente, time_id=time_id, fila=fila, leitura=leitura, contato=contato, tag=tag,
        view=view, busca=busca,
    )  # fmt: skip
    if cond is None:
        return []
    # 02/12/2026 — as fixadas desta pessoa: no topo da PRIMEIRA página, se cabem no filtro (em «Não lidas», só
    # se não lidas), e fora de todas as páginas, para nunca aparecerem duas vezes. A página normal encolhe na
    # mesma conta, então «tem mais» (página cheia) continua dizendo a verdade.
    # As «outras conversas do contato» (`contato=`) são histórico, não a caixa: ali o pino não muda a ordem.
    fixadas_ids = [] if contato else await conversa_fixada.ids_fixados(db, user)
    fixadas: list = []
    if fixadas_ids:
        if antes_id is None:
            fixadas = list(
                (
                    await db.execute(
                        select(TaConversation)
                        .where(*cond, TaConversation.id.in_(fixadas_ids))
                        .order_by(TaConversation.last_message_at.desc().nulls_last(), TaConversation.id.desc())
                    )
                ).scalars().all()
            )[:limit]
        cond.append(TaConversation.id.not_in(fixadas_ids))
    pagina = filtro_conversas.condicao_pagina(antes_de, antes_id)
    if pagina is not None:
        cond.append(pagina)

    resto = limit - len(fixadas)  # a resposta nunca passa do `limit`
    stmt = (
        select(TaConversation)
        .where(*cond)
        .order_by(TaConversation.last_message_at.desc().nulls_last(), TaConversation.id.desc())
        .limit(resto)
    )

    convs = fixadas + (list((await db.execute(stmt)).scalars().all()) if resto > 0 else [])
    convs = await visao.conferir_saida(db, user, convs, "lista de conversas")

    # Nome do agente por conversa — pra UI separar DevSecOps / Tier Empresas / etc.
    from models import TaAgent as _TaAgent

    _ag_rows = (
        await db.execute(select(_TaAgent.id, _TaAgent.nome).where(_TaAgent.id.in_(agent_ids)))
    ).all()
    agent_names = {aid: nome for aid, nome in _ag_rows}

    nao_lidas = await _nao_lidas(db, [c.id for c in convs])
    aguardando = await _aguardando_desde(db, [c.id for c in convs])
    fixadas_set = set(fixadas_ids)

    out: list[ConversationOut] = []
    for c in convs:
        ctags = c.tags or []
        if tag and tag not in ctags:
            continue
        # preview da última mensagem com texto
        last = (
            await db.execute(
                select(TaMessageLog.content)
                .where(TaMessageLog.conversation_id == c.id, TaMessageLog.content.isnot(None))
                .order_by(TaMessageLog.id.desc())
                .limit(1)
            )
        ).first()
        preview = (last[0][:120] if last and last[0] else None)
        resp_id, resp_origem = filtro_conversas.responsavel_da_conversa(
            c.assigned_member_id, dono_por_conector.get(getattr(c, "connector_id", None) or -1)
        )
        out.append(
            ConversationOut(
                id=c.id,
                agent_id=c.agent_id,
                agent_nome=agent_names.get(c.agent_id),
                connector_kind=c.connector_kind,
                external_id=c.external_id,
                contact_name=c.contact_name,
                status=c.status,
                msg_count=c.msg_count,
                last_message_at=c.last_message_at,
                last_preview=preview,
                tags=ctags,
                assigned_to=c.assigned_to,
                assigned_member_id=c.assigned_member_id,
                csat_state=c.csat_state,
                csat_score=c.csat_score,
                snoozed_until=c.snoozed_until,
                priority=c.priority,
                team_id=c.team_id,
                crm_opportunity_id=c.crm_opportunity_id,
                connector_id=getattr(c, "connector_id", None),
                canal_rotulo=(canal_por_conector.get(getattr(c, "connector_id", None) or -1) or (None, None))[0],
                canal_modo=(canal_por_conector.get(getattr(c, "connector_id", None) or -1) or (None, None))[1],
                started_at=c.started_at,
                responsavel_member_id=resp_id,
                responsavel_origem=resp_origem,
                nao_lidas=nao_lidas.get(c.id, 0),
                aguardando_desde=aguardando.get(c.id),
                fixada=c.id in fixadas_set,
            )
        )
    nomes = await nome_crm.nomes_do_crm(user.tenant_id, [o.external_id for o in out])
    for o in out:
        o.crm_nome = nomes.get(o.external_id)
    await _completar_com_agenda(db, user.tenant_id, out)
    return out


async def _nao_lidas(db: AsyncSession, ids: list[int]) -> dict[int, int]:
    """Quantas mensagens do CONTATO chegaram depois que a equipe viu a conversa (13/11/2026, CCDA).
    Uma consulta para a página inteira. Nunca derruba a lista: sem a coluna, tudo zero."""
    if not ids:
        return {}
    try:
        rows = (
            await db.execute(
                select(TaMessageLog.conversation_id, func.count())
                .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
                .where(
                    TaMessageLog.conversation_id.in_(ids),
                    TaMessageLog.role == "user",
                    or_(
                        TaConversation.visto_equipe_em.is_(None),
                        TaMessageLog.created_at > TaConversation.visto_equipe_em,
                    ),
                )
                .group_by(TaMessageLog.conversation_id)
            )
        ).all()
        return {int(cid): int(n) for cid, n in rows}
    except Exception:  # noqa: BLE001
        logger.warning("contagem de não lidas falhou", exc_info=True)
        await db.rollback()
        return {}


# A régua mora em `filtro_conversas`: a fila «Aguardando resposta» e o campo da linha são a mesma.
PAPEIS_QUE_RESPONDEM = filtro_conversas.PAPEIS_QUE_RESPONDEM

_SQL_AGUARDANDO = text(
    "WITH nosso AS ("
    "  SELECT conversation_id, MAX(created_at) AS em FROM ta_message_log"
    "   WHERE conversation_id = ANY(:ids) AND role = ANY(:papeis) GROUP BY conversation_id"
    ") "
    "SELECT l.conversation_id, MIN(l.created_at) FROM ta_message_log l"
    "  LEFT JOIN nosso n ON n.conversation_id = l.conversation_id"
    " WHERE l.conversation_id = ANY(:ids) AND l.role = 'user' AND (n.em IS NULL OR l.created_at > n.em)"
    " GROUP BY l.conversation_id"
)


async def _aguardando_desde(db: AsyncSession, ids: list[int]) -> dict[int, datetime]:
    """Desde quando a família espera resposta (16/11/2026, CCDA): a PRIMEIRA mensagem dela depois da
    nossa última resposta. É o `waiting_since` do Chatwoot, de onde o CCDA veio — lá, resposta do
    robô também tira a conversa da espera, e nota interna não tira. Uma consulta para a página
    inteira; nunca derruba a lista: com erro, ninguém aparece esperando."""
    if not ids:
        return {}
    try:
        rows = (
            await db.execute(_SQL_AGUARDANDO, {"ids": list(ids), "papeis": list(PAPEIS_QUE_RESPONDEM)})
        ).all()
        return {int(cid): desde for cid, desde in rows if desde}
    except Exception:  # noqa: BLE001
        logger.warning("contagem de «aguardando resposta» falhou", exc_info=True)
        await db.rollback()
        return {}


@router.post("/{conversation_id}/visto", response_model=dict)
async def marcar_visto(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A equipe viu a conversa (abriu, ou está com ela aberta na tela): zera as «não lidas»."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conv.visto_equipe_em = datetime.utcnow()
    await db.commit()
    return {"ok": True, "visto_equipe_em": conv.visto_equipe_em.isoformat()}


class MarcarLidasIn(BaseModel):
    # as escolhidas na lista (modo «Selecionar conversas»); sem `ids`, TODAS as não lidas do filtro da tela
    ids: list[int] | None = Field(default=None, max_length=500)
    # o `agora` do /resumo da última carga da tela (relógio do servidor, UTC). O que o contato mandou DEPOIS disso
    # ninguém viu e continua não lido (revisão 02/12/2026). Sem ele, vale o instante do pedido.
    vistas_ate: datetime | None = None


@router.post("/marcar-lidas", response_model=dict)
async def marcar_lidas(
    body: MarcarLidasIn,
    # os mesmos filtros da lista (sem página): «Marcar todas como lidas» vale para o que a tela está mostrando
    agent_id: int | None = None,
    status: str | None = None,
    tag: str | None = None,
    scope: str | None = None,
    view: str | None = None,
    de: date | None = None,
    ate: date | None = None,
    responsavel: int | None = Query(None, ge=0),
    numero: str | None = Query(None, max_length=80),
    canal: str | None = Query(None, max_length=32),
    agente: str | None = Query(None, max_length=160),
    time_id: int | None = Query(None, alias="time"),
    fila: Literal["nao_lidas", "lidas", "aguardando", "nao_atendidas"] | None = None,
    leitura: Literal["nao_lidas", "lidas", "aguardando"] | None = None,
    busca: str | None = Query(None, max_length=80),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """«Marcar como lida» de várias de uma vez, como no WhatsApp (02/12/2026, o Augusto): as escolhidas, ou todas as
    não lidas do filtro da tela. É o mesmo «visto» da EQUIPE do `/visto` — vale para todos que enxergam a conversa.
    Só toca o que a pessoa enxerga (a régua da lista) e só o que está de fato não lido."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids or (body.ids is not None and not body.ids):
        return {"ok": True, "marcadas": 0, "ids": []}
    if body.ids is not None:
        cond = [
            TaConversation.id.in_(body.ids),
            TaConversation.agent_id.in_(agent_ids),
            await visao.filtro_para(db, user),
        ]
    else:
        canal_por_conector, _ = await _rotulos_dos_numeros(db, agent_ids)
        cond = await _condicoes_do_filtro(
            db, user, agent_ids, canal_por_conector,
            scope=scope, de=de, ate=ate, responsavel=responsavel, agent_id=agent_id, status=status, numero=numero,
            canal=canal, agente=agente, time_id=time_id, fila=fila, leitura=leitura, contato=None, tag=tag,
            view=view, busca=busca,
        )  # fmt: skip
        if cond is None:
            return {"ok": True, "marcadas": 0, "ids": []}
        # a lista ainda filtra a etiqueta EXATA em Python depois do SQL (que compara em minúsculas): a mesma régua
        # aqui, senão «VIP» ou « » marcariam o que a lista não mostra (revisão 02/12/2026)
        if tag:
            cond.append(
                text("ta_conversation.tags @> CAST(:tag_exata AS jsonb)").bindparams(tag_exata=json.dumps([tag]))
            )
    agora = datetime.utcnow()
    corte = body.vistas_ate
    if corte is not None and corte.tzinfo is not None:
        corte = corte.astimezone(UTC).replace(tzinfo=None)
    corte = min(corte or agora, agora)
    cond.append(filtro_conversas.condicao_fila("nao_lidas"))
    # o visto só ANDA: quem já foi vista depois do corte (alguém abriu agora há pouco) fica como está
    cond.append(or_(TaConversation.visto_equipe_em.is_(None), TaConversation.visto_equipe_em < corte))
    m = aliased(TaMessageLog)
    depois = exists().where(m.conversation_id == TaConversation.id, m.role == "user", m.created_at > corte)
    linhas = (await db.execute(select(TaConversation.id, depois.label("depois")).where(*cond))).all()
    todas = [int(i) for i, _ in linhas]
    # lidas de VERDADE: nada do contato depois do corte. As outras andam até o corte (o que a tela mostrou vira
    # lido) e seguem não lidas pelo que chegou depois — não entram na conta nem somem da tela.
    lidas = [int(i) for i, d in linhas if not d]
    for k in range(0, len(todas), _LOTE_DO_UPDATE):
        await db.execute(
            sa_update(TaConversation)
            .where(
                TaConversation.id.in_(todas[k : k + _LOTE_DO_UPDATE]),
                or_(TaConversation.visto_equipe_em.is_(None), TaConversation.visto_equipe_em < corte),
            )
            .values(visto_equipe_em=corte)
            .execution_options(synchronize_session=False)
        )
    if todas:
        await db.commit()
    return {"ok": True, "marcadas": len(lidas), "ids": lidas}


# `id IN (…)` em pedaços: o asyncpg recusa mais de 32.767 parâmetros num comando (revisão 02/12/2026)
_LOTE_DO_UPDATE = 5000


@router.post("/{conversation_id}/nao-lida", response_model=dict)
async def marcar_nao_lida(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """«Marcar como não lida», como no WhatsApp (02/12/2026). A leitura é da EQUIPE — uma marca por conversa —,
    então vale para todos que enxergam a conversa. A última mensagem do contato volta a contar como não lida;
    conversa que já está não lida fica como está (não encolhe a contagem de quem ainda não leu)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    ultima = (
        await db.execute(
            select(func.max(TaMessageLog.created_at)).where(
                TaMessageLog.conversation_id == conv.id, TaMessageLog.role == "user"
            )
        )
    ).scalar()
    if ultima is None:
        raise HTTPException(
            409, "Esta conversa ainda não tem mensagem do contato, então não há o que marcar como não lida."
        )
    if conv.visto_equipe_em is not None and conv.visto_equipe_em >= ultima:
        conv.visto_equipe_em = ultima - timedelta(microseconds=1)
        await db.commit()
    n = (await _nao_lidas(db, [conv.id])).get(conv.id, 0)
    return {"ok": True, "nao_lidas": n}


@router.post("/{conversation_id}/fixar", response_model=dict)
async def fixar_conversa(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fixa a conversa no topo da lista DESTA pessoa (02/12/2026), até `conversa_fixada.MAX_FIXADAS`."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    visiveis = [TaConversation.agent_id.in_(agent_ids), await visao.filtro_para(db, user)]
    try:
        await conversa_fixada.fixar(db, user, conv.id, visiveis)
    except conversa_fixada.LimiteDeFixadas:
        raise HTTPException(
            409,
            f"Você já fixou {conversa_fixada.MAX_FIXADAS} conversas. "
            "O que fazer: desafixe uma delas para fixar esta.",
        ) from None
    except IntegrityError:
        # dois cliques ao mesmo tempo: o outro já fixou
        await db.rollback()
    return {"ok": True, "fixada": True}


@router.delete("/{conversation_id}/fixar", response_model=dict)
async def desafixar_conversa(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Tira o pino desta pessoa. Não confere a conversa: só apaga o que é dela (e serve para conversa que ela
    deixou de enxergar)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    await conversa_fixada.desafixar(db, user, conversation_id)
    return {"ok": True, "fixada": False}


async def _completar_com_agenda(db: AsyncSession, tenant_id: int | None, outs: list[ConversationOut]) -> None:
    """Nome da agenda do celular onde o CRM não deu nome, e o telefone do código oculto (09/11/2026).

    Com o telefone de um `@lid` em mãos, pergunta de novo ao CRM: o cliente que esconde o número
    passa a aparecer com o nome do CRM, como os outros. Nunca derruba a tela."""
    try:
        alvo = [o for o in outs if not o.crm_nome or "@lid" in (o.external_id or "")]
        if not alvo:
            return
        agenda = await nome_agenda.agenda_das_conversas(db, [(o.connector_id, o.external_id) for o in alvo])
        lids: dict[str, str] = {}
        for o in alvo:
            a = agenda.get(o.external_id) or {}
            o.agenda_nome = a.get("nome")
            if "@lid" in (o.external_id or "") and a.get("telefone"):
                o.telefone_oculto = a["telefone"]
                if not o.crm_nome:
                    lids[o.external_id] = a["telefone"]
        if lids:
            pelo_telefone = await nome_crm.nomes_do_crm(tenant_id, list(set(lids.values())))
            for o in alvo:
                if not o.crm_nome and o.external_id in lids:
                    o.crm_nome = pelo_telefone.get(lids[o.external_id])
    except Exception:  # noqa: BLE001 — nome é luxo
        logger.warning("agenda do celular falhou na lista de conversas", exc_info=True)


@router.get("/crm/funis")
async def crm_funis(user: CurrentUser = Depends(get_current_user)):
    """Funis do CRM do ERP, pro atendente escolher onde o card vai cair.

    ⚠️ Declarada ANTES de `/{conversation_id}`: o FastAPI casa as rotas na ordem
    em que foram definidas, e "crm" bateria primeiro no parâmetro int, devolvendo
    422 em vez de cair aqui.

    O secret de federação mora só no backend — por isso este proxy existe em vez
    de o browser falar direto com o ERP.
    """
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")

    from services import erp_crm_client

    if not erp_crm_client.integracao_ativa():
        return {"funis": []}  # sem integração: a UI esconde o seletor

    try:
        return {"funis": await erp_crm_client.listar_funis(agent_tenant_id=user.tenant_id)}
    except erp_crm_client.ErpCrmError:
        # Lista indisponível não pode travar o envio: sem opções, a UI manda sem
        # escolha e o ERP usa o funil padrão, que é o comportamento de antes.
        return {"funis": []}


def _variantes_do_numero(digitos: str) -> list[str]:
    """O número como o WhatsApp pode ter gravado: com e sem o 9 do celular (55 + DDD +
    9 + 8). O ERP guarda «(11) 94082-8393»; conversa antiga pode estar sem o 9."""
    from services.historico_contato import variantes_do_numero

    return variantes_do_numero(digitos)


@router.get("/por-telefone", response_model=dict)
async def conversa_por_telefone(
    telefone: str = Query(..., min_length=8, max_length=40),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """A conversa mais recente com este número, entre as que ESTA pessoa enxerga
    (15/10/2026, M7-257 — o WhatsApp do contato no CRM abre aqui dentro).

    Mesma régua da lista (`visao.filtro_para`): quem não vê a conversa recebe 404,
    não a conversa. Declarada ANTES de `/{conversation_id}` — senão «por-telefone»
    cairia na rota do id e daria 422."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    digitos = re.sub(r"\D", "", telefone)
    if len(digitos) < 10:
        raise HTTPException(422, "Telefone inválido")
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids:
        raise HTTPException(404, "Ainda não há conversa com este número.")
    variantes = _variantes_do_numero(digitos)
    casa = or_(
        *[TaConversation.external_id == v for v in variantes],
        *[TaConversation.external_id.like(f"{v}@%") for v in variantes],
    )
    stmt = (
        select(TaConversation.id)
        .where(TaConversation.agent_id.in_(agent_ids), casa, await visao.filtro_para(db, user))
        .order_by(TaConversation.last_message_at.desc().nulls_last(), TaConversation.id.desc())
        .limit(1)
    )
    cid = (await db.execute(stmt)).scalar()
    if not cid:
        raise HTTPException(404, "Ainda não há conversa com este número.")
    return {"id": int(cid)}


@router.get("/nome-do-contato", response_model=dict)
async def nome_do_contato(
    telefone: str = Query(..., min_length=8, max_length=40),
    user: CurrentUser = Depends(get_current_user),
):
    """O nome do contato no CRM para um número sem conversa ainda (09/11/2026, M7) — a tela de
    conversa nova, aberta pelo número do card, mostrava só o número. Declarada antes de
    `/{conversation_id}`, como a `/por-telefone`."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    return {"nome": await nome_crm.nome_do_crm_por_telefone(user.tenant_id, telefone)}


class IniciarConversaIn(BaseModel):
    telefone: str
    connector_id: int
    content: str


@router.post("/iniciar", response_model=dict)
async def iniciar_conversa(
    body: IniciarConversaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Começa a conversa com um número que ainda não falou com a escola (21/10/2026) —
    como o WhatsApp faz ao abrir pelo link: a primeira mensagem cria a conversa.

    Uma pessoa, uma conversa por vez (não é disparo). Só WhatsApp por QR: na API
    oficial a Meta só deixa iniciar com modelo aprovado. Atendente só pelos números
    DELE. O WhatsApp confirma o número antes (e devolve o endereço com ou sem o 9).
    """
    from services import agent_runtime
    from services.proactive import marcar_eco_do_envio

    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(422, "Escreva a mensagem")
    digitos = re.sub(r"\D", "", body.telefone or "")
    if len(digitos) < 10:
        raise HTTPException(422, "Telefone inválido")
    if not digitos.startswith("55") and len(digitos) in (10, 11):
        digitos = "55" + digitos

    conn = await db.get(TaConnector, body.connector_id)
    agente = await db.get(TaAgent, conn.agent_id) if conn else None
    if not conn or not agente or agente.tenant_id != user.tenant_id:
        raise HTTPException(404, "Número não encontrado")
    if conn.kind == "whatsapp_cloud":
        raise HTTPException(422, "Na API oficial, a Meta só deixa iniciar conversa com modelo aprovado")
    if conn.kind != "whatsapp" or not conn.enabled:
        raise HTTPException(422, "Iniciar conversa só existe no WhatsApp conectado por QR")
    if not visao.ve_tudo(user.role) and conn.id not in await visao.conectores_do_membro(
        db, user.tenant_id, user.member_id
    ):
        raise HTTPException(403, "Este número não é seu — escolha um dos seus")

    cfg = json.loads(decrypt(conn.config_json_enc))
    conferencia = await engine_client.on_whatsapp(cfg.get("instance_id", ""), cfg.get("api_key", ""), digitos)
    if conferencia and conferencia.get("checked") and not conferencia.get("exists"):
        raise HTTPException(422, "Este número não tem WhatsApp")
    chat = (conferencia or {}).get("jid") or f"{digitos}@s.whatsapp.net"

    out_content = _assina(conn, user, content)
    enviado_em = datetime.utcnow()
    try:
        resultado = await registry.get("whatsapp").send(
            ConnectorConfig(data=cfg), OutboundMessage(external_chat_id=chat, content=out_content)
        )
    except Exception as e:
        logger.exception("iniciar conversa falhou connector=%s", conn.id)
        raise HTTPException(502, f"Falha ao enviar: {e}") from e
    await marcar_eco_do_envio(db, conn, resultado)

    registro = (getattr(conn, "modo", None) or "agente") == "registro"
    # G1 (juiz 31/10): iniciar() SEMPRE escopa ao número de quem envia. Sem isto, em modo 'agente'
    # a busca por (agente, contato) achava a conversa do cliente em OUTRO número e a capturava para
    # quem iniciou (o _atribuir a reatribuía). O atendente só envia pelo próprio número (checado
    # acima), então escopar por ele nunca cruza. O caminho autônomo do agente (webhook) não passa aqui.
    conv = await agent_runtime.ensure_conversation(
        db, agent_id=conn.agent_id, connector_kind="whatsapp", external_id=chat,
        connector_id=conn.id, por_numero=True,
    )
    msg = await _gravar_resposta(
        db, conv, user, registro=registro, content=content,
        enviado={content, out_content}, enviado_em=enviado_em,
    )
    await _guardar_chave_do_envio(db, msg, conv, conn, resultado)
    _agendar_capinha(msg.id, content)
    return {"id": conv.id}


@router.get("/{conversation_id}", response_model=dict)
async def conversation_detail(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")

    conv = await _get_owned_conversation(db, conversation_id, user)
    from services import acesso_conversa

    await acesso_conversa.registrar(
        db, tenant_id=user.tenant_id, conversation_ids=[conv.id], member_id=user.member_id, papel=user.role, via="tela"
    )

    msgs = (
        await db.execute(
            select(TaMessageLog)
            .where(TaMessageLog.conversation_id == conversation_id)
            .order_by(TaMessageLog.id.asc())
            .limit(500)
        )
    ).scalars().all()

    saida = ConversationOut(
            id=conv.id,
            agent_id=conv.agent_id,
            connector_id=getattr(conv, "connector_id", None),
            connector_kind=conv.connector_kind,
            external_id=conv.external_id,
            contact_name=conv.contact_name,
            status=conv.status,
            msg_count=conv.msg_count,
            last_message_at=conv.last_message_at,
            tags=conv.tags or [],
            assigned_to=conv.assigned_to,
            assigned_member_id=conv.assigned_member_id,
            csat_state=conv.csat_state,
            csat_score=conv.csat_score,
            snoozed_until=conv.snoozed_until,
            priority=conv.priority,
            team_id=conv.team_id,
            crm_opportunity_id=conv.crm_opportunity_id,
            crm_nome=(await nome_crm.nomes_do_crm(user.tenant_id, [conv.external_id])).get(conv.external_id),
        )
    await _completar_com_agenda(db, user.tenant_id, [saida])
    entregas: dict[int, dict] = {}
    try:
        from services import entrega_whatsapp

        entregas = await entrega_whatsapp.da_conversa(db, conv, msgs)
    except Exception:  # noqa: BLE001 — tique é luxo: a conversa abre sem ele
        logger.warning("tiques de entrega falharam conv=%s", conv.id, exc_info=True)
        await db.rollback()
    mensagens = [{**MessageOut.model_validate(m).model_dump(), **entregas.get(m.id, {})} for m in msgs]
    # 14/11/2026 — ligações do WhatsApp oficial entram na linha do tempo (montadas na leitura, nunca
    # gravadas como mensagem: a IA, o follow-up e as métricas leem ta_message_log).
    try:
        from services import ligacoes

        extra = [MessageOut(**x).model_dump() for x in await ligacoes.linhas_da_conversa(db, conv.id)]
        if extra:
            mensagens = sorted(mensagens + extra, key=lambda x: x["created_at"])
    except Exception:  # noqa: BLE001 — a conversa abre sem as ligações
        logger.warning("ligações da conversa falharam conv=%s", conv.id, exc_info=True)
        await db.rollback()
    return {"conversation": saida.model_dump(), "messages": mensagens}


class EnviarCrmResponse(BaseModel):
    ok: bool
    oportunidade_id: int | None = None
    ja_existia: bool = False


class EnviarCrmRequest(BaseModel):
    """Destino escolhido pelo atendente. Vazio = funil padrão da conta (como era)."""

    estagio_id: int | None = None


@router.post("/{conversation_id}/enviar-crm", response_model=EnviarCrmResponse)
async def enviar_para_crm(
    conversation_id: int,
    body: EnviarCrmRequest | None = None,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria (ou reusa) uma oportunidade no CRM do Tier Empresas a partir desta conversa.

    Server-to-server: o backend do Agent chama o ERP com o shared secret de
    federação (o token SSO do inbox é do próprio Agent e não vale no ERP).
    Idempotente por conversa — o ERP deduplica por conversa_externa_id, então
    clicar 2x (ou botão + auto-qualificação) resulta numa oportunidade só.
    """
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")

    conv = await _get_owned_conversation(db, conversation_id, user)

    from services import erp_crm_client

    if not erp_crm_client.integracao_ativa():
        raise HTTPException(503, "Integração com o CRM (Tier Empresas) não está configurada.")

    # Resumo = última mensagem com texto (preview pro card do CRM).
    last = (
        await db.execute(
            select(TaMessageLog.content)
            .where(TaMessageLog.conversation_id == conversation_id, TaMessageLog.content.isnot(None))
            .order_by(TaMessageLog.id.desc())
            .limit(1)
        )
    ).first()
    resumo = last[0][:300] if last and last[0] else None

    try:
        res = await erp_crm_client.enviar_conversa_para_crm(
            agent_tenant_id=user.tenant_id,
            conversa_externa_id=str(conv.id),
            contato_nome=conv.contact_name,
            telefone=conv.external_id,  # o ERP normaliza (tira @s.whatsapp.net / máscara)
            canal=conv.connector_kind,
            resumo=resumo,
            estagio_id=(body.estagio_id if body else None),
        )
    except erp_crm_client.ErpCrmError as e:
        raise HTTPException(502, str(e)) from e

    op_id = res.get("oportunidade_id")
    if op_id:
        conv.crm_opportunity_id = op_id
        await db.commit()
    return EnviarCrmResponse(ok=True, oportunidade_id=op_id, ja_existia=bool(res.get("ja_existia")))


@router.get("/{conversation_id}/debug/{message_id}", response_model=dict)
async def message_debug(
    conversation_id: int,
    message_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Debug: o prompt EXATO + memory + RAG enviados ao LLM nesta mensagem do assistant.
    Útil pra diagnosticar persona/comportamento sem query crua no banco. Escopado por tenant."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    await _get_owned_conversation(db, conversation_id, user)  # só a posse/visão; a mensagem é lida abaixo
    from services import acesso_conversa

    await acesso_conversa.registrar(
        db, tenant_id=user.tenant_id, conversation_ids=[conversation_id], member_id=user.member_id, papel=user.role,
        via="depuracao",
    )
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conversation_id:
        raise HTTPException(404, "Mensagem não encontrada")
    return {
        "message_id": msg.id,
        "role": msg.role,
        "model_used": msg.model_used,
        "tokens_in": msg.tokens_in,
        "tokens_out": msg.tokens_out,
        "system_prompt_sent": msg.system_prompt_sent,
        "memory_block": msg.memory_block,
        "rag_block": msg.rag_block,
        "tool_calls_json": msg.tool_calls_json,
        "brakes_fired": msg.brakes_fired,
    }


class TagsIn(BaseModel):
    tags: list[str]


@router.put("/{conversation_id}/tags", response_model=dict)
async def set_tags(
    conversation_id: int,
    body: TagsIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Define as etiquetas da conversa (substitui a lista).

    12/11/2026: com a lista de etiquetas da conta criada, só entra etiqueta da lista (a que a
    conversa já tinha passa). Conta sem lista segue com texto livre. Ver `services/etiquetas.py`."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    from routes.etiquetas import nomes_da_conta
    from services import etiquetas as reg

    final, fora = reg.validar_tags(body.tags, await nomes_da_conta(db, user.tenant_id), conv.tags or [])
    if fora:
        raise HTTPException(
            422,
            f"A etiqueta «{fora[0]}» não está na lista da conta. Quem é administrador cria em Configurações › Etiquetas.",
        )
    conv.tags = final
    await db.commit()
    return {"conversation_id": conv.id, "tags": conv.tags}


async def _get_owned_conversation(
    db: AsyncSession, conversation_id: int, user: CurrentUser
) -> TaConversation:
    """A conversa é do tenant E esta pessoa a enxerga (mesma régua da lista).
    Todo detalhe/ação passa por aqui — não existe atalho por id."""
    conv = await db.get(TaConversation, conversation_id)
    if not conv:
        raise HTTPException(404, "Conversa não encontrada")
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if conv.agent_id not in agent_ids:
        raise HTTPException(403, "Conversa de outro tenant")
    if not await visao.pode_ver_conversa(db, user, conv):
        raise HTTPException(403, "Esta conversa é de outro número/atendente")
    return conv


async def _send_via_channel(db: AsyncSession, conv: TaConversation, content: str) -> None:
    """Envia uma mensagem pro cliente no canal da conversa. Levanta HTTPException
    em caso de erro (caller decide tratar)."""
    from services.proactive import conector_da_conversa

    # Pelo número DA CONVERSA, não pelo agente: no registro vários números dividem
    # o mesmo agente, e pelo agente a mensagem saía do celular de outra pessoa.
    conn = await conector_da_conversa(db, conv)
    if not conn:
        raise HTTPException(409, f"Sem canal {conv.connector_kind} ativo pra enviar")
    out = content
    if conv.connector_kind == "email" and not content.lower().startswith("subject:"):
        out = f"Subject: Atendimento\n\n{content}"
    impl = registry.get(conv.connector_kind)
    cfg = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
    await impl.send(cfg, OutboundMessage(external_chat_id=conv.external_id, content=out))


@router.post("/{conversation_id}/handoff", response_model=dict)
async def take_over(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Assumir manualmente: pausa a IA — o humano passa a conduzir a conversa."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conv.status = "handed_off"
    # quem assume manualmente vira o responsável (se for atendente)
    if user.member_id:
        conv.assigned_member_id = user.member_id
        conv.assigned_to = user.member_name or conv.assigned_to
    await db.commit()
    return {"status": "handed_off", "conversation_id": conv.id, "assigned_member_id": conv.assigned_member_id}


@router.post("/{conversation_id}/resume", response_model=dict)
async def resume_ai(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Devolver pra IA: o bot volta a responder automaticamente."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conv.status = "active"
    await db.commit()
    return {"status": "active", "conversation_id": conv.id}


@router.post("/{conversation_id}/resolve", response_model=dict)
async def resolve(
    conversation_id: int,
    csat: bool = True,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resolver: encerra a conversa. Por padrão envia a pesquisa de satisfação
    (CSAT) no canal — a próxima resposta numérica do cliente vira a nota."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conv.status = "closed"

    csat_sent = False
    # Número em registro: o sistema não fala por ele — nem a pesquisa de
    # satisfação, que sairia do celular da consultora como se fosse ela.
    from services.proactive import conversa_e_registro

    if csat and await conversa_e_registro(db, conv):
        csat = False
    if csat and conv.csat_state != "done":
        from services import csat as csat_svc

        try:
            await _send_via_channel(db, conv, csat_svc.CSAT_QUESTION)
            conv.csat_state = "pending"
            csat_sent = True
        except HTTPException:
            pass  # sem canal pra enviar — encerra mesmo assim
        except Exception:
            logger.exception("envio CSAT falhou conv=%s", conversation_id)

    await db.commit()
    return {"status": "closed", "conversation_id": conv.id, "csat_sent": csat_sent}


class NoteIn(BaseModel):
    content: str
    mentions: list[int] = []  # member_ids marcados com @


@router.post("/{conversation_id}/note", response_model=MessageOut)
async def add_note(
    conversation_id: int,
    body: NoteIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Nota interna — visível só pra equipe, NÃO é enviada ao cliente.
    Se houver @menções (member_ids), cria notificação direcionada a cada um."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(422, "Nota vazia")
    conv = await _get_owned_conversation(db, conversation_id, user)
    note = TaMessageLog(conversation_id=conv.id, role="note", content=content[:8000])
    db.add(note)

    # @menções → notificação direcionada por atendente
    from models import TaMember, TaNotification

    autor = user.member_name or "Equipe"
    for mid in set(body.mentions or []):
        m = await db.get(TaMember, mid)
        if not m or m.tenant_id != user.tenant_id:
            continue
        db.add(
            TaNotification(
                tenant_id=user.tenant_id,
                agent_id=conv.agent_id,
                conversation_id=conv.id,
                category="mention",
                queue="atendimento",
                title=f"{autor} te marcou numa conversa",
                body=content[:500],
                payload_json={"contato": conv.contact_name, "autor": autor},
                status="unread",
                target_member_id=mid,
            )
        )
    await db.commit()
    await db.refresh(note)
    return note


class SnoozeIn(BaseModel):
    minutes: int = 60


@router.post("/{conversation_id}/snooze", response_model=dict)
async def snooze(
    conversation_id: int,
    body: SnoozeIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Adia a conversa por N minutos — some da inbox ativa até a hora chegar."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    from datetime import timedelta

    conv = await _get_owned_conversation(db, conversation_id, user)
    mins = max(1, min(body.minutes or 60, 60 * 24 * 30))
    conv.snoozed_until = datetime.utcnow() + timedelta(minutes=mins)
    await db.commit()
    return {"conversation_id": conv.id, "snoozed_until": conv.snoozed_until.isoformat()}


@router.post("/{conversation_id}/unsnooze", response_model=dict)
async def unsnooze(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conv.snoozed_until = None
    await db.commit()
    return {"conversation_id": conv.id, "snoozed_until": None}


async def _exige_pode_atribuir(db: AsyncSession, user: CurrentUser) -> None:
    """Atribuir pessoa, time e prioridade é das «Ações da conversa». Quem o
    cargo no ERP não deixa atribuir (ex.: a Consultora do CCDA, 14/10/2026 — o
    Ganho dela já passa o card para a Secretaria) leva 403 aqui, não só some o
    painel na tela."""
    if not user.member_id:
        return
    from models import TaMember

    m = await db.get(TaMember, user.member_id)
    if m is not None and m.pode_atribuir is False:
        raise HTTPException(403, "Seu cargo não atribui conversas.")


class AssignIn(BaseModel):
    member_id: int | None = None  # null = desatribuir


@router.put("/{conversation_id}/assign", response_model=dict)
async def assign(
    conversation_id: int,
    body: AssignIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Atribui a conversa a um atendente (member_id) ou desatribui (null)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    await _exige_pode_atribuir(db, user)
    conv = await _get_owned_conversation(db, conversation_id, user)
    if body.member_id is None:
        conv.assigned_member_id = None
        conv.assigned_to = None
    else:
        from models import TaMember

        m = await db.get(TaMember, body.member_id)
        if not m or m.tenant_id != user.tenant_id:
            raise HTTPException(404, "Atendente não encontrado")
        conv.assigned_member_id = m.id
        conv.assigned_to = m.nome
    await db.commit()
    return {"conversation_id": conv.id, "assigned_member_id": conv.assigned_member_id, "assigned_to": conv.assigned_to}


class PriorityIn(BaseModel):
    priority: str  # none | low | medium | high | urgent


_VALID_PRIORITIES = {"none", "low", "medium", "high", "urgent"}


@router.put("/{conversation_id}/priority", response_model=dict)
async def set_priority(
    conversation_id: int,
    body: PriorityIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Define a prioridade da conversa (none/low/medium/high/urgent)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    await _exige_pode_atribuir(db, user)
    conv = await _get_owned_conversation(db, conversation_id, user)
    p = (body.priority or "none").lower()
    if p not in _VALID_PRIORITIES:
        raise HTTPException(400, "Prioridade inválida")
    conv.priority = p
    await db.commit()
    return {"conversation_id": conv.id, "priority": conv.priority}


class TeamAssignIn(BaseModel):
    team_id: int | None = None


@router.put("/{conversation_id}/team", response_model=dict)
async def set_team(
    conversation_id: int,
    body: TeamAssignIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Atribui a conversa a um Time (team_id) ou desatribui (null)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    await _exige_pode_atribuir(db, user)
    conv = await _get_owned_conversation(db, conversation_id, user)
    if body.team_id is None:
        conv.team_id = None
    else:
        from models import TaTeam

        t = await db.get(TaTeam, body.team_id)
        if not t or t.tenant_id != user.tenant_id:
            raise HTTPException(404, "Time não encontrado")
        conv.team_id = t.id
    await db.commit()
    return {"conversation_id": conv.id, "team_id": conv.team_id}


class ReplyIn(BaseModel):
    content: str
    # 09/12/2026 — id (local) do balão que a resposta cita, como no WhatsApp
    responder_a: int | None = None


async def _citacao_para_envio(
    db: AsyncSession, conv: TaConversation, conn, message_id: int
) -> tuple[dict, dict]:
    """(o que vai para o canal, o que fica gravado) para responder citando um balão.

    O WhatsApp só cita com a chave da mensagem (`wa_message_id`): mensagem antiga, a da
    IA e nota interna não têm — aí a recusa explica e a pessoa responde sem citar."""
    from services.citacao import trecho_do_balao

    if conn.kind not in ("whatsapp", "whatsapp_cloud"):
        raise HTTPException(422, "Responder citando só existe no WhatsApp. Envie a mensagem sem citar.")
    alvo = await db.get(TaMessageLog, message_id)
    if not alvo or alvo.conversation_id != conv.id:
        raise HTTPException(404, "A mensagem citada não está nesta conversa. Feche a citação e envie de novo.")
    if getattr(alvo, "apagada_em", None):
        # citar traria de volta, no balão do contato, o texto que acabou de ser apagado
        raise HTTPException(422, "A mensagem citada foi apagada para todos. Feche a citação e envie de novo.")
    wa_id = alvo.wa_message_id
    from_me = bool(alvo.wa_from_me)
    # No oficial a mensagem NOSSA (painel e IA) não guarda a chave: ela vem do status de entrega
    # (09/12/2026) — é assim que dá para corrigir uma resposta errada citando-a, já que a Meta não edita.
    if not wa_id and alvo.role in ("agent", "assistant") and conn.kind == "whatsapp_cloud":
        from services import entrega_whatsapp

        try:
            wa_id = await entrega_whatsapp.wamid_da_nossa(db, conv, alvo)
        except Exception:  # noqa: BLE001 — sem chave, cai na recusa abaixo
            logger.warning("chave da mensagem nossa nao achada msg=%s", alvo.id, exc_info=True)
            wa_id = None
        from_me = True
    if alvo.role == "note" or not wa_id:
        raise HTTPException(
            422,
            "Esta mensagem não pode ser citada: o WhatsApp não guardou a identificação dela "
            "(é antiga ou não chegou à pessoa). Feche a citação e envie sem citar.",
        )
    trecho = trecho_do_balao(alvo.content, alvo.attachments_json)
    para_o_canal = {
        "id": wa_id,
        "remote_jid": alvo.wa_remote_jid or conv.external_id,
        "from_me": from_me,
        "texto": trecho,
    }
    gravado = {
        "wa_id": wa_id, "texto": trecho or None, "message_id": alvo.id,
        "role": alvo.role, "member_id": alvo.member_id,
    }
    return para_o_canal, {k: v for k, v in gravado.items() if v is not None}


async def _canal_da_resposta(db: AsyncSession, conversation_id: int, user: CurrentUser):
    """Conversa + número por onde a resposta sai + se é número de registro."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)

    from services.proactive import conector_da_conversa, conversa_e_registro

    # Pelo número DA CONVERSA (07/10/2026): no registro vários números dividem o
    # mesmo agente, e a busca pelo agente mandava do celular de outra consultora.
    conn = await conector_da_conversa(db, conv)
    if not conn:
        raise HTTPException(409, f"Sem canal {conv.connector_kind} ativo pra enviar")
    return conv, conn, await conversa_e_registro(db, conv)


def _assina(conn, user: CurrentUser, texto: str) -> str:
    """«*Nome:*» na frente quando o número pede (número dividido — a família vê quem fala)."""
    if texto and getattr(conn, "assinar_nome", False) and conn.kind in ("whatsapp", "whatsapp_cloud"):
        from services.assinatura import com_assinatura

        return com_assinatura(user.member_name, texto)
    return texto


async def _gravar_resposta(
    db: AsyncSession,
    conv: TaConversation,
    user: CurrentUser,
    *,
    registro: bool,
    content: str,
    enviado: set[str],
    enviado_em: datetime,
    anexos: list | None = None,
    citacao: dict | None = None,
) -> TaMessageLog:
    """Grava a resposta humana (com QUEM respondeu) e atualiza a conversa.

    `enviado` = os textos que de fato saíram (com e sem a assinatura): o eco do
    celular pode ter chegado ANTES desta gravação (corrida rara) e já estar no
    histórico com a dona do número — aí ele só passa a ser de quem respondeu."""
    msg = None
    if registro:
        msg = (
            await db.execute(
                select(TaMessageLog)
                .where(
                    TaMessageLog.conversation_id == conv.id,
                    TaMessageLog.role == "agent",
                    TaMessageLog.content.in_({t[:8000] for t in enviado if t}),
                    TaMessageLog.created_at >= enviado_em,
                )
                .order_by(TaMessageLog.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if msg is not None:
            msg.member_id = user.member_id or msg.member_id
            msg.content = content[:8000]  # sem o «*Nome:*»: quem respondeu aparece embaixo do balão
            if anexos and not msg.attachments_json:
                msg.attachments_json = anexos
    if msg is None:
        # Se ninguém tinha a conversa, quem responde fica com ela (base das métricas por pessoa).
        msg = TaMessageLog(
            conversation_id=conv.id, role="agent", content=content[:8000],
            member_id=user.member_id, attachments_json=anexos or None,
        )
        db.add(msg)
        conv.msg_count += 1
    if citacao:
        msg.citacao_json = citacao
    if user.member_id and not conv.assigned_member_id:
        conv.assigned_member_id = user.member_id
        conv.assigned_to = user.member_name
    # Pausar a IA só existe onde há IA. No registro, `handed_off` partiria a
    # conversa em duas: a próxima mensagem da família procura a conversa ATIVA.
    if not registro:
        conv.status = "handed_off"
    conv.last_message_at = datetime.utcnow()
    await db.commit()
    await db.refresh(msg)
    return msg


_CAPINHAS_EM_ANDAMENTO: set = set()  # referência forte: task solta pode ser coletada no meio


async def _anexar_capinha(message_id: int, texto: str) -> None:
    """Monta a capinha do link que o PAINEL enviou e pendura na mensagem gravada.

    Quem monta a capinha que a família vê é o Engine; o eco dela é descartado (senão
    a resposta entraria duas vezes). Então o inbox monta a sua — como o WhatsApp Web."""
    from core.db import db_context
    from services.previa_link import montar_previa

    previa = await montar_previa(texto)
    if not previa:
        return
    try:
        async with db_context() as s:
            m = await s.get(TaMessageLog, message_id)
            if m is None or any((a or {}).get("kind") == "link" for a in (m.attachments_json or [])):
                return
            m.attachments_json = [*(m.attachments_json or []), previa]
            await s.commit()
    except Exception:  # noqa: BLE001 — capinha é enfeite; a mensagem já foi
        logger.info("capinha nao gravada msg=%s", message_id)


def _agendar_capinha(message_id: int, texto: str) -> None:
    from services.previa_link import primeira_url

    if not primeira_url(texto):
        return
    t = asyncio.create_task(_anexar_capinha(message_id, texto))
    _CAPINHAS_EM_ANDAMENTO.add(t)
    t.add_done_callback(_CAPINHAS_EM_ANDAMENTO.discard)


@router.post("/{conversation_id}/reply", response_model=MessageOut)
async def reply_manual(
    conversation_id: int,
    body: ReplyIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Atendente responde pelo painel — envia no canal do cliente e pausa a IA.

    A mensagem vai pelo mesmo conector do agente (WhatsApp/Telegram/e-mail) e é
    gravada com role='agent' (humano). Assumir = a IA não responde mais sozinha
    até "Devolver para a IA" (resume)."""
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(422, "Mensagem vazia")
    conv, conn, registro = await _canal_da_resposta(db, conversation_id, user)
    responder_a, citacao = (None, None)
    if body.responder_a:
        responder_a, citacao = await _citacao_para_envio(db, conv, conn, body.responder_a)

    from services.proactive import marcar_eco_do_envio

    # Email: 1ª linha vira assunto (padrão do adapter)
    out_content = _assina(conn, user, content)
    if conv.connector_kind == "email" and not content.lower().startswith("subject:"):
        out_content = f"Subject: Resposta do atendimento\n\n{content}"

    enviado_em = datetime.utcnow()
    try:
        impl = registry.get(conv.connector_kind)
        cfg = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
        resultado = await impl.send(
            cfg, OutboundMessage(external_chat_id=conv.external_id, content=out_content, responder_a=responder_a)
        )
    except Exception as e:
        logger.exception("reply manual falhou conv=%s", conversation_id)
        raise HTTPException(502, f"Falha ao enviar: {e}") from e
    await marcar_eco_do_envio(db, conn, resultado)

    msg = await _gravar_resposta(
        db, conv, user, registro=registro, content=content,
        enviado={content, out_content}, enviado_em=enviado_em, citacao=citacao,
    )
    await _guardar_chave_do_envio(db, msg, conv, conn, resultado)
    _agendar_capinha(msg.id, content)
    return msg


async def _guardar_chave_do_envio(db: AsyncSession, msg: TaMessageLog, conv: TaConversation, conn, resultado) -> None:
    """A chave da mensagem que o painel mandou (21/10/2026) — para dar para reagir a
    ela depois. Só no WhatsApp por QR (o Engine devolve `waMessageId`); falhar aqui
    não desfaz o envio, só deixa a mensagem sem reação."""
    wid = resultado.get("waMessageId") if isinstance(resultado, dict) else None
    if not wid or getattr(conn, "kind", None) != "whatsapp" or msg.wa_message_id:
        return
    try:
        msg.wa_message_id = str(wid)[:128]
        msg.wa_remote_jid = (conv.external_id or "")[:128] or None
        msg.wa_from_me = True
        await db.commit()
    except Exception:  # noqa: BLE001
        await db.rollback()
        logger.info("chave do envio nao gravada msg=%s", getattr(msg, "id", None))


_LIMITE_ANEXO = 25 * 1024 * 1024  # o Engine aceita mais (doc 100 MB), mas aqui o arquivo passa pela memória
_LIMITE_IMAGEM = 16 * 1024 * 1024  # imagem do WhatsApp; acima disso vai como documento
_IMAGENS = ("image/jpeg", "image/png", "image/webp")


def _nome_seguro(nome: str | None) -> str:
    base = os.path.basename((nome or "").replace("\\", "/")).strip()
    base = re.sub(r"[\x00-\x1f\x7f]", "", base)[:120]
    return base or "arquivo"


@router.post("/{conversation_id}/reply-anexo", response_model=MessageOut)
async def reply_anexo(
    conversation_id: int,
    arquivo: UploadFile = File(...),
    content: str = Form(""),
    voz: bool = Form(False),
    responder_a: int | None = Form(None),
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Resposta do painel com ANEXO — o clipe e o microfone do inbox (07/10/2026).

    Foto vai como foto (com a legenda), áudio gravado vira MENSAGEM DE VOZ
    (ogg/opus — o navegador grava webm ou mp4), o resto vai como documento. A
    legenda de documento e de áudio sai numa mensagem logo depois: o Engine não
    aceita legenda nesses dois.

    14/11/2026 — também no número OFICIAL (API da Meta), que recusava com 422 (caso
    Esneper). Lá os limites da Meta decidem o tipo (`services/anexo_oficial.py`), a
    legenda vai no mesmo balão em foto/vídeo/documento, e passar da janela de 24 h
    volta como 422 com o caminho do modelo, não como «falha»."""
    from services.anexo_oficial import legenda_vai_junto, mensagem_de_erro, tipo_no_oficial

    conv, conn, registro = await _canal_da_resposta(db, conversation_id, user)
    if conn.kind not in ("whatsapp", "whatsapp_cloud"):
        raise HTTPException(422, "Anexo pelo painel só existe no WhatsApp")
    oficial = conn.kind == "whatsapp_cloud"
    citado, citacao = (None, None)
    if responder_a:
        citado, citacao = await _citacao_para_envio(db, conv, conn, responder_a)

    dados = await arquivo.read(_LIMITE_ANEXO + 1)
    if not dados:
        raise HTTPException(422, "Arquivo vazio")
    if len(dados) > _LIMITE_ANEXO:
        raise HTTPException(413, "Arquivo maior que 25 MB")
    nome = _nome_seguro(arquivo.filename)
    mime = (arquivo.content_type or "").split(";")[0].strip().lower()
    if not mime or mime == "application/octet-stream":
        mime = (mimetypes.guess_type(nome)[0] or "application/octet-stream").lower()

    if voz or mime.startswith("audio/"):
        from services.audio_whatsapp import AudioInvalido, para_ogg_opus

        try:
            dados = await asyncio.to_thread(para_ogg_opus, dados)
        except AudioInvalido as e:
            raise HTTPException(422, f"Áudio inválido: {e}") from e
        kind, mime, nome = "audio", "audio/ogg", "voz.ogg"
    elif mime in _IMAGENS and len(dados) <= _LIMITE_IMAGEM:
        kind = "image"
    elif mime.startswith("video/"):
        kind = "video"
    else:
        kind = "document"
    if oficial:
        kind = tipo_no_oficial(kind, mime, len(dados))
        if kind == "document" and nome == "voz.ogg":
            nome = "audio.ogg"

    from services.storage_service import storage

    subido = await asyncio.to_thread(
        storage.upload, dados, folder=f"inbox/{user.tenant_id}", filename=nome, content_type=mime
    )
    if subido.get("storage") != "r2":
        # O Engine baixa o arquivo pelo link público — sem o armazenamento não há como enviar.
        raise HTTPException(503, "Armazenamento de arquivos indisponível")
    anexo = ConnectorAttachment(
        kind=kind, url=subido["url"], mime=mime, name=nome if kind in ("document", "video") else None,
        size_bytes=len(dados),
    )

    from services.previa_link import anexos_para_log
    from services.proactive import marcar_eco_do_envio

    legenda = (content or "").strip()
    legenda_canal = _assina(conn, user, legenda) if legenda else ""
    if kind == "image" and not legenda and getattr(conn, "assinar_nome", False):
        from services.assinatura import primeiro_nome

        quem = primeiro_nome(user.member_name)
        legenda_canal = f"*{quem}*" if quem else ""

    enviado_em = datetime.utcnow()
    impl = registry.get(conn.kind)
    cfg = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
    junto = legenda_vai_junto(oficial, kind)
    # Responder citando (09/12/2026): o áudio do QR o Engine não cita — aí sai sem citação,
    # e o balão também não mostra uma citação que o contato não viu.
    if citado and kind == "audio" and not oficial:
        citado, citacao = None, None
    try:
        resultado = await impl.send(
            cfg,
            OutboundMessage(
                external_chat_id=conv.external_id,
                content=legenda_canal if junto else "",
                attachments=[anexo],
                responder_a=citado,
            ),
        )
    except Exception as e:
        logger.exception("resposta com anexo falhou conv=%s kind=%s", conversation_id, kind)
        status, texto_erro = mensagem_de_erro(
            getattr(e, "meta_code", None), getattr(e, "detalhe", None), str(e)
        )
        raise HTTPException(status, texto_erro) from e
    await marcar_eco_do_envio(db, conn, resultado)

    if legenda and not junto:
        try:
            resultado2 = await impl.send(
                cfg, OutboundMessage(external_chat_id=conv.external_id, content=legenda_canal)
            )
            await marcar_eco_do_envio(db, conn, resultado2)
        except Exception:  # noqa: BLE001 — o arquivo já foi; a legenda falhar não desfaz isso
            logger.exception("legenda do anexo nao enviada conv=%s", conversation_id)

    texto = legenda or f"[{kind}]"
    msg = await _gravar_resposta(
        db, conv, user, registro=registro, content=texto,
        enviado={texto, legenda_canal}, enviado_em=enviado_em, anexos=anexos_para_log([anexo]),
        citacao=citacao,
    )
    await _guardar_chave_do_envio(db, msg, conv, conn, resultado)
    if legenda:
        _agendar_capinha(msg.id, legenda)
    return msg


class ReacaoIn(BaseModel):
    emoji: str = ""  # vazio = tirar a reação


@router.post("/{conversation_id}/mensagens/{message_id}/reacao", response_model=dict)
async def reagir_mensagem(
    conversation_id: int,
    message_id: int,
    body: ReacaoIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Reage com emoji a um balão (21/10/2026) — o contato vê o emoji embaixo dele,
    como no WhatsApp. Mesma régua da resposta: quem não vê a conversa não reage, e
    sai pelo número da conversa. Só mensagem com chave do WhatsApp (as novas).

    09/12/2026: também no número OFICIAL. A chave da mensagem do cliente vem gravada; a da
    nossa vem do status de entrega (mesmo caminho do «responder citando»)."""
    conv, conn, _registro = await _canal_da_resposta(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conv.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    if conn.kind not in ("whatsapp", "whatsapp_cloud"):
        raise HTTPException(422, "Reação só existe no WhatsApp")
    if msg.role in ("note", "ligacao"):
        raise HTTPException(422, "Nota interna e ligação não recebem reação")
    if getattr(msg, "apagada_em", None):
        raise HTTPException(422, "Esta mensagem foi apagada para todos")
    emoji = (body.emoji or "").strip()[:8]
    if conn.kind == "whatsapp_cloud":
        wa_id = msg.wa_message_id
        if not wa_id and msg.role in ("agent", "assistant"):
            from services import entrega_whatsapp

            try:
                wa_id = await entrega_whatsapp.wamid_da_nossa(db, conv, msg)
            except Exception:  # noqa: BLE001
                logger.warning("chave da nossa mensagem não achada conv=%s msg=%s", conv.id, msg.id, exc_info=True)
                wa_id = None
        if not wa_id:
            raise HTTPException(
                422, "Esta mensagem não pode receber reação: é antiga ou não chegou à pessoa."
            )
        # Fora da janela a Graph API responde 200 e a falha chega DEPOIS, pelo webhook — o painel
        # mostraria a reação e a família nunca a veria (revisão de 09/12). Barrar antes de mandar.
        agora = datetime.utcnow()
        ultima_da_familia = (
            await db.execute(
                select(func.max(TaMessageLog.created_at)).where(
                    TaMessageLog.conversation_id == conv.id, TaMessageLog.role == "user"
                )
            )
        ).scalar()
        if not ultima_da_familia or agora - ultima_da_familia > timedelta(hours=24):
            raise HTTPException(
                422, "Passaram mais de 24 h desde a última mensagem da família: a Meta não entrega a reação."
            )
        if msg.created_at and agora - msg.created_at > timedelta(days=30):
            raise HTTPException(422, "A Meta só aceita reação em mensagem dos últimos 30 dias.")
        from services import entrega_whatsapp
        from services.anexo_oficial import mensagem_de_erro

        impl = registry.get(conn.kind)
        cfg_cloud = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
        try:
            resposta = await impl.send_reaction(cfg_cloud, conv.external_id, wa_id, emoji)
        except Exception as e:
            logger.exception("reação (oficial) falhou conv=%s msg=%s", conversation_id, message_id)
            status, texto_erro = mensagem_de_erro(getattr(e, "meta_code", None), getattr(e, "detalhe", None), str(e))
            raise HTTPException(status, texto_erro) from e
        # A reação tem wamid próprio: o status dela não pode virar o tique (nem a chave) de outra mensagem.
        try:
            wamid_reacao = (((resposta or {}).get("messages") or [{}])[0] or {}).get("id")
            await entrega_whatsapp.fora_do_casamento(db, wamid_reacao, user.tenant_id, conn.id)
        except Exception:  # noqa: BLE001 — a reação já foi; isto só protege os tiques
            logger.warning("wamid da reação não separado conv=%s msg=%s", conv.id, msg.id, exc_info=True)
    else:
        if not msg.wa_message_id:
            raise HTTPException(422, "Esta mensagem é de antes das reações — reaja pelo celular")
        cfg = json.loads(decrypt(conn.config_json_enc))
        chave = {
            "id": msg.wa_message_id,
            "remoteJid": msg.wa_remote_jid or conv.external_id,
            "fromMe": bool(msg.wa_from_me),
        }
        try:
            await engine_client.send_reaction(cfg["instance_id"], cfg["api_key"], chave=chave, emoji=emoji)
        except Exception as e:
            logger.exception("reação falhou conv=%s msg=%s", conversation_id, message_id)
            raise HTTPException(502, f"O WhatsApp não aceitou a reação: {e}") from e
    reacoes = dict(msg.reacoes_json or {})
    if emoji:
        reacoes["nosso"] = {
            "emoji": emoji, "member_id": user.member_id, "nome": user.member_name,
            "em": datetime.utcnow().isoformat(),
        }
    else:
        reacoes.pop("nosso", None)
    msg.reacoes_json = reacoes or None
    await db.commit()
    return {"ok": True, "reacoes": reacoes}


_LIMITE_DOWNLOAD = 64 * 1024 * 1024  # o maior anexo do WhatsApp é documento de 100 MB; acima disso, abrir pelo link
_EXT_POR_TIPO = {"image": "jpg", "audio": "ogg", "video": "mp4", "sticker": "webp", "document": "bin"}
_MIME_OK = re.compile(r"[A-Za-z0-9.+-]+/[A-Za-z0-9.+-]+")
_NOME_POR_TIPO = {"image": "foto", "audio": "audio", "video": "video", "sticker": "figurinha", "document": "documento"}


def nome_para_baixar(anexo: dict, message_id: int, indice: int) -> str:
    """Nome do arquivo baixado: o do documento quando existe; senão «foto-123.jpg» pela extensão do tipo."""
    nome = (anexo.get("name") or "").strip().replace("/", "_").replace("\\", "_")
    if nome:
        return nome[:180]
    kind = anexo.get("kind") or "document"
    ext = mimetypes.guess_extension((anexo.get("mime") or "").split(";")[0].strip()) or ""
    if not ext:
        caminho = (anexo.get("url") or "").split("?")[0]
        ext = os.path.splitext(caminho)[1] if "." in caminho.rsplit("/", 1)[-1] else ""
    ext = ext or f".{_EXT_POR_TIPO.get(kind, 'bin')}"
    sufixo = f"-{indice + 1}" if indice else ""
    return f"{_NOME_POR_TIPO.get(kind, 'arquivo')}-{message_id}{sufixo}{ext}"


def _content_disposition(nome: str) -> str:
    from urllib.parse import quote

    ascii_ = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode() or "arquivo"
    ascii_ = re.sub(r'["\\\r\n]', "_", ascii_)
    return f"attachment; filename=\"{ascii_}\"; filename*=UTF-8''{quote(nome)}"


@router.get("/{conversation_id}/mensagens/{message_id}/anexos/{indice}")
async def baixar_anexo(
    conversation_id: int,
    message_id: int,
    indice: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Baixa um anexo do balão como ARQUIVO (09/12/2026, menu do clique direito → «Baixar»).

    O armazenamento público não manda cabeçalho de CORS, então o navegador não consegue baixar
    direto — passa por aqui. Só busca no host do NOSSO armazenamento (nada de URL qualquer: seria
    um proxy aberto) e quem baixa é quem vê a conversa; o acesso fica no registro LGPD."""
    from urllib.parse import urlparse

    import httpx
    from fastapi.responses import StreamingResponse

    from core.config import get_settings
    from services import acesso_conversa

    conv = await _get_owned_conversation(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conv.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    anexos = [a for a in (msg.attachments_json or []) if isinstance(a, dict)]
    if indice < 0 or indice >= len(anexos):
        raise HTTPException(404, "Anexo não encontrado")
    a = anexos[indice]
    url = (a.get("url") or "").strip()
    if a.get("kind") == "link" or not url or a.get("erro"):
        raise HTTPException(422, "Este anexo não tem arquivo para baixar")
    host_nosso = urlparse(get_settings().r2_public_url or "").hostname
    alvo = urlparse(url)
    if not host_nosso or alvo.scheme != "https" or alvo.hostname != host_nosso:
        raise HTTPException(422, "Este arquivo não está no armazenamento do sistema — abra pelo link")
    await acesso_conversa.registrar(
        db, tenant_id=user.tenant_id, conversation_ids=[conv.id], member_id=user.member_id, papel=user.role,
        via="baixar_anexo",
    )
    # Repassa em blocos (revisão de 09/12): juntar tudo na memória chegava a ~128 MB por download, e
    # este servidor já caiu por memória. O tamanho é conferido ANTES pelo cabeçalho; sem ele, corta no teto.
    cli = httpx.AsyncClient(timeout=60, follow_redirects=False)
    try:
        r = await cli.send(cli.build_request("GET", url), stream=True)
    except Exception as e:  # noqa: BLE001
        await cli.aclose()
        logger.warning("baixar anexo falhou conv=%s msg=%s: %s", conv.id, msg.id, e)
        raise HTTPException(502, "Não foi possível buscar o arquivo agora. Tente de novo.") from e

    async def _fechar() -> None:
        await r.aclose()
        await cli.aclose()

    if r.status_code != 200:
        await _fechar()
        raise HTTPException(502, "O arquivo não está mais disponível no armazenamento")
    try:
        tamanho = int(r.headers.get("content-length") or 0)
    except ValueError:
        tamanho = 0
    if tamanho > _LIMITE_DOWNLOAD:
        await _fechar()
        raise HTTPException(413, "Arquivo grande demais para baixar por aqui — abra pelo link")
    tipo = (a.get("mime") or r.headers.get("content-type") or "").split(";")[0].strip()
    if not _MIME_OK.fullmatch(tipo):  # o tipo vem do aparelho de quem mandou: cru, quebraria o cabeçalho
        tipo = "application/octet-stream"

    async def _blocos():
        total = 0
        try:
            async for bloco in r.aiter_bytes():
                total += len(bloco)
                if total > _LIMITE_DOWNLOAD:
                    # Interromper, não encerrar: um `break` fecharia o arquivo como se estivesse
                    # completo, e a pessoa abriria um PDF cortado sem saber (revisão de 09/12).
                    raise RuntimeError("anexo passou do teto de download sem avisar o tamanho")
                yield bloco
        finally:
            await _fechar()

    from starlette.background import BackgroundTask

    nome = nome_para_baixar(a, msg.id, indice)
    cabecalhos = {"Content-Disposition": _content_disposition(nome), "Cache-Control": "private, no-store"}
    if tamanho and not r.headers.get("content-encoding"):
        # comprimido, o httpx entrega já descomprimido: o tamanho do armazenamento não é o que sai
        cabecalhos["Content-Length"] = str(tamanho)
    # O BackgroundTask fecha a conexão mesmo se quem baixa desistir antes do primeiro bloco.
    return StreamingResponse(_blocos(), media_type=tipo, headers=cabecalhos, background=BackgroundTask(_fechar))


# O WhatsApp aceita editar até 15 min depois do envio; a margem cobre o caminho até
# o Engine — passar do prazo lá é silencioso (o contato continuaria vendo o antigo).
JANELA_EDICAO = timedelta(minutes=14, seconds=30)


class EdicaoIn(BaseModel):
    texto: str


def motivo_para_nao_editar(msg: TaMessageLog, member_id: int | None, agora: datetime | None = None) -> str | None:
    """Por que esta mensagem NÃO pode ser editada por esta pessoa (None = pode).

    Só a resposta que a própria pessoa mandou pelo painel, de texto, com a chave do
    WhatsApp (as de 21/10/2026 em diante) e dentro do prazo. Mensagem da IA e a do
    celular não têm dono no painel — editar o texto de outra pessoa trocaria o que
    ela disse sem ela saber."""
    if getattr(msg, "apagada_em", None):
        return "Esta mensagem foi apagada para todos"
    if msg.role != "agent" or not msg.wa_message_id or not msg.wa_from_me:
        return "Só dá para editar mensagem enviada pelo painel"
    if not member_id or msg.member_id != member_id:
        return "Só quem enviou a mensagem pode editar"
    if msg.attachments_json:
        return "Só mensagem de texto pode ser editada"
    if msg.created_at and (agora or datetime.utcnow()) - msg.created_at > JANELA_EDICAO:
        return "O WhatsApp só deixa editar até 15 minutos depois do envio"
    return None


@router.post("/{conversation_id}/mensagens/{message_id}/editar", response_model=MessageOut)
async def editar_mensagem(
    conversation_id: int,
    message_id: int,
    body: EdicaoIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Edita uma resposta já enviada (21/10/2026) — o contato vê o texto novo com
    «Editada», como no WhatsApp. Mesma régua da resposta (quem não vê a conversa não
    edita) e a versão anterior fica guardada em `edicoes_json`."""
    conv, conn, _registro = await _canal_da_resposta(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conv.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    if conn.kind != "whatsapp":
        raise HTTPException(422, "Editar só existe, por enquanto, no WhatsApp conectado por QR")
    motivo = motivo_para_nao_editar(msg, user.member_id)
    if motivo:
        raise HTTPException(403 if "quem enviou" in motivo else 422, motivo)
    texto = (body.texto or "").strip()
    if not texto:
        raise HTTPException(422, "A mensagem não pode ficar vazia")
    if len(texto) > 4000:
        raise HTTPException(422, "Mensagem longa demais")
    if texto == (msg.content or "").strip():
        return msg
    # A assinatura «*Nome:*» volta junto: o balão original saiu com ela.
    enviado = _assina(conn, user, texto)
    cfg = json.loads(decrypt(conn.config_json_enc))
    chave = {"id": msg.wa_message_id, "remoteJid": msg.wa_remote_jid or conv.external_id, "fromMe": True}
    try:
        await engine_client.send_edit(cfg["instance_id"], cfg["api_key"], chave=chave, texto=enviado)
    except Exception as e:
        logger.exception("edição falhou conv=%s msg=%s", conversation_id, message_id)
        raise HTTPException(502, f"O WhatsApp não aceitou a edição: {e}") from e
    agora = datetime.utcnow()
    edicoes = list(msg.edicoes_json or [])
    edicoes.append({
        "texto": msg.content, "em": agora.isoformat(), "por": user.member_name,
        "member_id": user.member_id, "enviado": enviado,
    })
    msg.edicoes_json = edicoes
    msg.content = texto[:8000]
    msg.editada_em = agora
    await db.commit()
    await db.refresh(msg)
    return msg


async def _purge_conversations(db: AsyncSession, ids: list[int]) -> int:
    """Apaga conversas + filhas (mensagens, execuções de playbook, notificações).

    Limpa os filhos explicitamente (defensivo — não depende do ON DELETE do schema):
    mensagens são removidas, referências em playbook/notificação viram NULL.
    """
    if not ids:
        return 0
    from models import TaNotification, TaPlaybookExecution

    await db.execute(sa_delete(TaMessageLog).where(TaMessageLog.conversation_id.in_(ids)))
    await db.execute(
        sa_update(TaPlaybookExecution)
        .where(TaPlaybookExecution.conversation_id.in_(ids))
        .values(conversation_id=None)
    )
    await db.execute(
        sa_update(TaNotification)
        .where(TaNotification.conversation_id.in_(ids))
        .values(conversation_id=None)
    )
    res = await db.execute(sa_delete(TaConversation).where(TaConversation.id.in_(ids)))
    return res.rowcount if res.rowcount and res.rowcount > 0 else len(ids)


@router.delete("/{conversation_id}", response_model=dict)
async def delete_conversation(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Exclui uma conversa e todo o histórico dela. Irreversível."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    visao.exigir_gestor(user, "apagar conversas")
    conv = await _get_owned_conversation(db, conversation_id, user)
    await _purge_conversations(db, [conv.id])
    await db.commit()
    return {"deleted": [conv.id], "count": 1}


class BulkDeleteIn(BaseModel):
    ids: list[int] | None = None
    status: str | None = None  # "active" | "handed_off" | "closed"
    agent_id: int | None = None
    all: bool = False


@router.post("/bulk-delete", response_model=dict)
async def bulk_delete(
    body: BulkDeleteIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Limpa várias conversas de uma vez. Escopo (sempre restrito ao tenant):
    por `ids`, por `status` (ex: só resolvidas), ou `all=true` (todas). Irreversível."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    visao.exigir_gestor(user, "apagar conversas")
    agent_ids = await _tenant_agent_ids(db, user.tenant_id)
    if not agent_ids:
        return {"deleted": [], "count": 0}

    stmt = select(TaConversation.id).where(TaConversation.agent_id.in_(agent_ids))
    if body.ids:
        stmt = stmt.where(TaConversation.id.in_(body.ids))
    elif body.status:
        stmt = stmt.where(TaConversation.status == body.status)
    elif not body.all:
        raise HTTPException(422, "Informe ids, status ou all=true")
    if body.agent_id is not None:
        if body.agent_id not in agent_ids:
            raise HTTPException(403, "Agente de outro tenant")
        stmt = stmt.where(TaConversation.agent_id == body.agent_id)

    ids = [r[0] for r in (await db.execute(stmt)).all()]
    count = await _purge_conversations(db, ids)
    await db.commit()
    return {"deleted": ids, "count": count}


# ── Tarefas do card no CRM, de dentro da conversa (15/10/2026, M7-258) ────────
# O ERP acha os cards do contato (DDD + 8 últimos do número + o ponteiro da
# conversa) e recusa card que não seja dele. Aqui só passa quem enxerga a conversa.


class TarefaCrmIn(BaseModel):
    oportunidade_id: int
    tipo: str = "TAREFA"
    titulo: str
    descricao: str | None = None
    # ISO com fuso (a tela manda `…Z`); o ERP grava em UTC.
    data_agendada: str | None = None
    duracao_minutos: int | None = None


def _telefone_da_conversa(conv: TaConversation) -> str | None:
    from services.historico_contato import chave_do_contato

    return chave_do_contato(conv.external_id, conv.connector_kind) or None


class BloqueioConversaIn(BaseModel):
    desbloquear: bool = False


async def _oficial_da_conversa(db: AsyncSession, conv: TaConversation, tenant_id: int):
    """O número oficial (Cloud API) por onde a conversa anda, deste tenant e ligado; senão None. Bloqueio é coisa
    da Meta: conversa em número comum (Baileys) não tem o que bloquear por aqui."""
    if conv.connector_kind != "whatsapp_cloud":
        return None
    from services.proactive import conector_da_conversa

    conn = await conector_da_conversa(db, conv)
    if conn is None or conn.kind != "whatsapp_cloud" or not conn.enabled:
        return None
    if conn.agent_id not in await _tenant_agent_ids(db, tenant_id):
        return None
    return conn


@router.get("/{conversation_id}/bloqueio", response_model=dict)
async def bloqueio_da_conversa(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """O contato desta conversa está bloqueado no WhatsApp oficial? `{disponivel, bloqueado, quem, em}`.

    23/12/2026 (CCDA, Augusto): o «Bloquear» também no topo da conversa, não só no card do CRM. `disponivel: false`
    = conversa fora do número oficial (a tela esconde o botão)."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conn = await _oficial_da_conversa(db, conv, user.tenant_id)
    if conn is None:
        return {"disponivel": False, "bloqueado": False}
    from services import bloqueio_whatsapp as B

    # O bloqueio da Meta (e a trava dos lembretes) vale para o NÚMERO oficial que bloqueou: o estado aqui é o do
    # número desta conversa, não o de qualquer número do tenant (revisão 23/12).
    if not await B.esta_bloqueado(db, conn.id, conv.external_id):
        return {"disponivel": True, "bloqueado": False}
    b = await B.bloqueio_do_numero(db, user.tenant_id, conv.external_id)
    mesmo = b is not None and b.connector_id == conn.id
    return {
        "disponivel": True,
        "bloqueado": True,
        "quem": b.quem if mesmo else None,
        "em": b.criado_em.isoformat() if mesmo and b.criado_em else None,
    }


@router.post("/{conversation_id}/bloqueio", response_model=dict)
async def bloquear_conversa(
    conversation_id: int,
    body: BloqueioConversaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Bloqueia (ou desbloqueia) o contato no WhatsApp oficial, pelo número desta conversa. Mesmo serviço do botão
    do card (`services/bloqueio_whatsapp`): a Meta só bloqueia quem escreveu nas últimas 24 h, e a recusa volta como
    **422** `{"detail": {codigo, mensagem, o_que_fazer}}`. Bloquear e desbloquear saem pelo número oficial DESTA
    conversa, que é onde o estado da tela é lido."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    conn = await _oficial_da_conversa(db, conv, user.tenant_id)
    if conn is None:
        raise HTTPException(409, "Só dá para bloquear em conversa do WhatsApp oficial.")
    from services import bloqueio_whatsapp as B

    try:
        return await B.bloquear(
            db,
            tenant_id=user.tenant_id,
            conn=conn,
            cfg=json.loads(decrypt(conn.config_json_enc)),
            numero=conv.external_id,
            desbloquear=body.desbloquear,
            motivo=None if body.desbloquear else "Atendimento",
            quem=getattr(user, "member_name", None) or user.email,
        )
    except B.Recusa as e:
        raise HTTPException(422, e.detalhe()) from e


@router.get("/{conversation_id}/crm/tarefas", response_model=dict)
async def tarefas_do_crm(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cards do contato no CRM (abertos primeiro) com as tarefas pendentes."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    from services import erp_crm_client

    if not erp_crm_client.integracao_ativa():
        return {"disponivel": False, "cards": []}
    try:
        cards = await erp_crm_client.tarefas_do_contato(
            agent_tenant_id=user.tenant_id,
            conversa_externa_id=str(conv.id),
            telefone=_telefone_da_conversa(conv),
        )
    except erp_crm_client.ErpCrmError as e:
        raise HTTPException(502, str(e)) from e
    return {"disponivel": True, "cards": cards}


@router.post("/{conversation_id}/crm/tarefas", response_model=dict)
async def criar_tarefa_no_crm(
    conversation_id: int,
    body: TarefaCrmIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria a tarefa no card escolhido. Quem criou vai pelo e-mail: o ERP casa com a
    pessoa da equipe e o histórico do card mostra o nome dela."""
    if not user.tenant_id:
        raise HTTPException(403, "Sem tenant")
    conv = await _get_owned_conversation(db, conversation_id, user)
    from services import erp_crm_client

    if not erp_crm_client.integracao_ativa():
        raise HTTPException(503, "Integração com o CRM (Tier Empresas) não está configurada.")
    if not body.titulo.strip():
        raise HTTPException(422, "Escreva o que é a tarefa.")
    corpo = {
        **body.model_dump(),
        "titulo": body.titulo.strip()[:200],
        "autor_email": user.email,
        "autor_nome": getattr(user, "member_name", None) or user.email,
        "conversa_externa_id": str(conv.id),
        "telefone": _telefone_da_conversa(conv),
    }
    try:
        return await erp_crm_client.criar_tarefa(agent_tenant_id=user.tenant_id, corpo=corpo)
    except erp_crm_client.ErpCrmError as e:
        raise HTTPException(502, str(e)) from e
