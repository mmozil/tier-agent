"""1ª resposta humana ao lead → CRM (30/11/2026, M7, regra 18.3): quem conta como pessoa e a ordem chegada → resposta."""

import asyncio
from datetime import datetime, timedelta

from services import crm_primeira_resposta as PR
from services.crm_primeira_resposta import Msg, chave_contato, e_resposta_humana, itens_dos_pares, par_da_conversa

T0 = datetime(2026, 11, 10, 12, 0)
MIN = timedelta(minutes=1)
CARD, CELULAR = 100, 200  # a conversa do card (número da IA) e a do celular da consultora, mesmo contato


def _m(conv, n, role, minutos, modelo=None):
    return Msg(conv, n, role, modelo, T0 + minutos * MIN)


# ── quem conta como pessoa ────────────────────────────────────────────────────────────────────────────────────
def test_so_a_pessoa_da_equipe_conta():
    assert e_resposta_humana("agent", None)  # painel ou celular (fromMe)
    assert e_resposta_humana("agent", "")
    assert not e_resposta_humana("assistant", "openai/gpt-4o-mini")  # a IA
    assert not e_resposta_humana("assistant", "Callback · tour")  # automação é gravada como assistant
    assert not e_resposta_humana("user", None)  # o próprio contato
    assert not e_resposta_humana("note", None)  # nota interna
    assert not e_resposta_humana("agent", "Disparo · boas_vindas")  # disparo em lote: texto pronto
    # o modelo da «Nova conversa» é uma pessoa respondendo fora da janela de 24h: CONTA (correção do dono, 30/11)
    assert e_resposta_humana("agent", "Modelo · retomar_contato")


def test_mesmo_contato_por_qualquer_numero():
    baileys, cloud, sem_9 = "5511987654321@s.whatsapp.net", "5511987654321", "551187654321@s.whatsapp.net"
    assert chave_contato(baileys, "whatsapp") == chave_contato(cloud, "whatsapp_cloud") == "1187654321"
    assert chave_contato(sem_9, "whatsapp") == "1187654321"  # com e sem o 9º dígito é a mesma pessoa
    assert chave_contato("5521987654321", "whatsapp_cloud") != "1187654321"  # outro DDD, outra pessoa
    assert chave_contato("123456789012345@lid", "whatsapp") == ""  # código oculto: fica só a própria conversa
    assert chave_contato("web:abc", "webchat") == ""


# ── a ordem chegada → resposta ────────────────────────────────────────────────────────────────────────────────
def test_chegada_ia_e_depois_a_pessoa():
    msgs = [_m(CARD, 1, "user", 0), _m(CARD, 2, "assistant", 1), _m(CARD, 3, "agent", 90)]
    assert par_da_conversa(CARD, msgs) == (T0, T0 + 90 * MIN)


def test_resposta_pelo_celular_da_consultora_conta():
    msgs = [_m(CARD, 1, "user", 0), _m(CARD, 2, "assistant", 1), _m(CELULAR, 3, "agent", 30), _m(CARD, 4, "agent", 300)]
    assert par_da_conversa(CARD, msgs) == (T0, T0 + 30 * MIN)


def test_ia_e_disparo_em_lote_nao_respondem():
    msgs = [
        _m(CARD, 1, "user", 0),
        _m(CARD, 2, "assistant", 1),
        _m(CARD, 3, "agent", 5, "Disparo · lembrete"),
    ]
    assert par_da_conversa(CARD, msgs) == (T0, None)
    assert par_da_conversa(CARD, msgs + [_m(CELULAR, 5, "agent", 600)]) == (T0, T0 + 600 * MIN)


def test_modelo_da_nova_conversa_manual_conta_como_resposta_tardia():
    # passou a janela de 24h: a consultora só consegue responder com modelo — é resposta dela, tarde
    um_dia_e_meio = 36 * 60
    msgs = [
        _m(CARD, 1, "user", 0),
        _m(CARD, 2, "assistant", 1),
        _m(CARD, 3, "agent", 30, "Disparo · campanha_novembro"),  # campanha antes: não conta
        _m(CARD, 4, "agent", um_dia_e_meio, "Modelo · retomar_contato"),
        _m(CELULAR, 5, "agent", um_dia_e_meio + 60),
    ]
    assert par_da_conversa(CARD, msgs) == (T0, T0 + um_dia_e_meio * MIN)


def test_fala_da_pessoa_antes_da_chegada_nao_e_resposta():
    # a consultora puxou assunto (abordagem) e o contato respondeu depois: a resposta é a fala SEGUINTE
    msgs = [_m(CELULAR, 1, "agent", -60), _m(CARD, 2, "user", 0), _m(CELULAR, 3, "agent", 45)]
    assert par_da_conversa(CARD, msgs) == (T0, T0 + 45 * MIN)


def test_sem_mensagem_do_contato_na_conversa_do_card_nao_ha_lead():
    msgs = [_m(CARD, 1, "agent", 0), _m(CELULAR, 2, "user", 5)]
    assert par_da_conversa(CARD, msgs) == (None, None)


def test_chegada_mais_antiga_por_outro_numero_dentro_de_7_dias():
    dois_dias = 2 * 24 * 60
    msgs = [_m(CELULAR, 1, "user", -dois_dias), _m(CARD, 2, "user", 0), _m(CARD, 3, "agent", 30)]
    chegada, resposta = par_da_conversa(CARD, msgs)
    assert chegada == T0 - dois_dias * MIN and resposta == T0 + 30 * MIN  # 2 dias e meia hora: resposta lenta


def test_mensagem_de_mais_de_7_dias_e_outra_conversa():
    dez_dias = 10 * 24 * 60
    msgs = [
        _m(CELULAR, 1, "user", -dez_dias),
        _m(CELULAR, 2, "agent", -dez_dias + 5),
        _m(CARD, 3, "user", 0),
        _m(CARD, 4, "agent", 30),
    ]
    assert par_da_conversa(CARD, msgs) == (T0, T0 + 30 * MIN)


# ── o lote: só ids e horas ────────────────────────────────────────────────────────────────────────────────────
def test_lote_so_com_ids_e_horas():
    chave_de = {CARD: "1187654321", CELULAR: "1187654321", 300: "conv:300"}
    por_chave = {"1187654321": [CARD, CELULAR], "conv:300": [300]}
    msgs = {
        CARD: [_m(CARD, 1, "user", 0)],
        CELULAR: [_m(CELULAR, 2, "agent", 20)],
        300: [_m(300, 3, "agent", 0)],  # card sem fala do contato: não vai
    }
    itens = itens_dos_pares([(CARD, 7001), (300, 7002)], chave_de, por_chave, msgs)
    assert itens == [
        {
            "conversa_externa_id": str(CARD),
            "oportunidade_id": 7001,
            "chegou_em": "2026-11-10T12:00:00Z",
            "respondeu_em": "2026-11-10T12:20:00Z",
        }
    ]


def test_desligado_nao_consulta_nada(monkeypatch):
    monkeypatch.setattr(PR, "ligado", lambda: False)
    assert asyncio.run(PR.rodar_ciclo(None)) == {"ligado": False}
