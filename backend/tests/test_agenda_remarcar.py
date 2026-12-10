"""Remarcação pela IA (CCDA, pedido do Augusto, 10/12/2026) — ferramentas do Agent, sem rede.

A família pede para remarcar → `horarios_para_remarcar` (dois horários parecidos no dia seguinte)
→ ela aceita → `remarcar_visita`. Uma vez: o segundo reagendamento vai para o telefone. O ERP
(`/crm-agenda/{slug}/remarcacao` e `/remarcar`) é simulado aqui; quem decide a regra é ele.
"""

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest

from services import agenda_tools
from services.agenda_tools import (
    _make_agendar_handler,
    _make_remarcar_handler,
    build_remarcar_tool_schemas,
    build_tool_schemas,
    resumo_para_remarcar,
    texto_de_familia_com_visita,
)

TELEFONE_DO_CANAL = "5511988887777"

INFO_PODE = {
    "tem_visita": True,
    # O ERP devolve o id da visita atual — ele NÃO pode chegar ao modelo (ver o teste abaixo).
    "visita": {"agendamento_id": 991, "dia": "2026-12-15", "dia_br": "15/12", "hora": "09:00", "status": "CONFIRMADO", "passou": False},
    "reagendamentos": 0,
    "limite": 1,
    "pode_remarcar": True,
    "dia_base": "2026-12-16",
    "dia_base_sem_horario": False,
    "sugestoes": [
        {"dia": "2026-12-16", "dia_br": "16/12", "semana": "quarta-feira", "hora": "08:30", "inicio": "2026-12-16T08:30:00-03:00", "com": "Karol"},  # o ERP não manda mais; se mandar, não passa
        {"dia": "2026-12-16", "dia_br": "16/12", "semana": "quarta-feira", "hora": "09:30", "inicio": "2026-12-16T09:30:00-03:00"},
    ],
}
INFO_SEGUNDO = {
    "tem_visita": True,
    "visita": {"agendamento_id": 992, "dia": "2026-12-15", "dia_br": "15/12", "hora": "09:00", "status": "CONFIRMADO", "passou": False},
    "reagendamentos": 1,
    "limite": 1,
    "pode_remarcar": False,
    "motivo": "segundo_reagendamento",
}


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Resp:
    def __init__(self, status: int, data):
        self.status_code = status
        self._data = data
        self.text = json.dumps(data, ensure_ascii=False)
        self.content = self.text.encode()

    def json(self):
        return self._data


class _Cli:
    """httpx.AsyncClient falso: devolve a resposta programada para GET/POST e anota as chamadas."""

    chamadas: list = []
    respostas: dict = {}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, params=None, headers=None):
        _Cli.chamadas.append(("GET", url, params, headers))
        r = _Cli.respostas.get("GET")
        if isinstance(r, Exception):
            raise r
        return r

    async def post(self, url, json=None, headers=None):
        _Cli.chamadas.append(("POST", url, json, headers))
        r = _Cli.respostas.get("POST")
        if isinstance(r, Exception):
            raise r
        return r


@pytest.fixture
def erp(monkeypatch):
    _Cli.chamadas = []
    _Cli.respostas = {}
    monkeypatch.setattr(agenda_tools.httpx, "AsyncClient", _Cli)
    monkeypatch.setattr(
        agenda_tools,
        "get_settings",
        lambda: SimpleNamespace(tier_erp_integration_secret="segredo-teste", tier_erp_api_url="https://erp.teste"),
    )
    return _Cli


# ── o que o modelo lê de horarios_para_remarcar ──────────────────────────────


def test_sugestoes_viram_horarios_agendaveis_com_o_inicio_exato():
    saida = resumo_para_remarcar(INFO_PODE)
    dados = json.loads(saida)
    assert "AGENDÁVEIS" in dados["status"]  # liga o freio denies_slots do tier_engine
    assert [s["inicio"] for s in dados["sugestoes"]] == [
        "2026-12-16T08:30:00-03:00",
        "2026-12-16T09:30:00-03:00",
    ]
    assert all("com" not in s for s in dados["sugestoes"])  # consultora da família passa na frente do rodízio
    assert dados["visita_atual"] == {"dia_br": "15/12", "hora": "09:00", "semana": "terça-feira", "faltou": False}
    assert "remarcar_visita" in dados["instrucao"] and "NUNCA com agendar_visita" in dados["instrucao"]


def test_consulta_nunca_leva_agendamento_id_ao_modelo():
    """🚨 O freio do tier_engine lê «agendamento_id» como «um agendamento foi feito neste turno»:
    só CONSULTAR não pode fazer o motor achar que remarcou."""
    for info in (INFO_PODE, INFO_SEGUNDO, {"tem_visita": False}, None, {**INFO_PODE, "sugestoes": []}):
        assert "agendamento_id" not in resumo_para_remarcar(info)
        assert "agendamento_id" not in (texto_de_familia_com_visita(info) or "")


def test_segundo_reagendamento_manda_ligar_e_nao_oferece_horario():
    saida = resumo_para_remarcar(INFO_SEGUNDO)
    assert "SEGUNDO REAGENDAMENTO" in saida
    assert "segundo reagendamento, pedimos que faça a remarcação por telefone" in saida
    assert "AGENDÁVEIS" not in saida


def test_segundo_reagendamento_diz_para_quando_ficou():
    """Sem a data, a família que já remarcou sai da conversa sem saber qual visita vale."""
    assert "15/12 às 09:00" in resumo_para_remarcar(INFO_SEGUNDO)
    assert "15/12 às 09:00" in texto_de_familia_com_visita(INFO_SEGUNDO)
    faltou = {**INFO_SEGUNDO, "visita": {**INFO_SEGUNDO["visita"], "passou": True, "status": "NAO_VEIO"}}
    assert "15/12" not in resumo_para_remarcar(faltou)


def test_sem_visita_e_agendamento_novo():
    saida = resumo_para_remarcar({"tem_visita": False})
    assert "agendamento NOVO" in saida and "agendar_visita" in saida


def test_sem_visita_da_um_caminho_so():
    """🚨 10/12/2026 (conversa 3240): «ligue» e «agende uma nova» no mesmo texto deram quatro voltas com a mãe."""
    saida = resumo_para_remarcar({"tem_visita": False})
    assert "NUNCA ofereça os dois" in saida
    assert "NÃO chame esta ferramenta de novo" in saida
    assert "nunca remarcar_visita" in saida


def test_falha_do_erp_nao_manda_o_link_de_agendar():
    """Link de agendar para quem já tem visita = duas visitas no nome dela."""
    saida = resumo_para_remarcar(None)
    assert "secretaria" in saida
    assert "calendario/" not in saida


def test_sem_horario_nos_proximos_dias_nao_marca_agendaveis():
    saida = resumo_para_remarcar({**INFO_PODE, "sugestoes": []})
    assert "AGENDÁVEIS" not in saida
    assert "consultar_horarios_visita" in saida


def test_dia_seguinte_lotado_e_dito_a_familia():
    dados = json.loads(resumo_para_remarcar({**INFO_PODE, "dia_base_sem_horario": True}))
    assert "próximo dia com vaga" in dados["aviso"]


@pytest.mark.parametrize("motivo", ["sem_card", "card_fechado", "desfecho_pendente", "telefone_ambiguo"])
def test_visita_que_a_ia_nao_remarca_vai_para_o_telefone(motivo):
    saida = resumo_para_remarcar({**INFO_PODE, "pode_remarcar": False, "motivo": motivo})
    assert "secretaria" in saida and "AGENDÁVEIS" not in saida


def test_telefone_ambiguo_nao_mostra_visita_de_outra_familia():
    """O ERP não manda a visita quando o telefone serve a duas famílias — e o texto não a inventa."""
    saida = resumo_para_remarcar({"tem_visita": True, "pode_remarcar": False, "motivo": "telefone_ambiguo"})
    assert "secretaria" in saida and "às" not in saida


# ── trava do agendar_visita (família que JÁ tem visita) ─────────────────────


def test_familia_com_visita_nao_ganha_segunda_pelo_agendar():
    recusa = texto_de_familia_com_visita(INFO_PODE)
    assert recusa.startswith("[NÃO agendado")
    assert "15/12 às 09:00" in recusa
    assert "remarcar_visita" in recusa


def test_familia_que_faltou_tambem_vai_para_a_remarcacao():
    info = {**INFO_PODE, "visita": {**INFO_PODE["visita"], "passou": True, "status": "NAO_VEIO"}}
    assert "e ela faltou" in texto_de_familia_com_visita(info)


def test_trava_deixa_seguir_quando_nao_sabe_ou_nao_tem_visita():
    assert texto_de_familia_com_visita(None) is None
    assert texto_de_familia_com_visita({"tem_visita": False}) is None
    # Duas famílias no telefone (pode ser outra pedindo a 1ª visita) ou visita que já passou: o
    # agendamento de sempre continua valendo, como era antes.
    for motivo in ("desfecho_pendente", "telefone_ambiguo"):
        assert texto_de_familia_com_visita({**INFO_PODE, "pode_remarcar": False, "motivo": motivo}) is None
    passada = {**INFO_PODE["visita"], "passou": True}
    for motivo in ("sem_card", "card_fechado"):
        info = {**INFO_PODE, "visita": passada, "pode_remarcar": False, "motivo": motivo}
        assert texto_de_familia_com_visita(info) is None


@pytest.mark.parametrize("motivo", ["sem_card", "card_fechado"])
def test_visita_futura_que_a_ia_nao_muda_tambem_nao_ganha_outra(motivo):
    """Revisão de 10/12: card perdido com visita futura viva — agendar outra deixaria duas."""
    recusa = texto_de_familia_com_visita({**INFO_PODE, "pode_remarcar": False, "motivo": motivo})
    assert recusa.startswith("[NÃO agendado") and "secretaria" in recusa and "15/12 às 09:00" in recusa


def test_trava_no_segundo_reagendamento_manda_ligar():
    assert "SEGUNDO REAGENDAMENTO" in texto_de_familia_com_visita(INFO_SEGUNDO)


_CONFIG = {"labels": {"nome": "Nome"}, "assuntos": [], "perguntas_extras": [], "local": "Rua Orense, 531"}
_ARGS_AGENDAR = {"inicio": "2026-12-16T08:30:00-03:00", "nome": "Fulana de Tal", "empresa": "Aluno", "assunto": "x"}


def _agendar(checar: bool, turno: dict | None = None):
    schemas, extras = build_tool_schemas("ccda", _CONFIG)
    return _make_agendar_handler("ccda", _CONFIG, schemas[1], extras, TELEFONE_DO_CANAL, turno or {}, checar_remarcacao=checar)


def test_agendar_com_remarcacao_ligada_recusa_familia_com_visita_sem_postar(erp):
    erp.respostas = {"GET": _Resp(200, INFO_PODE), "POST": _Resp(201, {"id": 1})}
    saida = _rodar(_agendar(True)(dict(_ARGS_AGENDAR)))
    assert saida.startswith("[NÃO agendado")
    assert [c[0] for c in erp.chamadas] == ["GET"]
    assert erp.chamadas[0][3] == {"X-Tier-Integration-Secret": "segredo-teste"}


def test_agendar_segue_normal_quando_a_consulta_falha(erp):
    erp.respostas = {"GET": _Resp(503, {"detail": "fora"}), "POST": _Resp(201, {"id": 77})}
    saida = _rodar(_agendar(True)(dict(_ARGS_AGENDAR)))
    assert json.loads(saida)["agendamento_id"] == 77
    assert [c[0] for c in erp.chamadas] == ["GET", "POST"]


def test_agendar_depois_de_remarcar_no_mesmo_turno_nao_cria_outra(erp):
    """Revisão de 10/12: com o turno marcado pela remarcação, a trava era pulada e o POST saía."""
    turno = {"agendado": {"inicio": "2026-12-16T08:30:00-03:00", "quando": "16/12 às 08:30", "remarcada": True}}
    saida = _rodar(_agendar(True, turno)(dict(_ARGS_AGENDAR)))
    assert "JÁ REMARCOU" in saida and erp.chamadas == []


def test_queda_do_erp_no_agendar_nao_manda_link_para_quem_remarca(erp):
    erp.respostas = {"GET": _Resp(503, {}), "POST": RuntimeError("rede")}
    saida = _rodar(_agendar(True)(dict(_ARGS_AGENDAR)))
    assert "NÃO mande link" in saida


def test_agendar_sem_remarcacao_ligada_nao_consulta_nada(erp):
    """Agente sem a remarcação na lista (todos, menos o que ligar): comportamento de sempre."""
    erp.respostas = {"POST": _Resp(201, {"id": 5})}
    _rodar(_agendar(False)(dict(_ARGS_AGENDAR)))
    assert [c[0] for c in erp.chamadas] == ["POST"]


# ── remarcar_visita ──────────────────────────────────────────────────────────


def test_remarcar_usa_o_telefone_do_canal_e_o_segredo(erp):
    erp.respostas = {"POST": _Resp(200, {"sucesso": True, "id": 501, "agendamento_id": 501, "inicio": "2026-12-16T08:30:00-03:00"})}
    turno: dict = {}
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, turno)({"inicio": "2026-12-16T08:30:00-03:00"}))
    dados = json.loads(saida)
    assert dados["sucesso"] and dados["remarcada"] and dados["agendamento_id"] == 501
    assert dados["dia_br"] == "16/12" and dados["hora"] == "08:30" and dados["local"] == "Rua Orense, 531"
    metodo, url, corpo, headers = erp.chamadas[0]
    assert (metodo, url) == ("POST", "https://erp.teste/api/crm-agenda/ccda/remarcar")
    assert corpo == {"telefone": TELEFONE_DO_CANAL, "inicio": "2026-12-16T08:30:00-03:00"}
    assert headers == {"X-Tier-Integration-Secret": "segredo-teste"}
    assert turno["agendado"]["quando"] == "16/12 às 08:30"


def test_segunda_chamada_no_mesmo_turno_nao_vira_segundo_reagendamento(erp):
    """🚨 Remarcar de novo na mesma resposta contaria como SEGUNDA remarcação no ERP e mandaria a
    família ligar à toa: o turno já sabe que remarcou."""
    turno = {"agendado": {"inicio": "2026-12-16T08:30:00-03:00", "quando": "16/12 às 08:30"}}
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, turno)({"inicio": "2026-12-16T09:30:00-03:00"}))
    assert "JÁ REMARCOU" in saida and "16/12 às 08:30" in saida
    assert erp.chamadas == []


@pytest.mark.parametrize(
    "status, codigo, trecho",
    [
        (409, "segundo_reagendamento", "SEGUNDO REAGENDAMENTO"),
        (409, "horario_indisponivel", "acabou de ser tomado"),
        (404, "sem_visita", "agendamento NOVO"),
        (409, "sem_card", "secretaria"),
        (409, "card_fechado", "secretaria"),
        (409, "desfecho_pendente", "secretaria"),
        (409, "telefone_ambiguo", "secretaria"),
        (409, "em_andamento", "Chame horarios_para_remarcar de novo"),
        (409, "", "Chame horarios_para_remarcar de novo"),  # corrida perdida no miolo: tentar de novo
        (500, "", "não consegui acessar a agenda"),
    ],
)
def test_recusas_do_erp_viram_instrucao_certa(erp, status, codigo, trecho):
    detalhe = {"codigo": codigo, "mensagem": "x"} if codigo else "erro"
    erp.respostas = {"POST": _Resp(status, {"detail": detalhe})}
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, {})({"inicio": "2026-12-16T08:30:00-03:00"}))
    assert trecho in saida
    assert "agendamento_id" not in saida


def test_mesmo_horario_da_visita_atual_nao_diz_remarcada(erp):
    erp.respostas = {"POST": _Resp(200, {"sucesso": True, "ja_era_seu": True, "agendamento_id": 7,
                                         "inicio": "2026-12-15T09:00:00-03:00"})}
    saida = json.loads(_rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, {})(
        {"inicio": "2026-12-15T09:00:00-03:00"})))
    assert "JÁ ESTÁ marcada" in saida["mensagem"] and "remarcada" not in saida


def test_tempo_esgotado_depois_de_remarcar_confere_antes_de_dizer_que_falhou(erp):
    """Revisão de 10/12: o ERP remarcou, a resposta não chegou — a família não pode ouvir «não consegui»."""
    depois = {**INFO_SEGUNDO, "visita": {**INFO_SEGUNDO["visita"], "dia": "2026-12-16", "hora": "08:30",
                                          "agendamento_id": 555}}
    erp.respostas = {"POST": RuntimeError("timeout"), "GET": _Resp(200, depois)}
    turno: dict = {}
    saida = json.loads(_rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, turno)(
        {"inicio": "2026-12-16T08:30:00-03:00"})))
    assert saida["remarcada"] and saida["agendamento_id"] == 555
    assert turno["agendado"]["remarcada"]


def test_tempo_esgotado_sem_remarcar_manda_ligar(erp):
    erp.respostas = {"POST": RuntimeError("timeout"), "GET": _Resp(200, INFO_PODE)}
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, {})({"inicio": "2026-12-16T08:30:00-03:00"}))
    assert "não consegui acessar a agenda" in saida


def test_remarcar_sem_segredo_nao_chama_o_erp(monkeypatch, erp):
    monkeypatch.setattr(
        agenda_tools, "get_settings", lambda: SimpleNamespace(tier_erp_integration_secret="", tier_erp_api_url="x")
    )
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, {})({"inicio": "2026-12-16T08:30:00-03:00"}))
    assert "secretaria" in saida and erp.chamadas == []


def test_remarcar_com_inicio_invalido_pede_de_novo(erp):
    saida = _rodar(_make_remarcar_handler("ccda", _CONFIG, TELEFONE_DO_CANAL, {})({"inicio": "amanhã às 9"}))
    assert "horário inválido" in saida and erp.chamadas == []


# ── só para quem pediu (opt-in pela lista do agente) ─────────────────────────


@pytest.mark.parametrize(
    "lista, tem_remarcar",
    [
        (None, False),  # sem lista = as ferramentas de sempre, NUNCA a remarcação
        ({"consultar_horarios_visita", "agendar_visita"}, False),
        ({"consultar_horarios_visita", "agendar_visita", "horarios_para_remarcar", "remarcar_visita"}, True),
        # Revisão de 10/12: só uma das duas = nenhuma (as instruções mandariam chamar a que falta)
        ({"consultar_horarios_visita", "agendar_visita", "remarcar_visita"}, False),
    ],
)
def test_remarcacao_so_existe_para_agente_que_a_lista(monkeypatch, lista, tem_remarcar):
    async def _slug(db, agent_id):
        return "ccda"

    async def _cfg(slug):
        return _CONFIG

    async def _perm(db, agent_id):
        return lista

    monkeypatch.setattr(agenda_tools, "get_agenda_slug", _slug)
    monkeypatch.setattr(agenda_tools, "_get_config", _cfg)
    monkeypatch.setattr(agenda_tools, "get_agenda_tools_permitidas", _perm)
    s, h = _rodar(agenda_tools.discover_agenda_tools(None, 26, TELEFONE_DO_CANAL))
    nomes_schema = {x["function"]["name"] for x in s}
    for nome in ("horarios_para_remarcar", "remarcar_visita"):
        assert (nome in h) is tem_remarcar
        assert (nome in nomes_schema) is tem_remarcar
    assert len(s) == len(h)


def test_schemas_da_remarcacao_nao_pedem_telefone():
    """A família é o canal: um campo de telefone deixaria o modelo remarcar a visita de outra pessoa."""
    for sc in build_remarcar_tool_schemas():
        assert "telefone" not in sc["function"]["parameters"]["properties"]


def test_freio_de_confirmacao_aponta_remarcar_visita_quando_ligada():
    from services import tier_engine

    src = inspect.getsource(tier_engine)
    assert 'if "remarcar_visita" in remote_handlers:' in src
    assert "NUNCA agendar_visita" in src
