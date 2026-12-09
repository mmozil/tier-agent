"""Fixar mensagem no topo da conversa e favoritar (09/12/2026) — só no painel; o contato não vê.

Como no WhatsApp, com um ajuste pensado para atendimento em equipe:
- FIXAR é da conversa: quem atende a mesma família vê o mesmo pino (o endereço combinado, o valor
  fechado). Até 3 por conversa; o quarto pede para desafixar um antes — tirar o pino de um colega
  sem aviso, como o WhatsApp faz com o mais antigo, seria pior numa equipe.
- FAVORITAR é da pessoa: cada um guarda as suas, e a estrela dos colegas não aparece.
"""

from __future__ import annotations

import re

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from models import TaMensagemMarcada as M
from models import TaMessageLog
from services.conversa_fixada import quem

MAX_FIXADAS = 3
EQUIPE = "equipe"  # o `quem` do pino da conversa: é de todos que veem a conversa
_ROTULO = {"image": "📷 Foto", "video": "🎥 Vídeo", "audio": "🎤 Áudio", "document": "📄 Documento", "sticker": "Figurinha"}


class LimiteDeFixadas(Exception):
    pass


def trecho(msg) -> str:
    """Uma linha do balão para a faixa de fixadas (o texto, ou o tipo do arquivo)."""
    t = (msg.content or "").strip()
    if t and not re.fullmatch(r"\[[a-z_]+\]", t, re.IGNORECASE):
        return t[:160]
    anexos = [a for a in (msg.attachments_json or []) if isinstance(a, dict)]
    if anexos:
        return _ROTULO.get(anexos[0].get("kind") or "", "Arquivo")
    return t


async def da_conversa(db, user, conversation_id: int) -> dict:
    """As fixadas da conversa (da equipe) e as favoritas DESTA pessoa. Nunca derruba a tela."""
    try:
        rows = (
            await db.execute(
                select(M, TaMessageLog)
                .join(TaMessageLog, TaMessageLog.id == M.message_id)
                .where(
                    M.conversation_id == conversation_id,
                    TaMessageLog.conversation_id == conversation_id,
                    or_(
                        (M.tipo == "fixada") & (M.quem == EQUIPE),
                        (M.tipo == "favorita") & (M.quem == quem(user)),
                    ),
                )
                .order_by(M.marcada_em)
            )
        ).all()
    except Exception:  # noqa: BLE001 — tabela ainda não criada: a conversa abre sem marcas
        await db.rollback()
        return {"favoritas": [], "fixadas": []}
    favoritas, fixadas = [], []
    for marca, msg in rows:
        if marca.tipo == "favorita":
            favoritas.append(msg.id)
        else:
            fixadas.append(
                {
                    "message_id": msg.id,
                    "trecho": trecho(msg),
                    "role": msg.role,
                    "por_nome": marca.por_nome,
                    "marcada_em": marca.marcada_em.isoformat() if marca.marcada_em else None,
                }
            )
    return {"favoritas": favoritas, "fixadas": fixadas}


async def _gravar(db, marca) -> None:
    db.add(marca)
    try:
        await db.commit()
    except IntegrityError:  # clique duplo ou colega no mesmo instante: a marca já está lá
        await db.rollback()


def _nova(tipo: str, dono: str, user, msg):
    return M(
        tipo=tipo,
        quem=dono,
        message_id=msg.id,
        conversation_id=msg.conversation_id,
        tenant_id=user.tenant_id or 0,
        por=quem(user),
        por_nome=(getattr(user, "member_name", None) or ("Dono da conta" if not user.member_id else None)),
    )


async def favoritar(db, user, msg, sim: bool) -> None:
    dono = quem(user)
    if not sim:
        await db.execute(delete(M).where(M.tipo == "favorita", M.quem == dono, M.message_id == msg.id))
        await db.commit()
        return
    if await db.get(M, ("favorita", dono, msg.id)):
        return
    await _gravar(db, _nova("favorita", dono, user, msg))


async def fixar(db, user, msg, sim: bool) -> None:
    if not sim:
        await db.execute(delete(M).where(M.tipo == "fixada", M.quem == EQUIPE, M.message_id == msg.id))
        await db.commit()
        return
    if await db.get(M, ("fixada", EQUIPE, msg.id)):
        return
    # conta só pino de mensagem que ainda existe nesta conversa (marca de mensagem apagada não ocupa vaga)
    ja = (
        await db.execute(
            select(func.count())
            .select_from(M)
            .join(TaMessageLog, TaMessageLog.id == M.message_id)
            .where(
                M.tipo == "fixada",
                M.quem == EQUIPE,
                M.conversation_id == msg.conversation_id,
                TaMessageLog.conversation_id == msg.conversation_id,
            )
        )
    ).scalar() or 0
    if ja >= MAX_FIXADAS:
        raise LimiteDeFixadas
    await _gravar(db, _nova("fixada", EQUIPE, user, msg))
