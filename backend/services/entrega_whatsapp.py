"""Tiques de entrega nos balões do número oficial — enviada · entregue · lida · não entregue (13/11/2026).

Pedido do CCDA (o Marcos): ver no balão, como no WhatsApp, se a mensagem chegou e se foi lida. A Meta já
manda isso por mensagem (`ta_wa_envio_status`, uma linha por wamid com o estado mais avançado).

🚨 A mensagem NOSSA no número oficial não guarda o wamid (medido 13/11: 0 de 409 em 2 dias — IA, painel e
modelo). O elo é a conversa + a hora: o status nasce segundos depois do envio (a resposta da IA é gravada
um instante ANTES de sair; o modelo também). Exato pelo wamid quando existir; senão, a mensagem nossa
mais próxima no tempo, até 2 min. Resposta em vários balões = vários status na mesma mensagem: falha
manda; senão vale o MENOS avançado (só é «lida» se todos foram lidos).

O motivo da falha sai em português: o caso que abriu isto foi o de 12/11 — 22 mensagens do painel não
chegaram (janela de 24 h fechada) e a tela dizia que tinham ido.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy import or_, select

FOLGA = timedelta(minutes=2)
ROTULO = {0: "enviada", 1: "enviada", 2: "entregue", 3: "lida", 9: "falhou"}

# 16/11/2026 (CCDA): «deixar bem claro por que não foi entregue» — cada motivo diz o que aconteceu E o que
# fazer. Os três primeiros são decisão da Meta sobre a PESSOA, não defeito do nosso número.
MOTIVOS = {
    131047: (
        "passaram mais de 24 h desde a última mensagem da família: texto livre não sai mais — "
        "use «Enviar modelo» (modelo aprovado) para retomar"
    ),
    131049: (
        "a Meta segurou esta mensagem de MARKETING: a família já recebeu muitas mensagens de marketing de "
        "empresas nos últimos dias. Não é defeito do número — tente de novo daqui a alguns dias ou ligue"
    ),
    130472: (
        "o número da família está num grupo de teste da Meta que não recebe mensagens de MARKETING. "
        "Pelo WhatsApp não há o que fazer — fale por ligação"
    ),
    131026: (
        "o número não recebe mensagens: não tem WhatsApp, usa versão muito antiga do app ou bloqueou o "
        "nosso número — confira o telefone ou ligue"
    ),
    131050: "a família pediu para não receber mensagens de marketing desta empresa",
    131051: "tipo de mensagem não aceito",
    131053: "o arquivo não pôde ser enviado",
    131056: "muitas mensagens seguidas para o mesmo número — espere um pouco",
    132000: "as variáveis do modelo não batem com o modelo aprovado",
    132001: "o modelo não existe ou não está aprovado neste idioma",
    # 14/11/2026 — os que travam número recém-cadastrado (o dono viu só «Não consegui enviar»).
    131042: "a conta da Meta está sem forma de pagamento válida — cadastre no Gerenciador do WhatsApp",
    131030: "o número de destino não está na lista de teste deste número",
    131031: "a conta da Meta está bloqueada ou restrita",
    131045: "o número ainda não terminou o registro na Meta",
    133010: "o número ainda não está registrado na Meta",
    131005: "o acesso à conta da Meta foi negado (permissão do app)",
    131008: "faltou um dado obrigatório na mensagem",
    131009: "um dos dados da mensagem é inválido",
    132015: "o modelo está pausado pela Meta (qualidade baixa)",
    132016: "o modelo foi desativado pela Meta",
    368: "a conta foi bloqueada temporariamente por política da Meta",
}


def explicar_erro_meta(texto: str) -> str:
    """Texto cru de erro da Meta → motivo em português + o código. Sem código conhecido, o texto cru."""
    import re

    t = str(texto or "")
    for m in re.finditer(r"\b(\d{3,6})\b", t):
        cod = int(m.group(1))
        if cod in MOTIVOS:
            return f"{MOTIVOS[cod]} (código {cod})"
    return t[:300]


def motivo(codigo: int | None, erro: str | None) -> str:
    if codigo in MOTIVOS:
        return MOTIVOS[codigo]
    texto = (erro or "").strip()
    return f"erro {codigo}: {texto}"[:160] if codigo else (texto[:160] or "a Meta não entregou")


def casar(
    mensagens: list[tuple[int, datetime | None, str | None]],
    statuses: list[tuple[str, datetime | None, int, int | None, str | None]],
) -> dict[int, dict]:
    """Regra pura. `mensagens` = só as NOSSAS: (id, criada_em, wamid). `statuses` = (wamid, criado_em,
    ordem, erro_codigo, erro). Devolve {id_da_mensagem: {"entrega": …, "entrega_erro": …}}."""
    por_wamid = {w: mid for mid, _, w in mensagens if w}
    sem_wamid = [(mid, t) for mid, t, w in mensagens if not w and t]
    juntos: dict[int, list[tuple[int, int | None, str | None]]] = {}
    for wamid, quando, ordem, codigo, erro in statuses:
        mid = por_wamid.get(wamid)
        if mid is None and quando and sem_wamid:
            perto_id, perto_t = min(sem_wamid, key=lambda x: abs((x[1] - quando).total_seconds()))
            if abs((perto_t - quando).total_seconds()) <= FOLGA.total_seconds():
                mid = perto_id
        if mid is not None:
            juntos.setdefault(mid, []).append((int(ordem), codigo, erro))
    saida: dict[int, dict] = {}
    for mid, lista in juntos.items():
        falha = next((x for x in lista if x[0] == 9), None)
        if falha:
            saida[mid] = {"entrega": "falhou", "entrega_erro": motivo(falha[1], falha[2])}
        else:
            saida[mid] = {"entrega": ROTULO.get(min(x[0] for x in lista), "enviada"), "entrega_erro": None}
    return saida


def wamid_por_mensagem(
    mensagens: list[tuple[int, datetime | None, str | None]],
    statuses: list[tuple[str, datetime | None, int, int | None, str | None]],
) -> dict[int, str]:
    """Regra pura, o mesmo casamento do `casar`: {id_da_mensagem: wamid do 1º balão dela}.

    Responder citando uma mensagem NOSSA no oficial (09/12/2026) — a mensagem não guarda o wamid,
    então ele vem daqui. Status `failed` fica de fora: a família nunca recebeu aquele balão, e citar
    o que ela não tem não faz sentido. Resposta em vários balões = cita o primeiro."""
    por_wamid = {w: mid for mid, _, w in mensagens if w}
    sem_wamid = [(mid, t) for mid, t, w in mensagens if not w and t]
    achados: dict[int, tuple[datetime, str]] = {}
    for wamid, quando, ordem, _codigo, _erro in statuses:
        mid = por_wamid.get(wamid)
        if mid is None and quando and sem_wamid:
            perto_id, perto_t = min(sem_wamid, key=lambda x: abs((x[1] - quando).total_seconds()))
            if abs((perto_t - quando).total_seconds()) <= FOLGA.total_seconds():
                mid = perto_id
        if mid is None or int(ordem) == 9 or not wamid:
            continue
        atual = achados.get(mid)
        chave = quando or datetime.max
        if atual is None or chave < atual[0]:
            achados[mid] = (chave, wamid)
    return {mid: w for mid, (_, w) in achados.items()}


async def wamid_da_nossa(db, conv, mensagem) -> str | None:
    """O wamid de UMA mensagem nossa desta conversa no oficial, pelo status de entrega. None = não achou."""
    from models import TaMessageLog
    from models import TaWaEnvioStatus as S

    t = getattr(mensagem, "created_at", None)
    if getattr(conv, "connector_kind", None) != "whatsapp_cloud" or not t:
        return None
    # As vizinhas entram no casamento: o status vai para a mensagem MAIS PERTO, não para a pedida.
    vizinhas = (
        await db.execute(
            select(TaMessageLog.id, TaMessageLog.created_at, TaMessageLog.wa_message_id).where(
                TaMessageLog.conversation_id == conv.id,
                TaMessageLog.role.in_(("agent", "assistant")),
                TaMessageLog.created_at >= t - 2 * FOLGA,
                TaMessageLog.created_at <= t + 2 * FOLGA,
            )
        )
    ).all()
    nossas = [(r[0], r[1], r[2]) for r in vizinhas]
    if not any(mid == mensagem.id for mid, _, _ in nossas):
        nossas.append((mensagem.id, t, getattr(mensagem, "wa_message_id", None)))
    quem = [S.conversation_id == conv.id]
    final = _final(conv.external_id)
    if final and getattr(conv, "connector_id", None):
        quem.append((S.connector_id == conv.connector_id) & S.destino.like(f"%{final}"))
    rows = (
        await db.execute(
            select(S.wamid, S.criado_em, S.ordem, S.erro_codigo, S.erro)
            .where(or_(*quem), S.criado_em >= t - FOLGA, S.criado_em <= t + FOLGA)
            .order_by(S.criado_em)
        )
    ).all()
    return wamid_por_mensagem(nossas, [(r[0], r[1], r[2], r[3], r[4]) for r in rows]).get(mensagem.id)


def _final(telefone: str | None) -> str | None:
    digitos = re.sub(r"\D", "", telefone or "")
    return digitos[-8:] if len(digitos) >= 8 else None


async def da_conversa(db, conv, msgs) -> dict[int, dict]:
    """Os tiques das mensagens nossas desta conversa. Só no número oficial; nunca derruba a tela."""
    from models import TaWaEnvioStatus as S

    if getattr(conv, "connector_kind", None) != "whatsapp_cloud":
        return {}
    nossas = [(m.id, m.created_at, m.wa_message_id) for m in msgs if m.role in ("agent", "assistant")]
    if not nossas:
        return {}
    horas = [t for _, t, _ in nossas if t]
    if not horas:
        return {}
    de, ate = min(horas) - FOLGA, max(horas) + FOLGA
    quem = [S.conversation_id == conv.id]
    final = _final(conv.external_id)
    if final and getattr(conv, "connector_id", None):
        quem.append((S.connector_id == conv.connector_id) & S.destino.like(f"%{final}"))
    wamids = [w for _, _, w in nossas if w]
    if wamids:
        quem.append(S.wamid.in_(wamids))
    rows = (
        await db.execute(
            select(S.wamid, S.criado_em, S.ordem, S.erro_codigo, S.erro)
            .where(or_(*quem), S.criado_em >= de, S.criado_em <= ate)
            .order_by(S.criado_em)
        )
    ).all()
    return casar(nossas, [(r[0], r[1], r[2], r[3], r[4]) for r in rows])


async def fora_do_casamento(db, wamid: str | None, tenant_id: int | None, connector_id: int | None = None) -> None:
    """A REAÇÃO enviada pelo painel (09/12/2026) tem wamid próprio, e a Meta manda status dele.

    O casamento acima é pela conversa + a hora: sem isto, o «enviada» (ou o «falhou») da reação grudava
    na mensagem nossa mais próxima — o tique dela caía de «lida» para «enviada» e o «responder citando»
    passava a citar a reação. A linha fica sem conversa e sem destino: o webhook só avança o
    status (`registrar_status` não mexe nesses campos), e nenhum dos dois filtros a encontra mais
    (o do número exige o destino). O NÚMERO fica: o relatório do oficial conta por número, e a
    reação também é mensagem enviada por ele. Achados da revisão independente de 09/12."""
    from sqlalchemy import update
    from sqlalchemy.exc import IntegrityError

    from models import TaWaEnvioStatus as S

    if not wamid:
        return
    soltar = update(S).where(S.wamid == wamid).values(conversation_id=None, destino=None)
    r = await db.execute(soltar.execution_options(synchronize_session=False))
    if (r.rowcount or 0) > 0:
        return
    try:
        async with db.begin_nested():
            db.add(S(wamid=wamid[:128], tenant_id=tenant_id, connector_id=connector_id, status="accepted", ordem=0))
            await db.flush()
    except IntegrityError:  # o webhook gravou no meio — solta a dele
        await db.execute(soltar.execution_options(synchronize_session=False))
