"""Fixar conversa no topo da lista (02/12/2026, o dono: «coisas que o WhatsApp tem»).

Igual ao WhatsApp: o pino é da PESSOA — cada um fixa as suas, até `MAX_FIXADAS`, e a lista dos colegas
não muda. A conversa fixada aparece no topo de qualquer filtro em que ela caiba (em «Não lidas», só se
estiver não lida), e sai das páginas seguintes para nunca aparecer duas vezes.

Quem é a pessoa: `m<member_id>` para a equipe e `u<user_id>` para o dono, que entra sem `member_id`.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, select

from models import TaConversaFixada, TaConversation

MAX_FIXADAS = 3


def quem(user) -> str:
    return f"m{user.member_id}" if getattr(user, "member_id", None) else f"u{getattr(user, 'user_id', None)}"


async def ids_fixados(db, user) -> list[int]:
    """As conversas que esta pessoa fixou nesta conta (a mais recente primeiro). Nunca derruba a lista."""
    try:
        rows = (
            await db.execute(
                select(TaConversaFixada.conversation_id)
                .where(TaConversaFixada.quem == quem(user), TaConversaFixada.tenant_id == user.tenant_id)
                .order_by(TaConversaFixada.fixada_em.desc())
            )
        ).all()
        return [int(r[0]) for r in rows]
    except Exception:  # noqa: BLE001 — tabela ainda não criada: a lista segue sem pinos
        await db.rollback()
        return []


class LimiteDeFixadas(Exception):
    pass


async def fixar(db, user, conversation_id: int, visiveis: list) -> None:
    """Fixa a conversa para esta pessoa. `visiveis` = as condições da lista (quem enxerga o quê): pino que a
    pessoa não enxerga mais não ocupa vaga — é apagado aqui, senão ela ficaria presa sem poder fixar."""
    ids = await ids_fixados(db, user)
    if conversation_id in ids:
        return
    if ids:
        ainda = {
            int(r[0])
            for r in (await db.execute(select(TaConversation.id).where(*visiveis, TaConversation.id.in_(ids)))).all()
        }
        perdidos = [i for i in ids if i not in ainda]
        if perdidos:
            await db.execute(
                delete(TaConversaFixada).where(
                    TaConversaFixada.quem == quem(user), TaConversaFixada.conversation_id.in_(perdidos)
                )
            )
        ids = [i for i in ids if i in ainda]
    if len(ids) >= MAX_FIXADAS:
        raise LimiteDeFixadas
    db.add(
        TaConversaFixada(
            quem=quem(user), conversation_id=conversation_id, tenant_id=user.tenant_id, fixada_em=datetime.utcnow()
        )
    )
    await db.commit()


async def desafixar(db, user, conversation_id: int) -> None:
    await db.execute(
        delete(TaConversaFixada).where(
            TaConversaFixada.quem == quem(user), TaConversaFixada.conversation_id == conversation_id
        )
    )
    await db.commit()
