"""Gasto da conta, puxado das APIs que ela usa — tela Métricas (21/12/2026, CCDA).

Antes a tela mostrava custo R$ 0: o provedor do CCDA não tem preço cadastrado e o `cost_calculator`
devolve 0. O OpenRouter informava US$ 22,17 só em dezembro. Agora o gasto vem de quem cobra:

- **IA (OpenRouter)** — o total do mês/semana/dia vem da própria chave (`GET /api/v1/key`, exato). O
  gasto por dia e por modelo vem de cada resposta: o OpenRouter devolve `usage.cost` em toda chamada e o
  runtime grava em `ta_message_log.custo_usd` (exato). Respostas de antes disso não têm o custo: entram
  ESTIMADAS por tokens × preço público do modelo (`GET /api/v1/models`), marcadas como estimativa.
  A diferença entre a chave e a soma das respostas é o que a chave gastou fora das conversas
  (resumos, testes no playground, outras chamadas) — a tela mostra separada, não esconde.
- **WhatsApp oficial (Meta)** — a Meta NÃO devolve o valor em dinheiro para conta cobrada por parceiro
  (`COST is not shown for businesses who bill through a partner`). Devolve o VOLUME por dia, categoria e
  tipo (`pricing_analytics`), e o próprio tipo diz o que é pago (`REGULAR`) e o que é grátis (`FREE_*`:
  franquia de atendimento, entrada por anúncio). Custo = volume pago × tabela publicada pela Meta em BRL.

Nada aqui levanta: API fora do ar devolve o bloco com `erro` e a tela mostra o que tiver.
🚨 Só leitura (GET). Nenhuma destas chamadas gasta crédito nem envia mensagem.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import select
from sqlalchemy import text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession

from core.encryption import decrypt
from models import TaAgent, TaConnector, TaLlmProvider

logger = logging.getLogger(__name__)

OPENROUTER = "https://openrouter.ai/api/v1"
GRAPH = "https://graph.facebook.com/v21.0"

# Tabela da Meta para o Brasil, em BRL, vigente desde 01/10/2026 (PDF oficial «effective October 1, 2026»,
# conferido em 15/08, 28/09 e 10/11/2026 — memória reference_whatsapp_pricing_meta_2026). Por mensagem PAGA.
TARIFAS_META_BRL = {
    "MARKETING": 0.3217,
    "UTILITY": 0.0350,
    "AUTHENTICATION": 0.0350,
    "SERVICE": 0.0350,
}
TARIFA_META_FONTE = "Tabela da Meta para o Brasil, em reais, vigente desde 01/10/2026"

# Fuso do Brasil sem horário de verão (desde 2019): o «dia» das métricas é o dia de Brasília.
_OFFSET_BR = timedelta(hours=-3)

_cache: dict[str, tuple[float, object]] = {}


def _do_cache(chave: str, ttl: float):
    item = _cache.get(chave)
    if item and time.monotonic() - item[0] < ttl:
        return item[1]
    return None


_CACHE_MAX = 200
_CACHE_VIDA = 86400  # nada vive mais que 24 h no cache, seja qual for o TTL de quem lê


def _guardar(chave: str, valor):
    agora = time.monotonic()
    if len(_cache) >= _CACHE_MAX:  # poda: sem isso cada janela de 15 min da Meta ficava até o restart
        for k in [k for k, (t, _) in _cache.items() if agora - t > _CACHE_VIDA]:
            _cache.pop(k, None)
        if len(_cache) >= _CACHE_MAX:
            for k, _ in sorted(_cache.items(), key=lambda kv: kv[1][0])[: _CACHE_MAX // 2]:
                _cache.pop(k, None)
    _cache[chave] = (agora, valor)
    return valor


_trava_precos = asyncio.Lock()


def dia_br(quando: datetime) -> str:
    return (quando + _OFFSET_BR).strftime("%Y-%m-%d")


# ─── OpenRouter ────────────────────────────────────────────────────────────


async def _get_json(url: str, *, headers: dict | None = None, timeout: float = 12) -> tuple[int, dict]:
    async with httpx.AsyncClient(timeout=timeout) as cli:
        r = await cli.get(url, headers=headers or {})
    try:
        return r.status_code, r.json()
    except ValueError:
        return r.status_code, {}


async def precos_openrouter() -> dict[str, tuple[float, float]]:
    """modelo → (US$ por token de entrada, US$ por token de saída). Lista pública, cache de 24 h.

    Uma busca por vez (trava) e a falha também fica em cache por 5 min: com o OpenRouter lento, cada
    abertura da tela não pode esperar de novo.
    """
    em_cache = _do_cache("or:precos", 86400)
    if em_cache is not None:
        return em_cache
    async with _trava_precos:
        em_cache = _do_cache("or:precos", 86400)
        if em_cache is not None:
            return em_cache
        if _do_cache("or:precos:falhou", 300) is not None:
            return {}
        try:
            status, j = await _get_json(f"{OPENROUTER}/models", timeout=8)
            precos = {}
            for m in (j.get("data") or []) if status == 200 else []:
                p = m.get("pricing") or {}
                try:
                    precos[m["id"]] = (float(p.get("prompt") or 0), float(p.get("completion") or 0))
                except (KeyError, TypeError, ValueError):
                    continue
            if precos:
                return _guardar("or:precos", precos)
        except Exception:  # noqa: BLE001
            logger.warning("gasto: lista de preços do OpenRouter indisponível", exc_info=True)
        _guardar("or:precos:falhou", True)
        return {}


def preco_do_modelo(precos: dict, modelo: str | None) -> tuple[float, float] | None:
    if not modelo:
        return None
    if modelo in precos:
        return precos[modelo]
    # o OpenRouter às vezes devolve o modelo com sufixo de data (openai/gpt-4o-2024-08-06)
    for k, v in precos.items():
        if modelo.startswith(k + "-"):
            return v
    return None


async def chaves_openrouter(db: AsyncSession, tenant_id: int) -> list[dict]:
    """Chaves OpenRouter ATIVAS da conta, na ordem em que o motor as usa (só banco; a rede vem depois).

    Chave que aparece também em OUTRA conta é compartilhada (ex.: chave da Tier): o OpenRouter devolve o
    gasto da CHAVE e o saldo da CONTA OpenRouter inteira — mostrar seria abrir o gasto de outros clientes.
    """
    provs = (
        (
            await db.execute(
                select(TaLlmProvider)
                .where(TaLlmProvider.provider == "openrouter", TaLlmProvider.active.is_(True))
                .order_by(TaLlmProvider.priority.asc(), TaLlmProvider.id.desc())
            )
        )
        .scalars()
        .all()
    )
    de_outras: set[str] = set()
    minhas: list[tuple] = []
    for p in provs:
        try:
            chave = decrypt(p.api_key_enc)
        except Exception:  # noqa: BLE001
            continue
        if not chave:
            continue
        if p.tenant_id == tenant_id:
            minhas.append((p, chave))
        else:
            de_outras.add(chave)
    saida, vistas = [], set()
    for p, chave in minhas:
        if chave in vistas:
            continue
        vistas.add(chave)
        saida.append(
            {
                "provider_id": p.id,
                "modelo_padrao": p.default_model,
                "rotulo": f"…{chave[-3:]}",
                "_chave": chave,
                "compartilhada": chave in de_outras,
            }
        )
    return saida


async def consultar_chave(item: dict) -> dict:
    """O que a chave gastou, segundo o próprio OpenRouter (exato). Cache de 5 min. Nunca devolve a chave."""
    chave = item["_chave"]
    publico = {k: v for k, v in item.items() if k != "_chave"}
    if item.get("compartilhada"):
        return {**publico, "erro": "chave compartilhada com outra conta — o gasto dela não é mostrado aqui"}
    em_cache = _do_cache(f"or:key:{item['provider_id']}", 300)
    if em_cache is not None:
        return em_cache
    try:
        h = {"Authorization": f"Bearer {chave}"}
        (st, j), (st2, j2) = await asyncio.gather(
            _get_json(f"{OPENROUTER}/key", headers=h, timeout=8),
            _get_json(f"{OPENROUTER}/credits", headers=h, timeout=8),
        )
        if st != 200:
            return {**publico, "erro": f"OpenRouter respondeu {st}"}
        d = j.get("data") or {}
        publico.update(
            {
                "hoje_usd": d.get("usage_daily"),
                "semana_usd": d.get("usage_weekly"),
                "mes_usd": d.get("usage_monthly"),
                "total_usd": d.get("usage"),
                "limite_usd": d.get("limit"),
                "limite_restante_usd": d.get("limit_remaining"),
            }
        )
        if st2 == 200:
            c = j2.get("data") or {}
            tot, usado = c.get("total_credits"), c.get("total_usage")
            publico["creditos_usd"] = tot
            publico["creditos_restantes_usd"] = (
                round(float(tot) - float(usado), 4) if tot is not None and usado is not None else None
            )
        return _guardar(f"or:key:{item['provider_id']}", publico)
    except Exception as e:  # noqa: BLE001
        return {**publico, "erro": f"OpenRouter indisponível ({type(e).__name__})"}


async def ia_por_dia(db: AsyncSession, tenant_id: int, desde: datetime) -> list[dict]:
    """Respostas da IA por dia (de Brasília) e modelo: requisições, tokens, custo exato e a parte sem custo."""
    q = sa_text(
        """
        select to_char((m.created_at - interval '3 hours')::date, 'YYYY-MM-DD') as dia,
               coalesce(m.model_used, '?') as modelo,
               count(*) as req,
               coalesce(sum(coalesce((m.gasto_json->>'tokens_in')::bigint, m.tokens_in)), 0) as tokens_in,
               coalesce(sum(coalesce((m.gasto_json->>'tokens_out')::bigint, m.tokens_out)), 0) as tokens_out,
               coalesce(sum(m.custo_usd), 0) as custo_exato,
               count(m.custo_usd) as n_exato,
               coalesce(sum(case when m.custo_usd is null then coalesce((m.gasto_json->>'tokens_in')::bigint, m.tokens_in) else 0 end), 0) as tin_sem,
               coalesce(sum(case when m.custo_usd is null then coalesce((m.gasto_json->>'tokens_out')::bigint, m.tokens_out) else 0 end), 0) as tout_sem
          from ta_message_log m
          join ta_conversation v on v.id = m.conversation_id
          join ta_agent a on a.id = v.agent_id
         where a.tenant_id = :t and m.role = 'assistant' and m.created_at >= :desde
           and (m.tokens_in > 0 or m.custo_usd is not null)
         group by 1, 2
         order by 1, 2
        """
    )
    linhas = (await db.execute(q, {"t": tenant_id, "desde": desde})).mappings().all()
    return [dict(r) for r in linhas]


def montar_ia(linhas: list[dict], precos: dict) -> dict:
    """Junta exato + estimado por dia/modelo. Puro (testável sem banco)."""
    por_dia, por_modelo = [], {}
    total = estimado = 0.0
    sem_preco = set()
    for r in linhas:
        custo = float(r["custo_exato"] or 0)
        parte_est = 0.0
        if int(r["req"]) > int(r["n_exato"]):
            p = preco_do_modelo(precos, r["modelo"])
            if p:
                parte_est = int(r["tin_sem"]) * p[0] + int(r["tout_sem"]) * p[1]
            else:
                sem_preco.add(r["modelo"])
        custo_dia = round(custo + parte_est, 6)
        total += custo_dia
        estimado += parte_est
        por_dia.append(
            {
                "dia": r["dia"],
                "modelo": r["modelo"],
                "req": int(r["req"]),
                "tokens_in": int(r["tokens_in"]),
                "tokens_out": int(r["tokens_out"]),
                "custo_usd": custo_dia,
                "estimado_usd": round(parte_est, 6),
            }
        )
        m = por_modelo.setdefault(
            r["modelo"],
            {"modelo": r["modelo"], "req": 0, "tokens_in": 0, "tokens_out": 0, "custo_usd": 0.0, "estimado_usd": 0.0},
        )
        m["req"] += int(r["req"])
        m["tokens_in"] += int(r["tokens_in"])
        m["tokens_out"] += int(r["tokens_out"])
        m["custo_usd"] = round(m["custo_usd"] + custo_dia, 6)
        m["estimado_usd"] = round(m["estimado_usd"] + parte_est, 6)
    return {
        "por_dia": por_dia,
        "por_modelo": sorted(por_modelo.values(), key=lambda x: -x["custo_usd"]),
        "total_periodo_usd": round(total, 4),
        "estimado_usd": round(estimado, 4),
        "modelos_sem_preco": sorted(sem_preco),
    }


async def custo_agrupado(db: AsyncSession, tenant_id: int, desde: datetime, por: str) -> dict[int, dict]:
    """Custo da IA por agente ou por conversa: exato onde houver, estimado (tokens × preço) no resto."""
    coluna = {"agente": "a.id", "conversa": "v.id"}[por]  # lista fechada: nada do usuário entra no SQL
    q = sa_text(
        f"""
        select {coluna} as chave, coalesce(m.model_used, '?') as modelo,
               coalesce(sum(m.custo_usd), 0) as custo_exato, count(*) as req, count(m.custo_usd) as n_exato,
               coalesce(sum(case when m.custo_usd is null then coalesce((m.gasto_json->>'tokens_in')::bigint, m.tokens_in) else 0 end), 0) as tin_sem,
               coalesce(sum(case when m.custo_usd is null then coalesce((m.gasto_json->>'tokens_out')::bigint, m.tokens_out) else 0 end), 0) as tout_sem
          from ta_message_log m
          join ta_conversation v on v.id = m.conversation_id
          join ta_agent a on a.id = v.agent_id
         where a.tenant_id = :t and m.role = 'assistant' and m.created_at >= :desde
           and (m.tokens_in > 0 or m.custo_usd is not null)
         group by 1, 2
        """
    )
    linhas = (await db.execute(q, {"t": tenant_id, "desde": desde})).mappings().all()
    precisa_preco = any(int(r["req"]) > int(r["n_exato"]) for r in linhas)
    precos = await precos_openrouter() if precisa_preco else {}
    if precisa_preco and not precos:
        return {}  # sem preço nenhum, «US$ 0,00» seria mentira: quem chama usa o caminho antigo
    saida: dict[int, dict] = {}
    for r in linhas:
        d = saida.setdefault(int(r["chave"]), {"custo_usd": 0.0, "estimado_usd": 0.0, "sem_preco": False})
        est = 0.0
        if int(r["req"]) > int(r["n_exato"]):
            p = preco_do_modelo(precos, r["modelo"])
            if p:
                est = int(r["tin_sem"]) * p[0] + int(r["tout_sem"]) * p[1]
            else:
                d["sem_preco"] = True  # parte do custo é desconhecida: a tela marca «≈»
        d["custo_usd"] = round(d["custo_usd"] + float(r["custo_exato"] or 0) + est, 6)
        d["estimado_usd"] = round(d["estimado_usd"] + est, 6)
    return saida


# ─── Meta (WhatsApp oficial) ───────────────────────────────────────────────


async def numeros_oficiais(db: AsyncSession, tenant_id: int) -> list[dict]:
    """Números oficiais da conta (um por WABA): o necessário para ler o volume na Meta."""
    conns = (
        (
            await db.execute(
                select(TaConnector)
                .join(TaAgent, TaAgent.id == TaConnector.agent_id)
                .where(TaAgent.tenant_id == tenant_id, TaConnector.kind == "whatsapp_cloud")
                .order_by(TaConnector.id)
            )
        )
        .scalars()
        .all()
    )
    saida, wabas = [], set()
    for c in conns:
        try:
            cfg = json.loads(decrypt(c.config_json_enc))
        except Exception:  # noqa: BLE001
            continue
        waba, token = cfg.get("waba_id"), cfg.get("token")
        if not waba or not token or waba in wabas:
            continue
        wabas.add(waba)
        fone = "".join(ch for ch in str(cfg.get("phone") or "") if ch.isdigit())
        saida.append(
            {
                "connector_id": c.id,
                "waba_id": waba,
                "token": token,
                "final": fone[-4:] if fone else None,
                "nome": cfg.get("verified_name"),
            }
        )
    return saida


async def volume_meta(waba_id: str, token: str, desde: datetime, ate: datetime) -> list[dict]:
    """Pontos diários da Meta: {start, pricing_category, pricing_type, volume}. Cache de 15 min."""
    # as datas chegam em UTC sem fuso (utcnow): sem o replace, .timestamp() leria no fuso do servidor
    ini = int(desde.replace(tzinfo=UTC).timestamp())
    fim = int(ate.replace(tzinfo=UTC).timestamp())
    chave = f"meta:{waba_id}:{ini // 900}:{fim // 900}"
    em_cache = _do_cache(chave, 900)
    if em_cache is not None:
        return em_cache
    campo = (
        f'pricing_analytics.start({ini}).end({fim}).granularity(DAILY).dimensions(["PRICING_CATEGORY","PRICING_TYPE"])'
    )
    st, j = await _get_json(
        f"{GRAPH}/{waba_id}?fields={campo}", headers={"Authorization": f"Bearer {token}"}, timeout=20
    )
    if st != 200:
        msg = ((j.get("error") or {}).get("message") or f"Meta respondeu {st}")[:200]
        raise RuntimeError(msg)
    pontos = [p for d in ((j.get("pricing_analytics") or {}).get("data") or []) for p in (d.get("data_points") or [])]
    return _guardar(chave, pontos)


def montar_meta(pontos: list[dict]) -> dict:
    """Volume da Meta → custo por dia e por categoria. Puro (testável sem rede)."""
    por_dia: dict[tuple[str, str], dict] = {}
    por_cat: dict[str, dict] = {}
    total = 0.0
    sem_tarifa = set()
    for p in pontos:
        cat = str(p.get("pricing_category") or "?").upper()
        tipo = str(p.get("pricing_type") or "?").upper()
        vol = int(p.get("volume") or 0)
        dia = datetime.utcfromtimestamp(int(p.get("start") or 0)) if p.get("start") else None
        dia_txt = dia_br(dia) if dia else "?"
        pago = tipo == "REGULAR"
        tarifa = TARIFAS_META_BRL.get(cat)
        custo = (vol * tarifa) if (pago and tarifa is not None) else 0.0
        if pago and tarifa is None:
            sem_tarifa.add(cat)
        total += custo
        d = por_dia.setdefault(
            (dia_txt, cat), {"dia": dia_txt, "categoria": cat, "pagas": 0, "gratis": 0, "custo_brl": 0.0}
        )
        d["pagas" if pago else "gratis"] += vol
        d["custo_brl"] = round(d["custo_brl"] + custo, 4)
        c = por_cat.setdefault(cat, {"categoria": cat, "pagas": 0, "gratis": 0, "custo_brl": 0.0, "tarifa_brl": tarifa})
        c["pagas" if pago else "gratis"] += vol
        c["custo_brl"] = round(c["custo_brl"] + custo, 4)
    return {
        "por_dia": sorted(por_dia.values(), key=lambda x: (x["dia"], x["categoria"])),
        "por_categoria": sorted(por_cat.values(), key=lambda x: -x["custo_brl"]),
        "total_periodo_brl": round(total, 2),
        "categorias_sem_tarifa": sorted(sem_tarifa),
    }


async def gasto_da_conta(db: AsyncSession, tenant_id: int, dias: int) -> dict:
    agora = datetime.utcnow()
    desde = agora - timedelta(days=dias)

    # 1) tudo o que vem do banco
    ia: dict = {"fonte": "OpenRouter", "moeda": "USD"}
    linhas: list[dict] | None = None
    try:
        linhas = await ia_por_dia(db, tenant_id, desde)
    except Exception:  # noqa: BLE001
        logger.exception("gasto: respostas da IA por dia falharam tenant=%s", tenant_id)
        await db.rollback()
    chaves = await chaves_openrouter(db, tenant_id)
    numeros = await numeros_oficiais(db, tenant_id)
    # 2) solta a conexão do pool ANTES da rede (OpenRouter e Meta podem levar segundos)
    await db.rollback()

    # 3) a rede, em paralelo
    async def _meta(n: dict):
        try:
            return await volume_meta(n["waba_id"], n["token"], desde, agora), None
        except Exception as e:  # noqa: BLE001
            return [], f"…{n['final'] or n['connector_id']}: {e}"

    precos, contas, metas = await asyncio.gather(
        precos_openrouter(),
        asyncio.gather(*[consultar_chave(c) for c in chaves]),
        asyncio.gather(*[_meta(n) for n in numeros]),
    )

    if linhas is None:
        ia.update({"por_dia": [], "por_modelo": [], "total_periodo_usd": 0, "estimado_usd": 0, "erro": "falha ao ler"})
    else:
        ia.update(montar_ia(linhas, precos))
    ia["contas"] = list(contas)

    wa: dict = {"fonte": "Meta", "moeda": "BRL", "tarifas": TARIFAS_META_BRL, "tarifa_fonte": TARIFA_META_FONTE}
    wa["numeros"] = [{k: n[k] for k in ("connector_id", "final", "nome")} for n in numeros]
    pontos = [p for ps, _ in metas for p in ps]
    erros = [e for _, e in metas if e]
    wa.update(montar_meta(pontos))
    if erros:
        wa["erro"] = "; ".join(erros)[:400]

    return {"periodo": {"dias": dias, "desde": dia_br(desde), "ate": dia_br(agora)}, "ia": ia, "whatsapp": wa}
