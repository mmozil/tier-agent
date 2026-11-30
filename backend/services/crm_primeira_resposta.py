"""1ª resposta HUMANA ao lead → CRM, por conversa com card (30/11/2026, regra 18.3 da «Rotina por Meta» da M7).

Pedido do dono: o CRM mostrar o tempo até a 1ª resposta humana e o % respondido em até 4h. O CRM só sabe quando a
pessoa REGISTROU o contato (tarefa, nota) — medido em novembro: mediana de 28 a 50 h pelo registro contra 4 a 11 h
pelas mensagens. A resposta de verdade está aqui. Este ciclo manda ao CRM, POR CONVERSA LIGADA A UM CARD, só duas
horas — nada de texto, nada de telefone:

- **chegou_em** = a 1ª mensagem do CONTATO na conversa do card. Se o mesmo contato escreveu ANTES por outro número da
  conta (o celular de uma consultora, o número da IA), vale a mais antiga — mas só dentro de `JANELA_CHEGADA` (7 dias)
  antes da 1ª mensagem da conversa do card. Mais velha que isso é outra conversa (cliente antigo, lead que voltou),
  que o CRM conta como outro lead. Medido em novembro (M7, 188 leads com conversa): 12 contatos tinham mensagem
  anterior em outra conversa — 1 a menos de 1 h, 6 entre 1 e 7 dias, 5 entre 7 e 30 dias.
- **respondeu_em** = a 1ª mensagem de uma PESSOA da equipe ao mesmo contato, por QUALQUER número da conta, a partir da
  chegada (decisão do dono, 30/11: a consultora costuma responder do próprio celular). Sem resposta → None.

Quem conta como pessoa (o mesmo «humano» de `metricas_atendimento`): `role="agent"` — resposta pelo painel ou pelo
celular (fromMe do número). NÃO contam: a IA (`assistant`), as automações (follow-up, callback, lembrete, envio
proativo do CRM — todas gravadas como `assistant`) e o DISPARO em lote (`agent` com «Disparo · …» em `model_used`):
é campanha, não resposta àquele lead — e o envio de modelo pelo ERP também sai com essa marca. CONTA o MODELO da
«Nova conversa com modelo» (`agent` com «Modelo · …», gravado só por `routes/whatsapp_oficial.py`, quando uma pessoa
manda): é a consultora respondendo tarde, fora da janela de 24h, onde o WhatsApp exige modelo (correção do dono,
30/11 — tirá-lo deixava o lead fora da base e o número melhor do que é). O `member_id`
NÃO é exigido: o dono entra no painel como tenant, sem membro, e a resposta dele é de pessoa (medido em 30/11, 60
dias: CCDA 32 respostas `agent` sem membro no número oficial, todas sem wamid nem fromMe — saíram pelo painel; M7 217
assim em outubro, nenhuma depois de 25/10, e nenhuma muda os leads de novembro).

Mesmo contato = `historico_contato.chave_do_contato` (só canais de telefone; `…@lid` fica só na própria conversa)
reduzida a DDD + 8 últimos dígitos (`disparo_oficial.chave_tolerante`, o casamento do ERP): com e sem o 9º dígito é a
mesma pessoa. Medido em novembro (M7): a chave exata e a tolerante deram o mesmo resultado nos 188 leads.

Quais conversas: as que têm card (`crm_opportunity_id`) e cujo CONTATO teve mensagem nova desde a última rodada — a
resposta pelo celular da consultora não mexe na conversa do card, por isso a atividade é olhada no contato inteiro.
Na 1ª rodada de cada tenant, as dos últimos `JANELA_PRIMEIRA_RODADA` dias. A marca de até onde foi é o maior id de
`ta_message_log` visto (não a hora: a fala do celular guardada é gravada depois com a hora de quando foi dita), com
`MARGEM_IDS` de folga para a transação que pegou id antes e gravou depois. Reenviar é inofensivo: o CRM faz upsert,
nunca apaga e só troca a resposta por uma MAIS CEDO.

🚨 JANELA DO CARD (revisão independente, 30/11): o Agent guarda UMA conversa por contato. Sem limite, o contato antigo
que volta e vira card NOVO era medido com a chegada e a resposta do lead antigo — e o CRM, que só troca a chegada por
uma mais cedo, nunca corrigiria. Agora chegada e resposta só contam a partir da CRIAÇÃO DO CARD − `JANELA_CHEGADA`
(a mesma folga do «outro número»); sem mensagem do contato nessa janela, o par não vai. O Agent não guarda quando o
card nasceu (o vínculo é só `crm_opportunity_id`), então pergunta ao CRM (`POST /crm/agent/cards-criados`, só ids e
horas). Sem essa rota no CRM a rodada falha e tenta de novo — nada é mandado sem a janela.

🚨 Nenhuma transação fica aberta enquanto se espera o CRM: a rodada LÊ tudo para a memória, fecha a transação, e só
então fala com o CRM; a marca é gravada numa transação curta e própria.

DESLIGADO por padrão (`CRM_PRIMEIRA_RESPOSTA_ATIVA`). Falha do CRM só loga e tenta na próxima rodada — nunca encosta
no atendimento.
"""

from __future__ import annotations

import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from models import TaAgent, TaConversation, TaMessageLog, TaRuntimeParam
from services.disparo_oficial import MARCA_DISPARO, chave_tolerante
from services.historico_contato import chave_do_contato

logger = logging.getLogger(__name__)

JANELA_CHEGADA = timedelta(days=7)
JANELA_PRIMEIRA_RODADA = timedelta(days=60)
MARGEM_IDS = 200
LOTE = 500
PARAM_CURSOR = "crm_primeira_resposta_ate_msg"  # TaRuntimeParam escopo=tenant: o maior id de mensagem já olhado

CONTATO, HUMANO = "user", "agent"


@dataclass(frozen=True)
class Msg:
    conversation_id: int
    id: int
    role: str
    model_used: str | None
    em: datetime


def ligado() -> bool:
    from core.config import get_settings

    return bool(getattr(get_settings(), "crm_primeira_resposta_ativa", False))


def e_resposta_humana(role: str | None, model_used: str | None) -> bool:
    """Mensagem de uma pessoa da equipe. O disparo em lote é `agent` mas é campanha, não resposta; o modelo da «Nova
    conversa» (`MARCA_MODELO`) é uma pessoa respondendo fora da janela de 24h e CONTA. Puro."""
    return role == HUMANO and not (model_used or "").startswith(MARCA_DISPARO)


def chave_contato(external_id: str | None, kind: str | None) -> str:
    """DDD + 8 últimos dígitos do telefone do contato; "" quando o id não é telefone (lid, grupo, webchat). Puro."""
    digitos = chave_do_contato(external_id, kind)
    return chave_tolerante(digitos) if digitos else ""


def par_da_conversa(
    conversation_id: int, msgs_do_contato: list[Msg], desde: datetime | None = None
) -> tuple[datetime | None, datetime | None]:
    """(chegada, 1ª resposta humana) da conversa do card. `msgs_do_contato` = as mensagens de TODAS as conversas do
    contato na conta, a do card inclusive. `desde` = o começo da janela do CARD (criação − `JANELA_CHEGADA`): nada
    antes disso conta, nem a chegada nem a resposta — o Agent guarda UMA conversa por contato, e o contato antigo que
    volta e vira card novo herdaria as horas do lead antigo (achado da revisão, 30/11). Sem mensagem do contato na
    conversa do card dentro da janela → (None, None): não há lead para medir. Puro."""
    ordenadas = sorted(
        (m for m in msgs_do_contato if m.em is not None and (desde is None or m.em >= desde)),
        key=lambda m: (m.em, m.id),
    )
    primeira = next((m.em for m in ordenadas if m.conversation_id == conversation_id and m.role == CONTATO), None)
    if primeira is None:
        return None, None
    chegada = min(
        (m.em for m in ordenadas if m.role == CONTATO and primeira - JANELA_CHEGADA <= m.em <= primeira),
        default=primeira,
    )
    resposta = next((m.em for m in ordenadas if m.em >= chegada and e_resposta_humana(m.role, m.model_used)), None)
    return chegada, resposta


def _iso(d: datetime | None) -> str | None:
    return d.replace(microsecond=0).isoformat() + "Z" if d else None


@dataclass
class Leitura:
    """O que a rodada leu do banco para um tenant — tudo em memória, para a transação fechar ANTES de falar com o
    CRM. `alvo` = (conversa com card, id do card)."""

    alvo: list[tuple[int, int]]
    chave_de: dict[int, str]
    por_chave: dict[str, list[int]]
    msgs: dict[int, list[Msg]]

    @property
    def cards(self) -> list[int]:
        return sorted({op for _, op in self.alvo})


def itens_dos_pares(leitura: Leitura, criados: dict[int, datetime]) -> list[dict]:
    """Monta o lote do CRM: uma linha por conversa com card e mensagem do contato DENTRO da janela do card. `criados`
    = {id do card: criação}, vindo do CRM — card sem data (apagado, de outra conta) não vai. Só ids e horas. Puro."""
    itens = []
    for cid, oportunidade in leitura.alvo:
        criado = criados.get(oportunidade)
        if criado is None:
            continue
        k = leitura.chave_de.get(cid) or f"conv:{cid}"
        todas = [m for c in leitura.por_chave.get(k, [cid]) for m in leitura.msgs.get(c, [])]
        chegada, resposta = par_da_conversa(cid, todas, desde=criado - JANELA_CHEGADA)
        if chegada is None:
            continue
        itens.append(
            {
                "conversa_externa_id": str(cid),
                "oportunidade_id": oportunidade,
                "chegou_em": _iso(chegada),
                "respondeu_em": _iso(resposta),
            }
        )
    return itens


async def ler_contatos(db, tenant_id: int, *, desde_id: int | None, ate_id: int, agora: datetime) -> Leitura | None:
    """As conversas com card cujo contato teve mensagem nova em (desde_id, ate_id], com as mensagens de todas as
    conversas desses contatos; `desde_id=None` = 1ª rodada, as dos últimos `JANELA_PRIMEIRA_RODADA` dias. None = nada
    a medir. SÓ LEITURA — nenhuma coluna de texto é lida."""
    agentes = [r[0] for r in (await db.execute(select(TaAgent.id).where(TaAgent.tenant_id == tenant_id))).all()]
    if not agentes:
        return None
    q = (
        select(TaMessageLog.conversation_id)
        .join(TaConversation, TaConversation.id == TaMessageLog.conversation_id)
        .where(TaConversation.agent_id.in_(agentes), TaMessageLog.id <= ate_id)
        .distinct()
    )
    if desde_id is None:
        q = q.where(TaMessageLog.created_at >= agora - JANELA_PRIMEIRA_RODADA)
    else:
        q = q.where(TaMessageLog.id > max(0, desde_id - MARGEM_IDS))
    ativas = {r[0] for r in (await db.execute(q)).all()}
    if not ativas:
        return None

    convs = (
        await db.execute(
            select(
                TaConversation.id,
                TaConversation.external_id,
                TaConversation.connector_kind,
                TaConversation.crm_opportunity_id,
            ).where(TaConversation.agent_id.in_(agentes))
        )
    ).all()
    chave_de: dict[int, str] = {}
    por_chave: dict[str, list[int]] = defaultdict(list)
    for cid, ext, kind, _ in convs:
        k = chave_contato(ext, kind) or f"conv:{cid}"
        chave_de[cid] = k
        por_chave[k].append(cid)
    chaves_ativas = {chave_de[c] for c in ativas if c in chave_de}
    alvo = [(cid, int(opp)) for cid, _, _, opp in convs if opp and chave_de[cid] in chaves_ativas]
    if not alvo:
        return None

    envolvidas = sorted({c for cid, _ in alvo for c in por_chave[chave_de[cid]]})
    msgs: dict[int, list[Msg]] = defaultdict(list)
    for i in range(0, len(envolvidas), 2000):
        rows = (
            await db.execute(
                select(
                    TaMessageLog.conversation_id,
                    TaMessageLog.id,
                    TaMessageLog.role,
                    TaMessageLog.model_used,
                    TaMessageLog.created_at,
                ).where(
                    TaMessageLog.conversation_id.in_(envolvidas[i : i + 2000]),
                    TaMessageLog.role.in_((CONTATO, HUMANO)),
                )
            )
        ).all()
        for cid, mid, role, modelo, em in rows:
            msgs[cid].append(Msg(cid, mid, role, modelo, em))
    return Leitura(alvo, chave_de, dict(por_chave), dict(msgs))


async def _tenants_com_card(db) -> list[int]:
    rows = await db.execute(
        select(TaAgent.tenant_id)
        .join(TaConversation, TaConversation.agent_id == TaAgent.id)
        .where(TaConversation.crm_opportunity_id.isnot(None))
        .distinct()
    )
    return sorted(int(r[0]) for r in rows.all())


def _como_id(valor: str | None) -> int | None:
    try:
        return int((valor or "").strip())
    except ValueError:
        return None


def _onde(tenant_id: int) -> tuple:
    return (
        TaRuntimeParam.escopo == "tenant",
        TaRuntimeParam.escopo_id == tenant_id,
        TaRuntimeParam.key == PARAM_CURSOR,
    )


async def _ler_cursor(db, tenant_id: int) -> int | None:
    return _como_id((await db.execute(select(TaRuntimeParam.value).where(*_onde(tenant_id)))).scalars().first())


async def _gravar_cursor(db, tenant_id: int, ate_id: int) -> None:
    """Transação CURTA e própria: só a marca, depois que o CRM recebeu."""
    linha = (await db.execute(select(TaRuntimeParam).where(*_onde(tenant_id)))).scalars().first()
    if linha is None:
        db.add(TaRuntimeParam(escopo="tenant", escopo_id=tenant_id, key=PARAM_CURSOR, value=str(ate_id)))
    else:
        linha.value = str(ate_id)
    await db.commit()


def datas_dos_cards(criados: dict | None) -> dict[int, datetime]:
    """{"123": "2026-11-10T12:00:00Z"} do CRM → {123: datetime UTC sem fuso}. Valor ruim é ignorado. Puro."""
    out: dict[int, datetime] = {}
    for k, v in (criados or {}).items():
        try:
            d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
            out[int(k)] = d.astimezone(UTC).replace(tzinfo=None) if d.tzinfo else d
        except (TypeError, ValueError):
            continue
    return out


async def _itens_do_tenant(erp, tenant_id: int, leitura: Leitura) -> list[dict] | None:
    """Pergunta ao CRM a criação dos cards e monta o lote. None = tenant sem conta no CRM. Só HTTP + conta pura."""
    itens: list[dict] = []
    for i in range(0, len(leitura.cards), LOTE):
        ids = leitura.cards[i : i + LOTE]
        resp = await erp.criacao_dos_cards(agent_tenant_id=tenant_id, oportunidade_ids=ids)
        if resp.get("nao_vinculado"):
            return None
        do_lote = set(ids)
        parte = Leitura([a for a in leitura.alvo if a[1] in do_lote], leitura.chave_de, leitura.por_chave, leitura.msgs)
        itens += itens_dos_pares(parte, datas_dos_cards(resp.get("criados")))
    return itens


async def rodar_ciclo(db) -> dict:
    """Uma rodada: para cada tenant com card, LÊ (e fecha a transação), pergunta ao CRM a criação dos cards, calcula e
    manda os pares; a marca só anda se o CRM recebeu tudo.

    🚨 Nenhuma transação fica aberta enquanto se espera o CRM (achado da revisão, 30/11): a chamada pode levar até
    20 s por tenant e, com a leitura aberta, o `ALTER TABLE` da subida do Agent (`main.py`, sem `lock_timeout`) entra
    na fila atrás dela — e toda consulta de mensagem entra na fila atrás do ALTER."""
    from services import erp_crm_client

    if not ligado():
        return {"ligado": False}
    if not erp_crm_client.integracao_ativa():
        return {"ligado": True, "integracao": False}
    try:
        ate_id = (await db.execute(select(func.max(TaMessageLog.id)))).scalar()
        tenants = await _tenants_com_card(db) if ate_id else []
    finally:
        await db.rollback()  # só leitura até aqui: fecha antes de qualquer chamada ao CRM
    resumo = {"ligado": True, "tenants": 0, "itens": 0, "falhas": 0}
    agora = datetime.utcnow()
    for tenant_id in tenants:
        try:
            desde = await _ler_cursor(db, tenant_id)
            if desde is not None and desde >= ate_id:
                continue
            leitura = await ler_contatos(db, tenant_id, desde_id=desde, ate_id=ate_id, agora=agora)
        except Exception:  # noqa: BLE001 — um tenant com problema não para os outros
            logger.exception("primeira resposta → CRM: leitura falhou tenant=%s", tenant_id)
            resumo["falhas"] += 1
            continue
        finally:
            await db.rollback()  # a leitura fecha AQUI: daqui até a marca, nenhuma transação aberta
        itens: list[dict] | None = []
        try:
            if leitura is not None:
                itens = await _itens_do_tenant(erp_crm_client, tenant_id, leitura)
            for i in range(0, len(itens or []), LOTE):
                resp = await erp_crm_client.enviar_primeira_resposta(
                    agent_tenant_id=tenant_id, itens=itens[i : i + LOTE]
                )
                if resp.get("nao_vinculado"):
                    itens = None
                    break
        except erp_crm_client.ErpCrmError:
            logger.warning("primeira resposta → CRM falhou (tenant %s) — tenta na próxima", tenant_id, exc_info=True)
            resumo["falhas"] += 1
            continue
        if itens is None:
            logger.info("primeira resposta → CRM: tenant %s sem conta no CRM — marcado como levado", tenant_id)
        try:
            await _gravar_cursor(db, tenant_id, ate_id)
        except Exception:  # noqa: BLE001 — a marca não andou: a próxima rodada reenvia (o CRM é idempotente)
            logger.exception("primeira resposta → CRM: marca não gravada tenant=%s", tenant_id)
            await db.rollback()
            resumo["falhas"] += 1
            continue
        resumo["tenants"] += 1
        resumo["itens"] += len(itens or [])
    return resumo
