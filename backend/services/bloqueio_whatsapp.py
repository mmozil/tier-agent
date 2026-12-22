"""Bloquear um número no WhatsApp oficial (22/12/2026, CCDA — pedido do Augusto).

Pedido: «tem umas conversas tão nada a ver chegando (...) aquela questão de bloquear, pra que a pessoa também
pare de mandar mensagem». O bloqueio é o da META, `POST /{phone_number_id}/block_users` (desbloquear = `DELETE`
no mesmo caminho, mesmo corpo). Regras da Meta que mandam aqui:

- só dá para bloquear quem escreveu para o número nas **últimas 24 horas** (senão volta 131047);
- bloqueada, a pessoa não consegue escrever para o número, e a empresa não consegue mandar nada para ela.

O número que vai à Meta é o `external_id` da conversa (o wa_id que a própria Meta mandou), não o telefone do
cadastro: o do CRM pode estar sem o 9º dígito. `ta_wa_bloqueio` guarda quem bloqueou e por quê, e é o que os
lembretes (`callbacks`) leem para parar sem perguntar à Meta. Nunca apaga mensagem nem conversa.
"""

from __future__ import annotations

import logging

import httpx
from sqlalchemy import delete, select

from models import TaAgent, TaConnector, TaConversation, TaWaBloqueio
from services.disparo_oficial import chave_tolerante, so_digitos

logger = logging.getLogger(__name__)

# Erro da Meta → (código nosso, o que aconteceu, o que fazer). Os da página «Block users» (22/12/2026).
_ERROS: dict[int, tuple[str, str, str]] = {
    131047: (
        "fora_da_janela",
        "A Meta só deixa bloquear quem escreveu para o número nas últimas 24 horas.",
        "bloqueie quando a pessoa escrever de novo.",
    ),
    131021: ("proprio_numero", "Esse é o número da própria escola.", "confira o contato do card."),
    139101: (
        "lista_cheia",
        "A lista de bloqueados do número chegou ao limite da Meta (64 mil).",
        "fale com o suporte da Tier.",
    ),
    130429: ("muitas_tentativas", "A Meta pediu para esperar antes de tentar de novo.", "tente em alguns minutos."),
}


class Recusa(Exception):
    """Não bloqueou: `codigo` para o ERP, `mensagem` + `o_que_fazer` para a pessoa."""

    def __init__(self, codigo: str, mensagem: str, o_que_fazer: str, *, meta_code: int | None = None):
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        self.o_que_fazer = o_que_fazer
        self.meta_code = meta_code

    def detalhe(self) -> dict:
        d = {"codigo": self.codigo, "mensagem": self.mensagem, "o_que_fazer": self.o_que_fazer}
        if self.meta_code is not None:
            d["meta_code"] = self.meta_code
        return d


async def conversa_do_numero(db, connector_id: int, numero: str | None) -> TaConversation | None:
    """A conversa mais recente deste número NESTE conector (casamento tolerante ao 9º dígito)."""
    chave = chave_tolerante(numero)
    if not chave:
        return None
    fim = so_digitos(numero)[-8:]
    linhas = (
        (
            await db.execute(
                select(TaConversation)
                .where(TaConversation.connector_id == connector_id, TaConversation.external_id.like(f"%{fim}%"))
                .order_by(TaConversation.last_message_at.desc())
                .limit(20)
            )
        )
        .scalars()
        .all()
    )
    return next((c for c in linhas if chave_tolerante(c.external_id) == chave), None)


async def numero_do_contato(db, tenant_id: int, conversa_id: int | None, numero: str | None) -> str | None:
    """O número da pessoa que a aba Conversas do card mostra (22/12/2026, revisão).

    O card guarda o ponteiro de UMA conversa (`conversa_id`), e a aba junta todas as conversas do mesmo contato.
    O telefone do cadastro pode ser outro (celular × telefone). Por isso o número sai do ponteiro quando ele é
    telefone de verdade. Conversa de outro tenant, `@lid` do Baileys (320 em 22/12, não é telefone), grupo e
    webchat caem no telefone do cadastro."""
    if conversa_id:
        conv = await db.get(TaConversation, conversa_id)
        ag = await db.get(TaAgent, conv.agent_id) if conv else None
        ext = (conv.external_id or "") if conv else ""
        if (
            ag is not None
            and ag.tenant_id == tenant_id
            and conv.connector_kind in ("whatsapp", "whatsapp_cloud")
            and "@lid" not in ext
            and "@g.us" not in ext
            and len(so_digitos(ext.split("@")[0])) >= 10
        ):
            return ext.split("@")[0]
    return numero


async def conector_do_registro(db, tenant_id: int, connector_id: int) -> TaConnector | None:
    """O conector oficial onde o número foi bloqueado, se ainda ativo e deste tenant: o desbloqueio vai pelo
    mesmo número oficial que bloqueou."""
    r = await db.execute(
        select(TaConnector)
        .join(TaAgent, TaConnector.agent_id == TaAgent.id)
        .where(
            TaConnector.id == connector_id,
            TaAgent.tenant_id == tenant_id,
            TaConnector.kind == "whatsapp_cloud",
            TaConnector.enabled.is_(True),
        )
    )
    return r.scalars().first()


async def bloqueio_do_numero(db, tenant_id: int, numero: str | None) -> TaWaBloqueio | None:
    """O registro de bloqueio deste número em qualquer conector do tenant (para a tela mostrar o estado)."""
    chave = chave_tolerante(numero)
    if not chave:
        return None
    r = await db.execute(
        select(TaWaBloqueio)
        .where(TaWaBloqueio.tenant_id == tenant_id, TaWaBloqueio.chave == chave)
        .order_by(TaWaBloqueio.id.desc())
        .limit(1)
    )
    return r.scalars().first()


async def esta_bloqueado(db, connector_id: int | None, numero: str | None) -> bool:
    chave = chave_tolerante(numero)
    if not chave or not connector_id:
        return False
    r = await db.execute(
        select(TaWaBloqueio.id).where(TaWaBloqueio.connector_id == connector_id, TaWaBloqueio.chave == chave).limit(1)
    )
    return r.scalars().first() is not None


def _primeiro_erro(dados: dict) -> int | None:
    for f in (dados.get("block_users") or {}).get("failed_users") or []:
        for e in f.get("errors") or []:
            if isinstance(e.get("code"), int):
                return e["code"]
    erro = dados.get("error") or {}
    return erro.get("code") if isinstance(erro.get("code"), int) else None


def ler_resposta(dados: dict, *, desbloquear: bool) -> int | None:
    """Função pura. `None` = a Meta confirmou o número; senão o código do erro (0 = sem código)."""
    lista = (dados.get("block_users") or {}).get("removed_users" if desbloquear else "added_users") or []
    if lista:
        return None
    return _primeiro_erro(dados) or 0


async def bloquear(
    db,
    *,
    tenant_id: int,
    conn,
    cfg: dict,
    numero: str,
    desbloquear: bool = False,
    motivo: str | None = None,
    quem: str | None = None,
) -> dict:
    """Bloqueia (ou desbloqueia) o número no conector oficial `conn`. Levanta `Recusa` com o porquê."""
    from services.connectors.adapters.whatsapp_cloud import GRAPH_BASE, resolve_cloud_creds
    from services.connectors.base import ConnectorConfig

    conv = await conversa_do_numero(db, conn.id, numero)
    registro = None
    if desbloquear:
        # Desbloqueia o MESMO número que foi à Meta no bloqueio: o do cadastro pode estar sem o 55 (revisão 22/12).
        chave_pedida = chave_tolerante(numero)
        if chave_pedida:
            registro = (
                await db.execute(
                    select(TaWaBloqueio)
                    .where(TaWaBloqueio.connector_id == conn.id, TaWaBloqueio.chave == chave_pedida)
                    .order_by(TaWaBloqueio.id.desc())
                    .limit(1)
                )
            ).scalars().first()
    alvo = so_digitos(registro.numero if registro is not None else (conv.external_id if conv else ""))
    if not alvo:
        if desbloquear:
            raise Recusa(
                "nao_bloqueado",
                "Este número não está bloqueado pelo sistema.",
                "se foi bloqueado direto na Meta, desbloqueie por lá.",
            )
        if not so_digitos(numero):
            raise Recusa("sem_numero", "O contato não tem telefone.", "cadastre o celular no contato.")
        raise Recusa(
            "sem_conversa",
            "Esta pessoa nunca escreveu para o número oficial.",
            "só dá para bloquear quem escreveu nas últimas 24 horas.",
        )
    pnid, token = resolve_cloud_creds(ConnectorConfig(data=cfg))
    if not pnid or not token:
        raise Recusa("sem_credencial", "O número oficial está sem credencial da Meta.", "fale com o suporte da Tier.")
    corpo = {"messaging_product": "whatsapp", "block_users": [{"user": f"+{alvo}"}]}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as cli:
            r = await cli.request(
                "DELETE" if desbloquear else "POST",
                f"{GRAPH_BASE}/{pnid}/block_users",
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                json=corpo,
            )
        dados = r.json() if r.content else {}
    except (httpx.HTTPError, ValueError) as e:
        logger.warning("bloqueio: Meta não respondeu (conector %s): %s", conn.id, e)
        raise Recusa("meta_fora", "A Meta não respondeu agora.", "tente de novo em instantes.") from e
    erro = ler_resposta(dados if isinstance(dados, dict) else {}, desbloquear=desbloquear)
    if erro is not None:
        codigo, msg, fazer = _ERROS.get(
            erro, ("meta_recusou", "A Meta recusou o pedido.", "tente de novo; se repetir, fale com o suporte da Tier.")
        )
        logger.info("bloqueio: Meta recusou (conector %s, conversa %s): %s", conn.id, conv.id if conv else None, erro)
        raise Recusa(codigo, msg, fazer, meta_code=erro or None)

    chave = chave_tolerante(alvo)
    await db.execute(delete(TaWaBloqueio).where(TaWaBloqueio.connector_id == conn.id, TaWaBloqueio.chave == chave))
    if registro is not None:
        await db.execute(delete(TaWaBloqueio).where(TaWaBloqueio.id == registro.id))
    if not desbloquear:
        db.add(
            TaWaBloqueio(
                tenant_id=tenant_id,
                connector_id=conn.id,
                numero=alvo[:32],
                chave=chave[:32],
                motivo=(motivo or "")[:255] or None,
                quem=(quem or "")[:120] or None,
            )
        )
    await db.commit()
    logger.info(
        "bloqueio: conector %s conversa %s %s",
        conn.id,
        conv.id if conv else None,
        "desbloqueada" if desbloquear else "bloqueada",
    )
    return {"ok": True, "bloqueado": not desbloquear, "conversation_id": conv.id if conv else None}
