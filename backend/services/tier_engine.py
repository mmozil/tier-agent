"""Tier Engine — motor de execução de agente PRÓPRIO do Tier (in-process).

O Tier chama o LLM **in-process**, lendo a config do tenant em `TaLlmProvider`
(provider/modelo/key/fallback/base_url). Sem container de execução externo, sem
dependência de terceiro — mesma superfície de rede do backend (control plane).

Contrato:
    send_message(tenant_id, user_content, db, *, system_override, attachments,
                 agent_id, session_id, use_cache, tools) -> EngineReply

Camadas reaproveitadas do Tier (control plane já existente):
    - llm_cache  : cache exact-match (Redis) — ~80% custo a menos em FAQ
    - pii_redactor: redação LGPD antes do LLM + restauração na resposta
    - TaLlmProvider: config de LLM por tenant (zero hardcode) + cadeia de fallback

Providers suportados:
    - OpenAI-compatible (default): minimax, openai, openrouter, gemini, local, nous,
      e qualquer custom via base_url → POST {base_url}/chat/completions
    - anthropic (nativo): POST https://api.anthropic.com/v1/messages

Tool-use (function calling) é opcional via `tools=` — o loop executa tool calls
contra o registry do Tier (mcp_client/code_executor/etc) e re-injeta o resultado.
Hoje os callers não passam tools (persona-driven), então o default é sem ferramentas.
"""

import contextlib
import logging
import math
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.encryption import decrypt
from models import TaFeatureFlag, TaLlmProvider
from services import agenda_familia

logger = logging.getLogger(__name__)
settings = get_settings()

# ── A ESCUTA DE FRASE (só a tela de voz usa) ───────────────────────────
#
# 🚨 Medido em produção: da última sílaba do visitante ao primeiro som dela
# eram ~6,5s. O maior pedaço era ESPERA POR NADA — o TTS só começava depois
# que a resposta INTEIRA existia, e o Kokoro leva ~1,5s fixos.
#
# A saída não é o modelo ficar mais rápido: é começar a sintetizar a PRIMEIRA
# FRASE enquanto ele ainda escreve o resto. Quando o HTTP volta, o MP3 já está
# no cache e o GET é instantâneo.
#
# Vai por ContextVar, e não por parâmetro, de propósito: entre a rota de voz e
# aqui há três camadas (runtime, adapter, fila) que não têm nada a ver com voz.
# Enfiar um argumento nelas seria espalhar o assunto por quem não o tem.
#
# Fora da tela de voz o contextvar é None e NADA muda — o caminho do WhatsApp,
# do ERP e do inbox continua exatamente o mesmo, sem streaming.
_ouvinte_de_frase: ContextVar[Callable[[str], None] | None] = ContextVar("ouvinte_de_frase", default=None)


def escutar_primeira_frase(cb: Callable[[str], None] | None):
    """Liga a escuta pro turno atual. Devolve o token pra desligar depois."""
    return _ouvinte_de_frase.set(cb)


def parar_de_escutar(token) -> None:
    with contextlib.suppress(Exception):
        _ouvinte_de_frase.reset(token)

# Endpoints default por provider (OpenAI-compatible salvo anthropic).
_DEFAULT_BASE_URL = {
    "openai": "https://api.openai.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "deepseek": "https://api.deepseek.com",
    "minimax": "https://api.minimax.io/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "anthropic": "https://api.anthropic.com/v1",
    "nous": "https://inference-api.nousresearch.com/v1",
    "local": "http://localhost:8000/v1",
}
_MAX_TOOL_ITERATIONS = 8  # trava anti-loop no tool-use (multi-serviço: banho+tosa+taxidog)

# Modelo canônico por provider — usado quando a config vem vazia OU com só o nome do
# provider (ex: usuário digita "DeepSeek" no campo modelo). Evita 400 "model not exist".
_DEFAULT_MODEL = {
    "deepseek": "deepseek-chat",
    "minimax": "MiniMax-M2",
    "openai": "gpt-4o",
    "openrouter": "openai/gpt-4o",
    "gemini": "gemini-2.0-flash",
    "anthropic": "claude-haiku-4-5-20251001",
}


def _norm_model(provider: str, model: str | None) -> str:
    """Normaliza o nome do modelo. Vazio ou == nome do provider ("DeepSeek", "deepseek")
    → usa o modelo canônico do provider. Um modelo específico é respeitado."""
    m = (model or "").strip()
    prov = (provider or "").lower()
    if not m or m.lower().replace(" ", "").replace("-", "") == prov.replace("-", ""):
        return _DEFAULT_MODEL.get(prov, m)
    return m


# ── Perfil de temperatura por porte do modelo (robustez model-agnostic) ────────────
# O dono decidiu: o TENANT escolhe o modelo (barato ou caro) E pode customizar os
# parâmetros — a gente NÃO força modelo nenhum, só entrega um default são pra quem não
# mexeu. Modelos compactos/baratos (mini, flash, haiku, minimax, deepseek-chat, 7-8B…)
# seguem instrução melhor com temperatura BAIXA: menos alucinação e menos vazamento de
# persona (foi exatamente o que derrubou o DevSecOps num modelo fraco). Por isso, quando o
# tenant deixou a temperatura no DEFAULT do schema (0.7 = "não personalizei") e o modelo é
# compacto, baixamos pra 0.3. Qualquer valor != 0.7 é escolha explícita e é respeitado 1:1.
_SCHEMA_DEFAULT_TEMP = 0.7
_COMPACT_TEMP_CEILING = 0.3
_COMPACT_MODEL_HINTS = (
    "mini", "flash", "haiku", "minimax", "deepseek-chat", "nano", "small",
    "lite", "7b", "8b", "9b", "13b",
)


def _is_compact_model(provider: str, model: str) -> bool:
    s = f"{provider or ''} {model or ''}".lower()
    return any(h in s for h in _COMPACT_MODEL_HINTS)


def _effective_temperature(provider: str, model: str, temperature: float | None) -> float:
    """Temperatura efetiva: respeita a escolha do tenant; só aplica default são pra quem
    não personalizou (temp == 0.7) rodando modelo compacto → 0.3."""
    t = float(temperature if temperature is not None else _SCHEMA_DEFAULT_TEMP)
    if abs(t - _SCHEMA_DEFAULT_TEMP) < 1e-9 and _is_compact_model(provider, model):
        return _COMPACT_TEMP_CEILING
    return t

# Modelos de raciocínio (MiniMax-M2, etc.) emitem <think>...</think> na resposta —
# o cliente NÃO pode ver o raciocínio. Removido antes de devolver.
_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)

# CJK (chinês/japonês/coreano) — MiniMax vaza caracteres orientais esporádicos no pt-BR.
# Cobre BMP (símbolos/kana/CJK unified+ext A/compat/fullwidth/hangul) + plano suplementar
# (Ext B-H, U+20000+). NÃO pega acentos pt-BR nem emoji (emoji fica em U+1F300+, fora destas
# faixas). Usado pra (1) forçar re-resposta em pt-BR e (2) sanitização final defensiva.
_CJK_RE = re.compile(
    "[　-〿぀-ヿㇰ-ㇿ㐀-䶿一-鿿"
    "豈-﫿＀-￯가-힯]"
    "|[\U00020000-\U0003ffff]"
)


# 🚨 O PRONOME PRESO AO VERBO — "ajudá-lo", "assisti-lo", "atendê-la".
#
# O dono ouviu isso na tela de voz e foi direto ao ponto: "assisti o quê? Parece
# uma TV. Esse termo não usamos aqui no Brasil." Ele tem razão duas vezes: a
# ênclise em atendimento soa a filme dublado, e "assistir alguém", no Brasil,
# é assistir televisão.
#
# A persona já proíbe. Mas proibição em prompt é pedido, não garantia — medido:
# de cinco saudações, quatro obedeceram e uma escapou. Numa frase que TODO
# cliente ouve na primeira interação, uma em cinco é muito.
#
# Por isso a troca é determinística e vale para todos os tenants: em pt-BR de
# atendimento não existe caso em que "ajudá-lo" seja melhor que "ajudar".
#
# Lista FECHADA de propósito. Um regex genérico de `-lo/-la` pegaria construção
# legítima ("é preciso lê-lo antes"), e reescrever texto do modelo por engano é
# pior que a ênclise.
_ENCLISE = {
    "ajudá": "ajudar", "atendê": "atender", "auxiliá": "auxiliar",
    "assisti": "ajudar", "informá": "informar", "orientá": "orientar",
    "apoiá": "apoiar", "servi": "servir", "acompanhá": "acompanhar",
    "atualizá": "atualizar", "avisá": "avisar",
}
_ENCLISE_RE = re.compile(
    r"\b(" + "|".join(_ENCLISE) + r")-(?:lo|la|los|las)\b", re.IGNORECASE
)


def _sem_enclise(text: str) -> str:
    """Troca o pronome preso pelo infinitivo simples. Preserva a caixa inicial."""
    def _troca(m: "re.Match[str]") -> str:
        base = _ENCLISE[m.group(1).lower()]
        return base.capitalize() if m.group(1)[:1].isupper() else base

    return _ENCLISE_RE.sub(_troca, text or "")


def _strip_thinking(text: str) -> str:
    return _sem_enclise(_THINK_RE.sub("", text or "").strip())


_HORA_CITADA_RE = re.compile(r"\b(\d{1,2}):(\d{2})\b|\b(\d{1,2})\s*h\s*(\d{2})?\b", re.I)


def horas_citadas(texto: str | None) -> set[str]:
    """As horas que um texto cita, normalizadas em HH:MM («8h», «08:00» e «8 h» são a mesma)."""
    saida: set[str] = set()
    for h, m, h2, m2 in _HORA_CITADA_RE.findall(texto or ""):
        hora, minuto = (h, m) if h else (h2, m2 or "00")
        if int(hora) < 24 and int(minuto) < 60:
            saida.add(f"{int(hora):02d}:{int(minuto):02d}")
    return saida


# Faixa de horas («das 07h às 12h30», «8h às 12h») é horário de AULA ou de expediente, não
# horário de visita oferecido. 18/11/2026 (CCDA): a persona manda dizer o horário da aula em
# toda resposta sobre série — «as aulas são das 07h às 12h30» + «agendar a sua visita» no mesmo
# texto disparava o freio de horário inventado, e a resposta certa virava «Peço desculpas pela
# confusão anterior. Não ofereci horários…» (2 de 2 no simulador; 2 de 148 respostas reais).
_FAIXA_HORAS_RE = re.compile(
    r"\b\d{1,2}(?::\d{2}|\s*h(?:\s*\d{2})?)\s*(?:às|as|até|ate)\s*\d{1,2}(?::\d{2}|\s*h(?:\s*\d{2})?)",
    re.I,
)


def horas_de_oferta(texto: str | None) -> set[str]:
    """As horas que um texto OFERECE: as citadas, tirando as que formam uma faixa «das X às Y»."""
    return horas_citadas(_FAIXA_HORAS_RE.sub(" ", texto or ""))


@dataclass
class EngineReply:
    text: str
    audio_url: str | None = None
    tokens_in: int = 0
    tokens_out: int = 0
    latency_ms: int = 0
    model_used: str | None = None
    raw_response: dict | None = None
    tool_calls_made: list = field(default_factory=list)
    brakes_fired: list = field(default_factory=list)  # nomes dos freios que dispararam no turno (observabilidade/eval)
    # 21/12/2026 — custo EXATO do turno (US$), somado de TODAS as chamadas ao modelo (tool-use e freios
    # fazem várias). None = o provedor não informou custo (só o OpenRouter manda `usage.cost`).
    custo_usd: float | None = None
    gasto: dict | None = None  # {chamadas, tokens_in, tokens_out, com_custo}


# O que o turno gastou, chamada a chamada. Aberto pelo `send_message`; somado em `_complete_with_fallback`.
_GASTO_TURNO: ContextVar[dict | None] = ContextVar("_gasto_turno", default=None)


def _somar_gasto(data: dict | None) -> None:
    """Soma uma chamada ao gasto do turno. Nunca levanta (métrica não derruba resposta)."""
    acc = _GASTO_TURNO.get()
    if acc is None or not isinstance(data, dict):
        return
    try:
        u = data.get("usage") or {}
        acc["chamadas"] += 1
        acc["tokens_in"] += int(u.get("prompt_tokens") or 0)
        acc["tokens_out"] += int(u.get("completion_tokens") or 0)
        custo = u.get("cost")
        if isinstance(custo, (int, float)) and not isinstance(custo, bool) and math.isfinite(custo):
            acc["custo_usd"] += float(custo)
            acc["com_custo"] += 1
    except Exception:  # noqa: BLE001
        logger.debug("gasto do turno: usage fora do formato", exc_info=True)


def _fechar_gasto(acc: dict) -> tuple[float | None, dict | None]:
    if not acc or not acc.get("chamadas"):
        return None, None
    gasto = {k: acc[k] for k in ("chamadas", "tokens_in", "tokens_out", "com_custo")}
    # Só é EXATO se todas as chamadas do turno trouxeram custo. Faltou uma (fallback para um provedor
    # que não informa custo) → None, e o turno inteiro entra estimado por tokens. Custo parcial
    # gravado como exato sairia baixo e ninguém saberia.
    exato = acc["com_custo"] == acc["chamadas"]
    return (round(acc["custo_usd"], 8) if exato else None), gasto


def somar_gastos(a: dict | None, b: dict | None) -> dict | None:
    """Junta o `gasto` de duas execuções do motor (ex.: resposta + reescrita do fecho de ajuda)."""
    if not a:
        return dict(b) if b else None
    if not b:
        return dict(a)
    return {k: int(a.get(k) or 0) + int(b.get(k) or 0) for k in ("chamadas", "tokens_in", "tokens_out", "com_custo")}


# ── Silêncio de propósito (15/11/2026, M7) ─────────────────────────────────────
# Há persona que manda NÃO responder (M7: «depois que a pessoa responder, não envie mais
# nada e transfira para o atendimento humano»). O modelo que obedece devolve vazio — e o
# guard de texto vazio trocava isso por «Certo! Me avisa se precisar…», o pior dos mundos:
# o cliente recebia uma frase sem sentido justo quando a regra era calar. Agora o modelo
# devolve este sinal (instruído em `build_base_directives`) e QUEM ENVIA decide não enviar.
# O vazio continua caindo no fallback: vazio é falha, o sinal é decisão.
SILENCIO = "[SILENCIO]"
_SILENCIO_RE = re.compile(r"^\W*\[\s*sil[eê]ncio\s*\]\W*$", re.IGNORECASE)


_VISITA_JA_MARCADA_RE = re.compile(
    r"\bvisita\b[^.!?\n]{0,40}\best[áa] (?:agendada|confirmada|marcada)\b|\bconfirme sua presen[çc]a\b", re.IGNORECASE
)


def visita_ja_marcada(history: list[dict] | None) -> bool:
    """A nossa última mensagem já dizia que a visita está marcada (confirmação ou lembrete)? Pura."""
    ultima = next(
        (m.get("content") for m in reversed(history or []) if m.get("role") == "assistant" and m.get("content")), None
    )
    return isinstance(ultima, str) and bool(_VISITA_JA_MARCADA_RE.search(ultima))


# «Anuncia e para»: o AGENTE diz que vai ver/verificar. 25/11/2026 (CCDA): o gerúndio solto pegava a vida do
# cliente («vocês ainda estão procurando escola?») e «um momento» pegava «em algum momento» — a resposta certa era
# jogada fora e refeita, e duas famílias que se despediram receberam a apresentação de novo (conversas 2295 e 2389).
# O gerúndio agora só conta abrindo a frase («Verificando a agenda…») ou na 1ª pessoa («estou consultando»).
_VERBOS_ANUNCIO = "consultando|verificando|checando|buscando|conferindo|olhando|pesquisando|procurando"
_ANUNCIA_RE = re.compile(
    r"\bdeixa eu (?:ver|conferir|verificar|confirmar|olhar|checar|consultar|buscar|pesquisar|procurar|puxar|dar uma olhada)|"
    r"\bum momento\b|\bs[óo] um (?:instante|momento|minutinho|segundo)|\baguarde\b|\b(?:es)?pera[ií]\b|"
    r"\bj[áa] (?:te )?(?:falo|retorno|aviso|respondo|digo|trago|passo|mando|verifico|consulto)\b|"
    r"\bvou (?:ver|verificar|checar|confirmar|conferir|consultar|buscar|olhar|puxar|pesquisar|procurar|dar uma olhada)|"
    rf"(?:^|[.!?…:,]\s*|\n\s*)(?:j[áa] )?(?:{_VERBOS_ANUNCIO})\b|"
    rf"\b(?:estou|t[ôo]|estamos|ficarei|vou estar) (?:aqui |j[áa] )?(?:{_VERBOS_ANUNCIO})\b",
    re.IGNORECASE,
)


def anuncia_e_para(texto: str | None) -> bool:
    """O agente anunciou que vai consultar/verificar? Pura."""
    return bool(texto) and bool(_ANUNCIA_RE.search(texto))


def eh_silencio(texto: str | None) -> bool:
    """A resposta é o sinal de silêncio (e nada mais)?"""
    return bool(texto) and bool(_SILENCIO_RE.match(texto.strip()))


# Registry de ferramentas (function calling). Cada handler: (args:dict) -> str.
# Populado por register_tool() — o agent_runtime/playbook registram as do Tier.
_TOOL_REGISTRY: dict[str, Callable[[dict], Awaitable[str]]] = {}
_TOOL_SCHEMAS: list[dict] = []


def register_tool(schema: dict, handler: Callable[[dict], Awaitable[str]]) -> None:
    """Registra uma ferramenta (schema OpenAI function + handler async)."""
    name = schema.get("function", {}).get("name") or schema.get("name")
    if not name:
        raise ValueError("tool schema sem name")
    _TOOL_REGISTRY[name] = handler
    _TOOL_SCHEMAS.append(schema)


class ProvidersAllDisabled(RuntimeError):
    """O tenant não tem NENHUMA LLM ativa (nunca configurou OU todas desligadas).

    Decisão de produto (jul/2026): SEM fallback global da plataforma. Sem LLM ativa do
    próprio tenant, o agente fica em silêncio (não responde) até configurar/ligar uma —
    o painel avisa "sem LLM funcionando". (Antes caía no MiniMax global; removido.)
    """


async def _fallback_do_tenant(tenant_id: int | None) -> str:
    """A frase que este cliente usa quando o modelo não produziu texto.

    `fallback_message` no escopo `tenant`. Vazio/ausente → o chamador usa a
    neutra. Best-effort: falhar aqui não pode deixar o balão vazio.
    """
    if not tenant_id:
        return ""
    try:
        from sqlalchemy import select as _sel

        from core.db import db_context as _dbc
        from models import TaRuntimeParam as _P

        async with _dbc() as _db:
            v = (
                await _db.execute(
                    _sel(_P.value).where(
                        _P.escopo == "tenant",
                        _P.escopo_id == tenant_id,
                        _P.key == "fallback_message",
                    )
                )
            ).scalar()
        return (v or "").strip()
    except Exception:  # noqa: BLE001
        logger.debug("tier_engine: fallback_message do tenant indisponivel")
        return ""


async def _load_provider(db: AsyncSession, tenant_id: int) -> TaLlmProvider:
    """Config de LLM do tenant — SÓ o provider ATIVO do próprio tenant.

    SEM fallback global da plataforma (jul/2026). Se o tenant não tem nenhuma LLM ativa
    (nunca configurou OU configurou e desligou), levanta `ProvidersAllDisabled` → o agente
    fica em silêncio e o painel avisa "sem LLM funcionando".
    """
    row = (
        await db.execute(
            select(TaLlmProvider)
            .where(TaLlmProvider.tenant_id == tenant_id, TaLlmProvider.active.is_(True))
            .order_by(TaLlmProvider.priority.asc(), TaLlmProvider.id.desc())
            .limit(1)
        )
    ).scalars().first()
    if row is not None:
        return row
    raise ProvidersAllDisabled(
        f"Tenant {tenant_id} sem LLM ativa — configure/ligue uma LLM pra o agente responder"
    )


async def _apply_agent_model(
    db: AsyncSession, provider: TaLlmProvider, agent_id: int | None
) -> TaLlmProvider:
    """Aplica a escolha de modelo DO AGENTE por cima do default do tenant.

    Desenho igual ao do Dify: a credencial vive no workspace (aqui, TaLlmProvider por
    tenant) e a escolha de modelo vive no app (aqui, ta_agent.llm_model). Agente sem
    escolha (NULL) continua herdando o default da conta — comportamento antigo intacto.

    `llm_provider_id` permite ainda apontar pra OUTRA credencial do mesmo tenant (ex:
    um agente no Anthropic e outro no OpenAI). Se o registro não for do tenant, ignora.

    Devolve um objeto DESANEXADO quando há override, pra não sujar a linha do provider
    na sessão (um `await db.commit()` depois gravaria o modelo do agente no tenant).
    """
    if agent_id is None:
        return provider

    from models import TaAgent

    agent = (
        await db.execute(
            select(TaAgent.llm_model, TaAgent.llm_provider_id, TaAgent.tenant_id).where(
                TaAgent.id == agent_id
            )
        )
    ).first()
    if agent is None:
        return provider

    llm_model, llm_provider_id, agent_tenant = agent
    base = provider

    if llm_provider_id and llm_provider_id != provider.id:
        alt = (
            await db.execute(
                select(TaLlmProvider).where(
                    TaLlmProvider.id == llm_provider_id,
                    TaLlmProvider.tenant_id == agent_tenant,
                    TaLlmProvider.active.is_(True),
                )
            )
        ).scalars().first()
        if alt is not None:
            base = alt

    if not llm_model and base is provider:
        return provider

    eff = TaLlmProvider(
        provider=base.provider,
        api_key_enc=base.api_key_enc,
        default_model=llm_model or base.default_model,
        base_url=base.base_url,
        temperature=base.temperature,
        max_tokens=base.max_tokens,
        timeout_s=base.timeout_s,
        fallback_chain_json=base.fallback_chain_json or [],
    )
    # A cópia não tem `id` (de propósito: não é a linha do banco). A saúde precisa saber de QUAL
    # credencial é a falha — sem isto o 402 do agente com modelo próprio nunca virava aviso
    # (revisão de 09/12: era exatamente o agente 26 da CCDA). Atributo comum, fora do mapeamento.
    eff._saude_pid = base.id
    eff._saude_tenant = base.tenant_id
    return eff


def _base_url(p: TaLlmProvider) -> str:
    return (p.base_url or _DEFAULT_BASE_URL.get(p.provider, "")).rstrip("/")


async def _call_openai_compatible(
    *, base_url: str, api_key: str, model: str, messages: list[dict],
    temperature: float, max_tokens: int, timeout_s: int, tools: list[dict] | None,
) -> dict:
    payload: dict[str, Any] = {"model": model, "messages": messages,
                               "temperature": temperature, "max_tokens": max_tokens}
    # Claude 5.x pela OpenRouter pensa antes de responder; no atendimento, pensar POUCO
    # (15/11/2026): mais rápido, mais barato, e o raciocínio não come o limite de tokens.
    if model.startswith("anthropic/") and "openrouter" in base_url:
        payload["reasoning"] = {"effort": "low"}
    if tools:
        payload["tools"] = tools
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    # Alguém escutando? Então vale o streaming: a primeira frase sai ~1,7s antes
    # do fim da resposta, e é esse adiantamento que paga o TTS.
    ouvinte = _ouvinte_de_frase.get()
    if ouvinte is not None:
        with contextlib.suppress(Exception):
            return await _stream_openai_compatible(
                base_url=base_url, headers=headers, payload=payload, model=model,
                timeout_s=timeout_s, ouvinte=ouvinte,
            )
        # 🚨 Falhou o streaming? Cai no caminho normal. Voz é melhoria; um
        # provedor que não fala SSE não pode derrubar a conversa.
        logger.warning("tier_engine: streaming falhou em %s — sigo sem", model)

    async with httpx.AsyncClient(timeout=timeout_s) as cli:
        r = await cli.post(f"{base_url}/chat/completions", json=payload, headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"LLM {model} retornou {r.status_code}: {r.text[:300]}")
    return r.json()


async def _stream_openai_compatible(
    *, base_url: str, headers: dict, payload: dict, model: str, timeout_s: int,
    ouvinte: Callable[[str], None],
) -> dict:
    """Mesma chamada, em SSE — e avisa o ouvinte na primeira frase fechada.

    Devolve o MESMO formato do não-streaming: quem chama não sabe a diferença.

    🚨 `tool_calls` chega picotado por índice (o `arguments` vem em pedaços de
    JSON que só fecham no fim). Remontar por índice não é detalhe: sem isso o
    agente perde as ferramentas e a jornada do CRM para de andar.
    """
    import json as _json

    # `include_usage` é o padrão OpenAI pra receber a contagem de tokens no
    # último evento — sem ele o turno de voz entraria no custo como zero.
    # Provedor que recusar o campo cai no fallback não-streaming, que é uma
    # perda de velocidade, nunca de resposta.
    corpo = {**payload, "stream": True, "stream_options": {"include_usage": True}}
    texto: list[str] = []
    pedacos: dict[int, dict] = {}
    avisou = False
    usage: dict = {}

    async with httpx.AsyncClient(timeout=timeout_s) as cli:
        async with cli.stream("POST", f"{base_url}/chat/completions", json=corpo, headers=headers) as r:
            if r.status_code >= 400:
                await r.aread()
                raise RuntimeError(f"LLM {model} retornou {r.status_code}: {r.text[:300]}")
            async for linha in r.aiter_lines():
                if not linha.startswith("data:"):
                    continue
                dado = linha[5:].strip()
                if not dado or dado == "[DONE]":
                    continue
                try:
                    j = _json.loads(dado)
                except Exception:
                    continue
                if j.get("usage"):
                    usage = j["usage"]
                esc = (j.get("choices") or [{}])[0]
                delta = esc.get("delta") or {}

                if delta.get("content"):
                    texto.append(delta["content"])
                    # Frase fechada? O ouvinte decide se já dá pra sintetizar.
                    if not avisou and any(c in delta["content"] for c in ".!?"):
                        juntado = "".join(texto)
                        with contextlib.suppress(Exception):
                            avisou = bool(ouvinte(juntado))

                for tc in delta.get("tool_calls") or []:
                    i = tc.get("index", 0)
                    alvo = pedacos.setdefault(
                        i, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}}
                    )
                    if tc.get("id"):
                        alvo["id"] = tc["id"]
                    fn = tc.get("function") or {}
                    if fn.get("name"):
                        alvo["function"]["name"] = fn["name"]
                    if fn.get("arguments"):
                        alvo["function"]["arguments"] += fn["arguments"]

    msg: dict[str, Any] = {"role": "assistant", "content": "".join(texto)}
    if pedacos:
        msg["tool_calls"] = [pedacos[i] for i in sorted(pedacos)]
    return {"model": model, "choices": [{"message": msg}], "usage": usage}


def _openai_tools_to_anthropic(tools: list[dict] | None) -> list[dict]:
    """Converte tools do formato OpenAI ({type:function,function:{...}}) pro Anthropic
    ({name,description,input_schema})."""
    out = []
    for t in tools or []:
        fn = t.get("function") or {}
        if not fn.get("name"):
            continue
        out.append({
            "name": fn["name"],
            "description": fn.get("description") or "",
            "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
        })
    return out


def _openai_messages_to_anthropic(messages: list[dict]) -> list[dict]:
    """Converte mensagens estilo OpenAI → Anthropic (sem as system). Suporta tool-use:
    assistant.tool_calls → blocos tool_use; role:tool → tool_result (coalescidos num único
    user, como a API exige); user multimodal (image_url) → blocos image."""
    import json as _json

    out: list[dict] = []
    pending: list[dict] = []

    def flush():
        nonlocal pending
        if pending:
            out.append({"role": "user", "content": pending})
            pending = []

    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "tool":
            pending.append({
                "type": "tool_result",
                "tool_use_id": m.get("tool_call_id"),
                "content": str(m.get("content") or ""),
            })
            continue
        flush()  # qualquer tool_result acumulado vira um user antes da próxima msg
        content = m.get("content")
        if role == "assistant":
            blocks: list[dict] = []
            if isinstance(content, str) and content.strip():
                blocks.append({"type": "text", "text": content})
            for tc in (m.get("tool_calls") or []):
                fn = tc.get("function") or {}
                try:
                    args = _json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                blocks.append({"type": "tool_use", "id": tc.get("id"), "name": fn.get("name"), "input": args})
            if not blocks:
                blocks = [{"type": "text", "text": content if isinstance(content, str) else "..."}]
            out.append({"role": "assistant", "content": blocks})
        else:  # user
            if isinstance(content, list):
                ab: list[dict] = []
                for part in content:
                    if part.get("type") == "text":
                        ab.append({"type": "text", "text": part.get("text", "")})
                    elif part.get("type") == "image_url":
                        url = (part.get("image_url") or {}).get("url")
                        if url:
                            ab.append({"type": "image", "source": {"type": "url", "url": url}})
                out.append({"role": "user", "content": ab or [{"type": "text", "text": ""}]})
            else:
                out.append({"role": "user", "content": content or "..."})
    flush()
    return out


async def _call_anthropic(
    *, base_url: str, api_key: str, model: str, messages: list[dict],
    temperature: float, max_tokens: int, timeout_s: int, tools: list[dict] | None = None,
) -> dict:
    """Anthropic Messages API (com TOOL-USE) → normaliza pro shape OpenAI (choices/usage/tool_calls)."""
    import json as _json

    system = "\n".join(m["content"] for m in messages if m.get("role") == "system" and isinstance(m.get("content"), str))
    payload: dict[str, Any] = {
        "model": model,
        "messages": _openai_messages_to_anthropic(messages),
        "max_tokens": max_tokens,
        "temperature": min(float(temperature), 1.0),  # Anthropic aceita 0..1
    }
    if system:
        payload["system"] = system
    if tools:
        payload["tools"] = _openai_tools_to_anthropic(tools)
    headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    async with httpx.AsyncClient(timeout=timeout_s) as cli:
        r = await cli.post(f"{base_url}/messages", json=payload, headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"Anthropic {model} retornou {r.status_code}: {r.text[:300]}")
    data = r.json()
    text_parts: list[str] = []
    tool_calls: list[dict] = []
    for b in data.get("content", []):
        if b.get("type") == "text":
            text_parts.append(b.get("text", ""))
        elif b.get("type") == "tool_use":
            tool_calls.append({
                "id": b.get("id"),
                "type": "function",
                "function": {"name": b.get("name"), "arguments": _json.dumps(b.get("input") or {})},
            })
    msg: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts)}
    if tool_calls:
        msg["tool_calls"] = tool_calls
    usage = data.get("usage", {})
    return {
        "model": data.get("model", model),
        "choices": [{"message": msg}],
        "usage": {"prompt_tokens": usage.get("input_tokens", 0),
                  "completion_tokens": usage.get("output_tokens", 0)},
    }


async def _complete(p: TaLlmProvider, model: str, messages: list[dict], tools: list[dict] | None) -> dict:
    api_key = decrypt(p.api_key_enc)
    base = _base_url(p)
    temp = _effective_temperature(p.provider, model, p.temperature)
    if p.provider == "anthropic":
        return await _call_anthropic(base_url=base, api_key=api_key, model=model, messages=messages,
                                     temperature=temp, max_tokens=p.max_tokens, timeout_s=p.timeout_s,
                                     tools=tools)
    return await _call_openai_compatible(base_url=base, api_key=api_key, model=model, messages=messages,
                                         temperature=temp, max_tokens=p.max_tokens,
                                         timeout_s=p.timeout_s, tools=tools)


async def _complete_with_fallback(p: TaLlmProvider, messages: list[dict], tools: list[dict] | None) -> dict:
    """Tenta o modelo default; se falhar, percorre fallback_chain_json."""
    attempts: list[tuple[str, str]] = [(p.provider, _norm_model(p.provider, p.default_model))]
    for fb in (p.fallback_chain_json or []):
        if isinstance(fb, dict) and fb.get("model"):
            _fp = fb.get("provider", p.provider)
            attempts.append((_fp, _norm_model(_fp, fb["model"])))
    last_err: Exception | None = None
    for prov, model in attempts:
        try:
            # provider de fallback diferente: usa o mesmo registro (key/base) só troca modelo,
            # salvo anthropic que muda o caminho de chamada.
            eff = p
            if prov != p.provider:
                eff = TaLlmProvider(provider=prov, api_key_enc=p.api_key_enc, default_model=model,
                                    base_url=None, temperature=p.temperature, max_tokens=p.max_tokens,
                                    timeout_s=p.timeout_s, fallback_chain_json=[])
            _t0 = time.perf_counter()
            data = await _complete(eff, model, messages, tools)
            # Carimbo por CHAMADA (um turno pode ter várias: tool-use, freios).
            # É o que separa "o modelo é lento" de "o turno faz muitas rodadas".
            _chars = sum(len(str(m.get("content") or "")) for m in messages)
            logger.info(
                "timing llm-call %s/%s %.2fs msgs=%d prompt_chars=%d tools=%d",
                prov, model, time.perf_counter() - _t0, len(messages), _chars, len(tools or []),
            )
            _saude_llm(p, None)
            _somar_gasto(data)
            return data
        except Exception as e:  # noqa: BLE001
            last_err = e
            logger.warning("tier_engine: modelo %s/%s falhou (%s) — tentando fallback", prov, model, e)
    _saude_llm(p, last_err)
    raise RuntimeError(f"tier_engine: todos os modelos falharam. Último erro: {last_err}")


def _saude_llm(p: TaLlmProvider, erro: Exception | None) -> None:
    """Grava a saúde do provedor para o vigia avisar (09/12/2026 — o crédito da CCDA acabou e a IA
    ficou 5 dias calada sem ninguém saber). Fogo e esquece; nunca interfere na resposta."""
    try:
        from services import saude

        pid = getattr(p, "id", None) or getattr(p, "_saude_pid", None)
        if not pid:
            return
        tenant = getattr(p, "tenant_id", None) or getattr(p, "_saude_tenant", None)
        if erro is None:
            saude.ok(f"llm:{pid}")
        else:
            saude.falha(f"llm:{pid}", tenant, saude.classificar_erro_llm(erro), str(erro))
    except Exception:  # noqa: BLE001
        logger.debug("saude do provedor não registrada", exc_info=True)


def _restaurar_pii(valor, mapping):
    """Devolve os dados reais no lugar dos marcadores do `pii_redactor`, em qualquer profundidade."""
    from services import pii_redactor

    if isinstance(valor, str):
        return pii_redactor.restore(valor, mapping)
    if isinstance(valor, dict):
        return {k: _restaurar_pii(v, mapping) for k, v in valor.items()}
    if isinstance(valor, list):
        return [_restaurar_pii(v, mapping) for v in valor]
    return valor


async def send_message(
    tenant_id: int,
    user_content: str,
    db: AsyncSession,
    *,
    session_id: str | None = None,
    system_override: str | None = None,
    attachments: list | None = None,
    agent_id: int | None = None,
    use_cache: bool = True,
    tools: list[dict] | None = None,
    history: list[dict] | None = None,
    customer_phone: str | None = None,
    audiencia: str = "cliente",
) -> EngineReply:
    """Gera a resposta do agente in-process (drop-in do antigo engine_proxy.send_message).

    Multimodal: attachments com kind=image viram content OpenAI Vision. Tool-use:
    se `tools` vier (ou houver tools registradas), roda o loop de function calling.
    `history`: turnos anteriores [{role, content}] pra o modelo manter contexto da
    conversa (senão "nao"/"sim" viram saudação genérica — agente "esquece" o cliente).
    `audiencia`: quem está do outro lado. "cliente" (padrão, todo canal) NÃO recebe as
    fontes marcadas `publico="equipe"`; só o teste do painel passa "equipe".
    """
    has_attachments = bool(attachments)
    has_history = bool(history)
    # O que o CLIENTE escreveu, antes de mascarar: a agenda só aceita um telefone que não é o do
    # canal se ele estiver aqui (10/12/2026 — o modelo passou o número da escola).
    textos_cliente = [
        str(h.get("content")) for h in history or [] if h.get("role") == "user" and h.get("content")
    ] + [user_content or ""]

    # 21/12/2026 — abre a conta do turno (cada chamada ao modelo soma aqui).
    _gasto_turno = {"chamadas": 0, "tokens_in": 0, "tokens_out": 0, "custo_usd": 0.0, "com_custo": 0}
    _GASTO_TURNO.set(_gasto_turno)

    # 1. Cache exact-match (pula se há imagem, histórico ou cache off).
    # Conversa com histórico NÃO é cacheável: o mesmo "nao"/"ok" significa coisas
    # diferentes em contextos diferentes — cache exact-match colidiria.
    if use_cache and not has_attachments and not has_history:
        from services import llm_cache

        cached = await llm_cache.get(
            tenant_id=tenant_id, agent_id=agent_id,
            system_prompt=system_override, user_content=user_content,
        )
        if cached:
            logger.info("tier_engine: cache HIT tenant=%s agent=%s", tenant_id, agent_id)
            return EngineReply(text=cached.text, latency_ms=1, model_used=cached.model,
                               raw_response={"_cache_hit": True, "cached_at": cached.cached_at})

    # 2. PII redaction (LGPD, gate por feature flag, default ON)
    pii_mapping = None
    if await _pii_enabled_for_tenant(db, tenant_id):
        from services import pii_redactor

        if system_override:
            system_override, _ = pii_redactor.redact(system_override or "")
        user_content, pii_mapping = pii_redactor.redact(user_content or "")

    # 3. Monta mensagens (system + user, multimodal se houver imagem)
    messages: list[dict] = []
    if system_override:
        messages.append({"role": "system", "content": system_override})
    # Histórico da conversa (turnos anteriores) ANTES do turno atual — dá memória
    # ao modelo. Só roles user/assistant com texto entram.
    for h in history or []:
        role = h.get("role")
        content = h.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    image_atts = [a for a in (attachments or [])
                  if getattr(a, "kind", None) == "image" and getattr(a, "url", None)]
    if image_atts:
        parts: list[dict] = []
        if user_content:
            parts.append({"type": "text", "text": user_content})
        for att in image_atts:
            parts.append({"type": "image_url", "image_url": {"url": att.url}})
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": user_content})

    # 4. Chama o LLM (com fallback) + loop de tool-use se houver ferramentas
    provider = await _load_provider(db, tenant_id)
    provider = await _apply_agent_model(db, provider, agent_id)

    # Tools = registry global do Tier + federação MCP por agente (TaToolProvider).
    # Só federa no caminho persona-driven (tools=None); se o caller passa tools
    # explícitas (ex: nó de playbook), respeita e não injeta as remotas.
    base_tools: list[dict] = list(tools) if tools is not None else list(_TOOL_SCHEMAS)
    remote_handlers: dict[str, Callable[[dict], Awaitable[str]]] = {}
    # O que o CRM já sabe da família (agenda de visita) — preenchido por `discover_agenda_tools`.
    _familia: dict = {}
    if agent_id is not None and tools is None:
        try:
            from services import tool_provider_service

            _t_disc = time.perf_counter()
            remote_schemas, remote_handlers = await tool_provider_service.discover_agent_tools(
                db, agent_id, customer_phone=customer_phone, audiencia=audiencia
            )
            _d_disc = time.perf_counter() - _t_disc
            if _d_disc >= 0.05:
                logger.info(
                    "timing mcp-discovery agent=%s %.2fs tools=%d",
                    agent_id, _d_disc, len(remote_schemas or []),
                )
            if remote_schemas:
                base_tools = base_tools + remote_schemas
        except Exception:
            logger.exception("tier_engine: descoberta de tool-providers MCP falhou agent=%s", agent_id)
        # Tools BUILTIN de agenda (calendário público do CRM) — gate por agente via
        # runtime param `agenda_slug`. Mesmo merge das remotas; falha degrada sem tools.
        try:
            from services import agenda_tools

            agenda_schemas, agenda_handlers = await agenda_tools.discover_agenda_tools(
                db, agent_id, customer_phone=customer_phone, textos_cliente=textos_cliente, contexto=_familia
            )
            if agenda_schemas:
                base_tools = base_tools + agenda_schemas
                remote_handlers = {**remote_handlers, **agenda_handlers}
        except Exception:
            logger.exception("tier_engine: descoberta de agenda tools falhou agent=%s", agent_id)
    active_tools = base_tools or None

    started = time.perf_counter()
    tool_calls_made: list = []
    brakes_fired: list[str] = []  # nomes dos freios que dispararam (observabilidade/eval)
    import json as _json
    import re as _re

    # Identidade AO VIVO do petshop: se o agente tem a ferramenta de info do petshop,
    # busca o nome/endereço/telefone REAIS (o que está nas Configurações) e injeta como
    # fonte da verdade no system prompt. Assim renomear o petshop nas configs reflete no
    # agente na hora, sem editar a persona. Só dispara em agentes que têm essa tool (Pet).
    if remote_handlers and messages and messages[0].get("role") == "system":
        _info_handler = next(
            (h for n, h in remote_handlers.items() if n.endswith("pet_info_petshop")), None
        )
        if _info_handler is not None:
            try:
                _raw = await _info_handler({})
                _info = _json.loads(_raw) if isinstance(_raw, str) else (_raw or {})
                _nome = (_info or {}).get("nome")
                if _nome:
                    _linhas = [
                        "# Identidade oficial do petshop (dados AO VIVO das Configurações — fonte da verdade)",
                        f"- Nome oficial: {_nome}",
                    ]
                    _tel = (_info or {}).get("telefone")
                    if _tel:
                        _linhas.append(f"- Telefone: {_tel}")
                    _end = (_info or {}).get("endereco")
                    _end_txt = _end.get("linha") if isinstance(_end, dict) else (_end if isinstance(_end, str) else None)
                    if _end_txt:
                        _linhas.append(f"- Endereço: {_end_txt}")
                    _linhas.append(
                        "Use SEMPRE este nome oficial ao falar do petshop. Se a persona acima citar um "
                        "nome diferente, ele está DESATUALIZADO — vale este."
                    )
                    messages[0]["content"] = f"{messages[0]['content']}\n\n" + "\n".join(_linhas)
            except Exception:
                logger.exception("tier_engine: prefetch pet_info_petshop falhou")

    # 11/12/2026 (CCDA): antes de perguntar, a IA sabe se a família já tem visita e o que o CRM já
    # tem dela. No FIM do prompt, que é o que o modelo lê por último.
    if _familia.get("texto") and messages and messages[0].get("role") == "system":
        messages[0]["content"] = f"{messages[0]['content']}\n\n{_familia['texto']}"

    async def _exec_loop(_data: dict) -> dict:
        """Executa o loop de tool-use a partir de _data até o modelo parar de chamar
        ferramentas (ou estourar o limite). Mutaria `messages`. Devolve o último data."""
        for _ in range(_MAX_TOOL_ITERATIONS):
            ch = (_data.get("choices") or [{}])[0]
            m = ch.get("message", {})
            calls = m.get("tool_calls") or []
            if not calls:
                break
            messages.append(m)
            for call in calls:
                fn = call.get("function", {})
                name = fn.get("name")
                try:
                    args = _json.loads(fn.get("arguments") or "{}")
                except Exception:
                    args = {}
                handler = _TOOL_REGISTRY.get(name) or remote_handlers.get(name)
                if handler:
                    try:
                        # O modelo viu o CNPJ/CPF mascarado ({CNPJ_1}) e repete o marcador no
                        # argumento: a ferramenta (sistema da própria empresa) recebe o número de
                        # verdade. O log abaixo segue com o argumento mascarado.
                        result = await handler(_restaurar_pii(args, pii_mapping) if pii_mapping else args)
                    except Exception as e:  # noqa: BLE001 — falha de tool NUNCA mata a resposta
                        logger.exception("tier_engine: ferramenta %s falhou", name)
                        result = f"[erro ao executar {name}: {e}]"
                else:
                    result = f"[ferramenta {name} indisponível]"
                tool_calls_made.append({"name": name, "args": args})
                messages.append({"role": "tool", "tool_call_id": call.get("id"), "content": str(result)})
            _data = await _complete_with_fallback(provider, messages, active_tools)
        return _data

    data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))

    choice = (data.get("choices") or [{}])[0]
    _final_msg = choice.get("message", {})
    text = _strip_thinking(_final_msg.get("content", "") or "")

    # Freio anti "anuncia e para": o modelo disse que ia ver/verificar mas NÃO chamou
    # nenhuma ferramenta no turno → força a ação UMA vez (modelo ignora a persona às
    # vezes). Pega "deixa eu ver", "um momento", "já te falo", "vou verificar"...
    if active_tools and not tool_calls_made and text and len(text) < 320 and anuncia_e_para(text):
        brakes_fired.append("announce_and_stop")
        messages.append({"role": "assistant", "content": text})
        messages.append({
            "role": "user",
            "content": "(sistema) Você disse que ia verificar mas não consultou nada. AJA AGORA: chame a ferramenta certa e responda com o resultado real na mesma mensagem — sem dizer que vai verificar/aguardar.",
        })
        try:
            data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))
            _nt = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
            if _nt:
                text = _nt
        except Exception:
            logger.exception("tier_engine: freio anti-anuncio falhou")

    # Freio anti "inventa / pula consulta": o modelo (1) ofereceu horário sem consultar
    # a agenda (alucina slots, inclusive já passados), ou (2) perguntou porte/raça/nome
    # do pet sem consultar o cadastro (esses dados já estão salvos). Existe ferramenta
    # pra ambos e o modelo deveria ter usado → força a consulta UMA vez. MiniMax ignora
    # a persona; a disciplina precisa morar no motor.
    _OFFERS_SLOT = _re.compile(r"\b\d{1,2}\s*h(?:\s*\d{2})?\b|\b\d{1,2}:\d{2}\b", _re.I)
    _SCHED_CTX = _re.compile(r"hor[áa]rio|dispon[íi]|livre|vaga|encaix|pode ser|agend", _re.I)
    _ASKS_PET = _re.compile(
        r"\b(qual|quais)\b[^?]{0,40}\b(porte|ra[çc]a|nome do (?:seu )?pet|peso)\b"
        r"|\bqual o porte\b|\bporte\b[^?]{0,12}\(\s*p\b",
        _re.I,
    )

    def _called(*subs: str) -> bool:
        return any(any(s in (c.get("name") or "").lower() for s in subs) for c in tool_calls_made)

    # Re-pedido do que o cliente JÁ informou nesta conversa (clássico "mas eu já te passei").
    # Junta o texto das mensagens do cliente e procura CEP/telefone pra devolver ao modelo.
    _user_texts = " ".join(
        m["content"] for m in messages if m.get("role") == "user" and isinstance(m.get("content"), str)
    )
    # Resultados das ferramentas DESTE turno (role:tool). Usado pra pegar o modelo mentindo
    # o retorno: ele consulta a agenda (dado certo) mas responde "não tem horário".
    _tool_results = " ".join(
        m["content"] for m in messages if m.get("role") == "tool" and isinstance(m.get("content"), str)
    )
    # A ferramenta de horários devolveu disponibilidade pro dia pedido? (faixa_livre só vem
    # quando há slots; dia vazio traz só `aviso`/`proximo_dia_disponivel`, sem faixa_livre.)
    _HORARIOS_OK = ("faixa_livre" in _tool_results) or ("AGENDÁVEIS" in _tool_results)
    # O agente NEGOU que tem horário (apesar da ferramenta ter retornado).
    _DENIES_SLOTS = _re.compile(
        r"n[ãa]o\s+t(em|emos|ê?m)\s+(mais\s+)?(hor[áa]rio|vaga|disponib|disponí)|"
        r"sem\s+hor[áa]rios?\s+dispon|indispon[íi]vel|n[ãa]o\s+h[áa]\s+hor[áa]rio|nenhum\s+hor[áa]rio|"
        r"n[ãa]o\s+temos\s+dispon",
        _re.I,
    )
    _ASKS_CEP = _re.compile(r"\bcep\b", _re.I)
    _ASKS_PHONE = _re.compile(r"whats|telefone|n[úu]mero|seu zap|seu contato", _re.I)
    _RE_CEP = _re.compile(r"\b\d{5}-?\d{3}\b")
    _RE_PHONE = _re.compile(r"(?:\+?55\s*)?\(?\d{2}\)?\s*9?\d{4}[-\s]?\d{4}")
    # Todos os CEPs que o cliente digitou, em ordem. SEMPRE vale o ÚLTIMO (correção). O
    # cliente que erra e corrige o CEP é o caso clássico — pegar o primeiro trava o agente
    # numa distância errada e ele fica repetindo "fora de área" pra sempre.
    _ceps = _RE_CEP.findall(_user_texts)
    # Resposta afirma distância/cobertura do Taxidog (km / fora de área / raio) — usado pra
    # detectar quando o modelo REPETE uma faixa velha de memória sem recotar com o CEP atual.
    _TAXI_CTX = _re.compile(
        r"\bkm\b|dist[âa]ncia|cobertura|[áa]rea de atend|fora da (?:nossa )?[áa]rea|raio de atend",
        _re.I,
    )
    # Fechamento de pedido COM Taxidog/entrega — o CEP só dá a rua, sem o NÚMERO da casa
    # o pet não é buscado/entregue. Pega quando o modelo confirma o pedido sem ter pego o número.
    _CLOSING_BOOKING = _re.compile(
        r"confirmad|fechad|fica assim|fica confirmad|t[áa]\s+marcad|agendad[oa]\s+(?:pra|para)|"
        r"ent[ãa]o fica|total\s*[:=]",
        _re.I,
    )
    _TAXI_DELIV = _re.compile(r"taxidog|busca e leva|busca.*leva|leva.*em casa|entreg", _re.I)
    _HOUSE_NUM = _re.compile(r",\s*\d{1,5}\b")  # "Rua X, 77" → número da casa presente
    _asks = "?" in (text or "")
    # Cliente perguntou ATÉ QUE HORAS um profissional trabalha (expediente) — isso é
    # diferente de "tem horário livre". O modelo respondia "não tem horário hoje".
    _USER_ASKS_HOURS = _re.compile(
        r"at[ée]\s+que\s+horas|at[ée]\s+quando|\bexpediente\b|"
        r"que\s+horas\b[^?]*\b(trabalh|atend|sai|fecha|abre|fica)|hor[áa]rio\s+(del[ea]|d[oa]\s+\w+)",
        _re.I,
    )
    # Cliente pergunta sobre um agendamento EXISTENTE (status/horário) — o modelo às vezes
    # "confirma" um agendamento que não existe (alucina do histórico). Tem que conferir a agenda.
    _USER_ASKS_BOOKING = _re.compile(
        r"confirmad|meu(s)?\s+(hor[áa]rio|agendament)|est[áa]\s+(marcad|agendad|confirmad)|"
        r"t[áa]\s+(marcad|confirmad)|tem\s+(algum\s+)?agendament|o\s+(do|da)\s+\w+\s+(est|t[áa]|ficou|continua)",
        _re.I,
    )
    # Citou um PREÇO sem consultar o sistema. Preço NUNCA é inventado nem fixo na persona —
    # vem sempre de pet_listar_servicos, pelo PORTE do pet. (Ex.: disse "banho R$ 80" sem checar;
    # porte G é R$ 144,90.) Só dispara se nenhuma tool com preço foi chamada no turno.
    _QUOTES_PRICE = _re.compile(r"r\$\s*\d", _re.I)
    _PRICE_CTX = _re.compile(
        r"banho|tosa|hidrata|desembara|escova|antipulga|servi[çc]o|fica em|custa|pre[çc]o|valor|sai por", _re.I
    )
    # Cliente DEU O OK final pra fechar ("pode confirmar tudo", "pode agendar", "fecha isso",
    # "confirma", "pode marcar"). O modelo fraco (gpt-4o-mini) às vezes re-pergunta/re-lista
    # horário em vez de AGENDAR. Detecta o OK explícito pra forçar a criação do agendamento.
    _CONFIRMS_BOOKING = _re.compile(
        r"pode\s+(confirmar|agendar|marcar|fechar)|confirma(r)?\s+tudo|fecha(r)?\s+(isso|tudo|o\s+agend)|"
        r"\bconfirmad[oa]\b|pode\s+ser\s+ent[ãa]o|isso\s+mesmo.*confirm|t[áa]\s+(bom|certo).*(agend|confirm)|"
        r"\bagenda(r)?\s+(isso|a[íi]|ent[ãa]o)\b",
        _re.I,
    )
    # A resposta do modelo JÁ é uma confirmação de agendamento criado? (não freia se já fechou)
    _BOOKED_OK = _re.compile(r"agendad|confirmad|marcad|prontinho|tudo certo|t[áa]\s+fechad|agendamento\s+criado", _re.I)
    # O Pet bloqueou a criação por já existir agendamento do mesmo serviço no mesmo dia
    # (remarcação): o payload de bloqueio TAMBÉM traz agendamento_id (do existente).
    _REMARCA_PENDING = "ja_tem_agendamento_nesse_dia" in _tool_results
    # Um agendamento foi REALMENTE criado/alterado neste turno? (sucesso devolve agendamento_id;
    # mas o bloqueio de remarcação também o traz → excluir esse caso pra não dar falso-positivo).
    _BOOKING_OK = "agendamento_id" in _tool_results and not _REMARCA_PENDING
    # A criação de agendamento FALHOU por serviço não resolvido (placeholder/código errado)?
    _SVC_FAIL = (
        "servico_ambiguo_ou_nao_encontrado" in _tool_results
        or "servico_nao_encontrado" in _tool_results
        or "opcoes_por_termo" in _tool_results
    )

    # Quais famílias de ferramenta estão ativas NESTE turno — decide o texto dos freios
    # que citam ferramenta pelo nome. Agente com tools do Pet mantém tudo como era; agente
    # de AGENDA (visita) ganha a variante própria; freios com instrução 100% pet ficam
    # gateados na presença das tools pet (antes disparavam pra qualquer agente com tools).
    _has_agenda_tools = "agendar_visita" in remote_handlers
    _has_pet_tools = any("pet_" in n for n in remote_handlers)
    # Os freios de AGENDAMENTO só fazem sentido para quem agenda (Pet ou agenda de visita).
    # Sem esta trava disparavam para qualquer agente com ferramenta: com o Tier Emissor ligado
    # (09/10/2026), «a nota 15 foi confirmada?» mandava o modelo consultar a agenda do pet.
    _agenda_ou_pet = _has_pet_tools or _has_agenda_tools
    # Horas que o PRÓPRIO agente já ofereceu nesta conversa (turnos anteriores e o
    # texto que ele escreveu antes de chamar ferramenta neste turno).
    # E a hora da visita que a família JÁ TEM, que o bloco do cadastro manda confirmar (11/12/2026).
    _horas_ja_ofertadas = horas_citadas(
        " ".join(
            [
                *(
                    m["content"]
                    for m in messages
                    if m.get("role") == "assistant" and isinstance(m.get("content"), str)
                ),
                agenda_familia.hora_da_visita_citada(text, _familia),
            ]
        )
    )

    _discipline_msg = None
    _brake = None
    if active_tools and text and _SVC_FAIL and not _BOOKING_OK:
        # O modelo tentou agendar mas passou nome de serviço genérico/placeholder ou código
        # errado → a tool devolveu opcoes_por_termo com os NOMES REAIS. Manda copiar de lá.
        _brake = "svc_fail"
        _discipline_msg = (
            "(sistema) O agendamento NÃO foi criado: você passou nome(s) de serviço genéricos/placeholder "
            "(ex.: 'Serviço 1', 'Nome do Serviço') ou um código errado. No resultado da ferramenta veio "
            "`opcoes_por_termo` com os NOMES REAIS do catálogo. Chame pet_criar_agendamento DE NOVO copiando "
            "LITERALMENTE o nome exato de cada serviço escolhido pelo cliente a partir de `opcoes_por_termo` "
            "em servico_ids (inclua o Taxidog se ele pediu), com pet_id = o NOME do pet (ex.: 'Aslan'), o "
            "horário REAL que o cliente escolheu nesta conversa (formato YYYY-MM-DDTHH:MM:SS — NÃO invente "
            "data nem use exemplos) e confirmado:true. Depois confirme ao cliente."
        )
    elif active_tools and text and _REMARCA_PENDING and not _called("alterar_agendamento"):
        # P1c: o Pet bloqueou o create porque já existe agendamento desse serviço no dia
        # (remarcação). O modelo precisa ALTERAR o existente, não criar outro.
        _brake = "remarcacao"
        _discipline_msg = (
            "(sistema) NÃO crie um novo agendamento: o pet já tem um agendamento desse serviço nesse dia "
            "(o resultado da ferramenta trouxe `agendamento_id` do existente em `ja_tem_agendamento_nesse_dia`). "
            "Para MUDAR o horário, chame pet_alterar_agendamento com esse agendamento_id e o novo_inicio "
            "(YYYY-MM-DDTHH:MM:SS, São Paulo) e confirmado:true. Depois confirme a remarcação ao cliente."
        )
    elif active_tools and text and _BOOKING_OK and not _BOOKED_OK.search(text):
        # P1c-fase1b: o agendamento FOI criado/alterado (agendamento_id no resultado) mas o texto
        # final não confirma ao cliente — garante a mensagem clara de confirmação.
        _brake = "confirm_summary_missing"
        _discipline_msg = (
            "(sistema) O agendamento FOI criado/alterado com sucesso no sistema. NÃO re-pergunte nem "
            "re-liste horários, e NÃO chame a ferramenta de novo. Apenas CONFIRME ao cliente agora, em uma "
            "mensagem clara: o(s) serviço(s), a data e a hora, e o valor total."
        )
    elif (
        active_tools and text and _agenda_ou_pet and _CONFIRMS_BOOKING.search(user_content or "")
        and not _BOOKING_OK  # nenhum agendamento criado com sucesso (mesmo que tenha tentado e falhado)
        and not _BOOKED_OK.search(text)
        # 25/11/2026 (CCDA): «Confirmado!» respondendo à NOSSA confirmação/lembrete não é pedido de agendar —
        # a visita já existe. Os 2 disparos reais deste freio eram isso, e a família teve de repetir os dados.
        and not (_has_agenda_tools and not _has_pet_tools and visita_ja_marcada(history))
    ):
        # Cliente confirmou e o modelo NÃO agendou (re-perguntando/re-listando). PRIORIDADE alta:
        # vem antes de offers_slot/denies_slots — a intenção de FECHAR domina "ofereceu horário".
        _brake = "confirm_no_book"
        if _has_agenda_tools:
            _discipline_msg = (
                "(sistema) O cliente CONFIRMOU o agendamento. AGENDE AGORA: chame agendar_visita com o "
                "horário que ele escolheu (campo 'inicio' EXATO do slot retornado por "
                "consultar_horarios_visita) e os dados já coletados na conversa. Se ainda faltar algum "
                "dado OBRIGATÓRIO, pergunte SÓ o que falta — não re-liste horários. Depois de agendar, "
                "confirme ao cliente com o resumo (dia, horário e local)."
            )
            if "remarcar_visita" in remote_handlers:
                # 10/12/2026 — remarcação pela IA: o «pode ser» pode ser o aceite de um horário
                # de REMARCAÇÃO, e agendar_visita marcaria uma segunda visita.
                _discipline_msg += (
                    " Se for REMARCAÇÃO de uma visita que a família já tinha, chame remarcar_visita "
                    "com o 'inicio' escolhido — NUNCA agendar_visita."
                )
        else:
            _discipline_msg = (
                "(sistema) O cliente CONFIRMOU o agendamento. AGENDE AGORA: chame pet_criar_agendamento com "
                "confirmado:true, passando em servico_ids o(s) serviço(s) escolhido(s) pelo NOME EXATO (inclua o "
                "Taxidog no MESMO servico_ids se ele pediu — é um atendimento só) e o horário que ele escolheu "
                "(YYYY-MM-DDTHH:MM:SS, São Paulo). NÃO re-pergunte nem re-liste horário. Depois de criar, confirme "
                "ao cliente com o resumo (serviços, data/hora, valor total)."
            )
    elif active_tools and text and _agenda_ou_pet and _HORARIOS_OK and _DENIES_SLOTS.search(text):
        # A ferramenta de horários RETORNOU disponibilidade, mas o agente respondeu "não tem".
        # Força ele a relatar os horários REAIS que a ferramenta devolveu (a equipe toda).
        _brake = "denies_slots"
        _discipline_msg = (
            "(sistema) A ferramenta de horários RETORNOU horários disponíveis neste turno (campo "
            "faixa_livre/horários no resultado). Se houver horário para o DIA e o PERÍODO que o cliente "
            "pediu, RELATE esses horários REAIS (com os profissionais que a ferramenta listou) — NÃO diga "
            "que 'não tem'. Os horários da lista cobrem a equipe toda e vão até o fim do expediente "
            "(inclusive à tarde). Só afirme indisponibilidade de um dia/período se a ferramenta realmente "
            "NÃO trouxe horário pra ELE. Refaça a resposta com a disponibilidade real; se o cliente já "
            "escolheu um horário da lista, AGENDE."
        )
    elif active_tools and text and _agenda_ou_pet and _OFFERS_SLOT.search(text) and _SCHED_CTX.search(text) and not _called(
        "horario", "disponiv"
    ) and not (_has_agenda_tools and not _has_pet_tools and (_BOOKING_OK or not (horas_de_oferta(text) - _horas_ja_ofertadas))):
        # 🚨 Agenda de VISITA (11/11/2026, ensaio do CCDA): o freio disparava (1) na
        # confirmação logo depois de agendar_visita dar certo — a hora citada é a da
        # reserva — e (2) quando a família escolhia um horário OFERECIDO no turno
        # anterior: a resposta que pedia os dados citava «08:00», o freio forçava a
        # consulta e o agente re-listava os horários em vez de seguir. Pior no turno
        # seguinte: «tá confirmado?» → consulta → o horário já não aparece (é DELA)
        # → «não está mais disponível». Hora que o próprio agente já ofereceu na
        # conversa veio de uma consulta; hora nova continua freada. Pet: inalterado.
        _brake = "offers_slot_no_check"
        _discipline_msg = (
            "(sistema) Você ofereceu horário SEM consultar a agenda. Chame AGORA a ferramenta de "
            "horários disponíveis para a data pedida e ofereça SOMENTE horários reais que ainda não "
            "passaram (considere a data e a hora atuais). Nunca invente horários nem ofereça horário passado."
        )
    elif active_tools and text and _has_pet_tools and _ASKS_PET.search(text) and not _called("tutor", "cliente", "historico"):
        _brake = "asks_pet_data"
        _discipline_msg = (
            "(sistema) Você perguntou um dado do pet (porte/raça/nome) que provavelmente já está no "
            "cadastro. Consulte AGORA o cadastro do cliente pelo telefone dele (pet_listar_tutores) e use "
            "porte/raça/nome de lá, sem perguntar. Só pergunte se realmente não existir cadastro."
        )
    elif (
        active_tools and text and _ceps and _CLOSING_BOOKING.search(text) and _TAXI_DELIV.search(text)
        and not _called("salvar_endereco", "cadastrar_cliente") and not _HOUSE_NUM.search(text)
    ):
        _brake = "taxidog_no_house_num"
        _discipline_msg = (
            "(sistema) Você está fechando um pedido com Taxidog/entrega, mas o CEP sozinho só dá a RUA. "
            "Antes de confirmar, PERGUNTE o número da casa e o complemento (apto/bloco), confirme rua+número "
            "com o cliente e salve o endereço completo com pet_salvar_endereco (cep + numero). NUNCA feche "
            "entrega/Taxidog sem o número da casa — sem ele não dá pra buscar o pet."
        )
    elif active_tools and text and _ceps and _TAXI_CTX.search(text) and not _called("taxidog"):
        _brake = "taxidog_no_quote"
        _discipline_msg = (
            f"(sistema) Você afirmou distância/cobertura do Taxidog SEM cotar agora — NUNCA repita faixa/"
            f"distância de memória. O CEP MAIS RECENTE do cliente é {_ceps[-1]} (se ele corrigiu, vale SEMPRE "
            f"o último). Chame AGORA pet_taxidog_cotar com cep_cliente={_ceps[-1]} e responda SÓ com o resultado "
            "dessa chamada (faixa e valor). Pare de repetir a mesma mensagem."
        )
    elif active_tools and text and _asks and _ASKS_CEP.search(text) and _ceps:
        _cep = _ceps[-1]
        _brake = "cep_reasked"
        _discipline_msg = (
            f"(sistema) O cliente JÁ informou o CEP nesta conversa (o mais recente é {_cep}). NÃO peça de novo "
            f"— chame AGORA pet_taxidog_cotar com cep_cliente={_cep} e traga a faixa do Taxidog. Se a ferramenta "
            "não conseguir calcular, aí sim confirme com o cliente se ele fica até 3km ou até 7km — UMA vez só."
        )
    elif active_tools and text and _asks and _ASKS_PHONE.search(text) and _RE_PHONE.search(_user_texts):
        _tel = _RE_PHONE.search(_user_texts).group(0).strip()  # type: ignore[union-attr]
        _brake = "phone_reasked"
        _discipline_msg = (
            f"(sistema) O cliente JÁ informou o número nesta conversa: {_tel}. NÃO peça de novo — use esse "
            "número pra cadastrar/buscar o cliente e siga (se não houver cadastro, cadastre AGORA com o nome "
            "do WhatsApp + esse número, sem ficar perguntando)."
        )
    # 🚨 Os dois freios abaixo são do PET (11/11/2026): mandam chamar
    # pet_consultar_agenda / pet_listar_profissionais, que o agente de VISITA não
    # tem — e o de agendamento existente ainda manda dizer «não encontrei». A
    # agenda de visita não lê agendamento existente: com o freio, a família que
    # acabou de remarcar e pergunta «tá confirmado?» ouviria que não há visita.
    elif active_tools and text and _has_pet_tools and _USER_ASKS_BOOKING.search(user_content or "") and not _called("agenda", "historico"):
        _brake = "booking_exists_query"
        _discipline_msg = (
            "(sistema) O cliente perguntou sobre um agendamento EXISTENTE (se está confirmado / qual o horário). "
            "NÃO afirme nem invente agendamento. Consulte AGORA a agenda real (pet_consultar_agenda do dia ou "
            "pet_historico_pet do pet) e responda SÓ com o que existir de verdade. Se não houver agendamento "
            "pra esse pet, diga que não encontrou e ofereça agendar — nunca confirme um horário/valor que você não verificou."
        )
    elif active_tools and text and _has_pet_tools and _USER_ASKS_HOURS.search(user_content or "") and not _called("profission"):
        _brake = "prof_hours"
        _discipline_msg = (
            "(sistema) O cliente perguntou o HORÁRIO/expediente de um profissional (até que horas atende hoje) "
            "— isso NÃO é 'tem horário livre'. Consulte AGORA pet_listar_profissionais (campo escala_texto) e "
            "responda até que horas o profissional atende hoje. Se ele atende mas o serviço não cabe hoje, "
            "EXPLIQUE o porquê (ex.: já tem agendamento até tal hora; serviço mais curto ainda pode caber) — "
            "nunca diga só que 'fechou tudo'."
        )
    elif (
        active_tools and text and _has_pet_tools and _QUOTES_PRICE.search(text) and _PRICE_CTX.search(text)
        and not _called("listar_servic", "criar_agendamento", "alterar_agendamento", "taxidog", "historico")
    ):
        _brake = "price_no_check"
        _discipline_msg = (
            "(sistema) Você citou um PREÇO sem consultar o sistema. O preço NUNCA é inventado nem fixo na "
            "persona — chame AGORA pet_listar_servicos e use o valor do PORTE do pet (P/M/G/GG). Refaça a "
            "resposta com o preço REAL do serviço pro porte certo."
        )
    if _discipline_msg:
        if _brake:
            brakes_fired.append(_brake)
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": _discipline_msg})
        try:
            data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))
            _nt = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
            if _nt:
                text = _nt
        except Exception:
            logger.exception("tier_engine: freio de disciplina de ferramenta falhou")

    # 11/12/2026 (CCDA, conversa 3454): a mãe remarcava e a IA pediu sete dados, quatro deles já no
    # card. A regra está no prompt, mas o roteiro da persona é mais forte: a disciplina mora aqui.
    # Depois dos outros freios, para pegar também a resposta que um deles mandou refazer. Com a visita
    # já gravada neste turno não freia: a mensagem do freio manda agendar, e seria a segunda vez.
    _aviso_dados = None
    if (
        active_tools and text and _familia
        and not any(
            m.get("role") == "tool" and "agendamento_id" in str(m.get("content") or "") for m in messages
        )
    ):
        _extras = _familia.get("extras_map") or {}
        # A ferramenta acabou de dizer o que falta (é de OUTRO filho): pedir é o certo.
        _falta_dado = any(
            m.get("role") == "tool" and "faltam dados obrigat" in str(m.get("content") or "") for m in messages
        )
        if agenda_familia.insistiu_com_quem_resiste(text, user_content or "", _familia, _extras, history):
            _aviso_dados = ("insists_on_data", agenda_familia.MSG_RESISTENTE)
        elif (
            _familia.get("texto") and not _falta_dado
            and agenda_familia.pediu_o_que_ja_temos(text, _familia, _extras, _user_texts)
        ):
            _aviso_dados = ("asks_known_data", agenda_familia.mensagem_do_freio(_familia))
        elif agenda_familia.mandou_ligar_quem_avisou(
            text, user_content or "", _familia, _user_texts,
            " ".join(str(m.get("content") or "") for m in messages if m.get("role") == "tool"),
        ):
            _aviso_dados = ("sends_to_call", agenda_familia.MSG_NAO_MANDE_LIGAR)
    if _aviso_dados:
        brakes_fired.append(_aviso_dados[0])
        messages.append({"role": "assistant", "content": text})
        messages.append({"role": "user", "content": _aviso_dados[1]})
        _antes_do_aviso = len(messages)
        _nt = ""
        try:
            data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))
            _nt = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
        except Exception:
            logger.exception("tier_engine: freio de dado que ja temos falhou")
        if _nt:
            text = _nt
        elif any(
            m.get("role") == "tool" and "agendamento_id" in str(m.get("content") or "")
            for m in messages[_antes_do_aviso:]
        ):
            # Remarcou e calou: a resposta velha (a que pede os dados) não pode sair. Vazio aqui liga a
            # segunda chance do `mudo_apos_ferramenta`.
            text = ""

    # Freio de UPSELL: fechou um agendamento mas NÃO ofereceu adicionais. Upsell é
    # disciplina de VENDA e o MiniMax não a segue pela persona → impõe no motor. Só dispara
    # se a tool de criação devolveu upsell_disponivel com algo a oferecer (taxidog ou extras)
    # → não re-oferece o que já está no agendamento nem inventa adicional inexistente.
    _OFFERS_UPSELL = _re.compile(
        r"taxidog|leva[- ]e[- ]traz|corte de unha|unhas|hidrata|desembara[çc]|extra|adicional|"
        r"quer (incluir|aproveitar|adicionar)",
        _re.I,
    )

    def _tem_upsell_pendente() -> bool:
        for _m in reversed(messages):
            if _m.get("role") != "tool":
                continue
            _c = _m.get("content") or ""
            if "upsell_disponivel" not in _c:
                continue
            if _re.search(r'"taxidog"\s*:\s*true', _c):
                return True
            _ex = _re.search(r'"extras"\s*:\s*\[(.*?)\]', _c, _re.S)
            return bool(_ex and _ex.group(1).strip())
        return False

    if (
        active_tools and text and _called("criar_agendamento")
        and not _OFFERS_UPSELL.search(text) and _tem_upsell_pendente()
    ):
        brakes_fired.append("upsell_missing")
        messages.append({"role": "assistant", "content": text})
        messages.append({
            "role": "user",
            "content": (
                "(sistema) Você fechou o agendamento mas não ofereceu nada a mais. ANTES de encerrar, "
                "veja o campo upsell_disponivel no resultado da ferramenta de criação e ofereça, de forma "
                "curta e gentil (1 frase), só os adicionais e o Taxidog (leva-e-traz) que AINDA NÃO estão "
                "neste agendamento. Não re-ofereça o que já está incluído. Sem pressão."
            ),
        })
        try:
            data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))
            _nt = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
            if _nt:
                text = _nt
        except Exception:
            logger.exception("tier_engine: freio de upsell falhou")

    # Freio de IDIOMA: MiniMax às vezes vaza caracteres CJK no meio do pt-BR. Re-roda UMA
    # vez forçando português (a sanitização final abaixo é a 2ª camada). Sem gate de tools:
    # o vazamento ocorre também em conversa persona-driven pura.
    if text and _CJK_RE.search(text):
        brakes_fired.append("cjk_leak")
        messages.append({"role": "assistant", "content": text})
        messages.append({
            "role": "user",
            "content": (
                "(sistema) Sua resposta tinha caracteres de outro idioma (chinês/japonês/coreano). "
                "Reescreva a MESMA resposta 100% em português do Brasil, sem nenhum caractere CJK, "
                "mantendo conteúdo e tom. Não comente sobre isto."
            ),
        })
        try:
            data = await _exec_loop(await _complete_with_fallback(provider, messages, active_tools))
            _nt = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
            if _nt:
                text = _nt
        except Exception:
            logger.exception("tier_engine: freio de idioma (CJK) falhou")

    # Rede de segurança: pendente de tool_call OU sem texto → fecho SEM ferramentas
    # (senão o agente fica MUDO depois de executar ações). Tools já estão em messages.
    _fm = (data.get("choices") or [{}])[0].get("message", {})
    if _fm.get("tool_calls") or not text:
        try:
            data = await _complete_with_fallback(provider, messages, None)
            text = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
        except Exception:
            logger.exception("tier_engine: fecho final sem ferramentas falhou")

    # 🚨 SEGUNDA CHANCE quando o modelo cala DEPOIS de usar ferramenta.
    #
    # Medido: ele chama as ferramentas, recebe os resultados e devolve 2 tokens.
    # Sem isto, o balão que chega ao cliente é o texto de fallback — e um
    # fallback no meio do roteiro é pior que um erro, porque parece resposta.
    #
    # O motor já faz exatamente isso no freio "anuncia e para": empurra uma
    # deixa e tenta de novo. Aqui a deixa diz o óbvio que o modelo perdeu de
    # vista — registrar no sistema não é responder à pessoa.
    if not (text or "").strip() and tool_calls_made:
        brakes_fired.append("mudo_apos_ferramenta")
        try:
            messages.append({
                "role": "user",
                "content": (
                    "[sistema] Você executou as ações internas, mas não respondeu à "
                    "pessoa. Registrar no sistema NÃO é responder. Escreva agora a "
                    "próxima mensagem do roteiro para ela, sem mencionar nada de "
                    "sistema, ferramenta ou registro."
                ),
            })
            data = await _complete_with_fallback(provider, messages, None)
            text = _strip_thinking((data.get("choices") or [{}])[0].get("message", {}).get("content", "") or "")
            logger.info("tier_engine: freio mudo_apos_ferramenta recuperou %d chars", len(text or ""))
        except Exception:
            logger.exception("tier_engine: segunda chance apos ferramenta falhou")
    # 2ª camada anti-CJK: remove caractere oriental residual ANTES do guard de texto vazio
    # (se sobrar só CJK, vira "" e cai no fallback — nunca manda balão vazio nem chinês).
    if text:
        text = _CJK_RE.sub("", text).strip()
    if eh_silencio(text):
        # Decisão de calar (persona) — normaliza o sinal; quem envia não envia.
        text = SILENCIO
        brakes_fired.append("silencio_da_persona")
    elif not text:
        # 🚨 O PADRÃO é NEUTRO de propósito. Isto serve TODO tenant, e a versão
        # anterior ("Prontinho! 🐾") era linguagem de petshop saindo na boca de
        # uma assistente de colégio. Fallback é o texto de quando tudo falhou —
        # ele não pode carregar a personalidade de um cliente só.
        #
        # Mas cada cliente TEM a frase dele. O CCDA, por exemplo, tem fecho
        # exato no roteiro ("Posso esclarecer mais alguma outra dúvida?"), e é
        # essa que deve sair no lugar da genérica. Por isso o texto é parâmetro
        # por tenant, com o neutro como piso.
        #
        # 🚨 Isto aparece mais do que se imagina: sempre que o modelo responde
        # vazio depois de executar ferramenta. O retorno das ferramentas já manda
        # CONTINUAR em vez de só "não comentar", o que reduziu muito a chance —
        # mas o piso continua existindo porque o modelo pode falhar de outras
        # formas, e balão vazio é pior que frase genérica.
        text = await _fallback_do_tenant(tenant_id) or "Certo! Me avisa se precisar de mais alguma coisa."
    latency_ms = int((time.perf_counter() - started) * 1000)
    usage = data.get("usage", {})

    # 5. Restaura PII na resposta
    if pii_mapping:
        from services import pii_redactor

        text = pii_redactor.restore(text, pii_mapping)

    # 6. Salva no cache (nunca quando há histórico — resposta é contextual)
    # Nem quando a resposta usou o cadastro da família: a 1ª mensagem («quero remarcar») é igual
    # para todo mundo, e o cache entregaria a uma família a resposta feita para outra.
    if (
        use_cache and not has_attachments and not has_history and text and not eh_silencio(text)
        and not _familia.get("texto")
    ):
        from services import llm_cache

        await llm_cache.put(
            tenant_id=tenant_id, agent_id=agent_id, system_prompt=system_override,
            user_content=user_content, reply_text=text,
            tokens_in=usage.get("prompt_tokens", 0), tokens_out=usage.get("completion_tokens", 0),
            model=data.get("model"),
        )

    _custo, _gasto = _fechar_gasto(_gasto_turno)
    return EngineReply(
        text=text,
        tokens_in=usage.get("prompt_tokens", 0),
        tokens_out=usage.get("completion_tokens", 0),
        latency_ms=latency_ms,
        model_used=data.get("model"),
        raw_response=data,
        tool_calls_made=tool_calls_made,
        brakes_fired=brakes_fired,
        custo_usd=_custo,
        gasto=_gasto,
    )


async def _pii_enabled_for_tenant(db: AsyncSession, tenant_id: int) -> bool:
    """Feature flag enable_pii_redaction (tenant > global). Default ON (LGPD)."""
    try:
        row = (
            await db.execute(
                select(TaFeatureFlag).where(
                    TaFeatureFlag.key == "enable_pii_redaction",
                    TaFeatureFlag.escopo == "tenant",
                    TaFeatureFlag.escopo_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            row = (
                await db.execute(
                    select(TaFeatureFlag).where(
                        TaFeatureFlag.key == "enable_pii_redaction",
                        TaFeatureFlag.escopo == "global",
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return True
        return bool(row.enabled and (str(row.value or "true").lower() in ("true", "1", "on", "yes")))
    except Exception:
        logger.exception("pii feature flag lookup falhou tenant=%s — default OFF", tenant_id)
        return False
