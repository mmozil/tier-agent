"""Webhooks inbound — Tier WhatsApp Engine, Telegram, etc.

Cada webhook valida assinatura/secret, faz idempotency via TaWebhookEvent,
encaminha pra agent_runtime via tier_engine.
"""

import asyncio
import functools
import hashlib
import hmac
import logging
import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.db import get_db
from models import (
    TaConnector,
    TaPlaybook,
    TaPlaybookTriggerIndex,
    TaWebhookEvent,
)
from services import playbook_executor

logger = logging.getLogger(__name__)

# 31/10/2026 — no máximo N mensagens sendo processadas ao mesmo tempo, por processo. Cada aviso do
# WhatsApp vira uma tarefa em segundo plano com uma conexão do banco; SEM limite, uma rajada
# (simulação da conta fictícia: 900 mensagens em 3 min) esgotava o pool (10 + 20 por processo) e
# mensagens se perdiam em silêncio com TimeoutError — 1 a 2 em 900, já antes das mudanças de
# 31/10. As que passam do limite esperam a vez EM MEMÓRIA, sem segurar conexão; o resto do pool
# fica para as telas.
_PROCESSANDO_NO_MAXIMO = 15
_vagas_por_loop: dict[int, asyncio.Semaphore] = {}


def _com_vaga(fn):
    @functools.wraps(fn)
    async def _envolto(*a, **kw):
        # um semáforo por loop: o de um loop não serve em outro (os testes criam vários)
        async with _vaga():
            return await fn(*a, **kw)

    return _envolto


def _vaga():
    chave = id(asyncio.get_running_loop())
    vagas = _vagas_por_loop.get(chave)
    if vagas is None:
        vagas = _vagas_por_loop[chave] = asyncio.Semaphore(_PROCESSANDO_NO_MAXIMO)
    return vagas
settings = get_settings()

router = APIRouter(prefix="/webhooks", tags=["webhooks"])


def _verify_tier_signature(body: bytes, signature: str | None) -> bool:
    if not settings.tier_whatsapp_webhook_secret or not signature:
        return False
    expected = hmac.new(
        settings.tier_whatsapp_webhook_secret.encode(),
        body,
        hashlib.sha256,
    ).hexdigest()
    sig_clean = signature.replace("sha256=", "")
    return hmac.compare_digest(expected, sig_clean)


def _segredo_confere(enviado: str, esperado: str) -> bool:
    """Comparação em tempo constante tolerante a não-ASCII.

    `hmac.compare_digest` com `str` exige ASCII puro e levanta TypeError fora
    disso — como o valor vem de entrada não autenticada (query/header), isso
    viraria 500 em vez de 401, e um 500 já é sinal pra quem está sondando.
    """
    if not enviado or not esperado:
        return False
    return hmac.compare_digest(enviado.encode("utf-8"), esperado.encode("utf-8"))


async def _record_idempotent(
    db: AsyncSession, source: str, event_id: str, payload: dict
) -> bool:
    """Retorna True se evento já foi processado (skip)."""
    existing = await db.execute(
        select(TaWebhookEvent).where(
            TaWebhookEvent.source == source, TaWebhookEvent.event_id == event_id
        )
    )
    if existing.scalar_one_or_none():
        return True
    db.add(TaWebhookEvent(source=source, event_id=event_id, payload_json=payload))
    await db.commit()
    return False



def _desembrulhar_mensagem(msg: dict) -> dict:
    """Tira os ENVELOPES do WhatsApp até chegar na mensagem de verdade.

    🚨 Quando o chat tem **mensagens temporárias** ligadas (ou é "ver uma vez",
    ou legenda de documento), o Baileys não entrega `conversation` no topo — ele
    embrulha tudo em `ephemeralMessage.message.*`. Ler só o topo devolvia texto
    VAZIO, e aí o agente respondia sem ter o que responder: regenerava a resposta
    anterior a partir do histórico, o que na tela do cliente parece o agente
    repetindo a mesma coisa duas vezes. Foi o caso do CCDA em 19/ago.
    """
    envelopes = (
        "ephemeralMessage",
        "viewOnceMessage",
        "viewOnceMessageV2",
        "viewOnceMessageV2Extension",
        "documentWithCaptionMessage",
        "editedMessage",
    )
    for _ in range(5):  # trava anti-loop: envelope aninhado é raro, infinito é bug
        if not isinstance(msg, dict):
            return {}
        for env in envelopes:
            interno = msg.get(env)
            if isinstance(interno, dict):
                msg = interno.get("message") or interno
                break
        else:
            return msg
    return msg if isinstance(msg, dict) else {}


def _texto_de_botao(msg: dict) -> str:
    """Resposta de botão/lista também é texto do cliente, não silêncio."""
    for chave, campos in (
        ("buttonsResponseMessage", ("selectedDisplayText", "selectedButtonId")),
        ("listResponseMessage", ("title", "description")),
        ("templateButtonReplyMessage", ("selectedDisplayText", "selectedId")),
    ):
        bloco = msg.get(chave)
        if isinstance(bloco, dict):
            for campo in campos:
                if bloco.get(campo):
                    return str(bloco[campo])
            titulo = (bloco.get("singleSelectReply") or {}).get("selectedRowId")
            if titulo:
                return str(titulo)
    return ""


@router.post("/whatsapp-engine")
async def whatsapp_engine_webhook(
    request: Request,
    x_tier_signature: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Recebe eventos do Tier WhatsApp Engine.

    Payload esperado (de tier-whatsapp-engine/src/services/webhook-dispatcher.ts):
    { instanceId, tenantId, event, payload, ts }
    """
    body = await request.body()
    if not _verify_tier_signature(body, x_tier_signature):
        raise HTTPException(401, "Assinatura inválida")

    data = await request.json()
    # event_id ÚNICO por mensagem. A Engine manda o payload com `instance_id`/
    # `timestamp` (snake_case) + o evento Baileys em `data`. O código antigo lia
    # `instanceId`/`ts` (que NÃO existem) → event_id virava "None-None-messages.upsert"
    # constante → TODA mensagem após a 1ª era tratada como duplicata e ignorada.
    # Agora usa o waMessageId real (key.id), com fallbacks robustos.
    _inst = data.get("instance_id") or data.get("instanceId")
    _ts = data.get("timestamp") or data.get("ts")
    _inner = data.get("data") or data.get("payload") or {}
    _msg_id = (_inner.get("key") or {}).get("id") if isinstance(_inner, dict) else None
    # O escopo por INSTÂNCIA é obrigatório: duas instâncias pareadas no MESMO número
    # entregam o mesmo key.id — sem o prefixo, a primeira a chegar (mesmo órfã, sem
    # conector) carimba o id e a entrega legítima vira "duplicata" e morre calada
    # (incidente 31/08: tenant 15 perdeu 4 de 5 mensagens pra instância órfã do 17).
    _base_id = data.get("id") or _msg_id or f"{_ts}-{data.get('event')}"
    # 🚨 `messages.update` (edição) traz a chave da mensagem ORIGINAL — sem o carimbo
    # do evento ela casava com a entrega da própria mensagem e morria como duplicata.
    if data.get("event") == "messages.update":
        _base_id = f"upd:{_msg_id}:{_ts}"
    event_id = f"{_inst}:{_base_id}"

    if await _record_idempotent(db, "whatsapp-engine", event_id, data):
        return {"status": "duplicate", "skipped": True}

    # Webhook Engine moderno usa `instance_id` + `data` (worker); legado/dev usam `instanceId` + `payload`
    instance_id = data.get("instance_id") or data.get("instanceId")
    event = data.get("event")
    payload = data.get("data") or data.get("payload") or {}

    # Edição (21/10/2026): o Baileys avisa a mensagem editada também por
    # `messages.update`, com a chave da original e o texto novo dentro de `update`.
    if event == "messages.update" and isinstance(payload, dict):
        _alvo = payload.get("key") or {}
        _novo = _texto_editado(((payload.get("update") or {}) if isinstance(payload.get("update"), dict) else {}).get("message"))
        if _alvo.get("id") and _novo is not None:
            import asyncio as _asyncio_e

            _asyncio_e.create_task(
                _registrar_edicao(
                    instance_id=instance_id, alvo_id=_alvo.get("id"), texto=_novo, from_me=bool(_alvo.get("fromMe"))
                )
            )
            return {"status": "edit"}

    # Aceita formato Baileys real (messages.upsert) + formato legado (message/message.text)
    if event not in {"messages.upsert", "message", "message.text"}:
        logger.debug("ignorando event %s", event)
        return {"status": "ignored", "event": event}

    # Mensagens enviadas POR NÓS (fromMe=true): no modo `agente` são o eco das
    # respostas da IA (já gravadas) e continuam ignoradas; no modo `registro`
    # são a CONSULTORA respondendo pelo celular — e isso é a abordagem que o
    # registro existe para guardar (Etapa 1 do caminho A, 09/09/2026). A decisão
    # fica no processamento em background, que sabe o modo do conector.
    key = payload.get("key") or {}
    from_me = bool(key.get("fromMe"))

    # Só DM 1:1 de cliente deve chegar ao agente. Status do WhatsApp (status@broadcast),
    # canais (@newsletter), listas de transmissão (@broadcast) e grupos (@g.us) NÃO são
    # conversa — descartar ANTES de cobrar LLM / mostrar "digitando". Usa o JID autoritativo
    # (key.remoteJid), não external_chat_id (que prefere resolvedPhoneJid e mascara a origem).
    # DM legítimo é só <numero>@s.whatsapp.net ou <id>@lid (convenções do Engine).
    _raw_jid = (key.get("remoteJid") or "").lower()
    if _raw_jid.endswith("@broadcast") or _raw_jid.endswith("@newsletter") or _raw_jid.endswith("@g.us"):
        logger.info("webhook Engine ignorado remetente não-DM jid=%s", _raw_jid)
        return {"status": "ignored", "reason": "non_dm_sender", "jid": _raw_jid}

    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment

    # Extrai texto + attachments do payload Baileys
    text_content = ""
    attachments: list[ConnectorAttachment] = []

    msg = _desembrulhar_mensagem(payload.get("message") or {})
    media_url = payload.get("mediaUrl")  # URL R2 pública (pre-uploaded pelo Engine)

    # Como a conversa foi aberta (anúncio, link, busca): vai para o CRM com a mensagem.
    from services.origem_whatsapp import sinal_de_origem

    origem_canal = sinal_de_origem(msg)

    # A chave desta mensagem no WhatsApp — sem ela não se reage depois (21/10/2026).
    chave_wa = {"id": key.get("id"), "remote_jid": key.get("remoteJid"), "from_me": from_me}
    # Responder citando (09/12/2026): o contato — ou a consultora pelo celular — respondeu em cima de um balão.
    try:
        from services.citacao import citacao_do_engine

        _citacao = citacao_do_engine(msg)
        if _citacao:
            chave_wa["citacao"] = _citacao
    except Exception:  # noqa: BLE001 — a citação é enfeite; a mensagem segue
        logger.info("citacao do engine nao lida")

    # Edição (21/10/2026): `protocolMessage` de edição não é fala nova — troca o texto
    # do balão antigo. Antes caía como «mensagem vazia» e a edição sumia.
    _edicao = _edicao_do_protocolo(msg)
    if _edicao:
        import asyncio as _asyncio_ed

        _asyncio_ed.create_task(
            _registrar_edicao(instance_id=instance_id, alvo_id=_edicao[0], texto=_edicao[1], from_me=from_me)
        )
        return {"status": "edit"}

    # Reação (emoji embaixo de um balão): não é fala, é marca na mensagem-alvo.
    # Antes caía como «mensagem vazia» e sumia.
    if isinstance(msg, dict) and msg.get("reactionMessage"):
        import asyncio as _asyncio_r

        rm = msg["reactionMessage"] or {}
        _asyncio_r.create_task(
            _registrar_reacao(
                instance_id=instance_id,
                alvo_id=(rm.get("key") or {}).get("id"),
                emoji=rm.get("text") or "",
                from_me=from_me,
            )
        )
        return {"status": "reaction"}

    def _midia(kind: str, bloco: dict, mime_padrao: str | None = None) -> ConnectorAttachment:
        # 🚨 Sem `mediaUrl` o Engine não conseguiu guardar o arquivo (07/10/2026: a
        # chave do armazenamento dele estava morta desde 11/06 e TODA foto, áudio e
        # documento sumia sem rastro). A mídia entra assim mesmo, marcada — o inbox
        # mostra «não foi possível baixar» em vez de fingir que nada chegou.
        return ConnectorAttachment(
            kind=kind,
            url=media_url or None,
            mime=bloco.get("mimetype") or mime_padrao,
            name=(bloco.get("fileName") or None) if kind == "document" else None,
            erro=None if media_url else "nao_baixada",
        )

    # Texto puro (conversation) ou caption de mídia
    if isinstance(msg, dict):
        if msg.get("conversation"):
            text_content = msg["conversation"]
        elif msg.get("extendedTextMessage"):
            text_content = msg["extendedTextMessage"].get("text") or ""
            # A capinha do link vem PRONTA (quem enviou montou) — igual no WhatsApp.
            from services.previa_link import previa_do_whatsapp

            previa = previa_do_whatsapp(msg)
            if previa:
                attachments.append(
                    ConnectorAttachment(
                        kind="link",
                        url=previa["url"],
                        title=previa.get("title"),
                        description=previa.get("description"),
                        thumb=previa.get("thumb"),
                    )
                )
        elif msg.get("imageMessage"):
            text_content = msg["imageMessage"].get("caption") or ""
            attachments.append(_midia("image", msg["imageMessage"], "image/jpeg"))
        elif msg.get("videoMessage"):
            text_content = msg["videoMessage"].get("caption") or ""
            attachments.append(_midia("video", msg["videoMessage"]))
        elif msg.get("audioMessage"):
            attachments.append(_midia("audio", msg["audioMessage"]))
        elif msg.get("documentMessage"):
            text_content = msg["documentMessage"].get("caption") or ""
            attachments.append(_midia("document", msg["documentMessage"]))
        elif msg.get("stickerMessage"):
            # Figurinha: no WhatsApp é uma imagem solta, sem balão — aqui também.
            attachments.append(_midia("sticker", msg["stickerMessage"], "image/webp"))

    # Resposta de botão/lista conta como fala do cliente
    if not text_content and isinstance(msg, dict):
        text_content = _texto_de_botao(msg)

    # Fallback: formato legado/dev (payload.text/body)
    if not text_content and not attachments:
        text_content = payload.get("text") or payload.get("body") or ""

    # External chat id — preferir resolvedPhoneJid (LID → phone), fallback remoteJid
    external_chat_id = (
        payload.get("resolvedPhoneJid")
        or key.get("remoteJid")
        or payload.get("from")
        or payload.get("chat_id")
        or ""
    )
    sender_name = payload.get("pushName") or payload.get("sender_name") or payload.get("notifyName")

    if not external_chat_id:
        return {"status": "missing_fields", "event": event}

    # Áudio/mídia: a transcrição (STT local) é centralizada em
    # agent_runtime.handle_inbound_message (vale pra todos os canais). Aqui só
    # garante um placeholder pra mensagem que vem só com mídia.
    if not text_content and attachments:
        text_content = f"[{attachments[0].kind}]"

    # 🚨 MENSAGEM VAZIA NÃO VIRA TURNO. Sem isto, um tipo de mensagem que o
    # extrator não conhece chega como texto vazio, o agente não tem o que
    # responder e REGENERA a resposta anterior a partir do histórico — na tela do
    # cliente isso parece o agente repetindo a mesma coisa duas vezes (caso CCDA,
    # 19/ago: "Desculpa, engano" chegou vazio e virou a mesma resposta de novo).
    # Loga as CHAVES do payload pra o próximo tipo desconhecido aparecer no log em
    # vez de virar adivinhação.
    if not (text_content or "").strip() and not attachments:
        logger.warning(
            "webhook Engine: mensagem sem texto reconhecível chat=%s tipos=%s — ignorada",
            external_chat_id,
            list((payload.get("message") or {}).keys())[:6],
        )
        return {"status": "ignored", "reason": "empty_message"}

    # Processa em BACKGROUND (sessão de DB própria) pra devolver o 200 na hora. Se
    # processar inline, o webhook segura a resposta durante o delay + LLM + envio; o
    # Engine estoura o timeout, acha que falhou e REENVIA (loop) / o WhatsApp mostra
    # "aguardando mensagem". A idempotência (acima) já protege contra reprocessar.
    import asyncio as _asyncio

    if from_me:
        _asyncio.create_task(
            _process_engine_from_me(
                instance_id=instance_id,
                external_chat_id=external_chat_id,
                text_content=text_content,
                attachments=attachments,
                chave_wa=chave_wa,
                perfil=sender_name,
                enviada_em=_hora_do_whatsapp(payload.get("messageTimestamp")),
            )
        )
        return {"status": "accepted", "from_me": True}

    _asyncio.create_task(
        _process_engine_message(
            instance_id=instance_id,
            external_chat_id=external_chat_id,
            sender_name=sender_name,
            text_content=text_content,
            attachments=attachments,
            chave_wa=chave_wa,
            origem_canal=origem_canal,
        )
    )
    logger.info("webhook WhatsApp Engine aceito chat=%s attachments=%s", external_chat_id, len(attachments))
    return {"status": "accepted"}


@_com_vaga
async def _registrar_reacao(*, instance_id: str | None, alvo_id: str | None, emoji: str, from_me: bool) -> None:
    """Reação recebida — do contato (`from_me=False`) ou do celular da consultora —
    gravada na mensagem-alvo, achada pela chave do WhatsApp. Emoji vazio = tirou.
    Mensagem anterior às reações não tem chave: a reação dela só existe no celular."""
    from core.db import db_context
    from models import TaConversation, TaMessageLog
    from services import agent_runtime

    if not alvo_id:
        return
    try:
        async with db_context() as db:
            conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp", instance_id)
            if not conn:
                return
            alvo = (
                await db.execute(
                    select(TaMessageLog)
                    .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
                    .where(TaConversation.connector_id == conn.id, TaMessageLog.wa_message_id == alvo_id)
                    .order_by(TaMessageLog.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if alvo is None:
                return
            reacoes = dict(alvo.reacoes_json or {})
            lado = "nosso" if from_me else "contato"
            atual = (reacoes.get(lado) or {}).get("emoji")
            if from_me and atual == emoji:
                return  # eco da reação que o PAINEL acabou de mandar: já está gravada, com quem reagiu
            if emoji:
                reacoes[lado] = {"emoji": emoji, "em": datetime.utcnow().isoformat(), **({"pelo_celular": True} if from_me else {})}
            else:
                reacoes.pop(lado, None)
            alvo.reacoes_json = reacoes or None
            await db.commit()
    except Exception:
        logger.exception("reação não gravada alvo=%s", alvo_id)


_TIPO_EDICAO = (14, "14", "MESSAGE_EDIT")


def _texto_editado(bloco) -> str | None:
    """O texto NOVO de uma edição, em qualquer dos formatos que o Baileys entrega
    (`editedMessage.message`, `protocolMessage.editedMessage`, texto simples ou
    estendido). None = não é edição de texto (status, apagada, legenda de foto…)."""
    m = bloco
    for _ in range(6):  # trava anti-loop: o aninhamento real tem 3 níveis
        if not isinstance(m, dict):
            return None
        if isinstance(m.get("conversation"), str):
            return m["conversation"]
        ext = m.get("extendedTextMessage")
        if isinstance(ext, dict) and isinstance(ext.get("text"), str):
            return ext["text"]
        pm = m.get("protocolMessage")
        if isinstance(pm, dict):
            if pm.get("type") not in _TIPO_EDICAO:
                return None
            m = pm.get("editedMessage")
            continue
        em = m.get("editedMessage")
        if isinstance(em, dict):
            m = em.get("message") or em
            continue
        if isinstance(m.get("message"), dict):
            m = m["message"]
            continue
        return None
    return None


def _edicao_do_protocolo(msg) -> tuple[str, str] | None:
    """(chave da mensagem editada, texto novo) quando a mensagem é uma edição."""
    pm = msg.get("protocolMessage") if isinstance(msg, dict) else None
    if not isinstance(pm, dict) or pm.get("type") not in _TIPO_EDICAO:
        return None
    alvo = (pm.get("key") or {}).get("id")
    texto = _texto_editado({"protocolMessage": pm})
    if not alvo or texto is None:
        return None
    return alvo, texto


@_com_vaga
async def _registrar_edicao(*, instance_id: str | None, alvo_id: str | None, texto: str, from_me: bool) -> None:
    """Mensagem editada no WhatsApp — pela família (`from_me=False`) ou pelo celular
    do número — troca o texto do balão, guardando a versão anterior. O mesmo aviso
    chega duas vezes (upsert + update) e a edição feita pelo PAINEL volta como eco:
    texto igual ao que já está gravado (ou ao que o painel enviou) não faz nada."""
    from core.db import db_context
    from models import TaConversation, TaMessageLog
    from services import agent_runtime

    if not alvo_id:
        return
    try:
        async with db_context() as db:
            conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp", instance_id)
            if not conn:
                return
            alvo = (
                await db.execute(
                    select(TaMessageLog)
                    .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
                    .where(TaConversation.connector_id == conn.id, TaMessageLog.wa_message_id == alvo_id)
                    .order_by(TaMessageLog.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if alvo is None:
                return
            novo = (texto or "").strip()
            edicoes = list(alvo.edicoes_json or [])
            if novo == (alvo.content or "").strip():
                return
            if from_me and edicoes and (edicoes[-1].get("enviado") or "").strip() == novo:
                return  # eco da edição que o PAINEL acabou de mandar (com a assinatura)
            agora = datetime.utcnow()
            edicoes.append({
                "texto": alvo.content, "em": agora.isoformat(),
                "por": "celular" if from_me else "contato",
            })
            alvo.edicoes_json = edicoes
            alvo.content = novo[:8000]
            alvo.editada_em = agora
            await db.commit()
    except Exception:
        logger.exception("edição não gravada alvo=%s", alvo_id)


def _hora_do_whatsapp(carimbo) -> datetime | None:
    """`messageTimestamp` do Baileys → UTC sem fuso. Vem como número, texto ou Long `{low, high}`."""
    if isinstance(carimbo, dict):
        carimbo = carimbo.get("low")
    try:
        segundos = int(float(carimbo))
        return datetime.utcfromtimestamp(segundos) if segundos > 0 else None
    except (TypeError, ValueError, OverflowError, OSError):
        return None


@_com_vaga
async def _process_engine_from_me(
    *,
    instance_id: str | None,
    external_chat_id: str,
    text_content: str,
    attachments: list,
    chave_wa: dict | None = None,
    perfil: str | None = None,
    enviada_em: datetime | None = None,
) -> None:
    """Mensagem que SAIU pelo número (fromMe).

    Modo registro: é a consultora falando pelo celular — grava sempre.
    Modo agente (18/11/2026): pode ser o eco do que o SISTEMA mandou (IA, painel, disparo — já
    gravado) ou alguém da equipe digitando no celular do número. Antes tudo era descartado e a
    fala da equipe sumia do Agent (M7, card 30963); agora o eco é separado pela anotação do envio
    e só a fala do celular entra."""
    from core.db import db_context
    from services import agent_runtime, wa_chave

    wa_chave.definir(chave_wa, "agent")
    numero_do_perfil = None
    try:
        async with db_context() as db:
            conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp", instance_id)
            numero_do_perfil = conn.id if conn and perfil else None
            if not conn:
                return
            if (getattr(conn, "modo", None) or "agente") != "registro":
                result = await agent_runtime.registrar_fala_do_celular(
                    db, conn, instance_id=instance_id, external_chat_id=external_chat_id,
                    text_content=text_content, attachments=attachments, enviada_em=enviada_em,
                )
                if result.get("status") == "gravada":
                    logger.info("fala do celular gravada conv=%s", result.get("conversation_id"))
                elif result.get("status") == "guardada":
                    logger.info("fala do celular guardada (ainda sem conversa) connector=%s", conn.id)
                return
            result = await agent_runtime.registrar_mensagem_sem_ia(
                db, conn, connector_kind="whatsapp", external_chat_id=external_chat_id,
                sender_name=None, text_content=text_content, attachments=attachments, role="agent",
            )
            logger.info("registro fromMe gravado conv=%s", result.get("conversation_id"))
    except Exception:
        logger.exception("registro fromMe falhou chat=%s", external_chat_id)
    finally:
        # De quem é o chip? O pushName de quem ENVIA pelo número é o perfil do próprio WhatsApp
        # (31/10/2026 — o número do Paulo era o WhatsApp da Rebecca). Roda DEPOIS de a sessão
        # acima devolver a conexão: abrir uma 2ª sessão com a 1ª presa esgotou o pool numa rajada
        # de mensagens na simulação (cada tarefa segurando uma conexão e esperando outra).
        if numero_do_perfil:
            from services import perfil_numero

            await perfil_numero.observar(numero_do_perfil, perfil)


async def _ia_vai_responder(db, conn, external_chat_id: str) -> bool:
    """A IA vai responder esta mensagem? Número em registro nunca; conversa que a equipe
    assumiu (`handed_off`) também não. Na dúvida (erro de leitura), não mostra «digitando…»."""
    if (getattr(conn, "modo", None) or "agente") != "agente":
        return False
    from services.agent_runtime import ia_responde_agora

    if not ia_responde_agora(conn):  # botão «IA ligada» desligado ou fora do horário da IA (10/11/2026)
        return False
    if getattr(conn, "kind", None) == "whatsapp":
        # A equipe escreveu antes pelo celular: a conversa vai nascer pausada (23/11/2026).
        from services import fala_pendente, wa_chave

        if await fala_pendente.ha(conn.id, [external_chat_id, wa_chave.remote_jid_atual()]):
            return False
    try:
        from sqlalchemy import select as _select

        from models import TaConversation

        status = (
            await db.execute(
                _select(TaConversation.status)
                .where(TaConversation.agent_id == conn.agent_id, TaConversation.external_id == external_chat_id)
                .order_by(TaConversation.last_message_at.desc().nulls_last())
                .limit(1)
            )
        ).scalar()
    except Exception:
        return False
    return status != "handed_off"


async def _process_engine_message(
    *,
    instance_id: str | None,
    external_chat_id: str,
    sender_name: str | None,
    text_content: str,
    attachments: list,
    chave_wa: dict | None = None,
    origem_canal: dict | None = None,
) -> None:
    """Processa 1 mensagem inbound do Tier WhatsApp Engine em background, com sessão de
    DB própria — não segura o 200 do webhook (evita timeout/retry do Engine).

    Timing humano (igual ao path Cloud): pausa curta de leitura → mostra '…digitando'
    no WhatsApp do cliente → o agente gera (a latência do LLM é o tempo de digitação)
    → envia. Sem delay aditivo (era o 'demora demais') — salvo o «digitando» mínimo do agente
    (param `digitando_minimo`, 13/11/2026), que só completa o que faltar se o modelo for rápido."""
    import asyncio
    import json as _json
    import random
    import time

    from core.db import db_context
    from core.encryption import decrypt
    from services import agent_runtime, wa_chave
    from services.connectors.base import ConnectorConfig
    from services.connectors.registry import registry as _reg

    wa_chave.definir(chave_wa, "user")
    digitando_desde: float | None = None  # ver services/digitando.py
    try:
        # 1. pausa curta de "leitura" ANTES do "…digitando" — dá um respiro humano
        #    (a msg ser "lida" antes dos 3 pontinhos) sem atrasar a resposta. A latência
        #    real do LLM já faz o tempo de digitação; aqui só um respiro mínimo anti-robô.
        await asyncio.sleep(random.uniform(0.6, 1.3))

        # a vaga (limite de mensagens processando ao mesmo tempo) só começa DEPOIS do respiro:
        # esperar de propósito não precisa ocupar lugar de quem tem trabalho a fazer.
        async with _vaga(), db_context() as db:
            # 2. marca '…digitando' (3 pontinhos no WhatsApp do cliente) — SÓ quando a IA vai
            #    responder. 09/11/2026 (M7): ia em toda mensagem, inclusive no número em registro
            #    (sem IA) e na conversa que a equipe assumiu — o cliente via «digitando…» de quem
            #    não estava digitando. Mesmas regras de `handle_inbound_message`.
            wa = cfg = None
            try:
                conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp", instance_id)
                if conn and await _ia_vai_responder(db, conn, external_chat_id):
                    wa = _reg.get("whatsapp")
                    cfg = ConnectorConfig(data=_json.loads(decrypt(conn.config_json_enc)))
                    await wa.send_typing(cfg, external_chat_id, "composing")
                    digitando_desde = time.monotonic()
            except Exception:
                wa = cfg = None
                digitando_desde = None
                logger.debug("typing whatsapp-engine falhou (segue)")

            # 3+4. gera e envia (latência do LLM = tempo de digitação percebido; se o agente
            #      tem «digitando» mínimo, o runtime completa o que faltar antes de enviar)
            result = await agent_runtime.handle_inbound_message(
                db,
                connector_kind="whatsapp",
                instance_id=instance_id,
                external_chat_id=external_chat_id,
                sender_name=sender_name,
                text_content=text_content,
                attachments=attachments,
                origem_canal=origem_canal,
                digitando_desde=digitando_desde,
            )
            logger.info(
                "Engine msg processada: agent=%s status=%s",
                result.get("agent_id"), result.get("status"),
            )
            # A IA acabou não respondendo (fora do horário, guarda, erro…): desliga o «digitando…»
            # na hora, em vez de deixar os 3 pontinhos até o WhatsApp apagar sozinho.
            # 16/11/2026 — exceto quando esta mensagem cedeu a vez para a seguinte do cliente (rajada): a
            # outra ainda está gerando, e apagar o «digitando…» agora faria os pontinhos sumirem antes da resposta.
            if wa and cfg and result.get("status") not in ("agrupada", "substituida"):
                try:
                    await wa.send_typing(cfg, external_chat_id, "paused")
                except Exception:
                    logger.debug("paused whatsapp-engine falhou (segue)")
    except Exception:
        logger.exception("processamento Engine em background falhou chat=%s", external_chat_id)


# ============================================================
# WhatsApp Cloud API (oficial Meta) webhook inbound
# ============================================================
@router.get("/whatsapp-cloud")
async def whatsapp_cloud_verify(request: Request):
    """Handshake de verificação do Meta (GET hub.mode=subscribe + verify_token + challenge)."""
    import os as _os

    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    expected = _os.environ.get("WHATSAPP_CLOUD_VERIFY_TOKEN")
    if mode == "subscribe" and expected and token == expected and challenge:
        return int(challenge) if challenge.isdigit() else challenge
    raise HTTPException(403, "Verify token mismatch")


def _verify_meta_signature(body: bytes, signature: str | None) -> bool:
    """Valida HMAC SHA-256 do body com o App Secret (header X-Hub-Signature-256).
    Se WHATSAPP_CLOUD_APP_SECRET não estiver setado, não bloqueia (dev/setup)."""
    import os as _os

    # Aceita múltiplos app secrets: o app de produção (Embedded Signup) +
    # o app legado (teste Tier 92336). Cada app assina com o secret dele.
    secrets = [
        _os.environ.get("WHATSAPP_CLOUD_APP_SECRET"),
        _os.environ.get("WHATSAPP_CLOUD_APP_SECRET_LEGACY"),
    ]
    secrets = [s for s in secrets if s]
    if not secrets:
        return True  # sem secret configurado → não valida (permite setup inicial)
    if not signature:
        return False
    for secret in secrets:
        expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(expected, signature):
            return True
    return False


# ── Timing humanizado (WhatsApp Cloud) ──────────────────────────────
# Responder no mesmo instante (tique + "digitando…" imediatos) entrega que é
# bot. Aqui damos um atraso de leitura curto antes de ler/digitar; o tempo de
# geração do agente já funciona como "tempo de digitação". Faixa ajustável.
_CLOUD_READ_DELAY_MIN = 2.0  # segundos
_CLOUD_READ_DELAY_MAX = 3.2  # segundos
_BG_TASKS: set = set()


async def _baixar_midia_cloud(db, phone_number_id: str | None, midia: dict):
    """Mídia recebida no número oficial → arquivo no armazenamento, como ConnectorAttachment.
    Nunca levanta: sem token, sem download ou sem armazenamento, devolve o anexo marcado."""
    import json as _json
    import os as _os

    from core.encryption import decrypt
    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment
    from services.connectors.registry import registry as _reg

    kind = midia.get("kind") or "document"
    mime = midia.get("mime")
    nome = midia.get("name")
    try:
        conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp_cloud", phone_number_id)
        token = None
        if conn:
            token = _json.loads(decrypt(conn.config_json_enc)).get("token")
        token = token or _os.getenv("WHATSAPP_CLOUD_TOKEN")
        conteudo = None
        if token and midia.get("id"):
            conteudo = await _reg.get("whatsapp_cloud").download_media(token, midia["id"])
        if conteudo:
            return await _guardar_midia_cloud(conteudo, kind=kind, mime=mime, nome=nome)
    except Exception:
        logger.exception("mídia whatsapp-cloud não baixou kind=%s", kind)
    return ConnectorAttachment(kind=kind, mime=mime, name=nome, erro="nao_baixada")


async def _guardar_midia_cloud(conteudo: bytes, *, kind: str, mime: str | None, nome: str | None = None):
    """Bytes já baixados da Meta → armazenamento, como ConnectorAttachment. Nunca levanta:
    sem armazenamento público, devolve o anexo marcado («não foi possível baixar»).

    21/12/2026 (CCDA, Augusto: «os áudios estão chegando errado»): o áudio do oficial era
    baixado só para transcrever e jogado fora — transcrição falhou, ninguém conseguia ouvir.
    Agora o áudio passa por aqui também, com os MESMOS bytes da transcrição (um download só)."""
    from services.connectors.base import ConnectorAttachment

    try:
        from services.storage_service import storage

        ext = (mime or "").split("/")[-1].split(";")[0].strip() or "bin"
        up = await asyncio.to_thread(
            storage.upload,
            conteudo,
            folder="inbound/whatsapp-cloud",
            filename=nome or f"{kind}.{ext}",
            content_type=mime or "application/octet-stream",
        )
        if str(up.get("url") or "").startswith("http"):
            return ConnectorAttachment(kind=kind, url=up["url"], mime=mime, size_bytes=len(conteudo), name=nome)
        logger.warning("mídia cloud sem armazenamento público (%s): entra marcada", up.get("storage"))
    except Exception:
        logger.exception("mídia whatsapp-cloud não guardou kind=%s", kind)
    return ConnectorAttachment(kind=kind, mime=mime, name=nome, erro="nao_baixada")


def _citacao_da_meta(m: dict) -> dict | None:
    """Citação da mensagem do oficial — nunca derruba o webhook (09/12/2026)."""
    try:
        from services.citacao import citacao_da_meta

        return citacao_da_meta(m)
    except Exception:  # noqa: BLE001 — a citação é enfeite; a mensagem segue
        return None


@_com_vaga
async def _registrar_reacao_cloud(
    *, phone_number_id: str | None, from_id: str | None, alvo_id: str | None, emoji: str
) -> None:
    """Reação recebida no número oficial, gravada na mensagem-alvo (pelo wamid). A mensagem do
    modelo e parte das respostas não guardam o wamid — sem achar o alvo, a reação vai para a
    última mensagem NOSSA da conversa desse contato (é nela que a pessoa reage, quase sempre).
    Emoji vazio = tirou a reação. Nunca chama a IA."""
    from core.db import db_context
    from models import TaConversation, TaMessageLog
    from services import agent_runtime

    try:
        async with db_context() as db:
            conn = await agent_runtime.resolve_connector_by_instance(db, "whatsapp_cloud", phone_number_id)
            if not conn:
                return
            base = select(TaMessageLog).join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
            alvo = None
            if alvo_id:
                alvo = (
                    await db.execute(
                        base.where(TaConversation.connector_id == conn.id, TaMessageLog.wa_message_id == alvo_id)
                        .order_by(TaMessageLog.id.desc())
                        .limit(1)
                    )
                ).scalars().first()
            if alvo is None and from_id:
                alvo = (
                    await db.execute(
                        base.where(
                            TaConversation.connector_id == conn.id,
                            TaConversation.external_id == from_id,
                            TaMessageLog.role.in_(("assistant", "agent")),
                        )
                        .order_by(TaMessageLog.id.desc())
                        .limit(1)
                    )
                ).scalars().first()
            if alvo is None:
                return
            reacoes = dict(alvo.reacoes_json or {})
            if emoji:
                reacoes["contato"] = {"emoji": emoji, "em": datetime.utcnow().isoformat()}
            else:
                reacoes.pop("contato", None)
            alvo.reacoes_json = reacoes or None
            await db.commit()
    except Exception:
        logger.exception("reação whatsapp-cloud não gravada alvo=%s", alvo_id)


async def _process_cloud_message_humanized(
    *,
    phone_number_id: str | None,
    mid: str,
    from_id: str,
    sender_name: str | None,
    text_content: str,
    attachments: list,
    audio_media_id: str | None = None,
    audio_mime: str | None = None,
    midia: dict | None = None,
    descadastro: bool = False,
    descadastro_de_botao: bool = False,
    origem_canal: dict | None = None,
    citacao: dict | None = None,
) -> None:
    """Processa 1 mensagem inbound do WhatsApp Cloud com timing humano.

    Roda em background (asyncio.create_task) pra não segurar o 200 do webhook:
    1. espera um intervalo curto (leitura) — não responde no mesmo instante
    2. marca como lido + "digitando…"
    3. o agente gera a resposta (a latência do LLM já é o tempo de digitação; com o param
       `digitando_minimo` do agente, completa o que faltar do mínimo — services/digitando.py)
    4. envia

    `descadastro=True` (11/11/2026): o contato pediu para parar os disparos (botão «Parar
    Mensagem» do modelo ou «parar»/«sair»/«stop» sozinho). Grava na lista do tenant, deixa a
    mensagem na conversa, confirma UMA vez e NÃO chama a IA neste turno. Botão vale sempre; a
    palavra em texto livre só vale se a última mensagem nossa foi um modelo — senão é conversa
    normal («quer continuar ou parar?») e segue para a IA.
    """
    import asyncio
    import json as _json
    import os as _os
    import random
    import time

    from core.db import db_context
    from core.encryption import decrypt
    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment, ConnectorConfig
    from services.connectors.registry import registry as _reg

    # quando o «digitando…» foi pedido — a partir daqui conta o «digitando» mínimo do agente
    # (services/digitando.py). Fica None se não chegou a pedir: aí não há espera extra.
    digitando_desde: float | None = None
    # o áudio guardado (21/12/2026) — None = não chegou a baixar
    anexo_audio = None
    try:
        # 1. atraso de leitura — não responder no mesmo instante
        await asyncio.sleep(random.uniform(_CLOUD_READ_DELAY_MIN, _CLOUD_READ_DELAY_MAX))

        async with db_context() as db:
            # 2. marca lido + "digitando…" + (se for áudio) transcreve com token
            try:
                conn = await agent_runtime.resolve_connector_by_instance(
                    db, "whatsapp_cloud", phone_number_id
                )
                if conn:
                    cloud = _reg.get("whatsapp_cloud")
                    cfg = ConnectorConfig(data=_json.loads(decrypt(conn.config_json_enc)))
                    await cloud.mark_read_and_typing(cfg, mid)
                    digitando_desde = time.monotonic()

                    # STT: áudio do cliente → texto (baixa com token + whisper local)
                    if audio_media_id:
                        token = cfg.data.get("token") or _os.getenv("WHATSAPP_CLOUD_TOKEN")
                        if token:
                            audio_bytes = await cloud.download_media(token, audio_media_id)
                            if audio_bytes:
                                # guarda ANTES de transcrever: se a transcrição quebrar, o áudio
                                # continua na conversa para a equipe ouvir
                                anexo_audio = await _guardar_midia_cloud(audio_bytes, kind="audio", mime=audio_mime)
                                from services.voice import whisper_local

                                _tr = await whisper_local.transcribe_bytes(audio_bytes, language="pt")
                                if _tr.ok and _tr.text:
                                    text_content = _tr.text
                                    logger.info(
                                        "cloud ASR ok from=%s (%.1fs) text='%s'",
                                        from_id, _tr.duration_seconds, _tr.text[:80],
                                    )
                                else:
                                    logger.warning("cloud ASR falhou from=%s: %s", from_id, _tr.error)
                                    text_content = "[áudio não compreendido]"
            except Exception:
                logger.exception("typing/ASR whatsapp-cloud falhou (segue)")

            # 21/12/2026 — o áudio entra na conversa como anexo (o painel já toca `kind=audio`).
            # Não baixou → entra marcado, igual às fotos, em vez de sumir.
            if audio_media_id:
                attachments = list(attachments or [])
                attachments.append(
                    anexo_audio or ConnectorAttachment(kind="audio", mime=audio_mime, erro="nao_baixada")
                )

            # 13/11/2026 — foto, vídeo, documento e figurinha: baixa da Meta com o token e guarda,
            # para o painel abrir e a IA ver. Não baixou → entra marcada («não foi possível baixar»),
            # igual ao outro WhatsApp, em vez de sumir.
            if midia:
                attachments = list(attachments or [])
                attachments.append(await _baixar_midia_cloud(db, phone_number_id, midia))

            if descadastro:
                from services import disparo_oficial

                vale = descadastro_de_botao
                if not vale:
                    try:
                        vale = await disparo_oficial.ultima_nossa_foi_modelo(
                            db, phone_number_id=phone_number_id, from_id=from_id
                        )
                    except Exception:  # na dúvida é conversa normal: a IA atende
                        logger.exception("descadastro: conferência do último modelo falhou from=%s", from_id)
                        await db.rollback()
                        vale = False
                if vale:
                    await disparo_oficial.tratar_descadastro(
                        db,
                        phone_number_id=phone_number_id,
                        from_id=from_id,
                        sender_name=sender_name,
                        texto=text_content,
                    )
                    return

            # A chave da mensagem no oficial (`wamid`) — sem ela não se responde citando
            # (09/12/2026). Mesmo caminho do Engine: quem grava a mensagem do contato consome.
            from services import wa_chave as _wa_chave

            _wa_chave.definir(
                {"id": mid, "remote_jid": from_id, "from_me": False, **({"citacao": citacao} if citacao else {})},
                "user",
            )

            # 3+4. gera e envia (latência do LLM = tempo de digitação percebido; se o agente
            #      tem «digitando» mínimo, o runtime completa o que faltar antes de enviar)
            await agent_runtime.handle_inbound_message(
                db,
                connector_kind="whatsapp_cloud",
                instance_id=phone_number_id,
                external_chat_id=from_id,
                sender_name=sender_name,
                text_content=text_content,
                attachments=attachments,
                digitando_desde=digitando_desde,
                origem_canal=origem_canal,
            )
    except Exception:
        logger.exception("processamento humanizado whatsapp-cloud falhou from=%s", from_id)


@router.post("/whatsapp-cloud")
async def whatsapp_cloud_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Recebe mensagens da WhatsApp Cloud API (Meta).

    Payload Meta:
    { object: "whatsapp_business_account",
      entry: [{ changes: [{ value: {
        metadata: { phone_number_id }, contacts: [{profile:{name}, wa_id}],
        messages: [{ from, id, type, text:{body} | image/audio/document:{id,caption} }]
      }}]}]}
    """
    body = await request.body()
    sig = request.headers.get("X-Hub-Signature-256")
    if not _verify_meta_signature(body, sig):
        raise HTTPException(401, "Assinatura inválida")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "JSON inválido")

    if data.get("object") != "whatsapp_business_account":
        return {"status": "ignored", "reason": "not_waba_object"}

    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment, ConnectorConfig

    results = []
    for entry in data.get("entry") or []:
        for change in entry.get("changes") or []:
            value = change.get("value") or {}
            metadata = value.get("metadata") or {}
            phone_number_id = metadata.get("phone_number_id")
            contacts = value.get("contacts") or []
            sender_name = (
                (contacts[0].get("profile") or {}).get("name") if contacts else None
            )

            for m in value.get("messages") or []:
                from_id = m.get("from")
                mid = m.get("id") or ""
                if not from_id or not mid:
                    continue
                if await _record_idempotent(db, "whatsapp-cloud", mid, m):
                    continue

                mtype = m.get("type")
                text_content = ""
                attachments: list[ConnectorAttachment] = []
                audio_media_id = None
                audio_mime = None
                midia: dict | None = None

                # 13/11/2026 (CCDA, o Marcos) — REAÇÃO (emoji embaixo de um balão) não é fala:
                # marca a mensagem-alvo e NÃO chama a IA. Antes virava a mensagem «[reaction]» e a
                # IA respondia «não posso abrir anexos» a quem só reagiu ao «tenha um ótimo dia».
                if mtype == "reaction":
                    rx = m.get("reaction") or {}
                    _tr = asyncio.create_task(
                        _registrar_reacao_cloud(
                            phone_number_id=phone_number_id,
                            from_id=from_id,
                            alvo_id=rx.get("message_id"),
                            emoji=rx.get("emoji") or "",
                        )
                    )
                    _BG_TASKS.add(_tr)
                    _tr.add_done_callback(_BG_TASKS.discard)
                    results.append({"from": from_id, "status": "reaction"})
                    continue

                if mtype == "text":
                    text_content = (m.get("text") or {}).get("body") or ""
                elif mtype == "interactive":
                    inter = m.get("interactive") or {}
                    br = inter.get("button_reply") or inter.get("list_reply") or {}
                    text_content = br.get("title") or br.get("id") or ""
                elif mtype == "button":
                    text_content = (m.get("button") or {}).get("text") or ""
                elif mtype in ("image", "audio", "video", "document", "sticker"):
                    media = m.get(mtype) or {}
                    text_content = media.get("caption") or ""
                    kind = "image" if mtype == "sticker" else mtype
                    # Áudio: guarda o media_id pra transcrever no processor (baixa
                    # com token → whisper local). 13/11/2026: foto, vídeo, documento e
                    # figurinha também baixam (no processor, com o token) e vão para o
                    # armazenamento — antes ficavam só «[image]», e ninguém conseguia abrir.
                    if mtype == "audio":
                        audio_media_id = media.get("id")
                        audio_mime = media.get("mime_type")
                    else:
                        midia = {
                            "kind": kind,
                            "id": media.get("id"),
                            "mime": media.get("mime_type"),
                            "name": media.get("filename"),
                        }
                    if not text_content:
                        text_content = f"[{kind}]"

                if not text_content:
                    text_content = f"[{mtype or 'mensagem'}]"

                # 11/11/2026 — descadastro: botão do modelo/interativo com o texto de parar, ou
                # a palavra curta escrita sozinha (esta só vale depois de um modelo — conferido no
                # processamento, que tem o banco). Frase longa segue para a IA normalmente.
                from services.disparo_oficial import eh_descadastro
                from services.origem_whatsapp import sinal_do_referral

                de_botao = mtype in ("button", "interactive")
                descadastro = eh_descadastro(text_content, de_botao=de_botao)

                # Processa em background com timing humanizado (atraso de leitura
                # + digitar), pra não responder no mesmo instante. O webhook
                # devolve 200 já; a idempotência acima evita reprocessar retries.
                import asyncio as _asyncio

                _task = _asyncio.create_task(
                    _process_cloud_message_humanized(
                        phone_number_id=phone_number_id,
                        mid=mid,
                        from_id=from_id,
                        sender_name=sender_name,
                        text_content=text_content,
                        attachments=attachments,
                        audio_media_id=audio_media_id,
                        audio_mime=audio_mime,
                        midia=midia,
                        descadastro=descadastro,
                        descadastro_de_botao=de_botao,
                        # de qual anúncio a pessoa veio: vai para o CRM com a mensagem
                        origem_canal=sinal_do_referral(m),
                        citacao=_citacao_da_meta(m),
                    )
                )
                _BG_TASKS.add(_task)
                _task.add_done_callback(_BG_TASKS.discard)
                results.append({"from": from_id, "status": "accepted"})

            # 11/11/2026 — retorno de entrega (sent/delivered/read/failed) por wamid. Antes era
            # ignorado e o disparo do ERP não sabia o que chegou. Falha aqui nunca derruba o 200
            # (a Meta reenviaria o lote inteiro, mensagens inclusive).
            # 14/11/2026 — LIGAÇÕES (Calling API): o campo `calls` traz a família ligando (com a
            # oferta SDP) e o fim da ligação. Falha aqui nunca derruba o 200.
            if value.get("calls"):
                try:
                    from services import ligacoes as _ligacoes

                    nl = await _ligacoes.registrar_evento_de_chamada(db, phone_number_id, value)
                    results.append({"calls": len(value.get("calls") or []), "gravados": nl})
                except Exception:
                    logger.exception("ligação whatsapp-cloud falhou pnid=%s", phone_number_id)
                    await db.rollback()

            statuses = value.get("statuses") or []
            if statuses:
                # Status de LIGAÇÃO (`type: "call"`) não é tique de mensagem.
                from services import ligacoes as _ligacoes

                statuses, de_ligacao = _ligacoes.separar_statuses(statuses)
                if de_ligacao:
                    try:
                        await _ligacoes.registrar_status_de_chamada(db, de_ligacao)
                    except Exception:
                        logger.exception("status de ligação falhou pnid=%s", phone_number_id)
                        await db.rollback()
            if statuses:
                try:
                    from services.disparo_oficial import registrar_statuses_do_webhook

                    n = await registrar_statuses_do_webhook(db, phone_number_id, statuses)
                    results.append({"statuses": len(statuses), "gravados": n})
                except Exception:
                    logger.exception("statuses whatsapp-cloud falharam pnid=%s", phone_number_id)
                    await db.rollback()

    logger.info("webhook whatsapp-cloud processed events=%s", len(results))
    return {"status": "ok", "processed": results}


# ============================================================
# Telegram Bot API webhook inbound
# ============================================================
@router.post("/telegram/{bot_id}")
async def telegram_webhook(
    bot_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Recebe update do Telegram Bot API.

    Cliente configurou setWebhook → POST /webhooks/telegram/{bot_id} com Update JSON.
    {update_id, message: {chat: {id}, text, from: {first_name}, voice?, photo?}}
    """
    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "JSON inválido")

    event_id = str(data.get("update_id") or "")
    if not event_id:
        return {"status": "no_update_id"}
    if await _record_idempotent(db, f"telegram:{bot_id}", event_id, data):
        return {"status": "duplicate"}

    msg = data.get("message") or data.get("edited_message") or {}
    chat = msg.get("chat") or {}
    chat_id = str(chat.get("id") or "")
    if not chat_id:
        return {"status": "ignored", "reason": "no_chat_id"}

    sender_name = (msg.get("from") or {}).get("first_name") or (msg.get("from") or {}).get("username")

    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment

    text_content = (msg.get("text") or msg.get("caption") or "").strip()
    attachments: list[ConnectorAttachment] = []

    # Telegram getFile resolver — extrai file_id de voice/photo/document/video,
    # chama getFile API pra resolver file_path, monta URL pública Telegram CDN
    # (https://api.telegram.org/file/bot<token>/<file_path>).
    # Precisa bot_token — resolve via TaConnector lookup.
    async def _resolve_telegram_url(file_id: str) -> str | None:
        try:
            from sqlalchemy import select as _sel

            from core.encryption import decrypt
            from models import TaConnector

            res = await db.execute(
                _sel(TaConnector).where(
                    TaConnector.kind == "telegram", TaConnector.enabled.is_(True)
                )
            )
            for conn in res.scalars().all():
                try:
                    import json as _json

                    cfg = _json.loads(decrypt(conn.config_json_enc))
                    token = cfg.get("bot_token") or ""
                    if not token:
                        continue
                    cbot_id = token.split(":")[0] if ":" in token else ""
                    if cbot_id != bot_id:
                        continue
                    import httpx as _httpx

                    async with _httpx.AsyncClient(timeout=10) as cli:
                        r = await cli.get(f"https://api.telegram.org/bot{token}/getFile?file_id={file_id}")
                        if r.status_code != 200:
                            return None
                        d = r.json()
                        if not d.get("ok"):
                            return None
                        file_path = d["result"].get("file_path")
                        if not file_path:
                            return None
                        return f"https://api.telegram.org/file/bot{token}/{file_path}"
                except Exception:
                    continue
        except Exception:
            return None
        return None

    if msg.get("voice"):
        file_id = msg["voice"].get("file_id")
        url = await _resolve_telegram_url(file_id) if file_id else None
        attachments.append(
            ConnectorAttachment(
                kind="audio",
                url=url,
                mime=msg["voice"].get("mime_type") or "audio/ogg",
            )
        )
    elif msg.get("photo"):
        # photo é lista de tamanhos — pega o maior (último)
        photos = msg["photo"] if isinstance(msg["photo"], list) else []
        if photos:
            file_id = photos[-1].get("file_id")
            url = await _resolve_telegram_url(file_id) if file_id else None
            attachments.append(ConnectorAttachment(kind="image", url=url, mime="image/jpeg"))
    elif msg.get("document"):
        file_id = msg["document"].get("file_id")
        url = await _resolve_telegram_url(file_id) if file_id else None
        attachments.append(
            ConnectorAttachment(
                kind="document",
                url=url,
                mime=msg["document"].get("mime_type") or "application/octet-stream",
            )
        )

    if not text_content:
        text_content = f"[{attachments[0].kind}]" if attachments else "[mensagem sem texto]"

    result = await agent_runtime.handle_inbound_message(
        db,
        connector_kind="telegram",
        instance_id=bot_id,
        external_chat_id=chat_id,
        sender_name=sender_name,
        text_content=text_content,
        attachments=attachments,
    )
    logger.info("webhook telegram processed bot=%s chat=%s status=%s", bot_id, chat_id, result.get("status"))
    return result


# ============================================================
# Slack Events API webhook inbound
# ============================================================
@router.post("/slack/{connector_id}")
async def slack_webhook(
    connector_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Recebe eventos do Slack (Events API).

    Cliente aponta o Request URL do Slack App (Event Subscriptions) pra
    /webhooks/slack/{connector_id}. Responde o handshake `url_verification` e
    processa eventos `message` (ignora bots/subtypes)."""
    import json as _json

    raw = await request.body()
    try:
        data = _json.loads(raw)
    except Exception:
        raise HTTPException(400, "JSON inválido")

    # Handshake de verificação da URL (setup do Slack App)
    if data.get("type") == "url_verification":
        return {"challenge": data.get("challenge")}

    from core.encryption import decrypt
    from models import TaConnector

    conn = await db.get(TaConnector, connector_id)
    if not conn or conn.kind != "slack" or not conn.enabled:
        return {"status": "no_connector"}
    try:
        cfg = _json.loads(decrypt(conn.config_json_enc))
    except Exception:
        cfg = {}

    # Verificação de assinatura HMAC-SHA256 — OBRIGATÓRIA. Sem signing_secret NÃO há
    # como autenticar o evento: qualquer um que descubra o connector_id (int na URL
    # pública) poderia forjar um POST e queimar LLM / injetar prompt / mandar resposta
    # num canal à escolha. Então: sem secret = rejeita; com secret = valida sempre.
    signing = cfg.get("signing_secret")
    if not signing:
        logger.warning("slack webhook conn=%s sem signing_secret — rejeitado", connector_id)
        raise HTTPException(401, "signing_secret ausente — reconfigure o canal Slack")

    import hashlib
    import hmac
    import time as _time

    ts = request.headers.get("X-Slack-Request-Timestamp", "")
    sig = request.headers.get("X-Slack-Signature", "")
    if not ts or not sig:
        raise HTTPException(401, "assinatura ausente")
    try:
        if abs(_time.time() - int(ts)) > 60 * 5:
            raise HTTPException(401, "timestamp expirado")
    except (ValueError, TypeError):
        raise HTTPException(401, "timestamp inválido")
    base = f"v0:{ts}:{raw.decode('utf-8', 'ignore')}"
    expected = "v0=" + hmac.new(signing.encode(), base.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig):
        raise HTTPException(401, "assinatura inválida")

    event = data.get("event") or {}
    if event.get("type") != "message" or event.get("bot_id") or event.get("subtype"):
        return {"status": "ignored"}

    channel = str(event.get("channel") or "")
    text_content = (event.get("text") or "").strip()
    if not channel or not text_content:
        return {"status": "ignored", "reason": "empty"}

    event_id = str(data.get("event_id") or event.get("event_ts") or "")
    if event_id and await _record_idempotent(db, f"slack:{connector_id}", event_id, data):
        return {"status": "duplicate"}

    # Processa em BACKGROUND (sessão DB própria) e devolve 200 na hora: o Slack Events
    # API exige 2xx em ~3s, senão reenvia e, após timeouts repetidos, DESATIVA o Request
    # URL do app (canal fica mudo). A idempotência acima protege o retry do caso comum.
    import asyncio as _asyncio

    _asyncio.create_task(
        _process_slack_message(
            connector_id=connector_id,
            channel=channel,
            sender_name=event.get("user"),
            text_content=text_content,
        )
    )
    logger.info("webhook slack aceito conn=%s channel=%s", connector_id, channel)
    return {"status": "accepted"}


async def _process_slack_message(
    *,
    connector_id: int,
    channel: str,
    sender_name: str | None,
    text_content: str,
) -> None:
    """Processa 1 mensagem Slack inbound em background (sessão DB própria) — não segura
    o 200 do webhook (evita retry/URL-disable do Slack Events API)."""
    from core.db import db_context
    from services import agent_runtime

    try:
        async with db_context() as db:
            result = await agent_runtime.handle_inbound_message(
                db,
                connector_kind="slack",
                instance_id=str(connector_id),
                external_chat_id=channel,
                sender_name=sender_name,
                text_content=text_content,
                attachments=[],
            )
            logger.info("slack msg processada conn=%s status=%s", connector_id, result.get("status"))
    except Exception:
        logger.exception("processamento slack em background falhou conn=%s", connector_id)


# ============================================================
# Instagram DM inbound — Meta Graph API webhook
# ============================================================
def _instagram_app_secrets() -> list[str]:
    """App secrets aceitos na validação da assinatura do webhook do Instagram.

    O DM do Instagram chega pelo MESMO app Meta do WhatsApp Cloud, então o secret
    do Cloud serve. INSTAGRAM_APP_SECRET existe pra quem separa os dois apps.
    """
    import os as _os

    nomes = (
        "INSTAGRAM_APP_SECRET",
        "META_APP_SECRET",
        "WHATSAPP_CLOUD_APP_SECRET",
        "WHATSAPP_CLOUD_APP_SECRET_LEGACY",
    )
    return [v for v in (_os.environ.get(n) for n in nomes) if v]


def _verify_instagram_signature(body: bytes, signature: str | None) -> bool:
    """HMAC SHA-256 do body com o App Secret (header X-Hub-Signature-256).

    FAIL-CLOSED de propósito: sem secret configurado o webhook não processa nada.
    O WhatsApp Cloud nasceu permissivo e já está em produção (mexer ali derruba
    ingestão); o Instagram entra agora, e o ig_user_id é público — deixar passar
    sem assinatura é convite a forjar POST, queimar LLM e injetar prompt na conta
    do cliente.
    """
    secrets = _instagram_app_secrets()
    if not secrets:
        logger.error(
            "webhook instagram recusado: nenhum app secret configurado "
            "(defina INSTAGRAM_APP_SECRET ou WHATSAPP_CLOUD_APP_SECRET)"
        )
        return False
    if not signature:
        return False
    for secret in secrets:
        esperado = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
        if hmac.compare_digest(esperado, signature):
            return True
    return False


def _instagram_verify_token() -> str | None:
    """Verify token do objeto `instagram` — ÚNICO por app Meta, nunca por conta.

    A Meta guarda UMA Callback URL + UM Verify Token por objeto, no App Dashboard
    do app: "Account level webhooks customization is not supported"
    (developers.facebook.com/docs/instagram-platform/webhooks). O Instagram não
    tem o override por conta que o WhatsApp tem
    (developers.facebook.com/docs/whatsapp/cloud-api/guides/set-up-webhooks),
    então token por conector é impossível de configurar do 2º cliente em diante:
    só um valor cabe no painel.
    """
    import os as _os

    return (
        _os.environ.get("INSTAGRAM_VERIFY_TOKEN")
        or _os.environ.get("META_WEBHOOK_VERIFY_TOKEN")
        or None
    )


def _instagram_ig_id(entry: dict) -> str:
    """IGID da conta que RECEBEU a DM — é ele que roteia o conector.

    Sai do PAYLOAD, nunca da URL: a Callback URL é uma só pro app inteiro, então
    o mesmo POST carrega DMs de todas as contas conectadas. Rotear pelo caminho
    entregaria a mensagem do cliente B ao agente do cliente A.
    `entry[].id` é o IGID do negócio; `recipient.id` é o mesmo valor e serve de
    reforço quando o entry vem sem id.
    """
    ig_id = str(entry.get("id") or "").strip()
    if ig_id:
        return ig_id
    for ev in entry.get("messaging") or []:
        rid = str(((ev or {}).get("recipient") or {}).get("id") or "").strip()
        if rid:
            return rid
    return ""


async def _instagram_handle(request: Request, db: AsyncSession) -> dict:
    """Recebe DM Instagram via Meta Graph webhook (multi-conta no mesmo endpoint).

    Payload Meta:
    {
      "object": "instagram",
      "entry": [{
        "id": "<ig_user_id do NEGÓCIO>",
        "time": ...,
        "messaging": [{
          "sender": {"id": "<scoped_user_id>"},
          "recipient": {"id": "<ig_user_id do NEGÓCIO>"},
          "timestamp": ...,
          "message": {"mid": "...", "text": "...", "attachments": [...]}
        }]
      }]
    }
    """
    body = await request.body()
    if not _verify_instagram_signature(body, request.headers.get("X-Hub-Signature-256")):
        raise HTTPException(401, "Assinatura inválida")

    try:
        data = await request.json()
    except Exception:
        raise HTTPException(400, "JSON inválido")

    if data.get("object") != "instagram":
        return {"status": "ignored", "reason": "not_instagram_object"}

    from services import agent_runtime
    from services.connectors.base import ConnectorAttachment

    results = []
    for entry in data.get("entry") or []:
        ig_user_id = _instagram_ig_id(entry)
        if not ig_user_id:
            logger.warning("webhook instagram: entry sem id de conta — ignorado")
            continue

        for ev in entry.get("messaging") or []:
            msg = ev.get("message") or {}
            if msg.get("is_echo"):
                continue
            mid = msg.get("mid") or ""
            if not mid:
                continue
            sender_id = (ev.get("sender") or {}).get("id") or ""
            if not sender_id:
                continue

            if await _record_idempotent(db, f"instagram:{ig_user_id}", mid, ev):
                continue

            text_content = (msg.get("text") or "").strip()
            attachments: list[ConnectorAttachment] = []
            for att in msg.get("attachments") or []:
                t = att.get("type")
                payload = att.get("payload") or {}
                url = payload.get("url")
                if not url:
                    continue
                if t in ("image", "story_mention"):
                    attachments.append(ConnectorAttachment(kind="image", url=url, mime="image/jpeg"))
                elif t == "audio":
                    attachments.append(ConnectorAttachment(kind="audio", url=url, mime="audio/mpeg"))
                elif t == "video":
                    attachments.append(ConnectorAttachment(kind="video", url=url, mime="video/mp4"))
                elif t == "file":
                    attachments.append(ConnectorAttachment(kind="document", url=url))

            if not text_content and attachments:
                text_content = f"[{attachments[0].kind}]"
            if not text_content:
                continue

            result = await agent_runtime.handle_inbound_message(
                db,
                connector_kind="instagram",
                instance_id=ig_user_id,
                external_chat_id=sender_id,
                sender_name=None,
                text_content=text_content,
                attachments=attachments,
            )
            results.append({"ig": ig_user_id, "sender": sender_id, "status": result.get("status")})

    logger.info("webhook instagram processed events=%s", len(results))
    return {"status": "ok", "processed": results}


@router.get("/instagram")
async def instagram_verify(request: Request):
    """Verify token handshake do Meta (GET com hub.mode=subscribe + hub.verify_token + hub.challenge)."""
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")

    esperado = _instagram_verify_token()
    # `esperado` precisa existir: sem ele, token=None do requisitante casaria com
    # expected=None e o handshake passaria pra qualquer um.
    if mode == "subscribe" and challenge and _segredo_confere(token or "", esperado or ""):
        return int(challenge) if challenge.isdigit() else challenge
    raise HTTPException(403, "Verify token mismatch")


@router.post("/instagram")
async def instagram_webhook(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    return await _instagram_handle(request, db)


# Compat: URL com o IGID no caminho (conectores criados antes da rota fixa).
# O caminho é IGNORADO no roteamento — quem manda é o entry[].id do payload.
@router.get("/instagram/{ig_user_id}")
async def instagram_verify_legacy(ig_user_id: str, request: Request):
    return await instagram_verify(request)


@router.post("/instagram/{ig_user_id}")
async def instagram_webhook_legacy(
    ig_user_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    return await _instagram_handle(request, db)


# ============================================================
# Email inbound — webhook genérico (Mailgun/Postmark/SES/Stalwart)
# ============================================================
async def _verify_email_secret(db: AsyncSession, connector_id: int, request: Request) -> bool:
    """Confere o segredo do conector de e-mail (header ou query).

    FAIL-CLOSED: conector sem `webhook_secret` na config recusa tudo. O
    connector_id é um inteiro sequencial na URL — sem segredo, qualquer um
    injeta mensagem na conversa de qualquer agente.
    """
    import json as _json

    from core.encryption import decrypt as _decrypt

    # Header primeiro: a query string vai parar em access log, Referer e proxy.
    # A query fica como plano B porque nem todo provedor deixa mandar header
    # custom no forward (Postmark, por exemplo).
    enviado = (
        request.headers.get("X-Tier-Webhook-Token")
        or request.query_params.get("token")
        or ""
    ).strip()
    if not enviado:
        return False

    conn = (
        await db.execute(select(TaConnector).where(TaConnector.id == connector_id))
    ).scalar_one_or_none()
    if not conn or conn.kind != "email":
        return False

    try:
        cfg = _json.loads(_decrypt(conn.config_json_enc))
    except Exception:  # noqa: BLE001
        logger.warning("webhook email: config ilegível conn=%s", connector_id, exc_info=True)
        return False

    esperado = str(cfg.get("webhook_secret") or "").strip()
    if not esperado:
        logger.error(
            "webhook email recusado: conector %s sem webhook_secret — "
            "salve o canal de novo pra gerar a URL com token",
            connector_id,
        )
        return False
    return _segredo_confere(enviado, esperado)


@router.post("/email/{connector_id}")
async def email_webhook(
    connector_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Recebe email inbound de provider externo.

    Cliente configura forward upstream pra este URL. Aceita payloads:
    - Mailgun: from, To, subject, body-plain, body-html, Message-Id
    - Postmark: From, To, Subject, TextBody, HtmlBody, MessageID
    - SES SNS: Records[0].ses.mail.commonHeaders.{from,to,subject}, content
    - Genérico: {from, to, subject, text}

    Normaliza tudo pra {from_addr, subject, text}.

    Autenticação: segredo por conector, aceito no header `X-Tier-Webhook-Token`
    ou na query `?token=`. Os provedores assinam de formas incompatíveis entre si
    (Mailgun tem HMAC próprio, Postmark não tem nada), então o denominador comum
    é um segredo que a gente gera e o cliente cola no forward.
    """
    if not await _verify_email_secret(db, connector_id, request):
        raise HTTPException(401, "Token do webhook inválido ou ausente")

    try:
        ct = request.headers.get("content-type", "")
        if "application/json" in ct:
            data = await request.json()
        else:
            form = await request.form()
            data = dict(form)
    except Exception:
        raise HTTPException(400, "Body inválido")

    # Extrai from/subject/text de qualquer formato
    from_addr = (
        data.get("from")
        or data.get("From")
        or data.get("sender")
        or (data.get("envelope") or {}).get("from")
        or ""
    )
    # Limpa "Nome <email@x.com>" → "email@x.com"
    import re as _re

    m = _re.search(r"<([^>]+)>", str(from_addr))
    if m:
        from_addr = m.group(1).strip()
    else:
        from_addr = str(from_addr).strip()

    subject = (
        data.get("subject")
        or data.get("Subject")
        or ""
    )
    text = (
        data.get("body-plain")
        or data.get("TextBody")
        or data.get("text")
        or data.get("stripped-text")
        or ""
    )
    sender_name = data.get("from_name") or data.get("FromName") or ""

    msg_id = (
        data.get("Message-Id")
        or data.get("MessageID")
        or data.get("message_id")
        or f"email-{connector_id}-{datetime.utcnow().timestamp()}"
    )

    if not from_addr:
        return {"status": "ignored", "reason": "no_from"}
    if not (subject or text):
        return {"status": "ignored", "reason": "empty"}

    if await _record_idempotent(db, f"email:{connector_id}", str(msg_id), {"from": from_addr, "subject": subject}):
        return {"status": "duplicate"}

    # Resolve connector pelo ID
    from sqlalchemy import select as _sel

    conn = (
        await db.execute(_sel(TaConnector).where(TaConnector.id == connector_id))
    ).scalar_one_or_none()
    if not conn or conn.kind != "email":
        raise HTTPException(404, "Connector email não encontrado")

    text_content = f"Subject: {subject}\n\n{text}".strip()

    from services import agent_runtime

    # Pra email, instance_id virtual = connector_id (resolve direto via fallback)
    # Mas precisa modificar resolve_connector_by_instance pra match email kind.
    # Workaround: passa connector encontrado direto via agent_id no agent_runtime
    # Por simplicidade, usa instance_id=str(connector_id) e resolve fallback funciona
    # se cfg tiver instance_id=connector_id setado, OU adicionar branch email no resolver.
    # Pra MVP: passa connector_id como instance_id, fallback simples.

    result = await agent_runtime.handle_inbound_message(
        db,
        connector_kind="email",
        instance_id=str(connector_id),
        external_chat_id=from_addr,
        sender_name=str(sender_name) or None,
        text_content=text_content,
    )
    logger.info("webhook email processed conn=%s from=%s status=%s", connector_id, from_addr, result.get("status"))
    return result


# ============================================================
# Trigger event — webhook externo dispara playbooks com trigger_event
# ============================================================
@router.post("/event/{event_key}")
async def trigger_event_webhook(
    event_key: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """Dispara TODOS playbooks publicados com trigger_event matching event_key.

    Sem autenticação por padrão (URL secret-ish via event_key).
    Body JSON inteiro vira `vars.event` no execution.

    Exemplos:
        POST /webhooks/event/pedido_criado {"pedido_id": 123, "valor_cents": 19900}
        POST /webhooks/event/pagamento_aprovado {"order_id": "abc"}

    Resposta:
        {triggered: N, executions: [{playbook_id, execution_id, status}, ...]}
    """
    try:
        body_json = await request.json()
    except Exception:
        body_json = {}

    if not isinstance(body_json, dict):
        body_json = {"raw": body_json}

    # Idempotency opcional via header X-Event-Id (se cliente fornecer)
    event_id = request.headers.get("X-Event-Id") or str(uuid.uuid4())
    duplicate = await _record_idempotent(
        db, source=f"event:{event_key}", event_id=event_id, payload=body_json
    )
    if duplicate:
        return {"status": "duplicate", "event_id": event_id, "triggered": 0}

    # Busca triggers ativos pra este event_key
    rows = (
        await db.execute(
            select(TaPlaybookTriggerIndex, TaPlaybook)
            .join(TaPlaybook, TaPlaybook.id == TaPlaybookTriggerIndex.playbook_id)
            .where(
                TaPlaybookTriggerIndex.trigger_type == "trigger_event",
                TaPlaybookTriggerIndex.enabled.is_(True),
                TaPlaybook.status == "published",
            )
        )
    ).all()

    matches = []
    for idx, pb in rows:
        data = idx.trigger_data or {}
        if (data.get("event_key") or "") != event_key:
            continue
        matches.append((idx, pb))

    if not matches:
        return {"status": "no_match", "event_key": event_key, "triggered": 0}

    executions = []
    for idx, pb in matches:
        try:
            result = await playbook_executor.run_playbook(
                db,
                playbook_id=pb.id,
                trigger_node_id=idx.node_id,
                trigger_type="trigger_event",
                agent_id=pb.agent_id,
                conversation_id=None,
                inbound_text=None,
                inbound_sender=None,
                connector_kind=None,
                external_chat_id=None,
                initial_vars={"event": body_json, "event_key": event_key},
            )
            executions.append(
                {
                    "playbook_id": pb.id,
                    "execution_id": result.get("execution_id"),
                    "status": result.get("status"),
                    "steps_executed": result.get("steps_executed"),
                }
            )
        except Exception as e:
            logger.exception("trigger_event execução falhou pb=%s", pb.id)
            executions.append({"playbook_id": pb.id, "error": str(e)})

    return {
        "status": "ok",
        "event_key": event_key,
        "event_id": event_id,
        "triggered": len(executions),
        "executions": executions,
    }
