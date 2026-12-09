"""Ações do menu do balão (09/12/2026): «Apagar para todos» e «Encaminhar», que mudam o que o contato vê,
e «Fixar» e «Favoritar», que ficam só no painel.

Ficam fora de `routes/conversations.py` (que já passa de 2 mil linhas), com o mesmo prefixo. As regras
de quem pode o quê vêm das mesmas funções da resposta: quem não enxerga a conversa não apaga nem
encaminha, e o envio sai sempre pelo número DA conversa de destino.
"""

import json
import logging
from datetime import datetime, timedelta

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import CurrentUser, get_current_user
from core.db import get_db
from core.encryption import decrypt
from models import TaMessageLog
from routes.conversations import (
    MessageOut,
    _canal_da_resposta,
    _get_owned_conversation,
    _gravar_resposta,
    _guardar_chave_do_envio,
    nome_para_baixar,
)
from services import engine_client
from services import mensagens_marcadas as mensagens_marcadas_service
from services.apagar_mensagem import motivo_para_nao_apagar, quem_apagou
from services.connectors import registry
from services.connectors.base import ConnectorAttachment, ConnectorConfig, OutboundMessage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/conversations", tags=["conversations"])

# «[áudio não compreendido]» é o que fica quando a transcrição do áudio do OFICIAL falha — não é fala de ninguém
_PLACEHOLDER = ("[image]", "[audio]", "[video]", "[document]", "[sticker]", "[file]", "[áudio não compreendido]")
MAX_DESTINOS = 5  # o WhatsApp também limita; mais que isso vira disparo, que tem caminho próprio


# ── Apagar para todos ────────────────────────────────────────────────────────


@router.post("/{conversation_id}/mensagens/{message_id}/apagar", response_model=MessageOut)
async def apagar_mensagem(
    conversation_id: int,
    message_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """O contato passa a ver «Esta mensagem foi apagada». Só no QR, só o que saiu do nosso número,
    até 2 dias (`services/apagar_mensagem.py`). O texto fica para a equipe, com quem apagou."""
    conv, conn, _registro = await _canal_da_resposta(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conv.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    motivo = motivo_para_nao_apagar(msg, user, conn.kind)
    if motivo:
        raise HTTPException(422, motivo)
    cfg = json.loads(decrypt(conn.config_json_enc))
    chave = {"id": msg.wa_message_id, "remoteJid": msg.wa_remote_jid or conv.external_id, "fromMe": True}
    try:
        await engine_client.send_revoke(cfg["instance_id"], cfg["api_key"], chave=chave)
    except Exception as e:
        logger.exception("apagar falhou conv=%s msg=%s", conversation_id, message_id)
        raise HTTPException(502, "O WhatsApp não aceitou apagar agora. Confira se o número está conectado.") from e
    msg.apagada_em = datetime.utcnow()
    msg.apagada_por = quem_apagou(user, msg.apagada_em)
    await db.commit()
    await db.refresh(msg)
    return msg


# ── Encaminhar ───────────────────────────────────────────────────────────────


class EncaminharIn(BaseModel):
    para: list[int] = Field(min_length=1, max_length=MAX_DESTINOS)


def o_que_encaminhar(msg) -> tuple[str, list[dict]]:
    """(texto, anexos) que saem no encaminhamento. Link vira texto (a capinha o WhatsApp refaz);
    mídia que não baixou não tem o que mandar."""
    texto = (msg.content or "").strip()
    if texto.lower() in _PLACEHOLDER:
        texto = ""
    anexos = []
    for i, a in enumerate(msg.attachments_json or []):
        if not isinstance(a, dict) or not a.get("url") or a.get("erro") or a.get("kind") == "link":
            continue
        if a.get("kind") in ("document", "video") and not (a.get("name") or "").strip():
            # sem nome o contato recebia «arquivo», sem extensão; o mesmo nome do «Baixar» do painel
            a = {**a, "name": nome_para_baixar(a, msg.id, i)}
        anexos.append(a)
    # No áudio o texto gravado é a TRANSCRIÇÃO da máquina (ou «[áudio não compreendido]»), não algo que
    # alguém escreveu: encaminhar mandaria isso como mensagem digitada (revisão de 09/12). Vai só o áudio.
    if any(a.get("kind") == "audio" for a in anexos):
        texto = ""
    return texto, anexos


async def _tamanho(url: str) -> int:
    """Tamanho do arquivo (para a regra de tipo da Meta). Sem resposta, 0 — a Meta decide."""
    try:
        async with httpx.AsyncClient(timeout=8, follow_redirects=False) as cli:
            r = await cli.head(url)
        return int(r.headers.get("content-length") or 0)
    except Exception:  # noqa: BLE001
        return 0


class EncaminhamentoParcial(Exception):
    """Parte do balão saiu e parte não. O que saiu fica gravado na conversa de destino; tentar de novo
    duplicaria a parte que já chegou, então a tela não oferece repetir."""

    def __init__(self, detalhe: str):
        super().__init__(detalhe)
        self.detalhe = detalhe


async def _encaminhar_para(db: AsyncSession, user: CurrentUser, destino_id: int, texto: str, anexos: list[dict]):
    """Manda numa conversa de destino e grava lá como fala de quem encaminhou.

    Se uma parte sai e a seguinte falha, o que saiu fica gravado e a recusa diz para não repetir
    (`EncaminhamentoParcial`): tentar de novo duplicaria o que a família já recebeu."""
    from services.anexo_oficial import legenda_vai_junto, mensagem_de_erro, tipo_no_oficial
    from services.proactive import marcar_eco_do_envio

    conv, conn, registro = await _canal_da_resposta(db, destino_id, user)
    if conn.kind not in ("whatsapp", "whatsapp_cloud"):
        raise HTTPException(422, "Encaminhar só existe no WhatsApp")
    oficial = conn.kind == "whatsapp_cloud"
    if oficial:
        # Fora da janela a Meta só entrega modelo aprovado — e a recusa pode chegar DEPOIS, pelo webhook
        # (o painel mostraria «encaminhada» e a pessoa nunca receberia). Mesma régua do aviso do compositor.
        ultima_da_familia = (
            await db.execute(
                select(func.max(TaMessageLog.created_at)).where(
                    TaMessageLog.conversation_id == conv.id, TaMessageLog.role == "user"
                )
            )
        ).scalar()
        if not ultima_da_familia or datetime.utcnow() - ultima_da_familia > timedelta(hours=24):
            raise HTTPException(
                422, "Faz mais de 24 h que este contato não escreve: no número oficial só sai modelo aprovado."
            )
    impl = registry.get(conn.kind)
    cfg = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
    enviado_em = datetime.utcnow()
    estado: dict = {"resultado": None, "texto_saiu": ""}
    saiu: list[dict] = []

    async def _mandar(out: OutboundMessage):
        try:
            r = await impl.send(cfg, out)
        except Exception as e:
            status, texto_erro = mensagem_de_erro(getattr(e, "meta_code", None), getattr(e, "detalhe", None), str(e))
            raise HTTPException(status, texto_erro) from e
        await marcar_eco_do_envio(db, conn, r)
        estado["resultado"] = r
        return r

    async def _gravar():
        texto_saiu = estado["texto_saiu"]
        conteudo = texto_saiu or (f"[{saiu[0].get('kind') or 'file'}]" if saiu else "")
        msg = await _gravar_resposta(
            db, conv, user, registro=registro, content=conteudo,
            enviado={conteudo, texto_saiu}, enviado_em=enviado_em, anexos=list(saiu) or None,
        )
        msg.encaminhada = True
        await db.commit()
        await _guardar_chave_do_envio(db, msg, conv, conn, estado["resultado"])

    try:
        texto_pendente = texto
        for a in anexos:
            kind = a.get("kind") or "document"
            if kind == "sticker":
                kind = "image"
            mime = a.get("mime") or ""
            if oficial:
                kind = tipo_no_oficial(kind, mime, await _tamanho(a["url"]))
            junto = bool(texto_pendente) and legenda_vai_junto(oficial, kind)
            anexo = ConnectorAttachment(
                kind=kind, url=a["url"], mime=mime or None,
                name=(a.get("name") or "arquivo") if kind in ("document", "video") else None,
            )
            await _mandar(
                OutboundMessage(
                    external_chat_id=conv.external_id,
                    content=texto_pendente if junto else "",
                    attachments=[anexo],
                    encaminhada=True,
                )
            )
            saiu.append(a)
            if junto:
                estado["texto_saiu"] = texto_pendente
                texto_pendente = ""
        if texto_pendente:
            await _mandar(OutboundMessage(external_chat_id=conv.external_id, content=texto_pendente, encaminhada=True))
            estado["texto_saiu"] = texto_pendente
    except HTTPException as e:
        if not saiu and not estado["texto_saiu"]:
            raise  # nada chegou à família: a recusa é inteira e dá para tentar de novo
        await _gravar_sem_perder(_gravar)
        raise EncaminhamentoParcial(
            f"Saiu só uma parte; o resto falhou ({e.detail}). Não encaminhe de novo para não duplicar."
        ) from e
    await _gravar_sem_perder(_gravar)
    return conv


async def _gravar_sem_perder(gravar) -> None:
    """Grava o que JÁ saiu. Se a gravação falha, a mensagem chegou mesmo assim: a recusa não pode virar
    «tente de novo» (duplicaria para o contato). Revisão de 09/12."""
    try:
        await gravar()
    except EncaminhamentoParcial:
        raise
    except Exception as e:  # noqa: BLE001
        logger.exception("encaminhar: enviado mas não gravado")
        raise EncaminhamentoParcial(
            "Foi enviada, mas não ficou registrada nesta conversa. Não encaminhe de novo para não duplicar."
        ) from e


@router.post("/{conversation_id}/mensagens/{message_id}/encaminhar", response_model=dict)
async def encaminhar_mensagem(
    conversation_id: int,
    message_id: int,
    body: EncaminharIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Encaminha o balão (texto e arquivos) para até 5 conversas. No QR o contato vê «Encaminhada»;
    no oficial sai como mensagem nova e segue a janela de 24 h. Cada destino responde por si:
    um que falha não impede os outros."""
    origem = await _get_owned_conversation(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != origem.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    if msg.role in ("note", "ligacao"):
        raise HTTPException(422, "Nota interna e ligação não se encaminham")
    if msg.apagada_em:
        raise HTTPException(422, "Esta mensagem foi apagada")
    texto, anexos = o_que_encaminhar(msg)
    if not texto and not anexos:
        raise HTTPException(422, "Esta mensagem não tem texto nem arquivo para encaminhar")
    resultados = []
    for destino in dict.fromkeys(body.para):  # sem repetir destino
        try:
            conv = await _encaminhar_para(db, user, destino, texto, anexos)
            resultados.append({"conversa": destino, "ok": True, "nome": conv.contact_name})
        except EncaminhamentoParcial as e:
            # algo já chegou ao contato: a tela não oferece repetir. O rollback só desfaz o que não gravou
            # (o que gravou já teve commit) e deixa a sessão limpa para o próximo destino.
            await db.rollback()
            resultados.append({"conversa": destino, "ok": False, "parcial": True, "erro": e.detalhe})
        except HTTPException as e:
            await db.rollback()
            resultados.append({"conversa": destino, "ok": False, "erro": e.detail})
        except Exception:  # noqa: BLE001 — um destino não derruba os outros
            await db.rollback()
            logger.exception("encaminhar falhou origem=%s msg=%s destino=%s", conversation_id, message_id, destino)
            resultados.append({"conversa": destino, "ok": False, "erro": "Não foi possível enviar agora"})
    return {"resultados": resultados}


# ── fixar e favoritar (09/12/2026) — só no painel ────────────────────────────


class MarcaIn(BaseModel):
    sim: bool = True  # False = desafixar / tirar dos favoritos


async def _mensagem_marcavel(db: AsyncSession, conversation_id: int, message_id: int, user: CurrentUser):
    conv = await _get_owned_conversation(db, conversation_id, user)
    msg = await db.get(TaMessageLog, message_id)
    if not msg or msg.conversation_id != conv.id:
        raise HTTPException(404, "Mensagem não encontrada nesta conversa")
    return conv, msg


@router.get("/{conversation_id}/marcadas", response_model=dict)
async def mensagens_marcadas(
    conversation_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """As mensagens fixadas no topo desta conversa (da equipe) e as favoritas de quem está vendo."""
    conv = await _get_owned_conversation(db, conversation_id, user)
    return await mensagens_marcadas_service.da_conversa(db, user, conv.id)


@router.post("/{conversation_id}/mensagens/{message_id}/fixar", response_model=dict)
async def fixar_mensagem(
    conversation_id: int,
    message_id: int,
    body: MarcaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Fixa (ou desafixa) a mensagem no topo da conversa, para a equipe toda. Até 3 por conversa."""
    conv, msg = await _mensagem_marcavel(db, conversation_id, message_id, user)
    try:
        await mensagens_marcadas_service.fixar(db, user, msg, body.sim)
    except mensagens_marcadas_service.LimiteDeFixadas as e:
        raise HTTPException(
            409,
            f"Esta conversa já tem {mensagens_marcadas_service.MAX_FIXADAS} mensagens fixadas. "
            "Desafixe uma (no topo da conversa) para fixar esta.",
        ) from e
    return await mensagens_marcadas_service.da_conversa(db, user, conv.id)


@router.post("/{conversation_id}/mensagens/{message_id}/favorita", response_model=dict)
async def favoritar_mensagem(
    conversation_id: int,
    message_id: int,
    body: MarcaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Marca (ou desmarca) a mensagem como favorita DESTA pessoa — os colegas não veem a estrela."""
    conv, msg = await _mensagem_marcavel(db, conversation_id, message_id, user)
    await mensagens_marcadas_service.favoritar(db, user, msg, body.sim)
    return await mensagens_marcadas_service.da_conversa(db, user, conv.id)
