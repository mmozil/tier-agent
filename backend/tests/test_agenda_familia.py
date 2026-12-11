"""A IA consulta o CRM antes de perguntar (CCDA, 11/12/2026) — `services/agenda_familia.py`.

Caso real (conversa 3454): a mãe faltou, quis remarcar e a IA pediu sete dados, quatro deles já
no card. E as três respostas novas se perderam.
"""

import asyncio
import inspect
import json
from types import SimpleNamespace

import pytest

from services import agenda_familia as af
from services import agenda_tools

TEL = "5511988887777"
NASC = "Data de nascimento do aluno (dd/mm/aaaa)"
CONFIG = {
    "titulo": "Visita",
    "labels": {"nome": "Nome completo do responsável", "empresa": "Nome completo do aluno"},
    "assuntos": [{"nome": "7º Ano - Ensino Fundamental II"}, {"nome": "1ª Série - Ensino Médio"}],
    "perguntas_extras": [
        {"label": NASC, "obrigatoria": True},
        {"label": "E-mail do aluno", "obrigatoria": False},
        {"label": "Onde estuda atualmente?", "obrigatoria": True},
        {"label": "Como conheceu o Colégio?", "obrigatoria": True},
        {"label": "Por que deseja mudar de Escola?", "obrigatoria": True},
    ],
    "local": "Rua X",
}
SCHEMAS, EXTRAS = agenda_tools.build_tool_schemas("ccda", CONFIG)
AGENDAR = SCHEMAS[1]
P_NASC = next(p for p, r in EXTRAS.items() if r == NASC)
P_ESCOLA = next(p for p, r in EXTRAS.items() if "estuda" in r)
P_CONHECEU = next(p for p, r in EXTRAS.items() if "conheceu" in r)
P_MOTIVO = next(p for p, r in EXTRAS.items() if "mudar" in r)

CADASTRO_29020 = {
    "nome": "Juliana Teste da Silva",
    "empresa": "Pedro Teste da Silva",
    "assunto": "7º Ano - Ensino Fundamental II",
    "respostas": [{"label": "Por que deseja mudar de Escola?", "resposta": "qualidade de ensino"}],
}
VISITA = {"agendamento_id": 1113, "dia": "2026-11-13", "dia_br": "13/11", "hora": "09:30"}
FALTOU = {"tem_visita": True, "pode_remarcar": True, "visita": {**VISITA, "status": "NAO_VEIO", "passou": True}}
FUTURA = {"tem_visita": True, "pode_remarcar": True, "visita": {**VISITA, "status": "CONFIRMADO", "passou": False}}
SEGUNDA = {"tem_visita": True, "pode_remarcar": False, "motivo": "segundo_reagendamento", "visita": FUTURA["visita"]}
PERSONA_PEDE_TUDO = (
    "Perfeito Juliana! Para confirmar o agendamento, por favor, poderia informar: nome completo do responsável, "
    "nome completo do aluno, data de nascimento, onde estuda, como conheceu o colégio e por que deseja mudar?"
)


def _sit(info):
    return af.montar_situacao(info, CONFIG, AGENDAR, EXTRAS)


# ── o bloco que a IA lê ──────────────────────────────────────────────────────


def test_quem_faltou_vai_direto_ao_horario():
    s = _sit({**FALTOU, "cadastro": CADASTRO_29020})
    assert s["sem_dados"] is True
    assert "13/11 às 09:30" in s["texto"] and "NÃO peça dado nenhum" in s["texto"]
    assert "remarcar_visita" in s["texto"] and "Não puxe o assunto da falta" in s["texto"]
    # Para remarcar não há cadastro a completar: agendar_visita nem é chamada.
    assert s["conhecidos"] == {}


def test_visita_futura_a_ia_sabe_o_dia_e_a_hora():
    s = _sit(FUTURA)
    assert "JÁ TEM visita marcada para 13/11 às 09:30" in s["texto"] and s["sem_dados"] is True


def test_quem_tem_visita_por_acontecer_nao_recebe_o_link():
    """O link marca uma visita NOVA e não desmarca a que existe: ficariam duas."""
    for info in (FUTURA, SEGUNDA):
        assert "NÃO mande o link de agendamento" in _sit(info)["texto"]
    assert "link" not in _sit(FALTOU)["texto"]  # quem faltou não tem visita viva


def test_agendamento_recusado_por_falta_de_dado_nao_manda_insistir(erp):
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False})
    erp.rotas["remarcacao"] = _Resp(200, {"tem_visita": False})
    _, h = _descobrir({})
    r = _rodar(h["agendar_visita"]({"inicio": "2026-12-15T14:00:00-03:00"}))
    assert "não insista" in r and r.endswith("]")


def test_segunda_remarcacao_vai_direto_para_a_secretaria_sem_pergunta():
    s = _sit(SEGUNDA)
    assert s["sem_dados"] is True
    assert "SEGUNDO reagendamento" in s["texto"] and "NÃO ofereça horários" in s["texto"]


def test_visita_que_a_ia_nao_pode_mudar():
    s = _sit({"tem_visita": True, "pode_remarcar": False, "motivo": "card_fechado", "visita": FUTURA["visita"]})
    assert "ligar na secretaria" in s["texto"] and s["sem_dados"] is True


@pytest.mark.parametrize(
    "info",
    [
        None,
        {},
        {"tem_visita": False},
        {"tem_visita": False, "cadastro": {}},
        {"tem_visita": True, "pode_remarcar": False, "motivo": "telefone_ambiguo"},
        {"tem_visita": True, "pode_remarcar": False, "motivo": "desfecho_pendente", "visita": FALTOU["visita"]},
        {"tem_visita": True, "pode_remarcar": False, "motivo": "card_fechado", "visita": FALTOU["visita"]},
    ],
)
def test_sem_certeza_a_ia_segue_como_sempre(info):
    s = _sit(info)
    assert s["texto"] == "" and s["sem_dados"] is False and s["conhecidos"] == {}


def test_familia_nova_so_responde_o_que_falta():
    s = _sit({"tem_visita": False, "cadastro": CADASTRO_29020})
    assert s["faltam"] == ["data de nascimento do aluno", "onde estuda atualmente", "como conheceu o Colégio"]
    assert "JÁ TEMOS no cadastro" in s["texto"] and "OUTRO filho" in s["texto"]
    assert "data de nascimento do aluno, onde estuda atualmente e como conheceu o Colégio" in s["texto"]


def test_quando_nao_falta_nada_marca_na_hora():
    cad = {**CADASTRO_29020, "respostas": [{"label": r, "resposta": "algo"} for r in EXTRAS.values()]}
    s = _sit({"tem_visita": False, "cadastro": cad})
    assert s["faltam"] == [] and "Não falta nada" in s["texto"]


def test_o_prompt_leva_o_primeiro_nome_do_aluno_e_mais_nada_da_familia():
    cad = {**CADASTRO_29020, "respostas": [{"label": NASC, "resposta": "09/05/2014"}, {"label": "Onde estuda atualmente?", "resposta": "Escola Secreta"}]}
    texto = _sit({"tem_visita": False, "cadastro": cad})["texto"]
    assert "(Pedro)" in texto
    for segredo in ("Juliana", "Silva", "09/05/2014", "Escola Secreta"):
        assert segredo not in texto


def test_serie_fora_da_lista_da_agenda_nao_conta():
    s = _sit({"tem_visita": False, "cadastro": {"nome": "Ana Lima", "assunto": "Série que não existe"}})
    assert "assunto" not in s["conhecidos"] and "série" in s["faltam"]


# ── o cadastro completa o agendamento, no servidor ───────────────────────────

CONHECIDOS = af.conhecidos_do_cadastro(CADASTRO_29020, AGENDAR, EXTRAS)


def test_o_que_a_familia_disse_ganha_do_cadastro():
    args = af.completar_com_cadastro({"empresa": "Pedro Teste da Silva Lima", P_NASC: "09/05/2014"}, CONHECIDOS)
    assert args["empresa"] == "Pedro Teste da Silva Lima"
    assert args["nome"] == "Juliana Teste da Silva" and args["assunto"] == "7º Ano - Ensino Fundamental II"
    assert args[P_MOTIVO] == "qualidade de ensino"


@pytest.mark.parametrize("desculpa", ["", None, "já informado", "não informado", "Já temos no cadastro", "conforme cadastro", "-", "N/A", "{NOME_1}"])
def test_desculpa_do_modelo_no_campo_nao_vale(desculpa):
    assert af.completar_com_cadastro({"nome": desculpa}, CONHECIDOS)["nome"] == "Juliana Teste da Silva"


@pytest.mark.parametrize(
    "desculpa",
    ["Não informado.", "não foi informado", "já informado pelo cliente", "não consta no cadastro", "Já está no cadastro", "no cadastro"],
)
def test_desculpa_escrita_de_outro_jeito(desculpa):
    assert af.sem_valor(desculpa) is True


@pytest.mark.parametrize(
    "resposta",
    [
        "Já tem irmão na escola", "Não gostamos da escola atual", "Nathalia Cadastro de Souza",
        "Já temos um filho estudando aí", "Não tem escola ainda", "Não sei se ele se adapta na atual",
        "Cadastrei no site e me ligaram", "Do Instagram", "No Google",
    ],
)
def test_resposta_de_verdade_nao_e_desculpa(resposta):
    assert af.sem_valor(resposta) is False


@pytest.mark.parametrize("dito", ["Pedro", "pedro silva", "PEDRO TESTE"])
def test_pedaco_do_nome_nao_ganha_do_nome_inteiro(dito):
    args = af.completar_com_cadastro({"empresa": dito, "nome": "Juliana"}, CONHECIDOS)
    assert args["empresa"] == "Pedro Teste da Silva" and args["nome"] == "Juliana Teste da Silva"


def test_outro_responsavel_que_fala_ganha_do_cadastro():
    assert af.completar_com_cadastro({"nome": "Marcos Silva"}, CONHECIDOS)["nome"] == "Marcos Silva"


def test_outro_filho_nao_herda_o_cadastro_deste():
    args = af.completar_com_cadastro({"empresa": "Ana Teste"}, CONHECIDOS)
    assert args.get("assunto") is None and args.get(P_MOTIVO) is None
    assert args["nome"] == "Juliana Teste da Silva"  # o responsável é o mesmo
    # irmãs com o mesmo primeiro nome
    marias = {**CONHECIDOS, "empresa": "Maria Clara Souza"}
    assert P_MOTIVO not in af.completar_com_cadastro({"empresa": "Maria Eduarda Souza"}, marias)
    assert P_MOTIVO in af.completar_com_cadastro({"empresa": "Maria Clara"}, marias)
    # sem o nome, a série diferente também denuncia
    assert "empresa" not in af.completar_com_cadastro({"assunto": "1ª Série - Ensino Médio"}, CONHECIDOS)


def test_schema_nao_exige_o_que_ja_temos_e_o_original_fica_intacto():
    novo = af.agendar_com_cadastro(AGENDAR, CONHECIDOS)
    # De quem é a visita o modelo sempre diz: com dois filhos, completar sozinho marcaria o errado.
    assert novo["function"]["parameters"]["required"] == ["inicio", "empresa", P_NASC, P_ESCOLA, P_CONHECEU]
    assert "«Pedro»" in novo["function"]["parameters"]["properties"]["empresa"]["description"]
    assert "JÁ TEMOS" in novo["function"]["parameters"]["properties"]["nome"]["description"]
    assert "nome" in AGENDAR["function"]["parameters"]["required"]
    assert "JÁ TEMOS" not in AGENDAR["function"]["parameters"]["properties"]["nome"]["description"]


# ── o freio ──────────────────────────────────────────────────────────────────


def test_freio_pega_a_mensagem_de_pedir_tudo_para_quem_ja_tem_visita():
    for info in (FALTOU, FUTURA, SEGUNDA):
        assert af.pediu_o_que_ja_temos(PERSONA_PEDE_TUDO, _sit(info), EXTRAS) is True


def test_freio_pega_o_pedido_de_dado_que_o_cadastro_tem():
    s = _sit({"tem_visita": False, "cadastro": CADASTRO_29020})
    assert af.pediu_o_que_ja_temos(PERSONA_PEDE_TUDO, s, EXTRAS) is True
    assert "data de nascimento do aluno" in af.mensagem_do_freio(s) and "que não Pedro" in af.mensagem_do_freio(s)
    # O freio não manda chamar ferramenta: se a família fala do irmão, remarcar moveria a visita errada.
    for info in (FALTOU, FUTURA, {"tem_visita": False, "cadastro": CADASTRO_29020}):
        assert "remarcar_visita" not in af.mensagem_do_freio(_sit(info)) and "agendar_visita" not in af.mensagem_do_freio(_sit(info))
        assert "OUTRO filho" in af.mensagem_do_freio(_sit(info))


@pytest.mark.parametrize(
    "texto",
    [
        # só o que falta
        "Perfeito Juliana! Para confirmar o agendamento, por favor, poderia informar: data de nascimento do aluno, onde estuda atualmente e como conheceu o Colégio?",
        # conferir a série não é cadastro
        "Qual a data de nascimento dele? Assim vejo a série certinha.",
        "Poderia me informar a data de nascimento dele? Assim vejo a série.",
        "Claro! Para remarcar, tenho o dia 16/12 às 08:00 ou às 09:30. Qual fica melhor pra vc?",
        "Confirmado Juliana, sua visita está agendada para 📅 15/12 às 14:00.",
        "",
    ],
)
def test_freio_nao_dispara_a_toa(texto):
    s = _sit({"tem_visita": False, "cadastro": CADASTRO_29020})
    assert af.pediu_o_que_ja_temos(texto, s, EXTRAS) is False


@pytest.mark.parametrize(
    "texto",
    [
        "Só preciso de alguns dados: nome completo do aluno, data de nascimento e onde estuda.",
        "Para seguir com o agendamento, preciso da data de nascimento do aluno.",
        "Pode me passar o seu nome completo, por favor?",
        "Que ótimo! Como conheceu o colégio e por que deseja mudar de escola?",
    ],
)
def test_freio_pega_os_outros_jeitos_de_pedir(texto):
    assert af.pediu_o_que_ja_temos(texto, _sit(FALTOU), EXTRAS) is True


@pytest.mark.parametrize(
    "fala",
    [
        "quero marcar pra minha outra filha", "é pro irmão dele", "tenho dois filhos", "é para o caçula",
        "tenho 2 filhos", "é a mais velha", "minha sobrinha", "meu enteado", "é pra minha filha Ana, vai pro 1º médio",
        "quero agendar pra minha filha Ana também",
    ],
)
def test_freio_nao_dispara_quando_a_familia_fala_de_outro_filho(fala):
    s = _sit({"tem_visita": False, "cadastro": CADASTRO_29020})
    assert af.pediu_o_que_ja_temos(PERSONA_PEDE_TUDO, s, EXTRAS, fala) is False


def test_quem_ja_tem_visita_e_quer_outra_para_o_irmao_liga_na_secretaria():
    for info in (FALTOU, FUTURA):
        assert "OUTRA visita, para OUTRO filho" in _sit(info)["texto"]


@pytest.mark.parametrize(
    "texto",
    [
        "Qual a data de nascimento dele? Assim vejo a série certinha.",
        "Poderia me informar a data de nascimento dele? Assim vejo a série.",
        "Para remarcar, tenho o dia 16/12 às 08:00. Pode ser?",
        "Pronto! Sua visita está confirmada. Aluno: nome completo e data de nascimento já estão no cadastro.",
        "Para a matrícula você precisa trazer: RG, CPF, certidão de nascimento e histórico da escola atual. Posso ajudar em algo mais?",
        "Para eu confirmar a série, qual a data de nascimento dele?",
        "Na chegada, informe seu nome completo na portaria, por favor.",
    ],
)
def test_freio_nao_dispara_a_toa_para_quem_tem_visita(texto):
    assert af.pediu_o_que_ja_temos(texto, _sit(FALTOU), EXTRAS) is False


def test_freio_nao_dispara_para_familia_sem_cadastro():
    assert af.pediu_o_que_ja_temos(PERSONA_PEDE_TUDO, _sit({"tem_visita": False}), EXTRAS) is False


def test_nome_do_aluno_que_falta_nao_e_confundido_com_o_do_responsavel():
    s = _sit({"tem_visita": False, "cadastro": {"nome": "Juliana Teste"}})
    assert af.pediu_o_que_ja_temos("Para confirmar o agendamento, poderia informar o nome completo do aluno e a série?", s, EXTRAS) is False
    assert af.pediu_o_que_ja_temos("Para confirmar o agendamento, poderia informar o nome completo dele?", s, EXTRAS) is False


# ── ligado no turno ──────────────────────────────────────────────────────────


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._d = status, data
        self.text = json.dumps(data, ensure_ascii=False)
        self.content = self.text.encode()

    def json(self):
        return self._d


@pytest.fixture
def erp(monkeypatch):
    """ERP falso: `rotas` = {final da url: resposta}; `posts` = o que a IA mandou gravar."""
    est = SimpleNamespace(rotas={}, posts=[], gets=[], timeouts=[])

    class _Cli:
        def __init__(self, *a, timeout=None, **k):
            est.timeouts.append(timeout)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, params=None, headers=None):
            est.gets.append((url.rsplit("/", 1)[-1], params, headers))
            r = est.rotas.get(url.rsplit("/", 1)[-1], _Resp(404, {}))
            if isinstance(r, Exception):
                raise r
            return r

        async def post(self, url, json=None, headers=None):
            est.posts.append((url.rsplit("/", 1)[-1], json))
            return est.rotas.get("POST " + url.rsplit("/", 1)[-1], _Resp(200, {"id": 1516, "inicio": json["inicio"]}))

    monkeypatch.setattr(agenda_tools.httpx, "AsyncClient", _Cli)
    monkeypatch.setattr(
        agenda_tools, "get_settings",
        lambda: SimpleNamespace(tier_erp_integration_secret="segredo", tier_erp_api_url="https://erp.teste"),
    )

    async def _slug(db, agent_id):
        return "ccda"

    async def _cfg(slug):
        return CONFIG

    async def _perm(db, agent_id):
        return {"consultar_horarios_visita", "agendar_visita", "horarios_para_remarcar", "remarcar_visita"}

    monkeypatch.setattr(agenda_tools, "get_agenda_slug", _slug)
    monkeypatch.setattr(agenda_tools, "_get_config", _cfg)
    monkeypatch.setattr(agenda_tools, "get_agenda_tools_permitidas", _perm)
    return est


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


def _descobrir(ctx=None):
    return _rodar(agenda_tools.discover_agenda_tools(None, 26, TEL, ["oi"], contexto=ctx))


def test_familia_nova_agenda_so_com_o_que_faltava(erp):
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False, "cadastro": CADASTRO_29020})
    erp.rotas["remarcacao"] = _Resp(200, {"tem_visita": False})
    ctx: dict = {}
    _, h = _descobrir(ctx)
    assert ctx["faltam"] and ctx["extras_map"] == EXTRAS
    r = _rodar(h["agendar_visita"]({
        "inicio": "2026-12-15T14:00:00-03:00", "empresa": "Pedro", P_NASC: "09/05/2014", P_ESCOLA: "EMEB",
        P_CONHECEU: "Instagram",
    }))
    assert json.loads(r)["sucesso"] is True
    rota, corpo = erp.posts[0]
    assert rota == "agendar" and corpo["nome"] == "Juliana Teste da Silva" and corpo["empresa"] == "Pedro Teste da Silva"
    assert {"label": "Por que deseja mudar de Escola?", "resposta": "qualidade de ensino"} in corpo["respostas_extras"]


def test_se_ainda_falta_dado_o_agendamento_diz_so_o_que_falta(erp):
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False, "cadastro": CADASTRO_29020})
    erp.rotas["remarcacao"] = _Resp(200, {"tem_visita": False})
    _, h = _descobrir({})
    r = _rodar(h["agendar_visita"]({"inicio": "2026-12-15T14:00:00-03:00"}))
    assert "de quem é a visita" in r and "«Pedro»" in r and erp.posts == []
    r = _rodar(h["agendar_visita"]({"inicio": "2026-12-15T14:00:00-03:00", "empresa": "Pedro"}))
    assert "NÃO agendado" in r and NASC in r
    assert "responsável" not in r and erp.posts == []


def test_respostas_do_agendamento_recusado_vao_na_remarcacao(erp):
    """O caso de 11/12: agendar_visita recusado (já tem visita) e remarcar_visita em seguida."""
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False})
    erp.rotas["remarcacao"] = _Resp(200, FALTOU)
    _, h = _descobrir({})
    recusa = _rodar(h["agendar_visita"]({
        "inicio": "2026-12-15T14:00:00-03:00", "nome": "Juliana", "empresa": "Pedro Teste",
        "assunto": "7º Ano - Ensino Fundamental II", P_NASC: "09/05/2014", P_ESCOLA: "EMEB", P_CONHECEU: "não informado",
    }))
    assert "JÁ TEM visita" in recusa
    _rodar(h["remarcar_visita"]({"inicio": "2026-12-15T14:00:00-03:00"}))
    rota, corpo = erp.posts[0]
    assert rota == "remarcar" and corpo["aluno"] == "Pedro Teste" and corpo["assunto"] == "7º Ano - Ensino Fundamental II"
    assert corpo["respostas_extras"] == [
        {"label": NASC, "resposta": "09/05/2014"},
        {"label": "Onde estuda atualmente?", "resposta": "EMEB"},
    ]


def test_remarcar_sem_resposta_nenhuma_manda_o_de_sempre(erp):
    erp.rotas["familia"] = _Resp(200, FALTOU)
    _, h = _descobrir({})
    _rodar(h["remarcar_visita"]({"inicio": "2026-12-15T14:00:00-03:00"}))
    assert erp.posts == [("remarcar", {"telefone": TEL, "inicio": "2026-12-15T14:00:00-03:00"})]


def test_o_que_a_familia_disse_vai_pelo_proprio_remarcar(erp):
    erp.rotas["familia"] = _Resp(200, FALTOU)
    schemas, h = _descobrir({})
    props = next(s for s in schemas if s["function"]["name"] == "remarcar_visita")["function"]["parameters"]
    assert props["required"] == ["inicio"] and set(props["properties"]) == {"inicio", P_NASC, P_ESCOLA, P_CONHECEU, P_MOTIVO}
    assert "NUNCA pergunte" in props["properties"][P_NASC]["description"]
    _rodar(h["remarcar_visita"]({"inicio": "2026-12-15T14:00:00-03:00", P_ESCOLA: "EMEB"}))
    assert erp.posts[0][1]["respostas_extras"] == [{"label": "Onde estuda atualmente?", "resposta": "EMEB"}]


@pytest.mark.parametrize("falha", [RuntimeError("rede"), _Resp(500, {}), _Resp(404, {}), _Resp(200, ["lista"])])
def test_sem_o_erp_a_ia_segue_como_sempre(erp, falha):
    erp.rotas["familia"] = falha
    ctx: dict = {}
    schemas, h = _descobrir(ctx)
    assert ctx["texto"] == "" and "agendar_visita" in h
    agendar = next(s for s in schemas if s["function"]["name"] == "agendar_visita")
    assert agendar["function"]["parameters"]["required"] == AGENDAR["function"]["parameters"]["required"]


def test_a_consulta_e_curta_e_assinada(erp):
    erp.rotas["familia"] = _Resp(200, FALTOU)
    _descobrir({})
    assert erp.timeouts == [agenda_tools._FAMILIA_TIMEOUT_S] and agenda_tools._FAMILIA_TIMEOUT_S <= 3
    # O telefone vai no cabeçalho: na URL ele ficaria no log de acesso a cada mensagem.
    assert erp.gets == [("familia", None, {"X-Tier-Integration-Secret": "segredo", "X-Tier-Telefone": TEL})]


def test_quem_nao_tem_remarcacao_ligada_nao_consulta_nada(erp, monkeypatch):
    async def _perm(db, agent_id):
        return {"consultar_horarios_visita", "agendar_visita"}

    monkeypatch.setattr(agenda_tools, "get_agenda_tools_permitidas", _perm)
    ctx: dict = {}
    _descobrir(ctx)
    assert ctx == {} and erp.gets == []


def test_quem_nao_pede_o_contexto_nao_consulta(erp):
    _descobrir(None)
    assert erp.gets == []


def test_motor_poe_o_bloco_no_fim_freia_e_nao_guarda_no_cache():
    from services import tier_engine

    src = inspect.getsource(tier_engine.send_message)
    assert "contexto=_familia" in src and "_familia['texto']" in src
    assert 'and not _familia.get("texto")' in src  # resposta com dado de uma família não vai para o cache
    assert "agenda_familia.pediu_o_que_ja_temos(text, _familia" in src
    # o freio do que já temos vem DEPOIS do bloco dos outros freios
    assert src.index("freio de disciplina de ferramenta falhou") < src.index("pediu_o_que_ja_temos")


# ── o turno inteiro, com o modelo simulado ───────────────────────────────────


def _turno(monkeypatch, roteiro, history=None, texto="Pode ser dia 15 às 14h"):
    """Roda `tier_engine.send_message` com o modelo respondendo o `roteiro`, na ordem."""
    from services import llm_cache, tier_engine, tool_provider_service

    visto = {"prompts": [], "tools": [], "cache": 0}

    async def _completa(provider, messages, tools):
        visto["prompts"].append([dict(m) for m in messages])
        visto["tools"].append(tools)
        fala = roteiro[min(len(visto["prompts"]) - 1, len(roteiro) - 1)]
        msg = (
            {"role": "assistant", "content": fala}
            if isinstance(fala, str)
            else {"role": "assistant", "content": "", "tool_calls": [
                {"id": "c1", "type": "function", "function": {"name": fala[0], "arguments": json.dumps(fala[1])}}
            ]}
        )
        return {"choices": [{"message": msg}], "usage": {}, "model": "teste"}

    async def _nada(*a, **k):
        return None

    async def _sem_mcp(*a, **k):
        return [], {}

    async def _prov(db, *a):
        return SimpleNamespace(provider="x")

    async def _guarda(**k):
        visto["cache"] += 1

    async def _pii(db, tenant_id):
        return False

    monkeypatch.setattr(tier_engine, "_complete_with_fallback", _completa)
    monkeypatch.setattr(tier_engine, "_load_provider", _prov)
    monkeypatch.setattr(tier_engine, "_apply_agent_model", _prov)
    monkeypatch.setattr(tier_engine, "_pii_enabled_for_tenant", _pii)
    monkeypatch.setattr(tool_provider_service, "discover_agent_tools", _sem_mcp)
    monkeypatch.setattr(llm_cache, "get", _nada)
    monkeypatch.setattr(llm_cache, "put", _guarda)
    reply = _rodar(tier_engine.send_message(
        12, texto, None, system_override="PERSONA", agent_id=26, history=history, customer_phone=TEL,
    ))
    return reply, visto


def test_turno_o_caso_real_de_11_12_vira_remarcacao_sem_pergunta(erp, monkeypatch):
    """Ela escolhe o horário; o modelo pede os sete dados; o motor freia e ele remarca."""
    erp.rotas["familia"] = _Resp(200, FALTOU)
    reply, visto = _turno(monkeypatch, [
        PERSONA_PEDE_TUDO,
        ("remarcar_visita", {"inicio": "2026-12-15T14:00:00-03:00"}),
        "Pronto Juliana, sua visita foi remarcada para 📅 15/12 às 14:00.",
    ])
    assert "SITUAÇÃO DESTA FAMÍLIA" in visto["prompts"][0][0]["content"]
    assert visto["prompts"][0][0]["content"].startswith("PERSONA")
    assert reply.brakes_fired == ["asks_known_data"]
    assert reply.text.startswith("Pronto Juliana") and "nome completo" not in reply.text
    assert [p[0] for p in erp.posts] == ["remarcar"]


def test_turno_sem_pergunta_indevida_nao_freia_e_nao_vai_para_o_cache(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, FUTURA)
    # Com a HORA: é a da visita dela, não um horário oferecido sem consultar a agenda.
    reply, visto = _turno(
        monkeypatch, ["Sua visita está agendada para o dia 13/11 às 09:30. Te esperamos!"], texto="quando é minha visita?"
    )
    assert reply.brakes_fired == [] and len(visto["prompts"]) == 1
    assert visto["cache"] == 0


def test_turno_hora_inventada_continua_freada_com_o_cadastro(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, FUTURA)
    reply, _ = _turno(monkeypatch, ["Tenho horário livre às 16:30, pode ser?", "Vou ver."], texto="quero mudar a visita")
    assert "offers_slot_no_check" in reply.brakes_fired


def test_turno_o_freio_confere_tambem_a_resposta_refeita(erp, monkeypatch):
    """Outro freio mandou refazer e o modelo, refazendo, pediu os dados."""
    erp.rotas["familia"] = _Resp(200, FUTURA)
    reply, _ = _turno(
        monkeypatch, ["Tenho horário livre às 16:30, pode ser?", PERSONA_PEDE_TUDO, "Qual dia fica melhor?"],
        texto="quero mudar a visita",
    )
    assert reply.brakes_fired == ["offers_slot_no_check", "asks_known_data"]
    assert reply.text == "Qual dia fica melhor?"


def test_turno_com_a_visita_gravada_o_freio_nao_manda_agendar_de_novo(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, FALTOU)
    reply, _ = _turno(monkeypatch, [
        ("remarcar_visita", {"inicio": "2026-12-15T14:00:00-03:00"}),
        "Visita remarcada para 15/12 às 14:00! Pode me passar o nome completo do aluno e a data de nascimento?",
    ])
    assert "asks_known_data" not in reply.brakes_fired
    assert len(erp.posts) == 1


RESISTE = [
    "Já passei tudo isso pra vocês por telefone",
    "já te informei",
    "Já passei meus dados",
    "Nossa, precisa de tudo isso?",
    "Não quero ficar passando meus dados não",
    "pra que tanta informação",
    "quanta pergunta",
    "que burocracia",
    "prefiro não falar",
    "Não vou passar o nome do meu filho",
]
JA_PEDIU = [{"role": "user", "content": "pode ser às 14h"}, {"role": "assistant", "content": PERSONA_PEDE_TUDO}]
NOVA = {"tem_visita": False}


@pytest.mark.parametrize("fala", RESISTE)
def test_insistir_com_quem_resiste_e_freado(fala):
    assert af.insistiu_com_quem_resiste(PERSONA_PEDE_TUDO, fala, _sit(NOVA), EXTRAS, JA_PEDIU) is True
    # a resposta não pede nada
    assert af.insistiu_com_quem_resiste("Sem problema! Segue o link: https://x", fala, _sit(NOVA), EXTRAS, JA_PEDIU) is False
    # é a primeira vez que a IA pede: não houve a que resistir
    assert af.insistiu_com_quem_resiste(PERSONA_PEDE_TUDO, fala, _sit(NOVA), EXTRAS, []) is False


@pytest.mark.parametrize(
    "info",
    [FALTOU, FUTURA, None, {}, {"tem_visita": True, "pode_remarcar": False, "motivo": "telefone_ambiguo"}],
)
def test_o_link_so_vai_para_quem_o_crm_afirma_que_nao_tem_visita(info):
    assert af.insistiu_com_quem_resiste(PERSONA_PEDE_TUDO, RESISTE[0], _sit(info), EXTRAS, JA_PEDIU) is False


@pytest.mark.parametrize(
    "fala",
    [
        "Pode ser às 14h", "Adorei tudo isso!", "Não quero ficar sem vaga", "Não vou conseguir ir na terça", "Sim", "", None,
        "Já falei com meu marido, pode ser quinta às 9h", "Terça é complicado pra mim", "Já passei na frente e adorei",
        "Já dei uma olhada no site", "prefiro não ir de manhã", "não vou dar conta de ir terça",
        "Quantas coisas preciso levar?", "Porque ele sofre tanto bullying", "não vou falar com ele hoje",
    ],
)
def test_quem_so_conversa_nao_e_resistente(fala):
    assert af.insistiu_com_quem_resiste(PERSONA_PEDE_TUDO, fala, _sit(NOVA), EXTRAS, JA_PEDIU) is False


def test_turno_familia_resistente_recebe_o_link_em_vez_da_lista(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, {**NOVA, "cadastro": {}})
    link = "Sem problema, Ana! Se preferir, vc pode escolher o melhor dia e horário por aqui: https://exemplo"
    reply, visto = _turno(
        monkeypatch, [PERSONA_PEDE_TUDO, link], texto="Já passei tudo isso por telefone", history=JA_PEDIU,
    )
    assert reply.brakes_fired == ["insists_on_data"] and reply.text == link
    assert "link de agendamento" in visto["prompts"][1][-1]["content"]


def test_turno_resistente_com_parte_do_cadastro_tambem_recebe_o_link(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, {**NOVA, "cadastro": CADASTRO_29020})
    reply, _ = _turno(
        monkeypatch, [PERSONA_PEDE_TUDO, "Segue o link"], texto="não quero passar esses dados, precisa de tudo isso?",
        history=JA_PEDIU,
    )
    assert reply.brakes_fired == ["insists_on_data"]


def test_turno_remarcou_e_calou_nao_manda_a_lista_antiga(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, FALTOU)
    reply, _ = _turno(
        monkeypatch,
        [PERSONA_PEDE_TUDO, ("remarcar_visita", {"inicio": "2026-12-15T14:00:00-03:00"}), "", "Visita remarcada para 15/12 às 14:00."],
    )
    assert "nome completo" not in reply.text and len(erp.posts) == 1


def test_turno_hora_da_visita_que_passou_nao_vira_horario_livre(erp, monkeypatch):
    """Ela faltou às 09:30 e pede «no mesmo horário»: 09:30 de outro dia tem de ser consultado."""
    erp.rotas["familia"] = _Resp(200, FALTOU)
    reply, _ = _turno(
        monkeypatch, ["Claro! Quinta, dia 17/12 às 09:30, está disponível. Pode ser?", "Vou ver."],
        texto="pode ser quinta no mesmo horário?",
    )
    assert "offers_slot_no_check" in reply.brakes_fired


def test_turno_de_familia_desconhecida_fica_igual_ao_de_antes(erp, monkeypatch):
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False, "cadastro": {}})
    reply, visto = _turno(monkeypatch, [PERSONA_PEDE_TUDO], texto="oi")
    assert visto["prompts"][0][0]["content"] == "PERSONA"
    assert reply.text == PERSONA_PEDE_TUDO and reply.brakes_fired == []
    assert visto["cache"] == 1


def test_turno_o_valor_do_cadastro_nao_aparece_em_lugar_nenhum_do_prompt(erp, monkeypatch):
    cad = {**CADASTRO_29020, "respostas": [{"label": NASC, "resposta": "09/05/2014"}]}
    erp.rotas["familia"] = _Resp(200, {"tem_visita": False, "cadastro": cad})
    _, visto = _turno(monkeypatch, ["Qual dia fica melhor?"], texto="quero agendar")
    tudo = json.dumps([visto["prompts"], visto["tools"]], ensure_ascii=False)
    for segredo in ("Juliana", "Teste da Silva", "09/05/2014"):
        assert segredo not in tudo
