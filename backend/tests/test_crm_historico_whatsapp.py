"""Mensagens automáticas do WhatsApp oficial → histórico do card (12/11/2026)."""

from services.crm_historico_whatsapp import eventos_pendentes, novo_levado, origem_da_mensagem


def test_primeira_vez_leva_o_envio_e_o_status_atual():
    assert eventos_pendentes(ordem_atual=0, levado=-1) == ["enviada"]
    assert eventos_pendentes(ordem_atual=1, levado=-1) == ["enviada"]
    assert eventos_pendentes(ordem_atual=2, levado=-1) == ["enviada", "entregue"]
    # lida pula «entregue»: quem leu recebeu
    assert eventos_pendentes(ordem_atual=3, levado=-1) == ["enviada", "lida"]
    assert eventos_pendentes(ordem_atual=9, levado=-1) == ["enviada", "falhou"]


def test_depois_so_o_que_avancou():
    assert eventos_pendentes(ordem_atual=2, levado=0) == ["entregue"]
    assert eventos_pendentes(ordem_atual=3, levado=2) == ["lida"]
    assert eventos_pendentes(ordem_atual=3, levado=3) == []
    assert eventos_pendentes(ordem_atual=1, levado=0) == []


def test_marca_de_ate_onde_foi():
    assert novo_levado(0, -1) == 0
    assert novo_levado(1, -1) == 0
    assert novo_levado(3, 0) == 3
    assert novo_levado(2, 3) == 3  # nunca volta


def test_origem():
    assert origem_da_mensagem("Disparo · visita_perdida_reagendar", "No-show 11/11 — reagendar visita") == "Disparo «No-show 11/11 — reagendar visita»"
    assert origem_da_mensagem("Modelo · retomada_de_solicitacao", None) == "Modelo «retomada_de_solicitacao»"
    assert origem_da_mensagem("Callback · tour", None) == "Retorno programado (callback)"
    assert origem_da_mensagem(None, None) == "Mensagem automática"


def test_nome_do_modelo_vai_no_evento():
    """16/11/2026 (CCDA): o CRM move o card pelo modelo entregue — o evento precisa dizer qual."""
    from services.crm_historico_whatsapp import nome_do_modelo

    assert nome_do_modelo(None, "ccda_3a_tentativa_de_contato") == "ccda_3a_tentativa_de_contato"
    assert nome_do_modelo("Disparo · ccda_2a_tentativa_de_contato_filho", None) == "ccda_2a_tentativa_de_contato_filho"
    assert nome_do_modelo("Modelo · visita_perdida_reagendar", None) == "visita_perdida_reagendar"
    assert nome_do_modelo("Callback · passo-3", None) is None
    assert nome_do_modelo(None, None) is None


# ── revisão 30/11: a leitura fecha a transação ANTES de falar com o ERP ────────────────────────────────────────
def test_nenhuma_transacao_aberta_enquanto_espera_o_erp(monkeypatch):
    import asyncio
    from datetime import datetime

    from services import crm_historico_whatsapp as CH
    from services import erp_crm_client

    class Sessao:
        aberta = False

        async def execute(self, *_a, **_k):
            self.aberta = True

        async def rollback(self):
            self.aberta = False

        async def commit(self):
            self.aberta = False

    db = Sessao()
    item = {
        "id": 1,
        "wamid": "w1",
        "ordem": 2,
        "levado": -1,
        "tenant_id": 17,
        "telefone": "5511987654321",
        "origem": "Disparo",
        "texto": "x",
        "enviada_em": datetime(2026, 11, 10, 12),
        "status_em": None,
        "erro_codigo": None,
        "erro": None,
        "modelo": None,
    }

    async def pendentes(sessao):
        await sessao.execute()
        return [item]

    async def nada(sessao):
        await sessao.execute()
        return []

    vistos = []

    async def enviar(**_k):
        vistos.append(db.aberta)
        return {"gravados": 1}

    monkeypatch.setattr(CH, "_modelos_pendentes", pendentes)
    monkeypatch.setattr(CH, "_callbacks_pendentes", nada)
    monkeypatch.setattr(erp_crm_client, "integracao_ativa", lambda: True)
    monkeypatch.setattr(erp_crm_client, "enviar_historico_whatsapp", enviar)
    assert asyncio.run(CH.rodar_ciclo(db)) == {"levados": 1}
    assert vistos == [False]
