"""APScheduler — jobs periódicos do Tier Agent.

Jobs:
- resume_waiting_playbooks (a cada 30s): retoma TaPlaybookExecution status='waiting'
  com resume_at <= NOW (saídas do nó wait)
- fire_cron_triggers (a cada minuto): consulta TaPlaybookTriggerIndex tipo
  trigger_cron, avalia cron_expr e dispara playbooks que casam

Stack: AsyncIOScheduler dentro do event loop do FastAPI.
"""

from __future__ import annotations

import logging
import re
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from sqlalchemy import func, or_, select
from sqlalchemy.orm import aliased

from core.db import db_context
from models import (
    TaAgent,
    TaConversation,
    TaMessageLog,
    TaNotification,
    TaPlaybook,
    TaPlaybookExecution,
    TaPlaybookTriggerIndex,
    TaRuntimeParam,
)
from services import cascatas_reengajamento as _cascatas
from services import playbook_executor

logger = logging.getLogger("tier-agent.scheduler")


def _now_utc_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


async def resume_waiting_playbooks_job() -> None:
    """Retoma execuções pausadas — chama playbook_executor.resume_playbook
    pra cada execution com status='waiting' e resume_at <= NOW.

    Resume parte de execution.next_node_id (salvo no pause do nó wait).
    """
    try:
        async with db_context() as db:
            now = _now_utc_naive()
            rows = (
                await db.execute(
                    select(TaPlaybookExecution.id)
                    .where(
                        TaPlaybookExecution.status == "waiting",
                        TaPlaybookExecution.resume_at.is_not(None),
                        TaPlaybookExecution.resume_at <= now,
                    )
                    .limit(50)
                )
            ).scalars().all()

        if not rows:
            return

        logger.info("resume_waiting: %s execuções pra retomar", len(rows))
        for exec_id in rows:
            # Cada resume em sessão separada pra isolar transações
            try:
                async with db_context() as db:
                    result = await playbook_executor.resume_playbook(db, exec_id)
                    logger.info(
                        "resume_waiting: execution=%s → %s steps=%s",
                        exec_id, result.get("status"), result.get("steps_executed"),
                    )
            except Exception:
                logger.exception("resume execution=%s falhou", exec_id)
    except Exception:
        logger.exception("resume_waiting_playbooks_job falhou")


async def fire_cron_triggers_job() -> None:
    """Avalia trigger_cron via croniter e dispara playbooks que matchearam na janela [now-65s, now].

    Tolerância 65s pra cobrir interval=60s (não dispara 2x mesmo cron porque guarda
    `last_fired_at` em trigger_data e só dispara se cron expr deu match APÓS last_fired_at).
    """
    try:
        from croniter import croniter
    except ImportError:
        logger.warning("croniter não instalado — fire_cron skip")
        return

    try:
        async with db_context() as db:
            rows = (
                await db.execute(
                    select(TaPlaybookTriggerIndex, TaPlaybook)
                    .join(TaPlaybook, TaPlaybook.id == TaPlaybookTriggerIndex.playbook_id)
                    .where(
                        TaPlaybookTriggerIndex.trigger_type == "trigger_cron",
                        TaPlaybookTriggerIndex.enabled.is_(True),
                        TaPlaybook.status == "published",
                    )
                )
            ).all()
    except Exception:
        logger.exception("fire_cron query falhou")
        return

    if not rows:
        return

    now_utc = datetime.now(UTC)
    fired = 0
    for idx, pb in rows:
        data = idx.trigger_data or {}
        cron_expr = (data.get("cron_expr") or "").strip()
        if not cron_expr:
            continue

        # last_fired_at pra evitar double-fire
        last_fired_str = data.get("last_fired_at")
        try:
            last_fired = (
                datetime.fromisoformat(last_fired_str.replace("Z", "+00:00"))
                if last_fired_str
                else now_utc.replace(year=now_utc.year - 1)
            )
        except Exception:
            last_fired = now_utc.replace(year=now_utc.year - 1)

        # Próximo trigger DEPOIS de last_fired
        try:
            it = croniter(cron_expr, last_fired)
            next_fire = it.get_next(datetime)
            if next_fire.tzinfo is None:
                next_fire = next_fire.replace(tzinfo=UTC)
        except Exception as e:
            logger.warning("cron expr inválida playbook=%s expr=%s: %s", pb.id, cron_expr, e)
            continue

        # Se próximo trigger está NO PASSADO (ou agora), dispara
        if next_fire <= now_utc:
            try:
                async with db_context() as db:
                    result = await playbook_executor.run_playbook(
                        db,
                        playbook_id=pb.id,
                        trigger_node_id=idx.node_id,
                        trigger_type="trigger_cron",
                        agent_id=pb.agent_id,
                        conversation_id=None,
                        inbound_text=None,
                        inbound_sender=None,
                        connector_kind=None,
                        external_chat_id=None,
                        initial_vars={"cron_fired_at": now_utc.isoformat()},
                    )
                    fired += 1
                    logger.info(
                        "cron fired playbook=%s exec=%s",
                        pb.id, result.get("execution_id"),
                    )
                    # Atualiza last_fired_at em trigger_data
                    data["last_fired_at"] = now_utc.isoformat()
                    import json as _json

                    await db.execute(
                        sql_text_update_trigger(),
                        {"data": _json.dumps(data), "id": idx.id},
                    )
                    await db.commit()
            except Exception:
                logger.exception("cron fire falhou playbook=%s", pb.id)

    if fired:
        logger.info("fire_cron: %s playbooks disparados", fired)


def sql_text_update_trigger():
    """Helper pra UPDATE JSONB em trigger_data."""
    from sqlalchemy import text as sql_text

    return sql_text(
        "UPDATE ta_playbook_trigger_index SET trigger_data = CAST(:data AS jsonb) WHERE id = :id"
    )


# Singleton scheduler
_scheduler: AsyncIOScheduler | None = None


async def sla_watch_job() -> None:
    """Alerta quando um cliente está esperando resposta humana há mais que o SLA.

    Mira conversas `handed_off` (humano assumiu) cuja última mensagem é do cliente
    e está parada há > `sla_minutes` (param por tenant; 0/ausente = desligado).
    Cria TaNotification(category='sla') + alerta externo, 1x por espera
    (anti-spam via `sla_alerted_at`)."""
    try:
        from services import team_alert

        async with db_context() as db:
            now = _now_utc_naive()
            convs = (
                await db.execute(
                    select(TaConversation)
                    .where(TaConversation.status == "handed_off")
                    .limit(300)
                )
            ).scalars().all()
            if not convs:
                return

            agent_ids = {c.agent_id for c in convs}
            agent_rows = (
                await db.execute(
                    select(TaAgent.id, TaAgent.tenant_id).where(TaAgent.id.in_(agent_ids))
                )
            ).all()
            agent_tenant = {aid: tid for aid, tid in agent_rows}

            tenant_ids = set(agent_tenant.values())
            sla_rows = (
                await db.execute(
                    select(TaRuntimeParam.escopo_id, TaRuntimeParam.value).where(
                        TaRuntimeParam.escopo == "tenant",
                        TaRuntimeParam.escopo_id.in_(tenant_ids),
                        TaRuntimeParam.key == "sla_minutes",
                    )
                )
            ).all()
            sla_by_tenant: dict[int, int] = {}
            for tid, val in sla_rows:
                try:
                    sla_by_tenant[tid] = int(val)
                except (TypeError, ValueError):
                    sla_by_tenant[tid] = 0

            alerted = 0
            for c in convs:
                tenant_id = agent_tenant.get(c.agent_id)
                mins = sla_by_tenant.get(tenant_id, 0) if tenant_id else 0
                if not mins or not c.last_message_at:
                    continue
                waited_min = (now - c.last_message_at).total_seconds() / 60.0
                if waited_min < mins:
                    continue
                # já alertou esta espera? (sla_alerted_at >= última msg)
                if c.sla_alerted_at and c.sla_alerted_at >= c.last_message_at:
                    continue
                # última mensagem é do cliente? (senão não está esperando)
                last_role = (
                    await db.execute(
                        select(TaMessageLog.role)
                        .where(TaMessageLog.conversation_id == c.id)
                        .order_by(TaMessageLog.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                if last_role != "user":
                    continue

                nome = c.contact_name or "Cliente"
                titulo = f"Cliente esperando há {int(waited_min)} min: {nome}"
                db.add(
                    TaNotification(
                        tenant_id=tenant_id,
                        agent_id=c.agent_id,
                        conversation_id=c.id,
                        category="sla",
                        queue="atendimento",
                        title=titulo,
                        body=f"Sem resposta há {int(waited_min)} min (SLA {mins} min).",
                        payload_json={"reason": "sla", "waited_min": int(waited_min), "contato": nome},
                        status="unread",
                    )
                )
                c.sla_alerted_at = now
                await db.commit()
                try:
                    await team_alert.dispatch_team_alert(
                        db, tenant_id=tenant_id, agent_id=c.agent_id,
                        category="sla", title=titulo,
                        summary=f"⏰ Sem resposta há {int(waited_min)} min (SLA {mins} min).",
                    )
                except Exception:
                    logger.exception("team_alert SLA falhou conv=%s", c.id)
                alerted += 1

            if alerted:
                logger.info("sla_watch: %s alertas de SLA disparados", alerted)
    except Exception:
        logger.exception("sla_watch_job falhou")


async def mirror_pet_conversations_job() -> None:
    """Espelha as conversas de WhatsApp dos agentes conectados ao Hovio Pet de volta
    pro Pet, pra o petshop ver o atendimento da IA no próprio painel ('Conversas').

    Push periódico (NÃO toca o hot-path de mensagem). Janela de 20min; o Pet deduplica
    por (conversa, criadaEm), então reenvio é inofensivo. Best-effort: falha só loga."""
    try:
        import httpx

        from core.encryption import decrypt
        from models import TaToolProvider
        from services import oauth_connect

        wa_kinds = ("whatsapp", "whatsapp_cloud")
        async with db_context() as db:
            providers = (
                await db.execute(
                    select(TaToolProvider).where(
                        TaToolProvider.enabled.is_(True),
                        TaToolProvider.mcp_server_url.like("%pet.hovio.com.br%"),
                    )
                )
            ).scalars().all()
            if not providers:
                return

            now = _now_utc_naive()
            since = now - timedelta(minutes=20)

            for provider in providers:
                try:
                    await oauth_connect.ensure_fresh_token(db, provider)
                    if not provider.bearer_enc:
                        continue
                    token = decrypt(provider.bearer_enc)
                    base = provider.mcp_server_url.split("/api/mcp")[0]
                    url = f"{base}/api/agent/mirror"
                    agente = await db.get(TaAgent, provider.agent_id)
                    agente_nome = (agente.nome if agente else None) or "Assistente"
                    agente_foto = (getattr(agente, "avatar_url", None) if agente else None) or None

                    convs = (
                        await db.execute(
                            select(TaConversation)
                            .where(
                                TaConversation.agent_id == provider.agent_id,
                                TaConversation.connector_kind.in_(wa_kinds),
                                TaConversation.last_message_at.isnot(None),
                                TaConversation.last_message_at > since,
                            )
                            .limit(100)
                        )
                    ).scalars().all()
                    if not convs:
                        continue

                    payload_msgs: list[dict] = []
                    for c in convs:
                        tel = re.sub(r"\D", "", (c.external_id or "").split("@")[0])
                        if not tel:
                            continue
                        rows = (
                            await db.execute(
                                select(TaMessageLog)
                                .where(
                                    TaMessageLog.conversation_id == c.id,
                                    TaMessageLog.created_at > since,
                                    TaMessageLog.role.in_(("user", "assistant", "agent")),
                                    TaMessageLog.content.isnot(None),
                                )
                                .order_by(TaMessageLog.id.asc())
                                .limit(80)
                            )
                        ).scalars().all()
                        for m in rows:
                            payload_msgs.append(
                                {
                                    "telefone": tel,
                                    "nome": c.contact_name,
                                    "papel": "user" if m.role == "user" else "assistant",
                                    "conteudo": m.content,
                                    "criadaEm": m.created_at.isoformat() + "Z",
                                }
                            )
                    if not payload_msgs:
                        continue

                    async with httpx.AsyncClient(timeout=20) as cli:
                        r = await cli.post(
                            url,
                            headers={"Authorization": f"Bearer {token}"},
                            json={
                                "messages": payload_msgs,
                                "agente_nome": agente_nome,
                                "agente_foto_url": agente_foto,
                            },
                        )
                    if r.status_code >= 400:
                        logger.warning(
                            "mirror_pet: push %s falhou %s: %s", url, r.status_code, r.text[:200]
                        )
                    else:
                        logger.info(
                            "mirror_pet: provider=%s convs=%s msgs=%s ok",
                            provider.id, len(convs), len(payload_msgs),
                        )
                except Exception:
                    logger.exception("mirror_pet: provider=%s falhou", provider.id)
    except Exception:
        logger.exception("mirror_pet_conversations_job falhou")


async def _bloqueado_ou_descartado(db, conv: TaConversation) -> bool:
    """22/12/2026 (CCDA) — número bloqueado pela equipe no oficial, ou contato que o CRM jogou fora: o follow-up
    (cadência e nudge único) não insiste. Best-effort no CRM, como a visita marcada."""
    from services import bloqueio_whatsapp as _bloq
    from services.callbacks import _contato_descartado

    if await _bloq.esta_bloqueado(db, conv.connector_id, conv.external_id):
        return True
    return await _contato_descartado(db, conv)


async def _no_horario_da_ia(db, conv: TaConversation) -> bool:
    """O número da conversa está no horário da IA? (10/11/2026). Na dúvida, sim — o envio
    tem as outras travas; um erro de leitura aqui não pode parar a cadência inteira."""
    try:
        from services import proactive
        from services.agent_runtime import ia_no_horario

        conn = await proactive.conector_da_conversa(db, conv)
        return conn is None or ia_no_horario(conn)
    except Exception:  # noqa: BLE001
        logger.exception("followup: leitura do horário da IA falhou conv=%s", conv.id)
        return True


async def _send_proactive(db, conv: TaConversation, text_content: str) -> bool:
    """Envia uma mensagem proativa (follow-up) pro contato da conversa, via connector.

    Mecânica extraída pra `services.proactive` (reusada pelo endpoint interno
    /internal/proactive-whatsapp)."""
    from services import proactive

    # 🚨 Segunda trava (07/10/2026): número em registro é da consultora — o
    # sistema não fala por ele. A primeira trava é a seleção (`_agentes_que_falam`).
    if await proactive.conversa_e_registro(db, conv):
        logger.warning("followup: conversa %s e de numero em registro — envio barrado", conv.id)
        return False
    # Pelo número DA CONVERSA, não pelo primeiro número do agente.
    conn = await proactive.conector_da_conversa(db, conv)
    if not conn:
        return False
    # Terceira trava (10/11/2026): número com o botão «IA ligada» desligado não manda follow-up.
    if not getattr(conn, "ia_ligada", True):
        logger.info("followup: número %s com a IA desligada — envio barrado (conv %s)", conn.id, conv.id)
        return False
    return await proactive.send_text_via_connector(conn, conv.external_id, text_content)


def _agentes_que_falam(tenant_id: int):
    """Agentes do tenant que PODEM mandar follow-up — todos, menos o «Registro (sem IA)».

    🚨 07/10/2026: o follow-up selecionava conversa por «qualquer agente do
    tenant», e o agente-sistema que segura os números das consultoras entrava
    junto. Com `followup_enabled` ligado (o caso do CCDA), a família que parasse
    de responder à consultora receberia a cascata inteira pelo celular dela.
    """
    return select(TaAgent.id).where(
        TaAgent.tenant_id == tenant_id,
        or_(TaAgent.template_kind.is_(None), TaAgent.template_kind != "registro"),
    )


def _sem_atendimento_humano(now):
    """Filtro: o CONTATO não pode ter atendimento humano em curso.

    🚨 Quando uma conversa vira `handed_off`, a próxima mensagem do mesmo contato
    abre uma conversa NOVA (`active`, sem histórico). O follow-up enxergava só
    essa nova e disparava a etapa 1 da cadência — a mensagem de PRIMEIRO contato
    — para quem já estava negociando e já tinha recebido preço. Foi exatamente o
    que aconteceu com o CCDA (conversa 210 `handed_off` com 12 mensagens ×
    conversa 212 `active` com 4).

    Enquanto existir conversa entregue a humano nos últimos 7 dias, o bot cala.
    """
    outra = aliased(TaConversation)
    return ~(
        select(outra.id)
        .where(
            outra.external_id == TaConversation.external_id,
            outra.agent_id == TaConversation.agent_id,
            outra.status == "handed_off",
            outra.last_message_at >= now - timedelta(days=7),
        )
        .exists()
    )


# 11/11/2026 — WhatsApp OFICIAL (Cloud API): texto livre só sai dentro da janela de 24 h que a
# última mensagem do CONTATO abriu. Fora dela a Meta recusa (131047) — e a conversa aberta por
# DISPARO de modelo não tem janela nenhuma: o contato ainda não escreveu. Sem este filtro, as
# conversas de um disparo de 5.000 entravam no follow-up, falhavam na Meta e ocupavam o teto de
# conversas por ciclo, deixando de fora quem podia de fato receber. Outros canais não mudam.
JANELA_CLOUD = timedelta(hours=24)


def _janela_cloud_aberta(now):
    """Filtro: conversa que não é do WhatsApp oficial, OU que teve mensagem do contato nas 24 h."""
    contato_recente = (
        select(TaMessageLog.id)
        .where(
            TaMessageLog.conversation_id == TaConversation.id,
            TaMessageLog.role == "user",
            TaMessageLog.created_at >= now - JANELA_CLOUD,
        )
        .exists()
    )
    return or_(TaConversation.connector_kind != "whatsapp_cloud", contato_recente)


async def _avisar_fora_da_janela(db, tenant_id: int, threshold, now) -> None:
    """Loga quantas conversas do WhatsApp oficial ficaram fora do follow-up por janela fechada.
    Só aviso: falha aqui nunca para a cadência."""
    try:
        n = (
            await db.execute(
                select(func.count())
                .select_from(TaConversation)
                .where(
                    TaConversation.agent_id.in_(_agentes_que_falam(tenant_id)),
                    TaConversation.status == "active",
                    TaConversation.last_message_at < threshold,
                    TaConversation.connector_kind == "whatsapp_cloud",
                    ~_janela_cloud_aberta(now),
                )
            )
        ).scalar()
        if n:
            logger.info(
                "followup: tenant %s — %s conversa(s) do WhatsApp oficial sem mensagem do contato nas "
                "últimas 24 h: puladas (texto livre seria recusado pela Meta, 131047)",
                tenant_id, n,
            )
    except Exception:  # noqa: BLE001
        logger.warning("followup: contagem da janela do WhatsApp oficial falhou tenant=%s", tenant_id, exc_info=True)


# Tenants com a cascata por origem DESLIGADA. Vazio = todos ligados — a cascata
# por origem é melhor que a genérica em qualquer caso. A lista existe para poder
# desligar num tenant específico sem mexer em código.
_CASCATAS_DESLIGADAS: set[int] = set()


def _cascatas_ligadas(tenant_id: int) -> bool:
    return tenant_id not in _CASCATAS_DESLIGADAS


async def _ultima_fala_do_agente(db, conversation_id: int) -> str | None:
    """Última mensagem que o AGENTE enviou nesta conversa.

    É o que identifica onde a família parou: o script é literal (a "Regra zero"
    da persona), então o texto da última fala diz qual pergunta ficou sem
    resposta.

    11/11/2026 — callback (services/callbacks.py) não conta: o fechamento «Antes de
    matricular…» sai sozinho 90 min depois e não diz onde a família parou. Sem este
    filtro a cascata leria o fechamento e cairia sempre na origem neutra.
    """
    from models import TaMessageLog
    from services.callbacks import MARCA_CALLBACK

    return (
        await db.execute(
            select(TaMessageLog.content)
            .where(
                TaMessageLog.conversation_id == conversation_id,
                TaMessageLog.role == "assistant",
                or_(TaMessageLog.model_used.is_(None), ~TaMessageLog.model_used.like(f"{MARCA_CALLBACK}%")),
            )
            .order_by(TaMessageLog.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _cascata_contexto(db, conv) -> dict:
    """O que o card sabe e que muda o TEXTO do 1º disparo.

    A origem 3 tem nove variantes, uma por categoria de motivo, e a categoria
    mora no card. Sem esta leitura o reengajamento cai sempre no texto neutro —
    que é justamente o que o documento v3 veio corrigir.

    🚨 Best-effort: CRM fora do ar não pode impedir o reengajamento. Sem contexto
    o texto sai neutro, que é o erro seguro.
    """
    try:
        import httpx

        from services.agenda_tools import _base_url, get_agenda_slug

        slug = await get_agenda_slug(db, conv.agent_id)
        telefone = (conv.external_id or "").split("@")[0]
        if not slug or not telefone:
            return {}
        async with httpx.AsyncClient(timeout=10.0) as cli:
            r = await cli.get(
                f"{_base_url()}/{slug}/cascata-contexto", params={"telefone": telefone}
            )
        return r.json() if r.status_code < 400 else {}
    except Exception:  # noqa: BLE001
        logger.debug("followup: contexto da cascata indisponivel (conv %s)", conv.id)
        return {}


async def _registrar_cascata(db, conv, *, campos: dict, perda: str | None = None) -> None:
    """Grava o eixo 5 no card e, no encerramento, tira o card do funil.

    🚨 Best-effort e silencioso: se o CRM estiver fora, o reengajamento JÁ
    aconteceu e a família já recebeu a mensagem. Falhar aqui não pode desfazer
    isso nem provocar reenvio no ciclo seguinte.
    """
    try:
        import httpx

        from services.agenda_tools import _base_url, get_agenda_slug

        slug = await get_agenda_slug(db, conv.agent_id)
        telefone = (conv.external_id or "").split("@")[0]
        if not slug or not telefone:
            return
        corpo = {"telefone": telefone, "campos": campos}
        if perda:
            corpo["perda"] = perda
        async with httpx.AsyncClient(timeout=10.0) as cli:
            r = await cli.post(f"{_base_url()}/{slug}/cascata", json=corpo)
        if r.status_code >= 400:
            logger.info("followup: cascata nao registrou (conv %s): %s", conv.id, r.text[:120])
        else:
            logger.info(
                "followup: conversa %s -> tentativa %s%s",
                conv.id, campos.get("tentativa_reengajamento"),
                " + PERDA" if perda else "",
            )
    except Exception:  # noqa: BLE001
        logger.warning("followup: falha ao registrar cascata da conversa %s", conv.id, exc_info=True)


async def followup_inactivity_job() -> None:
    """Follow-up por inatividade: conversa 'active' parada > N horas → 1 nudge.

    Fecha o gap do "Follow-up" aposentado do CRM (Fase 4). Config por tenant
    (TaRuntimeParam scope=tenant): followup_enabled='true', followup_hours='24',
    followup_message. Idempotente via last_followup_at (reseta quando entra msg
    nova). DESLIGADO por padrão (enabled != 'true') → seguro.
    """
    DEFAULT_MSG = "Oi! Vi que nossa conversa parou — posso te ajudar com mais alguma coisa? 😊"
    import json as _json
    from zoneinfo import ZoneInfo as _ZoneInfo

    try:
        async with db_context() as db:
            now = _now_utc_naive()
            enabled = (
                await db.execute(
                    select(TaRuntimeParam.escopo_id).where(
                        TaRuntimeParam.escopo == "tenant",
                        TaRuntimeParam.key == "followup_enabled",
                        TaRuntimeParam.value == "true",
                    )
                )
            ).scalars().all()
            if not enabled:
                return
            cfg_rows = (
                await db.execute(
                    select(TaRuntimeParam.escopo_id, TaRuntimeParam.key, TaRuntimeParam.value).where(
                        TaRuntimeParam.escopo == "tenant",
                        TaRuntimeParam.escopo_id.in_(enabled),
                        TaRuntimeParam.key.in_(["followup_hours", "followup_message", "followup_cadence"]),
                    )
                )
            ).all()
            hours_by: dict[int, int] = {}
            msg_by: dict[int, str] = {}
            cadence_by: dict[int, list] = {}
            for tid, key, val in cfg_rows:
                if key == "followup_hours":
                    try:
                        hours_by[tid] = max(1, int(val))
                    except (TypeError, ValueError):
                        pass
                elif key == "followup_message":
                    msg_by[tid] = val
                elif key == "followup_cadence":
                    # Cadência multi-etapa: JSON [{"h": horas desde a última msg da
                    # família (cumulativo), "msg": texto}, ...]. Presente e válida,
                    # substitui o nudge único do tenant (D+1/D+3/D+7/D+10 etc).
                    try:
                        parsed = [
                            {"h": float(s["h"]), "msg": str(s["msg"]).strip()}
                            for s in _json.loads(val or "[]")
                            if str(s.get("msg", "")).strip() and float(s.get("h", 0)) > 0
                        ]
                        if parsed:
                            cadence_by[tid] = sorted(parsed, key=lambda s: s["h"])
                    except (TypeError, ValueError, KeyError):
                        logger.warning("followup_cadence inválida tenant=%s", tid)

            # Cadência só roda em dia útil / horário comercial (America/Sao_Paulo) —
            # follow-up de madrugada queima o contato. O nudge único legado mantém
            # o comportamento de sempre.
            agora_sp = datetime.now(_ZoneInfo("America/Sao_Paulo"))
            dia_util_comercial = agora_sp.isoweekday() <= 5 and 8 <= agora_sp.hour < 18

            sent_total = 0
            for tid in enabled:
                cadence = cadence_by.get(tid)
                if cadence:
                    if not dia_util_comercial:
                        continue
                    threshold = now - timedelta(hours=cadence[0]["h"])
                    convs = (
                        await db.execute(
                            select(TaConversation)
                            .where(
                                TaConversation.agent_id.in_(
                                    _agentes_que_falam(tid)
                                ),
                                TaConversation.status == "active",
                                TaConversation.last_message_at < threshold,
                                _sem_atendimento_humano(now),
                                _janela_cloud_aberta(now),
                            )
                            .limit(100)  # cap defensivo por tick
                        )
                    ).scalars().all()
                    await _avisar_fora_da_janela(db, tid, threshold, now)
                    houve = False
                    for conv in convs:
                        step = conv.followup_step or 0
                        if conv.last_followup_at and conv.last_message_at > conv.last_followup_at:
                            step = 0  # a família respondeu depois do último nudge — recomeça
                        # 🚨 CASCATA POR ORIGEM. A cadência do tenant é o
                        # ritmo; o TEXTO vem de onde a família parou, lido da
                        # última fala do agente. Sem isto, quem parou na escolha
                        # da data recebe "vi que você demonstrou interesse" — e
                        # para quem já conversou isso lê como se o colégio
                        # tivesse esquecido a conversa.
                        passos_cascata = None
                        origem = None
                        ctx = {}
                        if _cascatas_ligadas(tid):
                            ultima = await _ultima_fala_do_agente(db, conv.id)
                            origem = _cascatas.identificar_origem(ultima)
                            # A categoria do motivo mora no CARD, não na conversa —
                            # é ela que escolhe qual dos nove textos da origem 3 sai.
                            ctx = await _cascata_contexto(db, conv)
                            # 🚨 Visita marcada NÃO é silêncio (08/09/2026). O Marcos
                            # confirmou a visita para 09/09 às 10h e no dia seguinte
                            # recebeu "vi que você demonstrou interesse, prefere que
                            # eu te ligue?". Quem tem visita marcada recebe o lembrete
                            # da visita (D-2, véspera), não a cascata. O CRM é quem
                            # sabe: etapa de visita agendada, agendamento futuro ou
                            # visita_em no futuro. Sem contexto (CRM fora), segue —
                            # é o erro seguro do best-effort.
                            if ctx.get("visita_marcada"):
                                logger.info(
                                    "followup: conv %s pulada — visita marcada (%s)",
                                    conv.id, ctx.get("visita_em") or ctx.get("etapa"),
                                )
                                continue
                            passos_cascata = _cascatas.passos(
                                origem, ctx.get("categoria_motivo")
                            )

                        efetiva = passos_cascata or cadence
                        if step >= len(efetiva):
                            continue  # cadência esgotada (encerramento já foi)
                        if now < conv.last_message_at + timedelta(hours=efetiva[step]["h"]):
                            continue  # etapa ainda não venceu
                        if step > 0 and conv.last_followup_at and now < conv.last_followup_at + timedelta(hours=20):
                            continue  # espaçamento mínimo: conversa velha não leva a cadência inteira de uma vez
                        passo = efetiva[step]
                        msg = passo["msg"]
                        perda = passo.get("perda")
                        # 🚨 O encerramento (D+13) NÃO manda mensagem: a despedida
                        # já saiu no D+10. Ele só registra a perda — e por isso é
                        # tratado aqui, antes de tudo que existe para enviar.
                        if perda and not msg:
                            conv.followup_step = step + 1
                            conv.last_followup_at = now
                            await db.commit()
                            await _registrar_cascata(
                                db, conv,
                                campos={"tentativa_reengajamento": str(passo.get("tentativa") or ""),
                                        "status_atendimento": "PERDIDO"},
                                perda=perda,
                            )
                            houve = True
                            continue
                        # 22/12/2026 — número bloqueado pela equipe, ou contato que o CRM jogou fora (card perdido
                        # como «Clicou errado» / na lixeira, sem outro aberto): não insiste. Fica DEPOIS do
                        # encerramento (que só registra a perda, sem mensagem) e CONSOME a etapa sem enviar —
                        # senão a conversa voltava a cada tique com uma consulta ao CRM (revisão 22/12).
                        if await _bloqueado_ou_descartado(db, conv):
                            logger.info(
                                "followup: conv %s etapa %s pulada — número bloqueado ou contato descartado",
                                conv.id,
                                step,
                            )
                            conv.followup_step = step + 1
                            conv.last_followup_at = now
                            await db.commit()
                            continue
                        # 10/11/2026 — fora do horário da IA do número: espera o horário
                        # abrir, SEM consumir a etapa (a marca logo abaixo a consumiria).
                        if not await _no_horario_da_ia(db, conv):
                            continue
                        nome = (conv.contact_name or "").strip().split(" ")[0]
                        if nome:
                            msg = msg.replace("{nome}", nome)
                        else:
                            msg = msg.replace(", {nome}", "").replace("{nome}", "").replace("  ", " ")
                        # 🚨 MARCA ANTES DE ENVIAR. A marca vinha depois do envio,
                        # e nessa janela (deploy roda 2 containers por alguns
                        # segundos) o mesmo nudge saía duas vezes — medido: 4,6ms
                        # entre as duas. Perder um ciclo é invisível; mandar duas
                        # vezes pro cliente, não.
                        conv.followup_step = step + 1
                        conv.last_followup_at = now
                        await db.commit()
                        if await _send_proactive(db, conv, msg):
                            db.add(TaMessageLog(conversation_id=conv.id, role="assistant", content=msg))
                            sent_total += 1
                            houve = True
                            # O contador de tentativa do desenho. Ele DEIXOU de ser
                            # coluna do funil: cinco colunas de "Tentativa de
                            # Contato" diziam onde o card estava quando o que
                            # contavam era quantas vezes tentamos falar. Virou
                            # campo, e o card fica onde a família chegou.
                            if passos_cascata:
                                campos = {
                                    "tentativa_reengajamento": str(passo.get("tentativa") or ""),
                                    "status_atendimento": "EM_REENGAJAMENTO",
                                }
                                if origem:
                                    campos["origem_da_cascata"] = str(origem)
                                # Só na origem 3 o contexto muda o texto — gravar
                                # nas outras poluiria o card com informação que
                                # não decidiu nada.
                                if origem == 3 and ctx.get("categoria_motivo"):
                                    campos["contexto_reengajamento"] = str(ctx["categoria_motivo"])
                                await _registrar_cascata(db, conv, campos=campos)
                    if houve:
                        await db.commit()
                    continue

                # ── modo legado: 1 nudge único por período de silêncio ──
                threshold = now - timedelta(hours=hours_by.get(tid, 24))
                message = (msg_by.get(tid) or DEFAULT_MSG).strip() or DEFAULT_MSG
                convs = (
                    await db.execute(
                        select(TaConversation)
                        .where(
                            TaConversation.agent_id.in_(
                                _agentes_que_falam(tid)
                            ),
                            TaConversation.status == "active",
                            TaConversation.last_message_at < threshold,
                            or_(
                                TaConversation.last_followup_at.is_(None),
                                TaConversation.last_followup_at < TaConversation.last_message_at,
                            ),
                            _sem_atendimento_humano(now),
                            _janela_cloud_aberta(now),
                        )
                        .limit(50)  # cap defensivo por tick
                    )
                ).scalars().all()
                await _avisar_fora_da_janela(db, tid, threshold, now)
                for conv in convs:
                    if not await _no_horario_da_ia(db, conv):
                        continue  # fora do horário da IA do número: tenta no próximo ciclo
                    if await _bloqueado_ou_descartado(db, conv):
                        # 22/12/2026 — mesma trava da cadência; marca o período como feito, sem enviar
                        logger.info("followup: conv %s pulada — número bloqueado ou contato descartado", conv.id)
                        conv.last_followup_at = now
                        await db.commit()
                        continue
                    conv.last_followup_at = now  # claim antes do envio (ver acima)
                    await db.commit()
                    if await _send_proactive(db, conv, message):
                        db.add(TaMessageLog(conversation_id=conv.id, role="assistant", content=message))
                        sent_total += 1
                if convs:
                    await db.commit()
            if sent_total:
                logger.info("followup_inactivity: %s nudges enviados", sent_total)
    except Exception:
        logger.exception("followup_inactivity_job falhou")


async def callbacks_job() -> None:
    """Callbacks por agente (11/11/2026, CCDA): mensagens com hora marcada depois de uma fala do
    agente — «a proposta fez sentido?» 30 min depois do link do valor, o vídeo do tour depois de 1 h
    sem resposta, o fechamento. Configuração e regras em services/callbacks.py. Agente sem a chave
    `callbacks` não entra: o ciclo termina numa consulta."""
    try:
        from services import callbacks

        async with db_context() as db:
            r = await callbacks.rodar_ciclo(db)
        if r.get("enviados"):
            logger.info("callbacks: %s passo(s) enviado(s) — bloqueados %s", r["enviados"], r.get("bloqueados"))
    except Exception:
        logger.exception("callbacks_job falhou")


async def crm_historico_whatsapp_job() -> None:
    """Mensagens automáticas do WhatsApp oficial (disparo, modelo, callback) e se a família recebeu e
    LEU — no histórico do card do CRM (12/11/2026). Regras em services/crm_historico_whatsapp.py."""
    try:
        from services import crm_historico_whatsapp

        async with db_context() as db:
            r = await crm_historico_whatsapp.rodar_ciclo(db)
        if r.get("levados"):
            logger.info("crm_historico_whatsapp: %s status levado(s) ao CRM", r["levados"])
    except Exception:
        logger.exception("crm_historico_whatsapp_job falhou")


async def crm_primeira_resposta_job() -> None:
    """A cada 15 min: a hora da 1ª mensagem do contato e a da 1ª mensagem de uma PESSOA da equipe, por conversa
    com card, para o CRM medir a 1ª resposta humana (30/11/2026, M7, regra 18.3). Desligado sem a env
    `CRM_PRIMEIRA_RESPOSTA_ATIVA` — aí a rodada termina sem consulta. Regras em services/crm_primeira_resposta.py."""
    try:
        from services import crm_primeira_resposta

        if not crm_primeira_resposta.ligado():
            return
        async with db_context() as db:
            r = await crm_primeira_resposta.rodar_ciclo(db)
        if r.get("itens") or r.get("falhas"):
            logger.info("crm_primeira_resposta: %s", r)
    except Exception:
        logger.exception("crm_primeira_resposta_job falhou")


async def _job_lock(name: str, ttl: int) -> bool:
    """Lock Redis por tick — com >1 worker, só quem pega o lock roda o job.
    TTL < intervalo do job → próximo tick re-disputa (auto-recupera se 1 worker cai).
    Fail-open: se o Redis estiver fora, deixa rodar (melhor o job rodar do que parar)."""
    try:
        import redis.asyncio as redis_async

        from core.config import get_settings

        r = redis_async.from_url(get_settings().redis_url, decode_responses=True)
        try:
            ok = await r.set(f"tier-agent:sched:{name}", "1", nx=True, ex=ttl)
        finally:
            await r.aclose()
        return bool(ok)
    except Exception:
        # Fail-open COM ALARME: sem lock, cada worker do uvicorn roda o job e o cliente
        # recebe mensagem em dobro. Foi exatamente este except, mudo, que escondeu por
        # semanas um ImportError (`settings` não existe em core.config — o certo é
        # get_settings) e dobrou todo disparo automático. Nunca silenciar aqui.
        logger.warning(
            "_job_lock %s: lock Redis indisponível — fail-open, job pode rodar em dobro",
            name,
            exc_info=True,
        )
        return True


def _locked(job, name: str, ttl: int):
    """Envolve um job async com o lock por tick (anti-duplicação multi-worker)."""

    async def wrapper() -> None:
        if not await _job_lock(name, ttl):
            return
        await job()

    wrapper.__name__ = f"{getattr(job, '__name__', name)}_locked"
    return wrapper


def init_scheduler() -> AsyncIOScheduler:
    global _scheduler
    if _scheduler is not None:
        return _scheduler

    sched = AsyncIOScheduler(timezone="UTC")
    sched.add_job(
        _locked(resume_waiting_playbooks_job, "resume_waiting", 25),
        trigger=IntervalTrigger(seconds=30),
        id="resume_waiting_playbooks",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(fire_cron_triggers_job, "fire_cron", 55),
        trigger=IntervalTrigger(seconds=60),
        id="fire_cron_triggers",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(sla_watch_job, "sla_watch", 110),
        trigger=IntervalTrigger(seconds=120),
        id="sla_watch",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(mirror_pet_conversations_job, "mirror_pet", 50),
        trigger=IntervalTrigger(seconds=60),
        id="mirror_pet_conversations",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(followup_inactivity_job, "followup_inactivity", 280),
        trigger=IntervalTrigger(seconds=300),
        id="followup_inactivity",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(callbacks_job, "callbacks", 50),
        trigger=IntervalTrigger(seconds=60),
        id="callbacks",
        replace_existing=True,
        max_instances=1,
    )
    sched.add_job(
        _locked(crm_historico_whatsapp_job, "crm_historico_whatsapp", 100),
        trigger=IntervalTrigger(seconds=120),
        id="crm_historico_whatsapp",
        replace_existing=True,
        max_instances=1,
    )
    # 1ª rodada 15 min depois de subir (o IntervalTrigger não dispara no start): nunca no startup.
    sched.add_job(
        _locked(crm_primeira_resposta_job, "crm_primeira_resposta", 850),
        trigger=IntervalTrigger(seconds=900),
        id="crm_primeira_resposta",
        replace_existing=True,
        max_instances=1,
    )
    sched.start()
    logger.info(
        "Scheduler iniciado: resume_waiting (30s) + fire_cron (60s) + sla_watch (120s) "
        "+ mirror_pet (60s) + followup_inactivity (300s) + callbacks (60s) [lock Redis por tick]"
    )
    _scheduler = sched
    return sched


def shutdown_scheduler() -> None:
    global _scheduler
    if _scheduler is not None:
        try:
            _scheduler.shutdown(wait=False)
        except Exception:
            logger.exception("shutdown_scheduler falhou")
        _scheduler = None
