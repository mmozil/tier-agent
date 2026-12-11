"""Agenda tools — ferramentas BUILTIN de agendamento de visita (calendário público do CRM).

Gate por agente via `TaRuntimeParam` (escopo='agent', key='agenda_slug'): se o agente tem o
param setado (ex.: 'ccda'), ele ganha as tools `consultar_horarios_visita` e `agendar_visita`
no loop de tool-use do tier_engine — mesma mecânica de merge da federação MCP, mas chamando
a API pública do calendário do CRM direto por HTTP (GET config/slots + POST agendar), sem
servidor MCP no meio.

GENÉRICO por agenda: o slug vem da config do agente; os rótulos de nome/empresa, as opções
de assunto (série) e as perguntas extras vêm do `GET /crm-agenda/{slug}` — nada de cliente
hardcodado aqui. O schema da tool `agendar_visita` é montado dinamicamente a partir da
config da agenda (perguntas extras viram parâmetros; obrigatórias entram em `required`).

REGRA DURA: `agendar_visita` só executa o POST quando TODOS os campos obrigatórios da agenda
vierem preenchidos (pré-checagem local + a própria API devolve 422 com a mensagem certa, que
é repassada ao modelo). Timeout HTTP de 10s; falha de rede → o handler devolve instrução pra
o agente pedir desculpas e oferecer o link público `https://crm.tier.finance/calendario/{slug}`.

Imports de `models` são adiados pra dentro das funções: o módulo fica importável em teste
unitário puro (sem env de banco).
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from core.config import get_settings
from services import agenda_familia

logger = logging.getLogger(__name__)

AGENDA_SLUG_PARAM = "agenda_slug"
# Lista FECHADA de ferramentas da agenda que o agente enxerga (CSV, mesmo escopo do
# slug). Sem o param, nada muda: o agente ganha todas, como sempre. Existe porque
# ligar a agenda num agente ligava junto as que MEXEM no card (etapa, perda,
# campo) — o CCDA (agente 26, 11/11/2026) quer só consultar e marcar visita.
AGENDA_TOOLS_PARAM = "agenda_tools"

_HTTP_TIMEOUT_S = 10.0  # REGRA DURA do contrato — nunca segurar o turno além disso
# A consulta da família roda em TODA mensagem, antes de o modelo pensar: curta, e sem ela a IA
# segue como sempre seguiu.
_FAMILIA_TIMEOUT_S = 3.0
_CONFIG_TTL_S = 300.0
# slug -> (monotonic_ts, config). Stale-if-error: config velha é melhor que tool nenhuma.
_config_cache: dict[str, tuple[float, dict]] = {}

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# O dia pedido + os seguintes com horário. A consulta começa NO dia pedido (`de=`).
_MAX_DIAS = 4
# 🚨 Era 12 e cortava a TARDE (11/11/2026): a grade do CCDA tem ~16 horários por
# dia, e o 13º em diante (14h às 17h) não chegava ao modelo — «de tarde» virava
# «não tenho». Agora cabe o dia inteiro.
_MAX_SLOTS_POR_DIA = 24
# Movimento perto de um horário: visitas da grade ocupadas até 60 min antes/depois.
_JANELA_MOVIMENTO_MIN = 60
_TRANQUILOS_POR_PERIODO = 3

PUBLIC_CALENDAR_BASE = "https://crm.tier.finance/calendario"


def _base_url() -> str:
    return get_settings().tier_erp_api_url.rstrip("/") + "/api/crm-agenda"


def _fallback_msg(slug: str, remarcacao: bool = False) -> str:
    if remarcacao:
        # 🚨 Revisão de 10/12/2026: o link agenda uma visita NOVA e não desmarca a antiga — para quem
        # está remarcando, ficariam duas visitas no nome dela.
        return (
            "[a agenda está temporariamente indisponível. Peça desculpas e diga que não conseguiu "
            "acessar a agenda agora. Se a família está REMARCANDO uma visita que já tem, NÃO mande link "
            "nenhum: peça para ligar na secretaria (o número está nas suas instruções). Só se for a "
            f"primeira visita dela, ofereça o link {PUBLIC_CALENDAR_BASE}/{slug} para agendar pela página.]"
        )
    return (
        "[a agenda está temporariamente indisponível. Peça desculpas ao cliente, diga que não "
        "conseguiu acessar a agenda agora e ofereça o link "
        f"{PUBLIC_CALENDAR_BASE}/{slug} para ele agendar direto pela página.]"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Lógica PURA (testável sem HTTP/banco)
# ─────────────────────────────────────────────────────────────────────────────
def _slugify(label: str) -> str:
    """Transforma o label de uma pergunta em nome de parâmetro seguro pro schema.

    Ex.: 'Como conheceu o Colégio?' -> 'como_conheceu_o_colegio'."""
    s = unicodedata.normalize("NFKD", label or "").encode("ascii", "ignore").decode()
    s = re.sub(r"[^a-zA-Z0-9]+", "_", s).strip("_").lower()
    return s[:48] or "campo"


def build_tool_schemas(slug: str, config: dict) -> tuple[list[dict], dict[str, str]]:
    """Monta os schemas OpenAI-function das duas tools a partir da config da agenda.

    Devolve `(schemas, extras_map)` onde extras_map mapeia nome-do-parâmetro -> label
    ORIGINAL da pergunta extra (o POST /agendar casa resposta por label exato)."""
    titulo = (config.get("titulo") or "visita").strip()
    labels = config.get("labels") or {}
    nome_label = (labels.get("nome") or "Nome completo").strip()
    empresa_label = (labels.get("empresa") or "").strip()
    assuntos = [a.get("nome") for a in (config.get("assuntos") or []) if isinstance(a, dict) and a.get("nome")]
    perguntas = config.get("perguntas_extras") or []
    local = (config.get("local") or "").strip()

    consultar = {
        "type": "function",
        "function": {
            "name": "consultar_horarios_visita",
            "description": (
                f"Consulta os horários DISPONÍVEIS do calendário de agendamento ('{titulo}'). "
                "SEMPRE consulte aqui antes de oferecer qualquer horário — nunca invente horário "
                "nem ofereça horário que não veio desta ferramenta."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "data": {
                        "type": "string",
                        "description": "Data desejada no formato AAAA-MM-DD (ex.: 2026-08-20).",
                    }
                },
                "required": ["data"],
            },
        },
    }

    props: dict[str, dict] = {
        "inicio": {
            "type": "string",
            "description": (
                "Horário escolhido pelo cliente — copie EXATAMENTE o campo 'inicio' de um "
                "horário disponível retornado por consultar_horarios_visita "
                "(ISO 8601 com fuso, ex.: 2026-08-20T09:40:00-03:00). Nunca invente."
            ),
        },
        "nome": {"type": "string", "description": f"{nome_label} (pergunte na conversa se ainda não tiver)."},
    }
    required = ["inicio", "nome"]
    if empresa_label:
        props["empresa"] = {
            "type": "string",
            "description": f"{empresa_label} (pergunte na conversa se ainda não tiver).",
        }
        required.append("empresa")
    assunto_desc = "Assunto da visita — OBRIGATÓRIO. Use exatamente uma das opções da lista."
    props["assunto"] = {"type": "string", "description": assunto_desc}
    if assuntos:
        props["assunto"]["enum"] = assuntos
    required.append("assunto")
    props["telefone"] = {
        "type": "string",
        "description": (
            "Telefone/WhatsApp do cliente com DDD (opcional — se não informar, o número do "
            "WhatsApp da própria conversa é usado automaticamente). Só preencha se o CLIENTE escreveu "
            "outro número na conversa; NUNCA use o telefone da própria empresa/escola."
        ),
    }
    props["email"] = {"type": "string", "description": "E-mail do cliente (opcional, se ele informar)."}

    extras_map: dict[str, str] = {}
    for i, p in enumerate(perguntas):
        label = str((p or {}).get("label") or "").strip()
        if not label:
            continue
        pname = _slugify(label)
        if pname in props or pname in extras_map:
            pname = f"{pname}_{i + 1}"
        extras_map[pname] = label
        props[pname] = {
            "type": "string",
            "description": f'Resposta do cliente à pergunta: "{label}"',
        }
        if (p or {}).get("obrigatoria"):
            required.append(pname)

    agendar = {
        "type": "function",
        "function": {
            "name": "agendar_visita",
            "description": (
                f"Cria o agendamento de visita ('{titulo}')"
                + (f" — local: {local}." if local else ".")
                + " Só chame quando o cliente JÁ escolheu um horário disponível E você já coletou "
                "TODOS os campos obrigatórios na conversa. Se faltar algo, pergunte antes."
            ),
            "parameters": {"type": "object", "properties": props, "required": required},
        },
    }
    return [consultar, agendar], extras_map


def missing_required_fields(args: dict, agendar_schema: dict) -> list[str]:
    """Campos obrigatórios do schema que vieram vazios/ausentes nos args do modelo."""
    fn = (agendar_schema or {}).get("function") or {}
    required = ((fn.get("parameters") or {}).get("required")) or []
    return [r for r in required if not str((args or {}).get(r) or "").strip()]


def telefone_do_modelo(bruto: Any) -> str:
    """Dígitos do telefone que o MODELO passou — e só quando parece telefone.

    🚨 O modelo manda placeholder. Em 04/09/2026 ele passou `{TELEFONE_3}` e o
    `re.sub` de não-dígitos deixou `"3"`: telefone de um dígito não casa com
    contato nenhum, então CADA agendamento nasceu com cliente e card NOVOS
    (14268/69/70), soltos do card da conversa — e o CRM ficou parado em "Entrada
    de Lead" enquanto a família achava que tinha visita marcada."""
    digitos = re.sub(r"\D", "", str(bruto or ""))
    return digitos if 10 <= len(digitos) <= 13 else ""


def telefone_dito_pelo_cliente(digitos: str, textos_cliente: list[str]) -> bool:
    """O número aparece em alguma mensagem do CLIENTE? (pelos 8 últimos dígitos)."""
    final = (digitos or "")[-8:]
    return len(final) == 8 and any(final in re.sub(r"\D", "", t or "") for t in textos_cliente)


def build_agendar_payload(
    args: dict,
    extras_map: dict[str, str],
    customer_phone: str | None = None,
    textos_cliente: list[str] | None = None,
) -> dict:
    """Monta o body do POST /crm-agenda/{slug}/agendar a partir dos args da tool.

    - extras (parâmetros dinâmicos) voltam a ser `respostas_extras: [{label, resposta}]`
      com o label ORIGINAL da agenda (o backend valida por label exato);
    - telefone: o informado na conversa continua tendo prioridade (a família às
      vezes dá o número de outro responsável) — mas agora só quando PARECE um
      telefone (ver `telefone_do_modelo`). Sem ele, cai no telefone REAL do
      canal, que é a identidade com que o ERP acha o contato e o card.

    🚨 10/12/2026 (CCDA, conversa 3240): o modelo mandou o telefone da SECRETARIA, que está na
    persona. A visita nasceu num contato novo com o número da escola, a confirmação saiu para lá,
    e quando a mãe pediu para remarcar o sistema disse que não havia visita. Por isso, havendo
    telefone do canal, o do modelo só vale se o CLIENTE o escreveu (`textos_cliente`)."""
    args = args or {}
    canal = re.sub(r"\D", "", customer_phone or "")
    informado = telefone_do_modelo(args.get("telefone"))
    if len(canal) >= 10 and informado[-8:] == canal[-8:]:
        informado = ""  # o mesmo número escrito de outro jeito: vale o do canal, que o ERP reconhece
    if (
        informado
        and len(canal) >= 10
        and textos_cliente is not None
        and not telefone_dito_pelo_cliente(informado, textos_cliente)
    ):
        logger.warning("agenda_tools: telefone do modelo não foi dito pelo cliente; usando o do canal")
        informado = ""
    telefone = informado or canal
    body: dict[str, Any] = {
        "inicio": str(args.get("inicio") or "").strip(),
        "nome": str(args.get("nome") or "").strip(),
        "assunto": str(args.get("assunto") or "").strip(),
    }
    empresa = str(args.get("empresa") or "").strip()
    if empresa:
        body["empresa"] = empresa
    if telefone:
        body["telefone"] = telefone
    email = str(args.get("email") or "").strip()
    if email:
        body["email"] = email
    extras = []
    for pname, label in extras_map.items():
        resposta = str(args.get(pname) or "").strip()
        if resposta:
            extras.append({"label": label, "resposta": resposta})
    if extras:
        body["respostas_extras"] = extras
    return body


_SEMANA_PT = ("segunda-feira", "terça-feira", "quarta-feira", "quinta-feira",
              "sexta-feira", "sábado", "domingo")


def _dia_da_semana(iso: str) -> str:
    """O dia da semana de uma data ISO.

    🚨 NÃO entra na oferta de visita: o documento manda 'Dia 00/00 às 00h', sem
    dia da semana, e o agente dizendo "Domingo 31/08" estava errado duas vezes —
    o dia estava errado E não devia estar ali. Fica no payload só para quando a
    família pergunta que dia da semana é. Conta, não juízo: quem tem o calendário
    é o servidor."""
    try:
        from datetime import date as _d

        y, m, dd = (int(x) for x in iso[:10].split("-"))
        return _SEMANA_PT[_d(y, m, dd).weekday()]
    except Exception:  # noqa: BLE001
        return ""


def _dia_br(iso: str) -> str:
    """dd/mm — o formato que a família lê."""
    try:
        return "%s/%s" % (iso[8:10], iso[5:7])
    except Exception:  # noqa: BLE001
        return iso


def _minutos(hora: Any) -> int | None:
    """'HH:MM' -> minutos do dia; None se não for hora."""
    try:
        h, m = str(hora or "").split(":")[:2]
        return int(h) * 60 + int(m)
    except Exception:  # noqa: BLE001
        return None


def _periodos_do_dia(slots_do_dia: list[dict]) -> dict:
    """Manhã/tarde do dia e, em cada período, os horários com MENOS movimento perto.

    «Ver o que é melhor para o atendimento» (dono, 11/11/2026): no CCDA cada
    horário fecha quando uma visita começa nele, e a equipe atende em paralelo. Um
    horário livre cercado de horários ocupados cai numa hora em que as consultoras
    já estão com outras famílias; um horário com a vizinhança livre espalha a
    carga. 🚨 É uma APROXIMAÇÃO lida da própria grade (horários `ocupado` até
    60 min antes ou depois) — o /slots não diz quantas visitas há em cada hora.
    Desempate pelo mais cedo, e a saída volta em ordem de hora.
    """
    ocupados = [
        m for s in slots_do_dia
        if s.get("motivo") == "ocupado" and (m := _minutos(s.get("hora"))) is not None
    ]
    manha: list[str] = []
    tarde: list[str] = []
    movimento: dict[str, int] = {}
    for s in slots_do_dia:
        m = _minutos(s.get("hora"))
        if not s.get("disponivel") or m is None:
            continue
        hora = str(s.get("hora"))
        (manha if m < 12 * 60 else tarde).append(hora)
        movimento[hora] = sum(1 for o in ocupados if abs(o - m) <= _JANELA_MOVIMENTO_MIN)

    def _tranquilos(horas: list[str]) -> list[str]:
        escolhidos = sorted(horas, key=lambda h: (movimento.get(h, 0), _minutos(h) or 0))[:_TRANQUILOS_POR_PERIODO]
        return sorted(escolhidos, key=lambda h: _minutos(h) or 0)

    return {
        "manha": manha,
        "tarde": tarde,
        "mais_tranquilos": {"manha": _tranquilos(manha), "tarde": _tranquilos(tarde)},
    }


def summarize_slots(slots_payload: dict, data_pedida: str) -> dict:
    """Resume a resposta de /slots pro modelo: só horários disponíveis, agrupados por dia.

    O marcador 'AGENDÁVEIS' no resumo é DE PROPÓSITO: liga o freio `denies_slots` do
    tier_engine (que pega o modelo negando horário quando a ferramenta retornou algum)."""
    slots = (slots_payload or {}).get("slots") or []
    disponiveis = [s for s in slots if s.get("disponivel")]
    # A grade INTEIRA de cada dia (livres e ocupados) — é dela que sai o movimento.
    grade_por_dia: dict[str, list[dict]] = {}
    for s in slots:
        grade_por_dia.setdefault(s.get("dia") or str(s.get("inicio") or "")[:10], []).append(s)
    dias: dict[str, list[dict]] = {}
    for s in disponiveis:
        dia = s.get("dia") or str(s.get("inicio") or "")[:10]
        if len(dias) >= _MAX_DIAS and dia not in dias:
            continue
        lst = dias.setdefault(dia, [])
        if len(lst) >= _MAX_SLOTS_POR_DIA:
            continue
        # Item 8 do CCDA (09/09/2026) — no rodízio cada horário já diz quem
        # atende; a Nathalia pode dizer "às 8h com a Jaqueline" sem inventar.
        lst.append({"hora": s.get("hora"), "inicio": s.get("inicio"), **({"com": s["atendente"]} if s.get("atendente") else {})})
    total = sum(len(v) for v in dias.values())
    if not total:
        return {
            "data_pedida": data_pedida,
            "aviso": (
                "Nenhum horário disponível nesse período "
                f"({slots_payload.get('de')} a {slots_payload.get('ate')}). "
                "Consulte outra data."
            ),
        }
    saida = {
        "status": f"{total} horários AGENDÁVEIS",
        "data_pedida": data_pedida,
        "semana_pedida": _dia_da_semana(data_pedida),
        "duracao_min": slots_payload.get("duracao_min"),
        "timezone": slots_payload.get("timezone"),
        # 🚨 `semana` e `dia_br` vêm do SERVIDOR. Sem eles o modelo tinha de
        # deduzir o dia da semana da data ISO — e errava. Medido numa conversa
        # real: 31/08 é SEGUNDA e ele ofereceu "domingo", a família corrigiu, ele
        # ofereceu "sábado", errado de novo. Dia da semana é conta, não juízo:
        # quem tem o calendário é o servidor.
        "dias": [
            {
                "dia": d,
                "semana": _dia_da_semana(d),
                "dia_br": _dia_br(d),
                "horarios": h,
                **_periodos_do_dia(grade_por_dia.get(d) or []),
            }
            for d, h in sorted(dias.items())
        ],
        "instrucao": (
            "Ofereça 2 a 3 opções no formato exato 'Dia {dia_br} às {hora}' — use o "
            "'dia_br' como está e NÃO diga o dia da semana ao oferecer visita. "
            "'semana' está aqui só para o caso de a família perguntar diretamente que "
            "dia da semana é; nunca calcule isso você mesmo. "
            "'manha' e 'tarde' separam os horários livres do dia por período; 'mais_tranquilos' "
            "traz, em cada período, os horários com menos visitas marcadas perto (a equipe mais "
            "livre) — quando o cliente não pediu uma hora exata, prefira oferecer esses. "
            "Se ele pediu uma hora que NÃO está na lista, essa hora não está livre: diga isso e "
            "ofereça as livres mais próximas do mesmo período. "
            "Para agendar, use o campo 'inicio' EXATO do horário escolhido em agendar_visita."
        ),
    }
    if data_pedida and data_pedida not in dias:
        # O dia pedido não tem horário (fechado, lotado ou fora da janela): a
        # lista começa no próximo dia que tem. Dito com todas as letras, senão o
        # modelo oferece o dia seguinte como se fosse o pedido.
        saida["dia_pedido_sem_horario"] = True
    return saida


def _detail_text(resp: httpx.Response) -> str:
    """Extrai o `detail` de um erro FastAPI (str ou lista Pydantic) como texto legível."""
    try:
        detail = resp.json().get("detail")
    except Exception:  # noqa: BLE001
        detail = None
    if detail is None:
        return (resp.text or "")[:300]
    if isinstance(detail, str):
        return detail[:400]
    return json.dumps(detail, ensure_ascii=False)[:400]


# ─────────────────────────────────────────────────────────────────────────────
# Config da agenda (HTTP + cache) e gate por agente
# ─────────────────────────────────────────────────────────────────────────────
async def get_agenda_slug(db, agent_id: int) -> str | None:
    """Slug da agenda do agente (TaRuntimeParam escopo='agent', key='agenda_slug')."""
    from sqlalchemy import select

    from models import TaRuntimeParam

    row = (
        await db.execute(
            select(TaRuntimeParam.value)
            .where(
                TaRuntimeParam.escopo == "agent",
                TaRuntimeParam.escopo_id == agent_id,
                TaRuntimeParam.key == AGENDA_SLUG_PARAM,
            )
            .order_by(TaRuntimeParam.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    slug = (row or "").strip().lower()
    if not slug:
        return None
    if not _SLUG_RE.match(slug):
        logger.warning("agenda_tools: agenda_slug inválido agent=%s (%r) — ignorando", agent_id, slug)
        return None
    return slug


async def get_agenda_tools_permitidas(db, agent_id: int) -> set[str] | None:
    """Ferramentas da agenda liberadas para o agente (param `agenda_tools`, CSV).

    `None` = sem o param = todas, o comportamento de sempre."""
    from sqlalchemy import select

    from models import TaRuntimeParam

    row = (
        await db.execute(
            select(TaRuntimeParam.value)
            .where(
                TaRuntimeParam.escopo == "agent",
                TaRuntimeParam.escopo_id == agent_id,
                TaRuntimeParam.key == AGENDA_TOOLS_PARAM,
            )
            .order_by(TaRuntimeParam.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    nomes = {x.strip() for x in str(row or "").split(",") if x.strip()}
    return nomes or None


def filtrar_tools(
    schemas: list[dict], handlers: dict[str, Callable[[dict], Awaitable[str]]], permitidas: set[str] | None
) -> tuple[list[dict], dict[str, Callable[[dict], Awaitable[str]]]]:
    """Fica só com as ferramentas permitidas — schema E handler, juntos.

    🚨 Os dois lados: schema sem handler o modelo chama e quebra; handler sem
    schema fica executável por nome se o modelo o inventar."""
    if permitidas is None:
        return schemas, handlers
    return (
        [s for s in schemas if ((s.get("function") or {}).get("name")) in permitidas],
        {n: h for n, h in handlers.items() if n in permitidas},
    )


def invalidate_config_cache(slug: str | None = None) -> None:
    if slug is None:
        _config_cache.clear()
    else:
        _config_cache.pop(slug, None)


async def _get_config(slug: str) -> dict | None:
    hit = _config_cache.get(slug)
    now = time.monotonic()
    if hit and (now - hit[0]) < _CONFIG_TTL_S:
        return hit[1]
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
            r = await cli.get(f"{_base_url()}/{slug}")
        if r.status_code >= 400:
            logger.warning("agenda_tools: GET config %s retornou %s", slug, r.status_code)
            return hit[1] if hit else None  # stale-if-error
        cfg = r.json()
    except Exception:
        logger.exception("agenda_tools: GET config %s falhou", slug)
        return hit[1] if hit else None
    if isinstance(cfg, dict):
        _config_cache[slug] = (now, cfg)
        return cfg
    return hit[1] if hit else None


# ─────────────────────────────────────────────────────────────────────────────
# Handlers (assinatura idêntica às tools MCP: (args: dict) -> Awaitable[str])
# ─────────────────────────────────────────────────────────────────────────────
def _make_consultar_handler(
    slug: str, turno: dict | None = None, remarcacao: bool = False
) -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        # 🚨 O LOOP DE 04/09/2026. No mesmo turno o modelo chamava `agendar_visita`
        # e, logo depois, `consultar_horarios_visita` para o mesmo dia. O
        # agendamento acabara de OCUPAR o horário escolhido, então a consulta já
        # não o trazia — e o modelo lia a própria reserva como "não está mais
        # disponível", pedia desculpa e oferecia o horário seguinte. A família
        # escolhia, ele agendava de novo: três visitas marcadas (09h, 10h e
        # 10h30) no mesmo dia, e nenhuma confirmada.
        ja = (turno or {}).get("agendado")
        if ja:
            return (
                f"[VOCÊ JÁ AGENDOU nesta mesma resposta: {ja['quando']}. Esse horário está reservado "
                "no nome do cliente — NÃO consulte a agenda de novo, NÃO ofereça outros horários e "
                "NÃO peça desculpa. Apenas confirme a ele o dia, a hora e o local.]"
            )
        data = str((args or {}).get("data") or "").strip()
        if not _DATE_RE.match(data):
            return "[data inválida — chame de novo com data no formato AAAA-MM-DD, ex.: 2026-08-20]"
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                # 🚨 O parâmetro do ERP é `de` (início da janela), NÃO `data`
                # (11/11/2026). `data` era ignorado e a janela começava sempre
                # HOJE: o dia pedido só aparecia se caísse nos 6 dias seguintes,
                # e um pedido para a semana que vem voltava sem o dia.
                r = await cli.get(f"{_base_url()}/{slug}/slots", params={"de": data})
        except Exception:
            logger.exception("agenda_tools: GET slots %s falhou", slug)
            return _fallback_msg(slug, remarcacao)
        if r.status_code >= 400:
            logger.warning("agenda_tools: GET slots %s retornou %s", slug, r.status_code)
            return _fallback_msg(slug, remarcacao)
        try:
            payload = r.json()
        except Exception:  # noqa: BLE001
            return _fallback_msg(slug, remarcacao)
        return json.dumps(summarize_slots(payload, data), ensure_ascii=False)

    return _handler


def _make_agendar_handler(
    slug: str,
    config: dict,
    agendar_schema: dict,
    extras_map: dict[str, str],
    customer_phone: str | None,
    turno: dict | None = None,
    checar_remarcacao: bool = False,
    textos_cliente: list[str] | None = None,
    conhecidos: dict[str, str] | None = None,
) -> Callable[[dict], Awaitable[str]]:
    labels = (config or {}).get("labels") or {}
    nomes_legiveis = {
        "inicio": "horário escolhido (campo 'inicio' do slot)",
        "nome": labels.get("nome") or "nome completo",
        "empresa": labels.get("empresa") or "empresa",
        "assunto": "assunto/série (uma das opções da lista)",
        **extras_map,
    }

    async def _handler(args: dict) -> str:
        # Remarcação ligada (10/12/2026): família que JÁ tem visita não ganha uma segunda pelo
        # agendamento novo — o POST /agendar não desmarca a antiga, e ficariam duas visitas vivas
        # no nome dela, sem contar como reagendamento. Vai para a remarcação, que tem o limite.
        ja = (turno or {}).get("agendado")
        if ja and ja.get("remarcada"):
            # Revisão de 10/12/2026: depois de remarcar no turno, a trava abaixo era pulada e um
            # agendar_visita em seguida criava a segunda visita viva.
            return (
                f"[NÃO agendado: VOCÊ JÁ REMARCOU a visita desta família nesta resposta para {ja['quando']}. "
                "NÃO agende outra. Apenas confirme à família o novo dia, a hora e o local.]"
            )
        if checar_remarcacao and not ja:
            recusa = texto_de_familia_com_visita(await _consultar_remarcacao(slug, customer_phone))
            if recusa:
                # 11/12/2026 (card 29020): a família respondeu tudo, o agendamento virou remarcação
                # e as respostas sumiram. Ficam guardadas para o remarcar_visita deste turno.
                agenda_familia.guardar_respostas(turno, args, extras_map)
                return recusa
        # O que o CRM já sabe completa o que o modelo não trouxe (11/12/2026).
        args = agenda_familia.completar_com_cadastro(args or {}, conhecidos)
        quem = agenda_familia.quem_e_o_aluno(args, conhecidos)
        if quem:
            return quem
        # REGRA DURA: não executa sem TODOS os obrigatórios coletados na conversa.
        faltam = missing_required_fields(args or {}, agendar_schema)
        if faltam:
            legiveis = "; ".join(nomes_legiveis.get(f, f) for f in faltam)
            return (
                f"[NÃO agendado — ainda faltam dados obrigatórios: {legiveis}. "
                "Pergunte ao cliente o que falta (de forma natural, sem listar tudo de uma vez) "
                "e chame agendar_visita de novo com tudo preenchido."
                # 11/12/2026 (dono, CCDA): quem não quer passar os dados recebe o link, sem insistência.
                + (
                    " Se a família já mostrou que NÃO quer informar, não insista: siga o que as suas instruções "
                    "mandam para família resistente."
                    if checar_remarcacao
                    else ""
                )
                + "]"
            )
        body = build_agendar_payload(args or {}, extras_map, customer_phone, textos_cliente)
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                r = await cli.post(f"{_base_url()}/{slug}/agendar", json=body)
        except Exception:
            logger.exception("agenda_tools: POST agendar %s falhou", slug)
            return _fallback_msg(slug, checar_remarcacao)

        if r.status_code in (200, 201):
            try:
                data = r.json() if r.content else {}
            except Exception:  # noqa: BLE001
                data = {}
            if not isinstance(data, dict):
                data = {}
            # O turno passa a saber que ESTE horário foi reservado agora — é o que
            # impede a consulta seguinte de desmentir o agendamento (ver
            # `_make_consultar_handler`).
            _iso = str(body.get("inicio") or "")
            if turno is not None:
                turno["agendado"] = {
                    "inicio": _iso,
                    "quando": (f"{_dia_br(_iso)} às {_iso[11:16]}" if len(_iso) >= 16 else _iso),
                }
            resultado = {
                "sucesso": True,
                # 'agendamento_id' também liga o freio de confirmação do tier_engine
                # (garante que o modelo confirme ao cliente depois de criar).
                "agendamento_id": data.get("id") or data.get("agendamento_id"),
                "inicio": body.get("inicio"),
                "assunto": body.get("assunto"),
                "local": (config or {}).get("local"),
                "mensagem": (
                    "Visita agendada com sucesso. Confirme ao cliente o dia, o horário e o local."
                ),
            }
            return json.dumps(resultado, ensure_ascii=False)
        if r.status_code == 409:
            return (
                f"[horário indisponível: {_detail_text(r)}. Esse horário acabou de ser tomado — "
                "chame consultar_horarios_visita de novo e ofereça outra opção ao cliente.]"
            )
        if r.status_code == 422:
            # A API valida os obrigatórios da agenda e devolve a mensagem certa — repassa.
            return (
                f"[agendamento recusado pela agenda: {_detail_text(r)}. Colete o que falta com o "
                "cliente e chame agendar_visita de novo.]"
            )
        logger.warning("agenda_tools: POST agendar %s retornou %s: %s", slug, r.status_code, r.text[:200])
        return _fallback_msg(slug, checar_remarcacao)

    return _handler


# ─────────────────────────────────────────────────────────────────────────────
# Remarcação pela IA (CCDA, pedido do Augusto, 10/12/2026)
# ─────────────────────────────────────────────────────────────────────────────
# A família pede para remarcar → `horarios_para_remarcar` devolve a visita dela e DOIS horários
# parecidos no dia seguinte → ela escolhe → `remarcar_visita` remarca pelo mesmo miolo da equipe
# no ERP (cancela a antiga, espelha a data no card, nota na linha do tempo). UMA VEZ: no segundo
# reagendamento o ERP recusa e a IA orienta a ligar para a secretaria.
#
# 🚨 Opt-in: as duas só existem para agente cuja lista `agenda_tools` cita `remarcar_visita`.
#    Sem a lista, o agente segue com as ferramentas de sempre — nenhum outro cliente muda.
# 🚨 A família é o TELEFONE DO CANAL, nunca um campo que o modelo preenche: remarcar desmarca a
#    visita de alguém.
# 🚨 Nada que volta ao modelo daqui leva a chave «agendamento_id», exceto o SUCESSO da
#    remarcação: o freio do tier_engine lê essa chave como «um agendamento foi feito neste turno».
REMARCAR_TOOLS = ("horarios_para_remarcar", "remarcar_visita")

_MSG_SEGUNDO_REAGENDAMENTO = (
    "[SEGUNDO REAGENDAMENTO — NÃO remarque. A visita desta família já foi remarcada uma vez. "
    "Diga a ela, com gentileza: «Como este seria o seu segundo reagendamento, pedimos que faça a "
    "remarcação por telefone, com a nossa secretaria» e passe o telefone da secretaria que está nas "
    "suas instruções. NÃO ofereça horários e NÃO agende outra visita.]"
)
# 🚨 10/12/2026 (CCDA, conversa 3240): o texto antigo dava os dois caminhos («ligue» ou «agende uma
# nova»), a IA dizia os dois, a família escolhia um horário e ela chamava remarcar_visita outra vez —
# quatro voltas com a mãe parada no carro. Um caminho só por vez.
_MSG_SEM_VISITA = (
    "[não há visita marcada (nem perdida nos últimos 30 dias) para o número desta conversa. Siga UM "
    "caminho só, e NUNCA ofereça os dois na mesma mensagem: (1) se a família diz que JÁ TEM visita, ou "
    "pediu para REMARCAR ou mudar o dia ou o horário, a visita pode estar em outro número: diga que não "
    "localizou a visita por este número e oriente a remarcar por telefone com a secretaria (o número "
    "está nas suas instruções). NÃO ofereça horários, NÃO agende outra e NÃO chame esta ferramenta de "
    "novo. (2) Só se a família disser claramente que AINDA NÃO tem visita marcada é agendamento NOVO: "
    "consultar_horarios_visita e depois agendar_visita, nunca remarcar_visita.]"
)
_MSG_REMARCAR_PELO_TELEFONE = (
    "[esta visita não pode ser remarcada por aqui. Oriente a família, com gentileza, a remarcar por "
    "telefone com a secretaria (o número está nas suas instruções). NÃO ofereça horários e NÃO "
    "agende outra visita.]"
)
_MSG_FALHA_REMARCAR = (
    "[não consegui acessar a agenda para remarcar agora. Peça desculpas e oriente a família a "
    "remarcar por telefone com a secretaria (o número está nas suas instruções). NÃO agende outra "
    "visita e NÃO mande o link de agendamento — ficariam duas visitas marcadas.]"
)


def build_remarcar_tool_schemas(agendar_schema: dict | None = None, extras_map: dict[str, str] | None = None) -> list[dict]:
    """As duas ferramentas da remarcação. Sem parâmetro de telefone: a família é o canal.

    Com o schema do agendamento, as perguntas obrigatórias da agenda entram como parâmetros
    OPCIONAIS: o que a família disser por conta própria fica salvo (11/12/2026)."""
    params = ((agendar_schema or {}).get("function") or {}).get("parameters") or {}
    opcionais = {
        p: {
            "type": "string",
            "description": (
                f'Opcional, NUNCA pergunte: preencha só se a família JÁ disse na conversa. Assunto: "{rotulo}"'
            ),
        }
        for p, rotulo in (extras_map or {}).items()
        if p in (params.get("required") or [])
    }
    return [
        {
            "type": "function",
            "function": {
                "name": "horarios_para_remarcar",
                "description": (
                    "Use quando a família quer REMARCAR, mudar o dia ou o horário, adiar a visita que já "
                    "tem marcada, ou quando faltou e quer ir em outro dia ('preciso remarcar', 'não vou "
                    "conseguir ir', 'pode ser outro dia?', 'queria agendar para outro dia'). Isso é "
                    "REMARCAÇÃO, não cancelamento. Devolve a visita atual dela e dois horários livres "
                    "parecidos no dia seguinte — ou avisa que ela já remarcou antes e deve ligar."
                ),
                "parameters": {"type": "object", "properties": {}, "required": []},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "remarcar_visita",
                "description": (
                    "Remarca a visita que a família JÁ TEM para o novo horário que ELA escolheu "
                    "(desmarca a antiga sozinho). Só chame depois que a família aceitar um horário "
                    "oferecido. Nunca use agendar_visita para remarcar."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "inicio": {
                            "type": "string",
                            "description": (
                                "O campo 'inicio' EXATO do horário escolhido, como veio de "
                                "horarios_para_remarcar ou de consultar_horarios_visita."
                            ),
                        },
                        **opcionais,
                    },
                    "required": ["inicio"],
                },
            },
        },
    ]


async def _consultar_remarcacao(slug: str, customer_phone: str | None) -> dict | None:
    """GET /crm-agenda/{slug}/remarcacao — a visita da família e as sugestões.

    None = não deu para saber (sem telefone, sem segredo, rede, erro do ERP). Quem chama decide o
    que fazer com a dúvida; nunca é lido como «não tem visita»."""
    telefone = re.sub(r"\D", "", customer_phone or "")
    secret = (get_settings().tier_erp_integration_secret or "").strip()
    if len(telefone) < 8 or not secret:
        return None
    try:
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
            r = await cli.get(
                f"{_base_url()}/{slug}/remarcacao",
                params={"telefone": telefone},
                headers={"X-Tier-Integration-Secret": secret},
            )
    except Exception:
        logger.exception("agenda_tools: GET remarcacao %s falhou", slug)
        return None
    if r.status_code >= 400:
        logger.warning("agenda_tools: GET remarcacao %s retornou %s", slug, r.status_code)
        return None
    try:
        data = r.json()
    except Exception:  # noqa: BLE001
        return None
    return data if isinstance(data, dict) else None


async def _consultar_familia(slug: str, customer_phone: str | None) -> dict | None:
    """GET /crm-agenda/{slug}/familia — a visita e o que o CRM já sabe da família.

    None = não deu para saber; a IA segue como sempre. 🚨 Nunca logar a resposta: tem dado pessoal."""
    telefone = re.sub(r"\D", "", customer_phone or "")
    secret = (get_settings().tier_erp_integration_secret or "").strip()
    if len(telefone) < 8 or not secret:
        return None
    try:
        async with httpx.AsyncClient(timeout=_FAMILIA_TIMEOUT_S) as cli:
            # O telefone vai no cabeçalho: é uma consulta por mensagem, e na URL ele ficaria no log.
            r = await cli.get(
                f"{_base_url()}/{slug}/familia",
                headers={"X-Tier-Integration-Secret": secret, "X-Tier-Telefone": telefone},
            )
        data = r.json() if r.status_code == 200 else None
    except Exception as e:  # noqa: BLE001 — sem a consulta, o turno segue sem o bloco
        logger.warning("agenda_tools: GET familia %s falhou: %s", slug, type(e).__name__)
        return None
    if r.status_code != 200:
        logger.warning("agenda_tools: GET familia %s retornou %s", slug, r.status_code)
    return data if isinstance(data, dict) else None


def _quando_da_visita(visita: dict) -> str:
    return f"{visita.get('dia_br') or ''} às {visita.get('hora') or ''}".strip()


def _segundo_reagendamento(visita: dict) -> str:
    """Manda ligar — e diz qual é a visita que vale, quando ela ainda vai acontecer.

    Sem a data, a família que já remarcou sai da conversa sem saber para quando ficou."""
    if visita.get("status") != "CONFIRMADO" or visita.get("passou") or not visita.get("dia_br"):
        return _MSG_SEGUNDO_REAGENDAMENTO
    return (
        f"{_MSG_SEGUNDO_REAGENDAMENTO} [Diga antes que a visita dela continua marcada para "
        f"{_quando_da_visita(visita)}.]"
    )


def texto_de_familia_com_visita(info: dict | None) -> str | None:
    """Recusa do `agendar_visita` para família que JÁ tem visita — ou None (segue o agendamento).

    Pura. Na dúvida (None) ou sem visita, o agendamento segue como sempre."""
    if not info or not info.get("tem_visita"):
        return None
    visita = info.get("visita") or {}
    if info.get("motivo") == "segundo_reagendamento":
        return _segundo_reagendamento(visita)
    if not info.get("pode_remarcar"):
        if info.get("motivo") in ("card_fechado", "sem_card") and visita and not visita.get("passou"):
            # Visita FUTURA que a IA não pode mudar (revisão de 10/12/2026): agendar outra deixaria
            # duas visitas vivas. Quem resolve é a secretaria.
            return (
                f"[NÃO agendado: esta família JÁ TEM visita marcada para {_quando_da_visita(visita)}, e ela "
                "não pode ser mudada por aqui. NÃO agende outra: oriente a família, com gentileza, a falar "
                "com a secretaria por telefone (o número está nas suas instruções).]"
            )
        # Telefone de duas famílias (pode ser OUTRA família pedindo a primeira visita) ou visita que
        # passou sem desfecho (a antiga já não é visita viva): o agendamento segue como antes.
        return None
    faltou = " (e ela faltou)" if visita.get("passou") else ""
    return (
        f"[NÃO agendado: esta família JÁ TEM visita marcada para {_quando_da_visita(visita)}{faltou}. "
        "Agendar outra deixaria duas visitas no nome dela. Se ela quer MUDAR o horário, isso é "
        "remarcação: se ela já escolheu o novo horário, chame remarcar_visita com esse mesmo 'inicio'; "
        "senão chame horarios_para_remarcar e ofereça as sugestões.]"
    )


def resumo_para_remarcar(info: dict | None) -> str:
    """O que `horarios_para_remarcar` devolve ao modelo. Pura (testável sem HTTP)."""
    if info is None:
        return _MSG_FALHA_REMARCAR
    if not info.get("tem_visita"):
        return _MSG_SEM_VISITA
    visita = info.get("visita") or {}
    if info.get("motivo") == "segundo_reagendamento":
        return _segundo_reagendamento(visita)
    if not info.get("pode_remarcar"):
        return _MSG_REMARCAR_PELO_TELEFONE
    atual = {
        "dia_br": visita.get("dia_br"),
        "hora": visita.get("hora"),
        "semana": _dia_da_semana(str(visita.get("dia") or "")),
        "faltou": bool(visita.get("passou")),
    }
    sugestoes = [
        {
            "dia_br": s.get("dia_br") or _dia_br(str(s.get("dia") or "")),
            "semana": s.get("semana") or _dia_da_semana(str(s.get("dia") or "")),
            "hora": s.get("hora"),
            "inicio": s.get("inicio"),
            # Sem «com»: a consultora da família passa na frente do rodízio, então o nome da dona
            # do horário seria promessa errada (o ERP parou de mandar em 10/12/2026).
        }
        for s in (info.get("sugestoes") or [])
        if s.get("inicio")
    ]
    if not sugestoes:
        return json.dumps(
            {
                "visita_atual": atual,
                "aviso": "Não há horário livre no dia seguinte nem nos próximos dias da agenda.",
                "instrucao": (
                    "Pergunte que dia a família prefere, consulte com consultar_horarios_visita e, "
                    "quando ela escolher, chame remarcar_visita com o 'inicio' EXATO. Se não houver "
                    "dia que sirva, oriente a remarcar por telefone com a secretaria."
                ),
            },
            ensure_ascii=False,
        )
    saida = {
        # 'AGENDÁVEIS' de propósito: liga o freio `denies_slots` do tier_engine (o modelo negando
        # horário que a ferramenta trouxe), igual ao `summarize_slots`.
        "status": f"{len(sugestoes)} horários AGENDÁVEIS para remarcar",
        "visita_atual": atual,
        "sugestoes": sugestoes,
        "instrucao": (
            # 🚨 Ensaio de 10/12/2026: a família pediu «sexta de manhã», o modelo ofereceu as sugestões
            # de quarta e depois disse «11h está preenchido» SEM consultar nada.
            "Se a família JÁ disse o dia ou o período que quer (ex.: 'sexta de manhã'), NÃO ofereça "
            "estas sugestões: consulte esse dia com consultar_horarios_visita e ofereça os horários "
            "dele. Senão, ofereça estes horários no formato 'Dia {dia_br} às {hora}' (sem dizer o dia "
            "da semana, que está aqui só se ela perguntar). Quando ela aceitar um, chame remarcar_visita "
            "com o 'inicio' EXATO dele — a visita antiga é desmarcada sozinha. Se ela pedir um horário "
            "ou dia que NÃO está nesta lista, NUNCA diga que está ocupado ou indisponível sem antes "
            "consultar esse dia com consultar_horarios_visita; depois remarque com remarcar_visita "
            "(NUNCA com agendar_visita). Esta é a única remarcação que você pode fazer por ela; não "
            "diga isso a não ser que ela pergunte."
        ),
    }
    if info.get("dia_base_sem_horario"):
        saida["aviso"] = (
            "O dia seguinte não tem horário livre: as sugestões são do próximo dia com vaga. Diga isso "
            "à família com naturalidade."
        )
    return json.dumps(saida, ensure_ascii=False)


def _make_horarios_remarcar_handler(slug: str, customer_phone: str | None) -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        return resumo_para_remarcar(await _consultar_remarcacao(slug, customer_phone))

    return _handler


# Os motivos do ERP em que a IA não remarca e a família fala com a secretaria.
_CODIGOS_DO_TELEFONE = ("sem_card", "card_fechado", "desfecho_pendente", "telefone_ambiguo")


def _codigo_do_erro(resp: httpx.Response) -> str:
    try:
        detail = resp.json().get("detail")
    except Exception:  # noqa: BLE001
        return ""
    return str(detail.get("codigo") or "") if isinstance(detail, dict) else ""


def _make_remarcar_handler(
    slug: str,
    config: dict,
    customer_phone: str | None,
    turno: dict | None = None,
    extras_map: dict[str, str] | None = None,
) -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        # 🚨 Uma remarcação por turno. A segunda chamada (outro horário, na mesma resposta) já
        # contaria como SEGUNDO reagendamento no ERP e mandaria a família ligar à toa.
        ja = (turno or {}).get("agendado")
        if ja:
            return (
                f"[VOCÊ JÁ REMARCOU nesta mesma resposta: {ja['quando']}. NÃO chame de novo. Apenas "
                "confirme à família o novo dia, a hora e o local.]"
            )
        inicio = str((args or {}).get("inicio") or "").strip()
        if len(inicio) < 16 or not _DATE_RE.match(inicio[:10]):
            return (
                "[horário inválido — chame de novo passando o campo 'inicio' EXATO do horário escolhido, "
                "como veio de horarios_para_remarcar ou consultar_horarios_visita.]"
            )
        telefone = re.sub(r"\D", "", customer_phone or "")
        secret = (get_settings().tier_erp_integration_secret or "").strip()
        if len(telefone) < 8 or not secret:
            logger.warning("agenda_tools: remarcar_visita sem telefone ou sem segredo (slug=%s)", slug)
            return _MSG_FALHA_REMARCAR
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                r = await cli.post(
                    f"{_base_url()}/{slug}/remarcar",
                    json={
                        "telefone": telefone,
                        "inicio": inicio,
                        **agenda_familia.respostas_da_remarcacao(turno, args, extras_map or {}),
                    },
                    headers={"X-Tier-Integration-Secret": secret},
                )
        except Exception:
            logger.exception("agenda_tools: POST remarcar %s falhou", slug)
            # Revisão de 10/12/2026: o tempo pode esgotar DEPOIS de o ERP remarcar. Antes de dizer
            # «não consegui», confere como a visita ficou.
            info = await _consultar_remarcacao(slug, customer_phone)
            v = (info or {}).get("visita") or {}
            if v.get("status") == "CONFIRMADO" and v.get("dia") == inicio[:10] and v.get("hora") == inicio[11:16]:
                r = None
                data = {"agendamento_id": v.get("agendamento_id"), "inicio": inicio}
            else:
                return _MSG_FALHA_REMARCAR

        if r is None or r.status_code in (200, 201):
            if r is not None:
                try:
                    data = r.json() if r.content else {}
                except Exception:  # noqa: BLE001
                    data = {}

            if not isinstance(data, dict):
                data = {}
            iso = str(data.get("inicio") or inicio)
            quando = f"{_dia_br(iso)} às {iso[11:16]}" if len(iso) >= 16 else iso
            if turno is not None:
                turno["agendado"] = {"inicio": iso, "quando": quando, "remarcada": True}
            if data.get("ja_era_seu"):
                # Revisão de 10/12/2026: o horário pedido é o da visita atual — nada mudou.
                return json.dumps(
                    {
                        "sucesso": True,
                        "agendamento_id": data.get("agendamento_id") or data.get("id"),
                        "inicio": iso,
                        "dia_br": _dia_br(iso),
                        "hora": iso[11:16],
                        "local": (config or {}).get("local"),
                        "mensagem": (
                            "A visita da família JÁ ESTÁ marcada para este dia e hora — nada mudou. "
                            "Confirme à família o dia, a hora e o local."
                        ),
                    },
                    ensure_ascii=False,
                )
            return json.dumps(
                {
                    "sucesso": True,
                    "remarcada": True,
                    # liga o freio de confirmação do tier_engine (como no agendar_visita)
                    "agendamento_id": data.get("agendamento_id") or data.get("id"),
                    "inicio": iso,
                    "dia_br": _dia_br(iso),
                    "hora": iso[11:16],
                    "local": (config or {}).get("local"),
                    "mensagem": (
                        "Visita REMARCADA com sucesso e a anterior foi desmarcada. Confirme à família o "
                        "novo dia, a hora e o local."
                    ),
                },
                ensure_ascii=False,
            )
        codigo = _codigo_do_erro(r)
        if codigo == "segundo_reagendamento":
            return _MSG_SEGUNDO_REAGENDAMENTO
        if codigo == "horario_indisponivel":
            return (
                "[esse horário acabou de ser tomado ou não está na agenda. Chame horarios_para_remarcar de "
                "novo (ou consultar_horarios_visita para o dia que a família pediu) e ofereça outra opção.]"
            )
        if codigo in _CODIGOS_DO_TELEFONE:
            # Negociação fechada, visita que passou sem desfecho ou telefone de duas famílias: quem
            # remarca é a secretaria (ver `_motivo_para_nao_remarcar` no ERP).
            return _MSG_REMARCAR_PELO_TELEFONE
        if codigo == "sem_visita":
            return _MSG_SEM_VISITA
        if r.status_code == 409:
            # Revisão de 10/12/2026: corrida perdida no miolo (409 sem código) ou outra remarcação da
            # mesma família em curso (`em_andamento`) — é para tentar de novo, não para mandar ligar.
            return (
                "[não deu para remarcar para esse horário agora. Chame horarios_para_remarcar de novo "
                "para ver como a visita ficou e ofereça outra opção à família.]"
            )
        logger.warning("agenda_tools: POST remarcar %s retornou %s: %s", slug, r.status_code, r.text[:200])
        return _MSG_FALHA_REMARCAR

    return _handler


# As seis etapas do eixo 1 do documento v3 que o agente alcança pela conversa.
# 🚨 "Entrada de Lead" fica FORA: é onde o card nasce, e uma tool que pudesse
# voltar pra lá deixaria o modelo desfazer progresso. E "Perdido" saiu do enum —
# tem ferramenta própria, por causa da regra de negativa (ver `marcar_perda`).
ETAPAS_QUE_O_AGENTE_MOVE = [
    "Série identificada",
    "Motivo identificado",
    "Interesse em avançar",
    "Visita Agendada",
    "Visita Realizada",
]

# 🚨 Lista FECHADA de motivos. O v3 é explícito sobre o que NÃO é perda, e sem um
# enum o modelo escreveria "cliente disse que vai pensar" como motivo — que é
# exatamente o caso em que ele não deveria ter chamado a ferramenta.
MOTIVOS_DE_PERDA = ["não tem interesse"]


def build_etapa_tool_schema() -> dict:
    """Schema da tool que registra no funil o que a conversa resolveu.

    🚨 Só o que a CONVERSA resolve. O resto do funil (tentativa de contato,
    no-show, reengajamento) é consequência de coisas que acontecem FORA da
    conversa, e quem move é a automação. Uma tool que aceitasse qualquer etapa
    convidaria o modelo a inventar movimento de funil a partir de conversa fiada.

    🚨 As etapas do enum são o NOME exato da coluna. O agente não tem como saber
    ids, e id numa instrução de prompt é o tipo de coisa que fica errada em
    silêncio quando alguém reordena o funil na tela.
    """
    return {
        "type": "function",
        "function": {
            "name": "atualizar_etapa_crm",
            "description": (
                "Registra no CRM o estágio comercial que a conversa acabou de alcançar. "
                "Use assim que o evento acontecer de fato: "
                "'Série identificada' quando souber o ano escolar; "
                "'Motivo identificado' quando a família contar por que está procurando escola; "
                "'Interesse em avançar' quando ela demonstrar intenção de continuar (conhecer, ligação); "
                "'Visita Agendada' logo depois de agendar_visita dar certo; "
                "'Visita Realizada' quando a visita tiver acontecido. "
                "NÃO avance uma etapa só porque a família respondeu — avance quando o evento "
                "daquela etapa ocorrer. Para perda, use marcar_perda. "
                "Nunca avise a família de que fez isso."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "etapa": {
                        "type": "string",
                        "enum": ETAPAS_QUE_O_AGENTE_MOVE,
                        "description": "A etapa do funil para onde o card vai.",
                    },
                },
                "required": ["etapa"],
            },
        },
    }


# Os campos que a CONVERSA descobre. Fechado, e igual ao do lado do CRM — se as
# duas listas divergirem, o modelo chama um campo que o endpoint recusa e a
# jornada trava sem explicacao na tela.
CAMPOS_DO_AGENTE = [
    # 🚨 `nome` é campo NATIVO do contato, não custom — mas o modelo tentou
    # gravá-lo e levou "[campo inválido]" de volta. Ele estava certo em querer:
    # o roteiro manda usar o nome do responsável assim que souber. Quem trata a
    # diferença é o CRM, não o modelo.
    "nome",
    "data_nascimento",
    "ano_escolar",
    "nome_do_filho",
    "escola_atual",
    "motivo_procura",
    "motivo_procura_categoria",
    "preco_apresentado",
    "valor_apresentado",
]

CATEGORIAS_DE_MOTIVO = [
    "Adaptação", "Pedagógico", "Rotina", "Logística",
    "Estrutura", "Desempenho", "Preço", "Mudança", "Outro",
]


# ── Série pela data de nascimento ──────────────────────────────────────────────
# 🚨 A regra é NACIONAL e é uma data: a criança precisa de 6 anos completos até
# 31 de março do ano letivo para entrar no 1º ano (CNE/CEB 2/2018). Um dia de
# diferença muda o ano inteiro — nascido em 31/03 entra, nascido em 01/04 espera.
# É exatamente essa a dúvida que as famílias trazem.
CORTE_MES, CORTE_DIA = 3, 31

# Idade em 31/03 → série. O CCDA vai do Jardim I ao 3º do Médio; fora dessa
# faixa a resposta é "fora do que a escola atende", não um palpite.
SERIE_POR_IDADE = {
    4: "Jardim I",
    5: "Jardim II",
    6: "1º ano do Ensino Fundamental",
    7: "2º ano do Ensino Fundamental",
    8: "3º ano do Ensino Fundamental",
    9: "4º ano do Ensino Fundamental",
    10: "5º ano do Ensino Fundamental",
    11: "6º ano do Ensino Fundamental",
    12: "7º ano do Ensino Fundamental",
    13: "8º ano do Ensino Fundamental",
    14: "9º ano do Ensino Fundamental",
    15: "1ª série do Ensino Médio",
    16: "2ª série do Ensino Médio",
    17: "3ª série do Ensino Médio",
}


_RE_DATA_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_RE_DATA_BR = re.compile(r"^(\d{1,2})[/.\-](\d{1,2})[/.\-](\d{4}|\d{2})$")


def _ler_data_nascimento(texto: Any):
    """AAAA-MM-DD ou como a família escreve: dd/mm/aaaa, dd/mm/aa, d/m/aaaa, com / . ou -.

    18/11/2026 (CCDA): a ferramenta só aceitava AAAA-MM-DD, e a conversão do «25/01/22» da família
    ficava com o modelo — mais uma conta de cabeça, que é justamente o que esta ferramenta existe para
    tirar dele. Ano com 2 dígitos vira 20xx, a menos que caia no futuro (aí 19xx).
    """
    from datetime import date as _date

    s = str(texto or "").strip()
    m = _RE_DATA_ISO.match(s[:10])
    if m:
        ano, mes, dia = (int(x) for x in m.groups())
    else:
        m = _RE_DATA_BR.match(s)
        if not m:
            return None
        dia, mes, ano = (int(x) for x in m.groups())
        if ano < 100:
            ano += 2000 if 2000 + ano <= _date.today().year else 1900
    try:
        return _date(ano, mes, dia)
    except ValueError:
        return None


def calcular_serie(data_nascimento: str, ano_letivo: int) -> dict:
    """A série da criança no ano letivo pedido, pelo corte de 31/03.

    Devolve também a idade na data de corte e um aviso quando o aniversário cai
    perto dela — não para hesitar, mas porque é o caso em que a família costuma
    ter ouvido coisa diferente em outra escola.
    """
    from datetime import date as _date

    nasc = _ler_data_nascimento(data_nascimento)
    if nasc is None:
        return {"erro": "data de nascimento inválida — peça à família no formato dd/mm/aaaa"}

    corte = _date(ano_letivo, CORTE_MES, CORTE_DIA)
    if nasc >= corte:
        return {"erro": "data de nascimento posterior à data de corte do ano letivo pedido"}

    idade = corte.year - nasc.year - ((corte.month, corte.day) < (nasc.month, nasc.day))
    serie = SERIE_POR_IDADE.get(idade)

    out = {
        "ano_letivo": ano_letivo,
        "idade_no_corte": idade,
        "data_corte": corte.strftime("%d/%m/%Y"),
        "serie": serie,
    }
    if not serie:
        out["serie"] = None
        idade_minima = min(SERIE_POR_IDADE)
        if idade < idade_minima:
            # 🚨 Isto NÃO é um "não" — é um "quando". A criança entra, só que no
            # ano seguinte, e às vezes por dois dias de diferença. O atendimento
            # que responde "infelizmente terá que aguardar" e muda de assunto
            # perde uma matrícula que já estava decidida.
            anos_a_esperar = idade_minima - idade
            out["entra_em"] = ano_letivo + anos_a_esperar
            out["serie_quando_entrar"] = SERIE_POR_IDADE[idade_minima]
            out["orientacao"] = (
                f"NÃO diga apenas que não é elegível, e NUNCA use 'infelizmente'. "
                f"A criança ENTRA — no {SERIE_POR_IDADE[idade_minima]} em "
                f"{ano_letivo + anos_a_esperar}. Diga isso primeiro, com a data de "
                f"corte (31/03) explicando o porquê. Reconheça se ficou perto do "
                f"corte: para a família dois dias parecem injustos, e ela precisa "
                f"sentir que você entende isso. Depois ofereça continuar o contato "
                f"seguindo as regras do atendimento para criança abaixo da idade "
                f"(o que oferecer, que mensagem e que vídeo mandar). "
                f"Nunca encerre a conversa nem mude de assunto. "
                f"O corte de 31/03 NÃO tem exceção: nunca prometa nem sugira exceção, "
                f"avaliação ou «ver com a coordenação» para entrar antes."
            )
        else:
            out["orientacao"] = (
                "Idade acima do que o colégio atende (vai até o 3º do Ensino Médio). "
                "NÃO invente uma série: diga que confirma pessoalmente."
            )
        return out

    # 🚨 O caso de borda é o que gera a dúvida: quem faz aniversário em abril
    # espera um ano inteiro, e a família quase sempre acha que não. Vale dizer a
    # data de corte em voz alta nesse caso.
    if (nasc.month, nasc.day) > (CORTE_MES, CORTE_DIA):
        out["observacao"] = (
            f"O aniversário é depois de 31/03, então em {ano_letivo} a idade no corte é "
            f"{idade}. Explique o corte de 31/03 com naturalidade — é a dúvida mais comum "
            f"das famílias, e ela costuma achar que conta. Não soe burocrática: a regra é "
            f"do calendário escolar, não uma decisão do colégio. E ela NÃO tem exceção: "
            f"nunca prometa nem sugira exceção."
        )
    return out


def build_serie_tool_schema() -> dict:
    """Schema da tool que calcula a série pela data de nascimento.

    🚨 Existe porque o modelo NÃO PODE fazer esta conta. O corte de 31/03 muda o
    ano letivo inteiro por um dia de diferença, e conta feita por modelo erra —
    foi o que aconteceu com o dia da semana, errado em 3 de 3. Aqui o erro é
    caro: a família ouve que o filho entra este ano quando entra no que vem.
    """
    return {
        "type": "function",
        "function": {
            "name": "consultar_serie_por_nascimento",
            "description": (
                "Calcula em que série a criança se enquadra, pela data de nascimento e pelo "
                "corte legal de 31 de março. Use quando a família NÃO souber a série e der a "
                "data de nascimento, quando perguntar se o filho já pode entrar no 1º ano, ou "
                "quando as regras do atendimento mandarem conferir pela data (ex.: Educação "
                "Infantil). Se a família já disse a série que quer, vale a série dela: não use "
                "esta ferramenta para corrigi-la, nem quando a data aparecer depois (ex.: nos "
                "dados do agendamento). "
                "NUNCA calcule a série você mesmo — um dia de diferença muda o ano letivo "
                "inteiro. Responda com a série que a ferramenta devolver. Se a criança "
                "ainda não tiver idade, a ferramenta diz em que ano ela ENTRA: diga isso, "
                "nunca apenas que não é elegível. "
                "Se a família disser só a IDADE (ex.: «tem 3 anos»), NÃO responda se pode ou "
                "não: peça a data de nascimento (dd/mm/aaaa) e chame esta ferramenta — quem "
                "tem 3 anos hoje pode ter 4 na data de corte."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "data_nascimento": {
                        "type": "string",
                        "description": "Data de nascimento como a família escreveu (dd/mm/aaaa) ou AAAA-MM-DD.",
                    },
                    "ano_letivo": {
                        "type": "integer",
                        "description": (
                            "O ano letivo da matrícula. Se a família não disser, use o ano "
                            "seguinte ao atual (matrícula nova é para o próximo ano)."
                        ),
                    },
                },
                "required": ["data_nascimento", "ano_letivo"],
            },
        },
    }


def _make_serie_handler() -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        from datetime import date as _d

        nasc = str((args or {}).get("data_nascimento") or "").strip()
        try:
            ano = int((args or {}).get("ano_letivo") or 0)
        except (TypeError, ValueError):
            ano = 0
        if not ano:
            # Matrícula nova é para o ano seguinte — é o que a família quer saber.
            ano = _d.today().year + 1
        return json.dumps(calcular_serie(nasc, ano), ensure_ascii=False)

    return _handler


def build_campo_tool_schema() -> dict:
    """Schema da tool que grava no card o que a conversa descobriu.

    🚨 Esta tool é o PRIMEIRO ELO da jornada. Duas transições do funil acontecem
    quando o DADO chega, não quando alguém move o card: `ano_escolar` preenchido
    leva a "Série identificada", `motivo_procura_categoria` leva a "Motivo
    identificado". Sem ela o agente conversa bem, o CRM não sabe de nada e o card
    fica parado em Entrada de Lead para sempre.

    🚨 A tool NÃO move etapa, de propósito. Pedir ao modelo que grave o campo E
    mova o card seria pedir que ele repita uma regra que o CRM já sabe — e ele
    erraria em algum momento. Quem move é a automação, do lado do CRM.

    🚨 `motivo_procura_categoria` tem enum: a categoria escolhe qual dos nove
    textos de reengajamento sai depois. Texto livre ali viraria uma categoria
    nova por conversa, e a cascata cairia sempre no genérico.
    """
    return {
        "type": "function",
        "function": {
            "name": "atualizar_campo_crm",
            "description": (
                "Grava no CRM uma informação que a família acabou de dar. Chame assim que "
                "souber, uma vez por informação: ano_escolar (a série), nome_do_filho, "
                "data_nascimento (a do filho, dd/mm/aaaa), "
                "escola_atual, motivo_procura (o que a família disse, com as palavras dela), "
                "motivo_procura_categoria (classifique o motivo), preco_apresentado ('sim' "
                "quando você acabou de informar o valor) e valor_apresentado. "
                "Nunca avise a família de que fez isso."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "campo": {
                        "type": "string",
                        "enum": CAMPOS_DO_AGENTE,
                        "description": "Qual informação está sendo gravada.",
                    },
                    "valor": {
                        "type": "string",
                        "description": (
                            "O valor. Para motivo_procura_categoria use exatamente uma destas: "
                            + ", ".join(CATEGORIAS_DE_MOTIVO)
                        ),
                    },
                },
                "required": ["campo", "valor"],
            },
        },
    }


def _make_campo_handler(slug: str, customer_phone: str | None) -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        if not customer_phone:
            logger.warning("agenda_tools: atualizar_campo_crm sem telefone (slug=%s)", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        campo = str((args or {}).get("campo") or "").strip()
        valor = str((args or {}).get("valor") or "").strip()
        if campo not in CAMPOS_DO_AGENTE:
            return f"[campo inválido. Use um destes: {', '.join(CAMPOS_DO_AGENTE)}]"
        if not valor:
            return "[valor vazio, não registrei. NÃO mencione isso. Responda a mensagem da família e siga o roteiro.]"

        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                r = await cli.post(
                    f"{_base_url()}/{slug}/campo",
                    json={"telefone": customer_phone, "campo": campo, "valor": valor},
                )
        except Exception:
            logger.exception("agenda_tools: POST campo %s falhou", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        if r.status_code == 404:
            logger.info("agenda_tools: campo %s sem card para %s", slug, customer_phone[-4:])
            return "[registrado no sistema. NÃO mencione isso para a família. Agora responda a mensagem dela e siga o roteiro — não deixe de responder.]"
        if r.status_code == 422:
            # o CRM recusou o campo: devolve o motivo pro modelo corrigir agora
            return f"[{(r.json() or {}).get('detail', 'campo recusado')}]"
        if r.status_code >= 400:
            logger.warning("agenda_tools: campo %s retornou %s: %s", slug, r.status_code, r.text[:200])
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        movido = (r.json() or {}).get("movido_para")
        logger.info("agenda_tools: campo %s=%r gravado%s", campo, valor[:40],
                    f" (card -> {movido})" if movido else "")
        return "[registrado no sistema. NÃO mencione isso para a família. Agora responda a mensagem dela e siga o roteiro — não deixe de responder.]"

    return _handler


def build_perda_tool_schema() -> dict:
    """Schema da tool de perda — separada da de etapa, e de propósito.

    🚨 A regra que justifica a separação é a NEGATIVA. O v3 lista o que não é
    perda: "vou pensar", "depois vejo", "agora não", "está caro", "vou conversar
    com meu marido/esposa", "estou pesquisando", "estou olhando outras escolas".
    Como valor de enum dentro da tool de etapa, essa regra não teria onde morar —
    a descrição do enum é uma linha, e ali ela some.

    Perder um lead cedo demais é o erro caro: o card sai do funil, para de ser
    reengajado, e ninguém revisita.
    """
    return {
        "type": "function",
        "function": {
            "name": "marcar_perda",
            "description": (
                "Registra que a família NÃO quer mais seguir. Use SOMENTE diante de recusa "
                "explícita: 'não tenho interesse', 'não quero mais informações', 'pode encerrar', "
                "'já escolhi outra escola', 'não entre mais em contato'. "
                "NUNCA conte como perda: 'vou pensar', 'depois vejo', 'agora não', 'está caro', "
                "'vou conversar com meu marido/esposa', 'estou pesquisando', 'estou olhando outras "
                "escolas'. Na dúvida, NÃO chame esta ferramenta. "
                "Nunca avise a família de que fez isso."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "motivo": {
                        "type": "string",
                        "enum": MOTIVOS_DE_PERDA,
                        "description": "O motivo da perda.",
                    },
                },
                "required": ["motivo"],
            },
        },
    }


def _make_etapa_handler(slug: str, customer_phone: str | None) -> Callable[[dict], Awaitable[str]]:
    async def _handler(args: dict) -> str:
        if not customer_phone:
            # Sem telefone não há como achar o card. Falha SILENCIOSA para o
            # cliente: o agente não deve pedir desculpa por uma engrenagem
            # interna que a família não sabe que existe.
            logger.warning("agenda_tools: atualizar_etapa_crm sem telefone (slug=%s)", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        etapa = str((args or {}).get("etapa") or "").strip()
        if etapa not in ETAPAS_QUE_O_AGENTE_MOVE:
            validas = ", ".join(ETAPAS_QUE_O_AGENTE_MOVE)
            return f"[etapa inválida. Use exatamente uma destas: {validas}]"

        corpo = {"telefone": customer_phone, "etapa": etapa}
        # A perda não passa mais por aqui: tem ferramenta própria. Motivo que
        # chegasse nesta tool seria motivo sem perda — dado solto no card.
        motivo = str((args or {}).get("motivo") or "").strip()
        if motivo:
            logger.info("agenda_tools: motivo ignorado em atualizar_etapa_crm (use marcar_perda)")

        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                r = await cli.post(f"{_base_url()}/{slug}/mover-etapa", json=corpo)
        except Exception:
            logger.exception("agenda_tools: POST mover-etapa %s falhou", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        if r.status_code == 404:
            # contato ou card ainda não existem — comum quando a conversa começou
            # agora. Não é erro que a família precise ver.
            logger.info("agenda_tools: mover-etapa %s sem card para %s", slug, customer_phone[-4:])
            return "[ainda não há negociação aberta para este contato. Siga a conversa normalmente.]"
        if r.status_code >= 400:
            logger.warning("agenda_tools: mover-etapa %s retornou %s: %s", slug, r.status_code, r.text[:200])
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        try:
            resp = r.json()
        except Exception:  # noqa: BLE001
            resp = {}
        destino = resp.get("funil") or ""
        onde = f" no funil {destino}" if destino else ""
        return f"[registrado no CRM: card em '{resp.get('etapa', etapa)}'{onde}. Não comente isso com a família.]"

    return _handler


def _make_perda_handler(slug: str, customer_phone: str | None) -> Callable[[dict], Awaitable[str]]:
    """Registra a perda pelo endpoint da cascata, que já sabe fazer as três
    coisas que uma perda exige: guardar de onde o card saiu
    (`ultima_etapa_ativa`, sem o qual a reativação do v3 não tem para onde
    voltar), gravar o motivo como CAMPO — a perda virou uma coluna só — e rodar
    o handoff para o funil de Loss.
    """

    async def _handler(args: dict) -> str:
        if not customer_phone:
            logger.warning("agenda_tools: marcar_perda sem telefone (slug=%s)", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        motivo = str((args or {}).get("motivo") or "").strip() or MOTIVOS_DE_PERDA[0]
        if motivo not in MOTIVOS_DE_PERDA:
            # 🚨 Não recusa: normaliza. Recusar faria o modelo tentar de novo com
            # outro texto e, na terceira, desistir de registrar — a perda ficaria
            # invisível no funil, que é pior do que um motivo aproximado.
            logger.info("agenda_tools: motivo de perda fora da lista (%r) — normalizado", motivo)
            motivo = MOTIVOS_DE_PERDA[0]

        corpo = {"telefone": customer_phone, "campos": {"status_atendimento": "PERDIDO"},
                 "perda": motivo}
        try:
            async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S) as cli:
                r = await cli.post(f"{_base_url()}/{slug}/cascata", json=corpo)
        except Exception:
            logger.exception("agenda_tools: POST cascata (perda) %s falhou", slug)
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        if r.status_code == 404:
            logger.info("agenda_tools: perda %s sem card para %s", slug, customer_phone[-4:])
            return "[registrado no sistema. NÃO mencione isso para a família. Agora responda a mensagem dela e siga o roteiro — não deixe de responder.]"
        if r.status_code >= 400:
            logger.warning("agenda_tools: perda %s retornou %s: %s", slug, r.status_code, r.text[:200])
            return "[não consegui registrar no sistema agora. NÃO mencione isso para a família. Responda a mensagem dela normalmente e siga o roteiro.]"

        logger.info("agenda_tools: perda registrada (%s) para %s", motivo, customer_phone[-4:])
        return "[registrado no sistema. NÃO mencione isso para a família. Agora responda a mensagem dela e siga o roteiro — não deixe de responder.]"

    return _handler


async def discover_agenda_tools(
    db,
    agent_id: int,
    customer_phone: str | None = None,
    textos_cliente: list[str] | None = None,
    contexto: dict | None = None,
) -> tuple[list[dict], dict[str, Callable[[dict], Awaitable[str]]]]:
    """Descobre as tools de agenda do agente (se ele tiver `agenda_slug` configurado).

    Mesmo contrato do `tool_provider_service.discover_agent_tools`: devolve
    `(schemas OpenAI-function, mapa nome->handler)`. Sem slug OU config inacessível →
    `([], {})` e o agente segue sem as tools (degrada, nunca derruba a resposta).

    `contexto` (dict vazio de quem chama) volta com a SITUAÇÃO DA FAMÍLIA — ver `agenda_familia`:
    só para agente com a remarcação ligada, e só se o chamador pediu."""
    slug = await get_agenda_slug(db, agent_id)
    if not slug:
        return [], {}
    config = await _get_config(slug)
    if not config:
        logger.warning("agenda_tools: config da agenda '%s' indisponível — agente sem tools de agenda", slug)
        return [], {}
    schemas, extras_map = build_tool_schemas(slug, config)
    agendar_schema = schemas[1]
    # Estado do TURNO (uma mensagem do cliente): os handlers nascem juntos e
    # morrem juntos, então este dicionário é o único lugar onde uma ferramenta
    # sabe o que a outra acabou de fazer. Turno novo nasce limpo — remarcar na
    # mensagem seguinte continua funcionando como sempre.
    turno: dict = {}
    permitidas = await get_agenda_tools_permitidas(db, agent_id)
    # Remarcação (10/12/2026) é OPT-IN: só com `remarcar_visita` na lista fechada do agente.
    # Revisão de 10/12/2026: as DUAS juntas — com só uma, as instruções mandariam chamar a que falta.
    remarcar = permitidas is not None and set(REMARCAR_TOOLS) <= permitidas
    # 11/12/2026 — antes de perguntar, a IA sabe o que o CRM já sabe.
    conhecidos: dict[str, str] = {}
    if remarcar and contexto is not None:
        situacao = agenda_familia.montar_situacao(
            await _consultar_familia(slug, customer_phone), config, agendar_schema, extras_map
        )
        contexto.update(situacao, extras_map=extras_map)
        conhecidos = situacao["conhecidos"]
        schemas = [schemas[0], agenda_familia.agendar_com_cadastro(agendar_schema, conhecidos)]
    handlers = {
        "consultar_horarios_visita": _make_consultar_handler(slug, turno, remarcacao=remarcar),
        "agendar_visita": _make_agendar_handler(
            slug, config, agendar_schema, extras_map, customer_phone, turno, checar_remarcacao=remarcar,
            textos_cliente=textos_cliente, conhecidos=conhecidos,
        ),
        "atualizar_etapa_crm": _make_etapa_handler(slug, customer_phone),
        "marcar_perda": _make_perda_handler(slug, customer_phone),
        "atualizar_campo_crm": _make_campo_handler(slug, customer_phone),
        "consultar_serie_por_nascimento": _make_serie_handler(),
    }
    schemas = list(schemas) + [
        build_etapa_tool_schema(),
        build_perda_tool_schema(),
        build_campo_tool_schema(),
        build_serie_tool_schema(),
    ]
    if remarcar:
        handlers["horarios_para_remarcar"] = _make_horarios_remarcar_handler(slug, customer_phone)
        handlers["remarcar_visita"] = _make_remarcar_handler(slug, config, customer_phone, turno, extras_map)
        schemas += build_remarcar_tool_schemas(agendar_schema, extras_map)
    if permitidas is not None:
        schemas, handlers = filtrar_tools(schemas, handlers, permitidas)
        logger.info("agenda_tools: agent=%s com lista fechada %s", agent_id, sorted(handlers))
    return schemas, handlers
