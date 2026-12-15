"""A família avisa que vai se atrasar, ou que não vem à visita (CCDA, 15/12/2026).

Dois casos reais:
- 14/12, 08:10 (conversa 2825): atrasada e a caminho, a mãe avisou, e a IA mandou ligar na secretaria.
- 15/12, 10:02 (conversa 3454): a conversa estava com a equipe, a IA calada. A mãe pediu para trocar a
  visita das 14:00 daquele dia e ninguém ficou sabendo.

Por isso a detecção roda em TODA mensagem que chega, com a IA respondendo ou não, antes do modelo. O
ERP (`POST /crm-agenda/{slug}/aviso`) decide se há visita a que o aviso se refira, grava a nota no card e
toca o sino da consultora. O que a IA diz depois vem de `GET /familia` (`aviso`), em `agenda_familia`.

🚨 Aqui a regra é só «PARECE um aviso»: sem visita de hoje ou por vir, o ERP não grava nada. As frases que
já enganaram a regra estão em `tests/test_agenda_aviso.py`: mexeu numa expressão, rode o arquivo inteiro.
🚨 Opt-in por agente (`ta_runtime_param`, key `agenda_avisar_equipe` = 1). Sem ele, nada muda.
🚨 O telefone é o do canal, e a frase da família nunca vai para o log.
"""

from __future__ import annotations

import asyncio
import logging
import re
import unicodedata

import httpx

logger = logging.getLogger(__name__)

PARAM_KEY = "agenda_avisar_equipe"
CANAIS = ("whatsapp", "whatsapp_cloud")
#: Teto da chamada inteira (o do httpx é por fase: conectar, mandar, ler).
_TIMEOUT_S = 4.0


def _limpo(texto: str | None) -> str:
    t = unicodedata.normalize("NFKD", texto or "")
    t = "".join(c for c in t if not unicodedata.combining(c)).lower()
    for de, para in _ABREVIADO:
        t = de.sub(para, t)
    return re.sub(r"\s+", " ", t).strip()


#: O jeito de escrever do WhatsApp, antes de qualquer regra («ñ vou hj», «atrazada»).
_ABREVIADO = (
    (re.compile(r"\b(?:n|nn|naum)\b"), "nao"),
    (re.compile(r"\bhj\b"), "hoje"),
    (re.compile(r"\b(?:pra|p)\b"), "para"),
    (re.compile(r"\bpro\b"), "para o"),
    (re.compile(r"\batraz"), "atras"),
)

# ── Tudo abaixo casa no texto SEM acento, minúsculo e com as abreviações abertas ──
_DIA = (
    r"(?:(?:n?es[st][ea]|[nd]?[ao]|ess[ea]) )?(?:hoje|amanha|segunda|terca|quarta|quinta|sexta|semana|horario|"
    r"dia|data|visita)\b"
)
_IR = r"(?:ir|vir|chegar|comparecer|aparecer|estar|participar|visitar|fazer a visita|passar (?:ai|la))\b"

#: «Não vou (conseguir) ir», «não dá pra ir hoje», «não consigo amanhã», «não tem como eu ir», «vou faltar».
_NAO_VOU = re.compile(
    r"\bnao (?:vou|vamos|irei|iremos|vai|vao|posso|pode|podemos|poderei|poderemos|consigo|consegue|conseguimos|consegui|"
    r"conseguirei|conseguiremos|pude|pudemos|da|deu|dara|e possivel|sera possivel|foi possivel)"
    r"(?: mais)?(?: (?:conseguir|poder|dar tempo|dar|ser possivel|ter como))?(?: mais)?(?: (?:de|para))?"
    rf"(?: (?:eu|nos|a gente))? (?:{_IR}|{_DIA})|"
    rf"\bnao (?:tem|tenho|temos|vou ter|vai ter) como (?:(?:eu|nos|a gente) )?(?:{_IR}|{_DIA})|"
    r"\b(?:vou|vamos|irei|iremos|preciso|terei) (?:ter (?:que|de) |precisar |que )?faltar\b|"
    r"\b(?:hoje|amanha|segunda|terca|quarta|quinta|sexta|dia|horario)\b[^.!?]{0,20}\bnao (?:consigo|posso|vou|da)\s*(?:[.!]|$)"
)
#: «Não vou conseguir.», «Não poderei», «não vai dar» — solto, sem dizer o quê. Com dinheiro na frase, é outra coisa.
_NAO_VOU_SOLTO = re.compile(
    r"\bnao (?:(?:vou|vamos|irei|iremos|poderei|poderemos|conseguirei|conseguiremos)(?: mais)?|(?:vou|vamos) (?:mais )?(?:conseguir|poder)(?: mais)?|"
    r"vai (?:mais )?(?:dar|rolar|ser possivel)(?: mais| mesmo)?)"
    r"\s*(?:$|[.,!;]|infelizmente\b|desculp|porque\b|pois\b|por (?:conta|causa)\b|devido\b|obrigad)"
)
_DINHEIRO = re.compile(r"\b(?:valor|car[oa]|pagar|pagamento|mensalidade|orcamento|financeir\w*|preco|matricul\w*|boleto)\b")
#: Quem não vem é OUTRA pessoa: «meu marido não vai conseguir ir, mas eu vou», «só eu vou, tudo bem?».
_OUTRO_NAO_VAI = re.compile(
    r"\b(?:marido|espos[oa]|mulher|mae|pai|avo|av[oa]|el[ea]|filh[oa]|namorad[oa]|companheir[oa]|irma|irmao|espoza)\b[^.!?]{0,20}"
    r"\bnao (?:vai|consegue|pode|podera|vem|ira)\b"
)
_EU_VOU = re.compile(r"\b(?:so eu|eu vou|vou (?:so eu|sozinh[oa]|sim|mesmo assim)|sozinh[oa])\b")
#: A hora não vai bater, mas a família vem: com «atrasar» na mesma frase, é atraso.
_NAO_CHEGO_NA_HORA = re.compile(
    r"\bnao (?:vou|vamos|irei|consigo|vai)(?: conseguir| poder| dar para)? chegar (?:ai |la )?(?:no horario|na hora|a tempo|as \d)"
)

#: O contrário do pedido, ou só uma hipótese. Sai do texto antes da leitura: «não precisa cancelar», «não é pra
#: cancelar», «se precisar remarcar eu aviso», «qualquer coisa eu remarco», «não consigo chegar antes».
_NAO_MUDA = re.compile(
    r"\bnao (?:e |sera |vai ser )?(?:preciso|precisa|precisamos|precisar|quero|queremos|queria|vou|vamos|pretendo|necessario)"
    r"(?: mais)?(?: (?:precisar|querer|ter que))?(?: mais)? (?:cancel|desmarc|desmarq|remarc|remarq|reagend|mud|troc|adi|alter)\w*|"
    r"\bnao (?:e para )?(?:cancel|desmarc|desmarq|remarc|remarq|reagend)\w*|"
    r"\bse (?:eu |a gente |nos |caso )?(?:precisar(?:mos)?|for (?:preciso|necessario)|tiver(?:mos)?|acontecer|houver|surgir|"
    r"(?:eu )?(?:me )?atrasar|nao (?:conseguir|puder|der|for))\b[^.!?;]{0,45}|"
    r"\bqualquer (?:coisa|imprevisto|problema|mudanca)\b[^.!?;]{0,45}|\bcaso (?:eu |a gente |nos |nao |haja |tenha |ocorra )[^.!?;]{0,45}|"
    r"\bnao (?:\w+ ){1,3}chegar (?:\w+ ){0,3}(?:antes|mais cedo)\b"
)
#: O que já foi feito: «obrigada por remarcar», «já remarquei», «consegui remarcar».
_JA_FEITO = re.compile(
    r"\b(?:obrigad\w*|agradec\w*) (?:\w+ ){0,2}(?:por|pel[oa]) (?:\w+ )?(?:remarc|reagend|mudar|trocar)\w*|"
    r"\bja (?:remarquei|reagendei|cancelei|desmarquei|remarcamos|reagendamos|remarcaram|cancelaram|reagendaram)\b|"
    r"\bconsegui (?:remarcar|reagendar|desmarcar|cancelar|mudar|trocar)\b"
)
_OUTRA_COISA = (
    r"(?! (?:(?:a|o|as|os|minha|meu|nossa|nosso|ess[ea]|est[ea]|d[eao]s?) )*(?:matric|rematric|contrat|plano|disparo|mensag|"
    r"inscri|cadastro|curso|boleto|cart[ao]|compra|natacao|aula))"
)
_DA_ESCOLA = r"(?! d[eao]s? (?:aulas?|escola|turma|turno|entrada|saida|curso|integral|natacao|colegio|pagamento|vencimento|boleto|mensalidade))"
_QUER_MUDAR = re.compile(
    rf"\b(?:desmarc|cancel)(?:ar|a|o|e|em|amos|ei|aremos|arei)\b{_OUTRA_COISA}|\b(?:desmarqu|remarqu)(?:e|em|emos)\b|"
    r"\bremarc(?:ar|a|o|amos|aria|armos)\b|\breagend(?:ar|a|o|e|em|amos|amento|armos)\b|"
    r"\b(?:mudar|trocar|adiar|transferir|alterar|antecipar) (?:\w+ ){0,4}?(?:visita|horario|data|dia|hora|amanha|segunda|terca|"
    rf"quarta|quinta|sexta)\b{_DA_ESCOLA}|"
    r"\badiar\b(?! (?:a |o )?(?:matric|pagament))|\bdesist(?:i|o|ir|imos|iu) d[ae] visita\b|"
    r"\bnao (?:quero|queremos|vou querer|vamos querer|tenho interesse|temos interesse) mais (?:\w+ ){0,3}visita\b|"
    r"\bdeixar para (?:amanha|segunda|terca|quarta|quinta|sexta|semana|a semana|dia \d)|"
    r"\bpassar (?:(?:a |nossa |minha )?visita )?para (?:o |a )?(?:outr|amanha|segunda|terca|quarta|quinta|sexta|dia \d|proxim|as \d)|"
    r"\b(?:ser|ir|vou|vamos|marcar|deixar|fica|ficar|agendar) (?:depois )?(?:para |em )?(?:um )?outro (?:dia|horario)\b"
)

#: Motivo sem dizer que não vem. Vale, mas perde para «já estou a caminho» e para «vou atrasar».
_MOTIVO = re.compile(
    r"\b(?:tive|tivemos|teve|acab\w+ de ter|surgiu|surgiram|aconteceu|aconteceram|ocorreu|houve|apareceu|devido a?|estou com|estamos com|com)"
    r"(?: (?:um|uns|uma|o|a|alguns|pequeno|grande))* (?:imprevistos?|compromissos?|contratempos?|emergencias?)\b|"
    r"\b(?:fiquei|fique|ficando|ficou|esta|estou|to|ta|amanheceu|acordou|estamos|estao) (?:muito |bem |bastante )?"
    r"(?:doentes?|com febre|internad[oa]s?)\b|\bpass(?:ando|ei|ou) mal\b"
)

_DESCULPA_PELO_ATRASO = re.compile(r"\b(?:desculp\w*|perdao|perdoe) (?:me )?(?:pel)?[oa]s? (?:\w+ )?(?:atraso|demora)\b(?! (?:em|para|por|de|na|no) )")
#: O atraso que não é da visita: «ele está atrasado na leitura», «sem atraso», «não vou me atrasar».
_OUTRO_ATRASO = re.compile(
    r"\b(?:ele|ela|filh[oa]|menin[oa]) (?:\w+ ){0,4}atrasad\w*|\btolerancia\b[^.!?]{0,20}atras\w*|\batras\w* (?:na|no|de|da|em) (?:leitura|"
    r"escola|materia|fala|linguagem|aprend\w*|desenvolv\w*|serie|conteudo|escrita|pagamento|mensalidade)|\bsem atras\w*|\bnao (?:vou|vamos|irei) (?:me )?(?:chegar )?atras\w*|"
    r"\b(?:boleto|pagamento|mensalidade|parcela) (?:\w+ )?atrasad\w*"
)
#: Vai chegar depois da hora, com todas as letras.
_ATRASO = re.compile(
    r"\batras(?:o|ar|arei|arem|aremos|ad[oa]s?|adinh[oa]s?|and[oa]|ei|amos)\b|"
    r"\bcheg\w+ (?:ai |la )?(?:\w+ ){0,3}(?:depois|mais tarde)\b|"
    r"\b(?:pres[oa]s?|parad[oa]s?|peg(?:uei|amos|ando|ou)|enfrentando|por causa d[eo]|devido ao?|culpa do) (?:\w+ ){0,3}transito\b|"
    r"\btransito (?:\w+ ){0,2}(?:horrivel|parado|pesado|intenso|ruim|complicado|terrivel|caotico|pessimo)\b|"
    r"^(?:muito |o )?transito[.! ]*$"
)
#: Vem vindo, ou disse a que horas chega. Só o ERP sabe se é atraso: ele compara com a hora da visita.
_A_CAMINHO = re.compile(
    r"\b(?:a|no) caminho\b|\b(?:estou|to|estamos|tamo|tamos|ja) (?:\w+ )?(?:chegando|no transito)\b|"
    r"\b(?:estou|to|estamos|tamo|tamos|ja) (?:\w+ )?indo\b(?! (?:(?:para|ao|a|no) )?(?:o |a )?(?:trabalh|servico|viaj|embora|dormir|"
    r"medico|hospital|mercado|buscar))|"
    r"\bcheg(?:o|ar|arei|amos|aremos|ando) (?:ai |la |no colegio |na escola )?(?:em \d|daqui|umas? |uns |por volta|(?:so |somente )?as \d|"
    r"\d{1,2}(?:[:h]| ?min))|\bdaqui a pouco (?:eu )?(?:chego|estou)\b"
)
_ANTES_DA_HORA = re.compile(r"\bcheg\w+ (?:\w+ ){0,4}(?:antes|mais cedo|adiantad[oa]s?)\b")
#: Voltou atrás: agora consegue vir. 🚨 «Confirmado» e «vou sim» ficam de fora: depois de pedir outro horário, é ao
#: horário NOVO que a família responde, e a consultora leria «agora vem» na visita velha.
_VEM = re.compile(r"(?<!nao )\b(?:consegui(?:mos)?|(?:vou|vamos) conseguir) (?:ir|vir|chegar)\b")
_OUTRO_DIA = re.compile(
    r"\b(?:amanha|segunda|terca|quarta|quinta|sexta|sabado|semana|mes|dia \d|outro dia|outra data|proxim[oa])\b"
)
#: «Vou atrasar» é o aviso. «Muito trânsito» e «me atrasei no trabalho» podem ser só o motivo do que ela já disse.
_VOU_ATRASAR = re.compile(r"\b(?:vou|vamos|irei|iremos|devo|posso|chego|chegar|chegarei) (?:\w+ ){0,5}(?:atras\w*|depois|mais tarde)\b")


def ler_aviso(texto: str | None) -> tuple[str | None, bool]:
    """(tipo, é só um motivo?). Tipo: «nao_vem» (não vem ou quer mudar) · «atraso» · «a_caminho» · «vem» · None. Puro.

    A ordem é a força da frase: pedir para remarcar ou dizer que não vai vence trânsito e «já estou indo»
    («não vou conseguir ir, já estou indo pro trabalho»). Já o motivo solto («tive um imprevisto») perde
    para quem diz que está vindo (conversa 3328).

    🚨 Só um motivo = True: a família escreve em pedaços, e «vou atrasar 15 minutos» + «tive um imprevisto» não é
    «não vem». O ERP usa o motivo para ABRIR um aviso, nunca para trocar o que ela já tinha dito."""
    t = _limpo(texto)
    if not t:
        return None, False
    t = _JA_FEITO.sub(" ", _NAO_MUDA.sub(" ", t))
    if _QUER_MUDAR.search(t):
        return "nao_vem", False
    sem_desculpa = _DESCULPA_PELO_ATRASO.sub(" ", t)
    sem_outro = _OUTRO_ATRASO.sub(" ", sem_desculpa)
    atraso = bool(_ATRASO.search(sem_outro))
    if _OUTRO_NAO_VAI.search(t) and _EU_VOU.search(t):
        return None, False
    if _NAO_VOU.search(t) or (_NAO_VOU_SOLTO.search(t) and not _DINHEIRO.search(t)):
        resto, na_hora = _NAO_CHEGO_NA_HORA.subn(" ", t)
        return ("atraso" if na_hora and (atraso or _A_CAMINHO.search(resto)) else "nao_vem"), False
    if _ANTES_DA_HORA.search(t):
        return None, False
    if atraso:
        return "atraso", not _VOU_ATRASAR.search(sem_outro)
    if _A_CAMINHO.search(t):
        return (None if _OUTRO_DIA.search(t) else "a_caminho"), False
    if _MOTIVO.search(t):
        return (None, False) if _EU_VOU.search(t) else ("nao_vem", True)
    if _VEM.search(t) and not _OUTRO_DIA.search(t):
        return "vem", False
    return ("a_caminho", True) if sem_desculpa != t else (None, False)


def tipo_do_aviso(texto: str | None) -> str | None:
    """Só o tipo de `ler_aviso`."""
    return ler_aviso(texto)[0]


async def avisar_equipe(
    db, agent_id: int, connector_kind: str, external_chat_id: str | None, texto: str | None, *, ia_calada: bool
) -> dict | None:
    """Parece um aviso? Conta ao ERP. None = não é o caso (ou não deu). Nunca levanta exceção.

    Roda antes do modelo e na conversa assumida: por isso o regex vem primeiro e quase nenhuma mensagem
    passa dele."""
    tipo, so_motivo = ler_aviso(texto)
    if not tipo or connector_kind not in CANAIS or "@lid" in (external_chat_id or ""):
        return None
    telefone = re.sub(r"\D", "", (external_chat_id or "").split("@")[0])
    if len(telefone) < 8:
        return None
    try:
        slug = await _slug_se_ligado(db, agent_id)
        if not slug:
            return None
        from core.config import get_settings
        from services.agenda_tools import _base_url

        secret = (get_settings().tier_erp_integration_secret or "").strip()
        if not secret:
            return None
        async with asyncio.timeout(_TIMEOUT_S), httpx.AsyncClient(timeout=_TIMEOUT_S) as cli:
            r = await cli.post(
                f"{_base_url()}/{slug}/aviso",
                headers={"X-Tier-Integration-Secret": secret, "X-Tier-Telefone": telefone},
                json={"tipo": tipo, "texto": (texto or "").strip()[:2000], "ia_calada": ia_calada, "so_motivo": so_motivo},
            )
        if r.status_code != 200:
            logger.warning("agenda_aviso: POST aviso %s retornou %s", slug, r.status_code)
            return None
        data = r.json()
    except Exception as e:  # noqa: BLE001 — o aviso nunca atrasa nem derruba o atendimento
        logger.warning("agenda_aviso: agente %s falhou: %s", agent_id, type(e).__name__)
        return None
    if not isinstance(data, dict):
        return None
    logger.info(
        "agenda_aviso: agente %s tipo=%s avisado=%s novo=%s motivo=%s",
        agent_id, tipo, data.get("avisado"), data.get("novo"), data.get("motivo"),
    )
    return data


async def _slug_se_ligado(db, agent_id: int) -> str | None:
    """O slug da agenda, se o agente tem o aviso ligado."""
    from sqlalchemy import select

    from models import TaRuntimeParam
    from services.agenda_tools import get_agenda_slug

    ligado = (
        await db.execute(
            select(TaRuntimeParam.value)
            .where(
                TaRuntimeParam.escopo == "agent",
                TaRuntimeParam.escopo_id == agent_id,
                TaRuntimeParam.key == PARAM_KEY,
            )
            .order_by(TaRuntimeParam.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if str(ligado or "").strip().lower() not in ("1", "true", "sim"):
        return None
    return await get_agenda_slug(db, agent_id)
