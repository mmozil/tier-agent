"""1ª resposta humana ao lead → CRM (30/11/2026, M7, regra 18.3): quem conta como pessoa e a ordem chegada → resposta."""

import asyncio
from datetime import datetime, timedelta

from services import crm_primeira_resposta as PR
from services import erp_crm_client
from services.crm_primeira_resposta import (
    Leitura,
    Msg,
    chave_contato,
    datas_dos_cards,
    e_resposta_humana,
    itens_dos_pares,
    par_da_conversa,
)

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
    criados = {7001: T0 - 60 * MIN, 7002: T0}
    itens = itens_dos_pares(Leitura([(CARD, 7001), (300, 7002)], chave_de, por_chave, msgs), criados)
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


# ── defeito 1 (revisão, 30/11): o contato que VOLTA e vira card novo não herda as horas do lead antigo ──────────
def test_lead_que_volta_pela_mesma_conversa_e_medido_pelo_card_novo():
    setembro = -60 * 24 * 60  # o lead antigo: escreveu e foi atendido em setembro, na MESMA conversa
    msgs = [
        _m(CARD, 1, "user", setembro),
        _m(CARD, 2, "agent", setembro + 10),
        _m(CARD, 3, "user", 0),  # volta em novembro e vira card novo
        _m(CARD, 4, "assistant", 1),
        _m(CELULAR, 5, "agent", 300),
    ]
    # sem janela (o comportamento antigo): as horas do lead de setembro
    assert par_da_conversa(CARD, msgs) == (T0 + setembro * MIN, T0 + (setembro + 10) * MIN)
    # com a janela do card novo (criado em novembro): chegada e resposta de novembro
    criado = T0 + 5 * MIN
    leitura = Leitura(
        [(CARD, 9001)], {CARD: "k", CELULAR: "k"}, {"k": [CARD, CELULAR]}, {CARD: msgs[:4], CELULAR: msgs[4:]}
    )
    assert itens_dos_pares(leitura, {9001: criado}) == [
        {
            "conversa_externa_id": str(CARD),
            "oportunidade_id": 9001,
            "chegou_em": "2026-11-10T12:00:00Z",
            "respondeu_em": "2026-11-10T17:00:00Z",
        }
    ]


def test_card_sem_mensagem_do_contato_na_janela_nao_vai():
    # o contato só escreveu em setembro; o card foi criado em novembro (à mão) e ninguém do contato escreveu depois
    msgs = [_m(CARD, 1, "user", -60 * 24 * 60), _m(CARD, 2, "agent", 30)]
    leitura = Leitura([(CARD, 9002)], {CARD: "k"}, {"k": [CARD]}, {CARD: msgs})
    assert itens_dos_pares(leitura, {9002: T0}) == []


def test_janela_do_card_aceita_a_mensagem_de_ate_7_dias_antes_da_criacao():
    seis_dias = 6 * 24 * 60
    msgs = [_m(CARD, 1, "user", -seis_dias), _m(CARD, 2, "agent", -seis_dias + 45)]
    leitura = Leitura([(CARD, 9003)], {CARD: "k"}, {"k": [CARD]}, {CARD: msgs})
    (item,) = itens_dos_pares(leitura, {9003: T0})  # card criado 6 dias depois da 1ª mensagem
    assert item["chegou_em"] == "2026-11-04T12:00:00Z" and item["respondeu_em"] == "2026-11-04T12:45:00Z"


def test_card_sem_data_de_criacao_nao_vai():
    leitura = Leitura([(CARD, 9004)], {CARD: "k"}, {"k": [CARD]}, {CARD: [_m(CARD, 1, "user", 0)]})
    assert itens_dos_pares(leitura, {}) == []  # apagado no CRM ou de outra conta: sem janela, sem par


def test_datas_dos_cards_vem_em_utc_sem_fuso():
    assert datas_dos_cards({"9001": "2026-11-10T12:00:00Z", "9002": "2026-11-10T09:00:00-03:00", "x": "?"}) == {
        9001: T0,
        9002: T0,
    }


# ── defeito 2 (revisão, 30/11): nenhuma transação aberta enquanto se espera o CRM ─────────────────────────────
class _Resultado:
    def scalar(self):
        return 500


class _Sessao:
    """Sessão falsa: qualquer consulta abre a transação; rollback/commit fecham."""

    def __init__(self):
        self.aberta = False
        self.marcas = []

    async def execute(self, *_a, **_k):
        self.aberta = True
        return _Resultado()

    async def rollback(self):
        self.aberta = False

    async def commit(self):
        self.aberta = False


def _rodada(monkeypatch, *, criacao, envio):
    db = _Sessao()
    leitura = Leitura(
        [(CARD, 7001)], {CARD: "k"}, {"k": [CARD]}, {CARD: [_m(CARD, 1, "user", 0), _m(CARD, 2, "agent", 30)]}
    )

    async def tenants(sessao):
        await sessao.execute()
        return [17, 18]

    async def cursor(sessao, tenant_id):
        await sessao.execute()
        return None

    async def ler(sessao, tenant_id, **_k):
        await sessao.execute()
        return leitura

    async def gravar(sessao, tenant_id, ate_id):
        await sessao.execute()
        sessao.marcas.append(tenant_id)
        await sessao.commit()

    monkeypatch.setattr(PR, "ligado", lambda: True)
    monkeypatch.setattr(PR, "_tenants_com_card", tenants)
    monkeypatch.setattr(PR, "_ler_cursor", cursor)
    monkeypatch.setattr(PR, "ler_contatos", ler)
    monkeypatch.setattr(PR, "_gravar_cursor", gravar)
    monkeypatch.setattr(erp_crm_client, "integracao_ativa", lambda: True)
    monkeypatch.setattr(erp_crm_client, "criacao_dos_cards", lambda **k: criacao(db, **k))
    monkeypatch.setattr(erp_crm_client, "enviar_primeira_resposta", lambda **k: envio(db, **k))
    return db, asyncio.run(PR.rodar_ciclo(db))


def test_nenhuma_chamada_ao_crm_com_transacao_aberta(monkeypatch):
    chamadas = []

    async def criacao(db, *, agent_tenant_id, oportunidade_ids):
        chamadas.append(("criacao", agent_tenant_id, db.aberta))
        return {"criados": {"7001": "2026-11-10T11:00:00Z"}}

    async def envio(db, *, agent_tenant_id, itens):
        chamadas.append(("envio", agent_tenant_id, db.aberta))
        return {"gravados": len(itens)}

    db, r = _rodada(monkeypatch, criacao=criacao, envio=envio)
    assert [c[:2] for c in chamadas] == [("criacao", 17), ("envio", 17), ("criacao", 18), ("envio", 18)]
    assert not any(aberta for *_, aberta in chamadas)  # toda chamada ao CRM com a transação FECHADA
    assert db.marcas == [17, 18] and r == {"ligado": True, "tenants": 2, "itens": 2, "falhas": 0}


def test_crm_sem_a_rota_da_criacao_nao_manda_nada_e_nao_anda_a_marca(monkeypatch):
    enviados = []

    async def criacao(db, *, agent_tenant_id, oportunidade_ids):
        if agent_tenant_id == 17:
            raise erp_crm_client.ErpCrmError("CRM sem a rota da criação dos cards (404 Not Found)")
        return {"criados": {"7001": "2026-11-10T11:00:00Z"}}

    async def envio(db, *, agent_tenant_id, itens):
        enviados.append(agent_tenant_id)
        return {"gravados": len(itens)}

    db, r = _rodada(monkeypatch, criacao=criacao, envio=envio)
    assert enviados == [18] and db.marcas == [18]  # o 17 não manda sem a janela e tenta de novo; o 18 segue
    assert r["falhas"] == 1 and r["tenants"] == 1
