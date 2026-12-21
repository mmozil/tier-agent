"""Gasto real nas Métricas (21/12/2026, CCDA): IA pelo OpenRouter, WhatsApp oficial pela Meta.

A tela mostrava R$ 0 (provedor sem preço cadastrado) com US$ 22,17 gastos no mês segundo o OpenRouter.
"""

from datetime import datetime

from services import gasto, tier_engine


def test_turno_soma_o_custo_de_todas_as_chamadas():
    acc = {"chamadas": 0, "tokens_in": 0, "tokens_out": 0, "custo_usd": 0.0, "com_custo": 0}
    tier_engine._GASTO_TURNO.set(acc)
    # tool-use: o turno faz duas chamadas ao modelo; o OpenRouter manda o custo em cada uma
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.0026}})
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 1200, "completion_tokens": 40, "cost": 0.0034}})
    custo, g = tier_engine._fechar_gasto(acc)
    assert round(custo, 6) == 0.006
    assert g == {"chamadas": 2, "tokens_in": 2200, "tokens_out": 50, "com_custo": 2}


def test_provedor_sem_custo_nao_inventa_zero():
    acc = {"chamadas": 0, "tokens_in": 0, "tokens_out": 0, "custo_usd": 0.0, "com_custo": 0}
    tier_engine._GASTO_TURNO.set(acc)
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 500, "completion_tokens": 5}})  # Anthropic direto
    custo, g = tier_engine._fechar_gasto(acc)
    assert custo is None and g["chamadas"] == 1


def test_ia_junta_exato_e_estimado_por_preco_do_modelo():
    precos = {"openai/gpt-4o": (2.5e-6, 10e-6)}
    linhas = [
        # dia antigo: sem custo gravado → estimado por tokens × preço
        {
            "dia": "2026-12-20",
            "modelo": "openai/gpt-4o",
            "req": 2,
            "tokens_in": 20000,
            "tokens_out": 100,
            "custo_exato": 0,
            "n_exato": 0,
            "tin_sem": 20000,
            "tout_sem": 100,
        },
        # dia novo: custo exato do OpenRouter
        {
            "dia": "2026-12-21",
            "modelo": "openai/gpt-4o",
            "req": 1,
            "tokens_in": 15000,
            "tokens_out": 60,
            "custo_exato": 0.0391,
            "n_exato": 1,
            "tin_sem": 0,
            "tout_sem": 0,
        },
        # modelo sem preço: não inventa
        {
            "dia": "2026-12-21",
            "modelo": "x/desconhecido",
            "req": 1,
            "tokens_in": 10,
            "tokens_out": 1,
            "custo_exato": 0,
            "n_exato": 0,
            "tin_sem": 10,
            "tout_sem": 1,
        },
    ]
    r = gasto.montar_ia(linhas, precos)
    assert r["por_dia"][0]["custo_usd"] == 0.051  # 20000×2,5e-6 + 100×1e-5
    assert r["por_dia"][0]["estimado_usd"] == 0.051
    assert r["por_dia"][1]["custo_usd"] == 0.0391 and r["por_dia"][1]["estimado_usd"] == 0
    assert r["total_periodo_usd"] == round(0.051 + 0.0391, 4)
    assert r["estimado_usd"] == 0.051
    assert r["modelos_sem_preco"] == ["x/desconhecido"]
    assert r["por_modelo"][0]["modelo"] == "openai/gpt-4o" and r["por_modelo"][0]["req"] == 3


def test_preco_aceita_modelo_com_sufixo_de_data():
    assert gasto.preco_do_modelo({"openai/gpt-4o": (1, 2)}, "openai/gpt-4o-2024-08-06") == (1, 2)
    assert gasto.preco_do_modelo({"openai/gpt-4o": (1, 2)}, None) is None


def test_meta_cobra_so_o_pago_pela_tabela():
    dia = int(datetime(2026, 12, 21, 3, 0).timestamp())  # meia-noite de Brasília
    pontos = [
        {"start": dia, "pricing_category": "MARKETING", "pricing_type": "REGULAR", "volume": 10},
        {"start": dia, "pricing_category": "UTILITY", "pricing_type": "REGULAR", "volume": 4},
        {"start": dia, "pricing_category": "SERVICE", "pricing_type": "FREE_CUSTOMER_SERVICE", "volume": 30},
        {"start": dia, "pricing_category": "SERVICE", "pricing_type": "FREE_ENTRY_POINT", "volume": 7},
    ]
    r = gasto.montar_meta(pontos)
    assert r["total_periodo_brl"] == round(10 * 0.3217 + 4 * 0.0350, 2)
    cats = {c["categoria"]: c for c in r["por_categoria"]}
    assert (cats["SERVICE"]["pagas"], cats["SERVICE"]["gratis"], cats["SERVICE"]["custo_brl"]) == (0, 37, 0.0)
    assert cats["MARKETING"]["pagas"] == 10
    assert {d["dia"] for d in r["por_dia"]} == {gasto.dia_br(datetime.utcfromtimestamp(dia))}


def test_meta_categoria_nova_paga_sem_tarifa_aparece():
    r = gasto.montar_meta([{"start": 0, "pricing_category": "MARKETING_LITE", "pricing_type": "REGULAR", "volume": 3}])
    assert r["categorias_sem_tarifa"] == ["MARKETING_LITE"] and r["total_periodo_brl"] == 0


def test_custo_parcial_nao_vira_exato():
    # fallback no meio do turno: 1ª chamada pelo OpenRouter (com custo), 2ª por provedor sem custo →
    # o turno inteiro fica estimado (None), nunca «exato» pela metade
    acc = {"chamadas": 0, "tokens_in": 0, "tokens_out": 0, "custo_usd": 0.0, "com_custo": 0}
    tier_engine._GASTO_TURNO.set(acc)
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 1000, "completion_tokens": 10, "cost": 0.0026}})
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 900, "completion_tokens": 8}})
    tier_engine._somar_gasto({"usage": {"prompt_tokens": 1, "completion_tokens": 1, "cost": float("nan")}})
    custo, g = tier_engine._fechar_gasto(acc)
    assert custo is None
    assert g == {"chamadas": 3, "tokens_in": 1901, "tokens_out": 19, "com_custo": 1}


def test_reescrita_soma_no_gasto_do_turno():
    a = {"chamadas": 2, "tokens_in": 2200, "tokens_out": 50, "com_custo": 2}
    b = {"chamadas": 1, "tokens_in": 800, "tokens_out": 30, "com_custo": 1}
    assert tier_engine.somar_gastos(a, b) == {"chamadas": 3, "tokens_in": 3000, "tokens_out": 80, "com_custo": 3}
    assert tier_engine.somar_gastos(None, b) == b
    assert tier_engine.somar_gastos(a, None) == a


def test_cache_nao_cresce_sem_limite():
    gasto._cache.clear()
    for i in range(gasto._CACHE_MAX * 3):
        gasto._guardar(f"meta:x:{i}", i)
    assert len(gasto._cache) <= gasto._CACHE_MAX
    assert gasto._do_cache(f"meta:x:{gasto._CACHE_MAX * 3 - 1}", 900) == gasto._CACHE_MAX * 3 - 1
    gasto._cache.clear()
