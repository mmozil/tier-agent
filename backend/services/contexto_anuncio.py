"""De onde a pessoa chegou: o anúncio que ela clicou entra no prompt (22/12/2026, M7).

Pedido do dono em 22/12: «quando chegam alguns anúncios, o agente não entende o contexto do cliente por
onde ele chegou». Medido no 2040 em 30 dias: 166 entradas de anúncio. O texto do anúncio dizia o
produto (cadeiras Cavaletti a pronta entrega, cabine acústica, linha Mind...), mas a IA abria com «pode
me dizer o que você está procurando?», porque esse texto nunca chegava a ela. Quem usou o contexto foi a
consultora: «vi que você viu nosso anúncio de cabines».

O texto vem SÓ na 1ª mensagem do clique (`referral` no oficial, `externalAdReply` no QR) e não ficava
guardado. Na rajada («Olá! Tenho interesse...» + «Onde fica localizado»), a 1ª mensagem cede a vez, e a
2ª, que é a que chega ao modelo, já não traz a origem. Por isso o anúncio vira um fato do contato:
- fica em `ta_contact_memory`, categoria `origem`;
- é gravado SEM embedding, para a busca semântica da memória ignorá-lo;
- é lido de volta pela categoria quando o prompt é montado.

Liga por agente: `ta_runtime_param` agent/<id>/`contexto_do_anuncio` = 1. Sem o parâmetro, nada muda.
Nunca levanta: contexto é enriquecimento, e o turno segue sem ele.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

PARAM = "contexto_do_anuncio"
CATEGORIA = "origem"
VALIDADE_DIAS = 30
_APPS = {"instagram": "Instagram", "facebook": "Facebook"}


def fato_do_anuncio(origem: dict | None, quando: datetime) -> str | None:
    """A frase que fica guardada, ou `None` quando a mensagem não veio de anúncio.

    Só conta como anúncio com id do anúncio, clique (`ctwa`) ou texto do anúncio. Publicação impulsionada
    (`publicacao`) sem texto não diz o produto e fica de fora."""
    if not isinstance(origem, dict) or not origem:
        return None
    texto = " ".join(str(origem.get("anuncio_texto") or "").split())
    if not (origem.get("anuncio_id") or origem.get("ctwa") or texto):
        return None
    app = _APPS.get(str(origem.get("anuncio_app") or "").lower(), "")
    onde = f"um anúncio do {app}" if app else "um anúncio"
    frase = f"Chegou clicando em {onde} em {quando:%d/%m/%Y às %H:%M}."
    if texto:
        frase += f" Texto do anúncio: «{texto}»"
    else:
        frase += " O texto do anúncio não veio."
    return frase


def bloco_do_anuncio(fato: str | None) -> str:
    """O bloco do prompt. Vazio quando não há fato (o prompt de sempre)."""
    if not fato:
        return ""
    return (
        "# De onde esta pessoa chegou (registrado pelo sistema)\n"
        f"- {fato}\n"
        "- Use o anúncio para entender o interesse dela. Confirme o produto do anúncio em vez de perguntar "
        "do zero. Não copie o texto do anúncio e não diga «vi que você clicou no anúncio»."
    )


async def ligado(agent_id: int | None) -> bool:
    """O agente tem o parâmetro ligado? Sessão própria, como os balões (não abre transação no turno)."""
    if not agent_id:
        return False
    try:
        from sqlalchemy import text as _sa_text

        from core.db import db_context

        async with db_context() as s:
            valor = (
                await s.execute(
                    _sa_text(
                        "SELECT value FROM ta_runtime_param WHERE escopo = 'agent' AND escopo_id = :a AND key = :k "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"a": agent_id, "k": PARAM},
                )
            ).scalar()
        return str(valor or "").strip().strip('"').lower() in ("1", "true", "sim", "on")
    except Exception:  # noqa: BLE001
        logger.warning("contexto_anuncio: não li o parâmetro do agente %s", agent_id, exc_info=True)
        return False


async def guardar(tenant_id: int, agent_id: int, external_chat_id: str, origem: dict | None, quando: datetime) -> bool:
    """Grava o anúncio como fato do contato. Devolve True quando gravou.

    O mesmo texto nas últimas 24 h não é gravado de novo (o mesmo clique chega em mais de uma mensagem)."""
    fato = fato_do_anuncio(origem, quando)
    if not fato or not external_chat_id:
        return False
    try:
        from sqlalchemy import text as _sa_text

        from core.db import db_context

        async with db_context() as s:
            repetido = (
                await s.execute(
                    _sa_text(
                        "SELECT 1 FROM ta_contact_memory WHERE agent_id = :a AND external_chat_id = :e "
                        "AND category = :c AND fact = :f AND created_at > NOW() - INTERVAL '1 day' LIMIT 1"
                    ),
                    {"a": agent_id, "e": external_chat_id, "c": CATEGORIA, "f": fato},
                )
            ).first()
            if repetido:
                return False
            await s.execute(
                _sa_text(
                    "INSERT INTO ta_contact_memory (tenant_id, agent_id, external_chat_id, category, fact, importance, "
                    "source_message_at) VALUES (:t, :a, :e, :c, :f, 5, NOW())"
                ),
                {"t": tenant_id, "a": agent_id, "e": external_chat_id, "c": CATEGORIA, "f": fato},
            )
            await s.commit()
        logger.info("contexto_anuncio: guardado agent=%s contato=%s", agent_id, external_chat_id[:20])
        return True
    except Exception:  # noqa: BLE001
        logger.warning("contexto_anuncio: não gravei agent=%s", agent_id, exc_info=True)
        return False


async def bloco(agent_id: int, external_chat_id: str) -> str:
    """O bloco do anúncio mais recente deste contato nos últimos 30 dias, ou "" (nunca levanta)."""
    if not external_chat_id:
        return ""
    try:
        from sqlalchemy import text as _sa_text

        from core.db import db_context

        async with db_context() as s:
            fato = (
                await s.execute(
                    _sa_text(
                        "SELECT fact FROM ta_contact_memory WHERE agent_id = :a AND external_chat_id = :e "
                        "AND category = :c AND created_at > :desde ORDER BY id DESC LIMIT 1"
                    ),
                    {
                        "a": agent_id,
                        "e": external_chat_id,
                        "c": CATEGORIA,
                        "desde": datetime.utcnow() - timedelta(days=VALIDADE_DIAS),
                    },
                )
            ).scalar()
        return bloco_do_anuncio(fato)
    except Exception:  # noqa: BLE001
        logger.warning("contexto_anuncio: não li o anúncio agent=%s", agent_id, exc_info=True)
        return ""
