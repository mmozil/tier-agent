"""Aviso de IA parada (09/12/2026): o crédito do OpenRouter da CCDA acabou em 04/12 e a IA ficou 5 dias
calada sem ninguém da Tier saber. Aqui: o tipo de cada falha, quando ela vira aviso, os números caídos, o
vigia de silêncio e a assinatura da rota que o servidor lê."""

import hashlib
import hmac
from datetime import datetime, timedelta

import httpx
import pytest

from routes import secops
from services import saude

AGORA = datetime(2026, 12, 9, 12, 0)  # UTC = 09:00 em Brasília

# Texto REAL do erro de 09/12 (agente 26, tenant 17).
ERRO_CCDA = (
    'LLM openai/gpt-4o retornou 402: {"error":{"message":"This request requires more credits, or fewer '
    "max_tokens. You requested up to 4096 tokens, but can only afford 3886. To increase, visit "
    'https://openrouter.ai/settings/credits and add more credits","code":402,"metadata":{"limit_source":'
    '"openrouter_credits"'
)


# ── tipo da falha ────────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "erro,tipo",
    [
        (ERRO_CCDA, "credito"),
        ('LLM gpt-4o-mini retornou 429: {"error":{"code":"insufficient_quota"}}', "credito"),
        ('Anthropic claude-haiku retornou 400: {"error":{"message":"Your credit balance is too low"}}', "credito"),
        ("LLM openai/gpt-4o retornou 401: No auth credentials found", "chave"),
        ("LLM x retornou 403: forbidden", "chave"),
        ('LLM x retornou 429: {"error":"rate limit"}', "limite"),
        ('LLM foo/bar retornou 400: {"error":{"message":"foo/bar is not a valid model ID"}}', "modelo"),
        ("LLM x retornou 404: model not found", "modelo"),
        ("LLM x retornou 503: upstream", "provedor_fora"),
        ("LLM x retornou 400: messages vazio", "outro"),
        ("qualquer coisa", "outro"),
        # Erro do PEDIDO, não da conta: passa na próxima mensagem (revisão de 09/12)
        (
            "LLM openai/gpt-4o retornou 400: This model's maximum context length is 128000 tokens",
            "outro",
        ),
        (
            'LLM x retornou 403: {"error":{"message":"Input flagged by moderation","metadata":'
            '{"reasons":["harassment"],"flagged_input":"texto da familia"}}}',
            "outro",
        ),
        ('LLM x retornou 400: {"error":{"message":"model is required"}}', "outro"),
    ],
)
def test_tipo_da_falha(erro, tipo):
    assert saude.classificar_erro_llm(RuntimeError(erro)) == tipo


def test_detalhe_nao_leva_o_texto_da_familia():
    erro = (
        'LLM x retornou 403: {"error":{"metadata":{"reasons":["x"],'
        '"flagged_input":"meu filho \\"Pedro\\" faltou hoje"}}}'
    )
    limpo = saude._limpo(erro)
    assert "Pedro" not in limpo and "faltou" not in limpo and '"flagged_input":"…"' in limpo
    cortado = 'LLM x retornou 403: {"error":{"metadata":{"flagged_input":"meu filho Pedro falt'
    assert "Pedro" not in saude._limpo(cortado)


def test_timeout_e_conexao_sao_provedor_fora():
    assert saude.classificar_erro_llm(httpx.ReadTimeout("x")) == "provedor_fora"
    assert saude.classificar_erro_llm(httpx.ConnectError("x")) == "provedor_fora"


def test_detalhe_nao_guarda_chave():
    limpo = saude._limpo("falhou com sk-or-v1-abcdef0123456789abcdef e mais")
    assert "0123456789" not in limpo and "sk-or-" in limpo


# ── quando a falha vira aviso ────────────────────────────────────────────────────────────────


def _falha(**kw):
    base = dict(
        chave="llm:22",
        tenant_id=17,
        tipo="credito",
        falhas=1,
        primeira_falha_em=AGORA,
        detalhe=ERRO_CCDA,
        tenant_nome="CCDA",
        provedor="openrouter",
        modelo="openai/gpt-4o",
        ativo=True,
    )
    base.update(kw)
    return base


def test_credito_avisa_na_primeira_falha_e_diz_o_que_fazer():
    p = saude.problema_de_falha(_falha())
    assert p["chave"] == "llm_22" and p["severidade"] == "critico" and p["confirmar"] == 1
    assert "sem crédito" in p["titulo"] and "CCDA" in p["titulo"]
    assert "openrouter.ai/settings/credits" in p["corpo"]
    assert "09/12 09:00" in p["corpo"]  # hora de Brasília, não UTC


@pytest.mark.parametrize("tipo", ["chave", "modelo"])
def test_definitivos_avisam_na_primeira(tipo):
    assert saude.problema_de_falha(_falha(tipo=tipo))["severidade"] == "critico"


@pytest.mark.parametrize("tipo", ["limite", "provedor_fora", "outro"])
def test_passageiros_so_avisam_se_repetirem(tipo):
    assert saude.problema_de_falha(_falha(tipo=tipo, falhas=2)) is None
    p = saude.problema_de_falha(_falha(tipo=tipo, falhas=3))
    assert p and p["severidade"] == "alerta"


def test_provedor_desligado_nao_avisa():
    assert saude.problema_de_falha(_falha(ativo=False)) is None


def test_envio_avisa_a_partir_da_terceira():
    base = dict(
        chave="envio:56",
        tenant_id=17,
        tipo="envio",
        primeira_falha_em=AGORA,
        detalhe="401",
        tenant_nome="CCDA",
        numero="5511900000000",
        ativo=True,
    )
    assert saude.problema_de_falha({**base, "falhas": 2}) is None
    p = saude.problema_de_falha({**base, "falhas": 3})
    assert p["chave"] == "envio_56" and "5511900000000" in p["titulo"]
    assert saude.problema_de_falha({**base, "falhas": 9, "ativo": False}) is None


# ── números do motor ─────────────────────────────────────────────────────────────────────────


def _num(**kw):
    base = dict(
        id=9,
        tenant_id=6,
        tenant_nome="Loja",
        modo="registro",
        numero="5511988887777",
        dono="Ana",
        perfil=None,
        status="connected",
    )
    base.update(kw)
    return base


def test_numero_conectado_nao_avisa():
    assert saude.problema_de_numero(_num()) is None


def test_numero_caido_confirma_em_duas_rodadas():
    p = saude.problema_de_numero(_num(status="logged_out"))
    assert p["chave"] == "numero_9" and p["confirmar"] == 2 and p["severidade"] == "alerta"
    assert "Ana" in p["corpo"] and "registradas" in p["corpo"]


def test_numero_que_atende_com_ia_e_critico():
    p = saude.problema_de_numero(_num(status="qr", modo="agente"))
    assert p["severidade"] == "critico" and "A IA não recebe" in p["corpo"]


def test_motor_so_avisa_quando_nenhuma_consulta_respondeu():
    assert saude.problema_do_motor(0, 0) is None
    assert saude.problema_do_motor(17, 16) is None
    assert saude.problema_do_motor(17, 17)["chave"] == "motor_whatsapp"


# ── vigia de silêncio ────────────────────────────────────────────────────────────────────────


def _sil(**kw):
    base = dict(
        agent_id=26,
        tenant_id=17,
        agente="Agente CCDA",
        tenant_nome="CCDA",
        tenant_status="active",
        pendentes=5,
        mais_antiga=AGORA - timedelta(hours=3),
        ultima_resposta=None,
        agora=AGORA,
    )
    base.update(kw)
    return base


def test_poucas_conversas_esperando_nao_avisam():
    assert saude.problema_de_silencio(_sil(pendentes=2)) is None


def test_ia_que_respondeu_ha_pouco_nao_esta_calada():
    assert saude.problema_de_silencio(_sil(ultima_resposta=AGORA - timedelta(minutes=10))) is None


def test_ia_calada_avisa_com_a_espera():
    p = saude.problema_de_silencio(_sil(ultima_resposta=AGORA - timedelta(hours=2)))
    assert p["chave"] == "silencio_26" and "5 conversas" in p["titulo"] and "180 min" in p["corpo"]


def test_silencio_com_causa_ja_avisada_fica_na_lista_sem_avisar():
    """Sumir da lista = o vigia manda «Resolvido». Com a causa já avisada, o silêncio fica marcado."""
    lista = saude.silencios_para_problemas([_sil(), _sil(agent_id=30, tenant_id=18)], {17})
    por_chave = {p["chave"]: p for p in lista}
    assert por_chave["silencio_26"].get("silenciar") is True
    assert not por_chave["silencio_30"].get("silenciar")


def test_conta_suspensa_diz_o_motivo():
    p = saude.problema_de_silencio(_sil(tenant_status="suspended"))
    assert "SUSPENSA" in p["corpo"]


def test_silencio_de_proposito_recente_nao_e_ia_calada():
    """M7 à noite: a persona manda não responder ([SILENCIO]) → o runtime grava sinal de vida."""
    assert saude.problema_de_silencio(_sil(vivo_em=AGORA - timedelta(minutes=5))) is None
    assert saude.problema_de_silencio(_sil(vivo_em=AGORA - timedelta(hours=2)))


def test_fila_antiga_antes_do_sinal_de_vida_nao_conta():
    """Depois de recarregar o crédito, as conversas que ficaram para trás não viram alarme: a IA viveu
    depois delas. Só conta o que chegou depois da última resposta (ou silêncio de propósito)."""
    sinal = AGORA - timedelta(hours=1)
    antigas = [AGORA - timedelta(hours=h) for h in (5, 4, 3, 2)]
    novas = [AGORA - timedelta(minutes=m) for m in (40, 30)]
    assert saude.contar_sem_resposta(antigas + novas, sinal) == (2, AGORA - timedelta(minutes=40))
    assert saude.contar_sem_resposta(antigas, None) == (4, AGORA - timedelta(hours=5))
    assert saude.contar_sem_resposta([], sinal) == (0, None)


def test_envio_caido_explica_so_o_silencio_do_proprio_agente():
    lista = saude.silencios_para_problemas(
        [_sil(agent_id=26, tenant_id=17), _sil(agent_id=20, tenant_id=17)], set(), {26}
    )
    por_chave = {p["chave"]: p for p in lista}
    assert por_chave["silencio_26"].get("silenciar") is True
    assert not por_chave["silencio_20"].get("silenciar")


def test_envio_leva_o_agente_do_numero():
    r = dict(
        chave="envio:56",
        tenant_id=17,
        tipo="envio",
        falhas=3,
        primeira_falha_em=AGORA,
        detalhe="x",
        tenant_nome="CCDA",
        numero="5511900000000",
        ativo=True,
        agent_id=26,
    )
    assert saude.problema_de_falha(r)["agent_id"] == 26


# ── o 402 do agente com modelo próprio (era o caso da CCDA) ─────────────────────────────────


def test_falha_do_agente_com_modelo_proprio_e_gravada(monkeypatch):
    """`_apply_agent_model` devolve uma cópia SEM id quando o agente escolhe o modelo (agente 26 da CCDA:
    `openai/gpt-4o`). Antes a falha dele não era gravada e o 402 nunca virava aviso."""
    from models import TaLlmProvider
    from services import tier_engine

    gravado = []
    monkeypatch.setattr(saude, "falha", lambda c, t, tipo, d: gravado.append((c, t, tipo)))
    copia = TaLlmProvider(provider="openrouter", api_key_enc="x", default_model="openai/gpt-4o")
    copia._saude_pid = 22
    copia._saude_tenant = 17
    tier_engine._saude_llm(copia, RuntimeError(ERRO_CCDA))
    assert gravado == [("llm:22", 17, "credito")]


# ── gravar sem pesar ─────────────────────────────────────────────────────────────────────────


def test_ok_escreve_no_maximo_uma_vez_por_minuto_e_falha_libera(monkeypatch):
    disparos = []

    def _conta(coro):
        disparos.append(coro.__name__)
        coro.close()

    monkeypatch.setattr(saude, "_disparar", _conta)
    monkeypatch.setattr(saude, "_OK_VISTO", {})
    saude.ok("llm:1")
    saude.ok("llm:1")
    assert disparos == ["_gravar_ok"]
    saude.falha("llm:1", 17, "credito", "x")
    saude.ok("llm:1")  # depois de uma falha, a próxima chamada boa zera NA HORA
    assert disparos == ["_gravar_ok", "_gravar_falha", "_gravar_ok"]


def test_sinal_de_vida_escreve_no_maximo_uma_vez_por_minuto(monkeypatch):
    disparos = []

    def _conta(coro):
        disparos.append(coro.__name__)
        coro.close()

    monkeypatch.setattr(saude, "_disparar", _conta)
    monkeypatch.setattr(saude, "_VIVO_VISTO", {})
    saude.vivo(26)
    saude.vivo(26)
    saude.vivo(None)
    saude.vivo(20)
    assert disparos == ["_gravar_vivo", "_gravar_vivo"]


# ── assinatura da rota que o servidor lê ─────────────────────────────────────────────────────


def _assina(segredo, ts):
    return "sha256=" + hmac.new(segredo.encode(), ts.encode(), hashlib.sha256).hexdigest()


def test_rota_exige_assinatura_valida_e_recente(monkeypatch):
    monkeypatch.setattr(secops.settings, "tier_secops_webhook_secret", "segredo-teste", raising=False)
    agora = 1_765_281_600
    ts = str(agora)
    assert secops.saude_autorizada(ts, _assina("segredo-teste", ts), agora=agora)
    assert not secops.saude_autorizada(ts, _assina("outro", ts), agora=agora)
    assert not secops.saude_autorizada(ts, _assina("segredo-teste", ts), agora=agora + 301)
    assert not secops.saude_autorizada(None, None, agora=agora)
    assert not secops.saude_autorizada("abc", _assina("segredo-teste", "abc"), agora=agora)
