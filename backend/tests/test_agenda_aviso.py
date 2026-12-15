"""A família avisa que se atrasa ou que não vem à visita (CCDA, 15/12/2026) — `services/agenda_aviso.py`.

As frases das listas de cima são das conversas do agente 26 (01/11 a 15/12/2026). As do revisor são as que
enganaram a primeira versão (trânsito com «não vou», «vou passar aí», «se tiver algum imprevisto»).
"""

import asyncio
import inspect
from types import SimpleNamespace

import pytest

from services import agenda_aviso as av
from services import agenda_familia as af
from services import agenda_tools, agent_runtime

from .test_agenda_familia import FALTOU, FUTURA, NOVA, SEGUNDA, TEL, _Resp, _sit, _turno, erp  # noqa: F401

ATRASO = [
    "Estou atrasada", "Muito trânsito", "Me atrasei um pouco 🤦🏻‍♀️", "vou atrasar uns minutos",
    "Oi boa tarde tudo bem ? Infelizmente tive um imprevisto e estou presa no trânsito mas já estou a caminho. Irei "
    "chegar 15:40 vocês conseguem me atender ? Obrigada e desculpa o atraso",
]
A_CAMINHO = ["Chego em 10 minutos", "Desculpa o atraso", "Mas, ja estou chegando", "Estou no caminho", "Estou a caminho", "Desculpe o atraso", "to indo"]
NAO_VEM = [
    "Tive um imprevisto", "Não consegui ir no horário", "Pode reagendar para amanhã às 14:00 meu marido não consegue hoje",
    "Preciso desmarcar a visita ,meu marido teve um imprevisto e não vai poder ir", "Então cancela o dia 30 e deixa esse do dia 26",
    "desculpe precisamos cancelar.", "Gostaria de reagendar para terça que vem", "Não vou conseguir chegar aí às 13h30",
    "meu esposo não vai conseguir chegar a tempo do trabalho", "Infelizmente vamos precisar remarcar nossa visita",
    "Acabei ficando doente, estou com uma amigdalite bem forte", "essa sexta eu não consigo", "Vou cancelar ! Confundi os horários",
    "Infelizmente não vou conseguir comparecer a visita hoje", "podemos mudar aora amanhã na parte da tarde?",
    "Infelizmente não vou conseguir chegar a tempo , aconteceu um imprevisto", "Oi e possível trocar o horário da visita",
    "Hoje ele tem corte e dentista.. eu não consigo ir.. Porque depois",
]
NADA = [
    "Sim", "Obrigada", "SIM…", "Cheguei", "Estou dirigindo", "Pode ser às 15:00", "Ok nos vemos amanhã, obrigado",
    "Não sei entrar em site", "Não tem problemas", "Não era 14:30 ?", "Minha esposa vai comigo", "há pouco tempo atrás eu passei aí",
    "não consigo abrir o link", "não vou conseguir pagar esse valor", "não vai dar problema?", "Quero cancelar a matrícula de 2027",
    "Mudando de cidade", "gostaria de mudar ele de escola", "Obrigada por remarcar a visita", "moramos em São Paulo", "", None, "[image]",
    "Pode finalizar as 13", "Seriam dois alunos 1° ano fundamental I", "Ele está bem adiantado", "Quais horários vocês têm amanhã?",
]

#: As que enganaram a primeira versão.
REVISOR = {
    "nao_vem": [
        "Não posso ir hoje, estou presa no trânsito", "Vou precisar remarcar, estou presa no trânsito",
        "Me atrasei, pode remarcar para amanhã?", "Não vou conseguir ir, já estou indo pro trabalho",
        "Estamos indo viajar, preciso remarcar a visita", "n vou conseguir ir", "ñ vou conseguir ir", "Não poderei", "não irei",
        "Não vamos mais", "nao vou hj", "Não dá pra ir hoje", "não deu pra ir", "não tem como eu ir hoje", "vou faltar",
        "Pode ser outro dia?", "podemos marcar outro dia?", "meu filho ta doente", "surgiu um compromisso",
        "Remarque por favor", "Posso passar a visita para amanhã?", "Hoje não vou conseguir ir, mas amanhã eu vou",
        "não vou conseguir ir hoje, mas eu vou amanhã", "não vai dar mesmo", "eu acabei de ter o imprevisto",
        "Vou agendar depois para outro dia", "Hoje não vai dar, mas eu vou na semana que vem",
        "não vai dar hoje mas eu vou te avisar", "pode já cancelar", "já remarca pra amanhã", "Preciso adiar", "não conseguirei",
        "desisti da visita", "podemos deixar pra amanhã?", "gostaria de saber se consigo remarcar", "se puder remarcar agradeço",
        "não quero mais a visita", "Não quero mais fazer a visita, obrigada", "cancela pra mim",
    ],
    "vem": ["vou conseguir ir hoje", "consegui ir sim"],
    "atraso": [
        "Não vou conseguir chegar no horário, vou atrasar 15 minutos", "vou atrazar", "to atrasadinha",
        "Vou chegar 10 minutos depois", "peguei muito trânsito", "não vou conseguir chegar às 14h, chego 14h30",
    ],
    "a_caminho": ["Vamos chegar às 14h", "chego 14:20", "só consigo chegar 14h30", "chegando em 5 min", "daqui a pouco chego", "não cancelem, estou chegando"],
    None: [
        # Depois de pedir outro horário, é ao horário NOVO que ela responde: não pode virar «agora vem» na visita velha.
        "Confirmado", "Confirmo", "Vou sim, obrigada", "estarei aí amanhã às 10h", "chego às 10h amanhã",
        "Não precisa cancelar, vou sim", "Não vou cancelar, confirmado", "Confirmado, salvo algum imprevisto",
        "Se precisar remarcar eu aviso", "qualquer coisa eu remarco", "não é para cancelar", "Vou chegar uns 10 minutos antes",
        "Não consigo chegar antes, tudo bem?", "meu marido não vai conseguir ir, mas eu vou", "Minha filha não pode ir, vou só eu",
        "Meu filho está doente mas vou sim", "não posso sair do trabalho agora, me passa o valor",
        "consigo mudar o dia do pagamento?", "Tem tolerância de atraso?", "se eu atrasar 10 min tem problema?",
        "meu filho tem atraso na fala", "Desculpa a demora em responder",
        "Vou passar aí amanhã às 14h", "Pode me passar o horário da visita?", "Obrigada! Se tiver algum imprevisto eu aviso",
        "não precisa mudar a data", "Meu filho está mal na escola atual", "não consigo levar ele de manhã, tem à tarde?",
        "Não vou poder conversar agora", "Dá pra mudar o horário da aula depois?", "Tem muito trânsito nessa região?",
        "Ele está atrasado na leitura", "não vou conseguir mandar os documentos hoje", "Não vou conseguir, está muito caro",
        "já remarquei, obrigada", "não vou me atrasar", "boleto atrasado",
        "não quero marcar visita agora, só os valores", "não quero mais receber mensagem",
    ],
}


@pytest.mark.parametrize(("frase", "tipo"), [(f, t) for t, fs in REVISOR.items() for f in fs])
def test_frases_que_enganaram_a_primeira_versao(frase, tipo):
    assert av.tipo_do_aviso(frase) == tipo


@pytest.mark.parametrize(
    ("frase", "so_motivo"),
    [
        ("Tive um imprevisto", True), ("Muito trânsito", True), ("me atrasei no trabalho", True), ("Desculpa o atraso", True),
        ("Vou me atrasar uns 15 minutos", False), ("Não vou conseguir ir", False), ("chego em 10 minutos", False),
    ],
)
def test_o_motivo_solto_vai_marcado(frase, so_motivo):
    """«vou atrasar 15 minutos» + «tive um imprevisto»: a segunda mensagem não pode virar «não vem»."""
    assert av.ler_aviso(frase)[0] and av.ler_aviso(frase)[1] is so_motivo


@pytest.mark.parametrize("frase", ATRASO)
def test_vai_chegar_depois_da_hora(frase):
    assert av.tipo_do_aviso(frase) == "atraso"


@pytest.mark.parametrize("frase", A_CAMINHO)
def test_a_caminho_so_o_erp_sabe_se_e_atraso(frase):
    assert av.tipo_do_aviso(frase) == "a_caminho"


@pytest.mark.parametrize("frase", NAO_VEM)
def test_nao_vem_ou_quer_mudar(frase):
    assert av.tipo_do_aviso(frase) == "nao_vem"


@pytest.mark.parametrize("frase", NADA)
def test_o_resto_nao_chama_o_erp(frase):
    assert av.tipo_do_aviso(frase) is None


# ── a chamada ao ERP ─────────────────────────────────────────────────────────


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def posts(monkeypatch):
    feitos: list = []
    resposta = SimpleNamespace(valor=_Resp(200, {"avisado": True, "novo": True, "tipo": "nao_vem"}))

    class _Cli:
        def __init__(self, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, headers=None, json=None):
            feitos.append((url, headers, json))
            if isinstance(resposta.valor, Exception):
                raise resposta.valor
            return resposta.valor

    async def _slug(db, agent_id):
        return "ccda" if agent_id == 26 else None

    monkeypatch.setattr(av.httpx, "AsyncClient", _Cli)
    monkeypatch.setattr(av, "_slug_se_ligado", _slug)
    monkeypatch.setattr("core.config.get_settings", lambda: SimpleNamespace(tier_erp_integration_secret="segredo"))
    monkeypatch.setattr(agenda_tools, "_base_url", lambda: "http://erp/api/crm-agenda")
    return SimpleNamespace(feitos=feitos, resposta=resposta)


def _avisar(texto="Não vou conseguir ir", agente=26, canal="whatsapp_cloud", chat=TEL, calada=False):
    return _rodar(av.avisar_equipe(None, agente, canal, chat, texto, ia_calada=calada))


def test_conta_ao_erp_com_o_telefone_no_cabecalho(posts):
    assert _avisar(calada=True)["avisado"] is True
    url, cab, corpo = posts.feitos[0]
    assert url == "http://erp/api/crm-agenda/ccda/aviso" and TEL not in url
    assert cab == {"X-Tier-Integration-Secret": "segredo", "X-Tier-Telefone": TEL}
    assert corpo == {"tipo": "nao_vem", "texto": "Não vou conseguir ir", "ia_calada": True, "so_motivo": False}


@pytest.mark.parametrize(
    "k",
    [{"texto": "Sim"}, {"agente": 25}, {"canal": "webchat"}, {"chat": "1234"}, {"chat": "123456789012345@lid"}, {"chat": None}],
)
def test_nao_chama_quando_nao_e_o_caso(posts, k):
    assert _avisar(**k) is None and posts.feitos == []


@pytest.mark.parametrize("falha", [RuntimeError("rede"), _Resp(500, {}), _Resp(404, {}), _Resp(200, ["lista"])])
def test_falha_do_erp_nunca_derruba_o_atendimento(posts, falha):
    posts.resposta.valor = falha
    assert _avisar() is None


def test_banco_fora_nao_derruba_o_atendimento(posts, monkeypatch):
    async def _quebra(db, agent_id):
        raise RuntimeError("banco")

    monkeypatch.setattr(av, "_slug_se_ligado", _quebra)
    assert _avisar() is None and posts.feitos == []


def test_o_gancho_vem_antes_da_conversa_assumida():
    """3454: a conversa estava com a equipe, a IA calada, e o aviso ficou sem ninguém saber."""
    src = inspect.getsource(agent_runtime.handle_inbound_message)
    assert src.count("avisar_equipe(") == 2  # IA desligada no número, e toda mensagem que entra
    aviso = src.index('ia_calada=conv.status == "handed_off"')
    assert src.index("_minha_msg_id = await log_message") < aviso < src.index("bot em silêncio (humano no controle)")


# ── o que a IA lê ────────────────────────────────────────────────────────────

ATRASADA = {**FUTURA, "aviso": "atraso"}
AVISOU = {**FUTURA, "aviso": "nao_vem"}


def test_atraso_nao_manda_ligar_nem_promete_ser_atendida():
    s = _sit(ATRASADA)
    ultima = s["texto"].split("\n")[-1]
    assert s["avisou"] == "atraso" and s["ligar_e_o_certo"] is False
    assert "JÁ FOI AVISADA" in ultima and "NÃO mande ligar" in ultima and "NÃO garanta" in ultima
    assert s["texto"].count(af.TITULO) == 1 and s["sem_dados"] is True


def test_nao_vem_segue_com_a_remarcacao():
    s = _sit(AVISOU)
    assert "horarios_para_remarcar" in s["texto"] and "JÁ FOI AVISADA" in s["texto"] and "cancelar" in s["texto"]


def test_cancelou_a_ia_tenta_reagendar_uma_vez_so():
    """Pedido do Augusto, 15/12: «você deseja reagendar uma nova visita?» antes de encerrar; se não quiser, encerra."""
    texto = _sit(AVISOU)["texto"]
    assert "Você deseja reagendar uma nova visita?" in texto and "UMA vez só" in texto and "não insista" in texto
    # Ensaio com o modelo: sem isto, «quero cancelar a visita» era só despedida.
    assert "só tenha pedido para CANCELAR" in texto
    assert "segunda visita" in texto  # não briga com o «não ofereça outra visita» do bloco da visita


@pytest.mark.parametrize("motivo", ["segundo_reagendamento", "desfecho_pendente", "telefone_ambiguo", "card_fechado"])
def test_quem_a_ia_nao_pode_remarcar_nao_ouve_a_pergunta(motivo):
    texto = _sit({**SEGUNDA, "motivo": motivo, "pode_remarcar": False, "aviso": "nao_vem"})["texto"]
    assert "deseja reagendar" not in texto and "Agradeça o aviso" in texto and "não insista" in texto


def test_atraso_nao_vira_reagendamento():
    assert "deseja reagendar" not in _sit(ATRASADA)["texto"]


def test_segundo_reagendamento_continua_por_telefone_so_para_outro_dia():
    """Regra do Augusto de 10/12: a segunda remarcação é com a secretaria. Só avisar, não."""
    s = _sit({**SEGUNDA, "aviso": "nao_vem"})
    assert s["ligar_e_o_certo"] is True and "OUTRO dia" in s["texto"].split("\n")[-1]


def test_visita_que_passou_sem_desfecho_ganha_o_bloco_so_do_aviso():
    info = {
        "tem_visita": True, "pode_remarcar": False, "motivo": "desfecho_pendente", "aviso": "atraso",
        "visita": {**FUTURA["visita"], "passou": True},
    }
    assert _sit({**info, "aviso": None})["texto"] == ""
    s = _sit(info)
    assert s["texto"].startswith(af.TITULO) and "ATRASAR" in s["texto"]


@pytest.mark.parametrize("info", [FUTURA, FALTOU, SEGUNDA, NOVA, None, {}])
def test_sem_aviso_nada_muda(info):
    s = _sit(info)
    assert not s.get("avisou") and s == af._situacao_sem_aviso(info, *_args())


def _args():
    from .test_agenda_familia import AGENDAR, CONFIG, EXTRAS

    return CONFIG, AGENDAR, EXTRAS


# ── o freio ──────────────────────────────────────────────────────────────────

RESPOSTA_DE_14_12 = (
    "Obrigada por avisar, Dayana! Para garantir que tudo esteja certo, por favor, ligue na secretaria: (11) 4043–0461. "
    "Eles poderão te ajudar com qualquer ajuste necessário. Te esperamos!"
)


def test_o_caso_de_14_12_e_freado():
    assert af.mandou_ligar_quem_avisou(RESPOSTA_DE_14_12, "Mas, ja estou chegando", _sit(ATRASADA))
    assert not af.mandou_ligar_quem_avisou("Obrigada por avisar! Já avisei a equipe.", "estou chegando", _sit(ATRASADA))


@pytest.mark.parametrize(
    ("texto", "fala", "info"),
    [
        (RESPOSTA_DE_14_12, "estou atrasada", FUTURA),  # o ERP não avisou ninguém: o telefone é o caminho
        (RESPOSTA_DE_14_12, "não vou conseguir ir", {**SEGUNDA, "aviso": "nao_vem"}),
        (RESPOSTA_DE_14_12, "estou atrasada, qual o telefone daí?", ATRASADA),
        ("Aos sábados, a visita é agendada somente por telefone, com a nossa secretaria: (11) 4043–0461.", "pode ser sábado?", AVISOU),
    ],
)
def test_quando_ligar_e_o_certo_o_freio_nao_fala(texto, fala, info):
    assert not af.mandou_ligar_quem_avisou(texto, fala, _sit(info))


AVISOU_RESPOSTA = "Para outro horário, ligue na secretaria: (11) 4043–0461."


@pytest.mark.parametrize(
    ("texto", "fala", "falas", "ferramentas"),
    [
        (AVISOU_RESPOSTA, "não vou conseguir ir", "", '{"orientacao": "oriente a ligar na secretaria"}'),  # a ferramenta mandou
        (AVISOU_RESPOSTA, "Quais documentos precisa?", "", ""),  # a mensagem de agora já é outra
        (AVISOU_RESPOSTA, "não vou conseguir ir", "quero ver vaga para o meu outro filho também", ""),
        ("Nossa secretaria atende das 7h às 18h.", "não vou conseguir ir", "", ""),
        ("Posso te ligar amanhã a partir das 9h?", "não vou conseguir ir", "", ""),
    ],
)
def test_o_freio_nao_corrige_resposta_certa(texto, fala, falas, ferramentas):
    assert not af.mandou_ligar_quem_avisou(texto, fala, _sit(AVISOU), falas, ferramentas)
    assert af.mandou_ligar_quem_avisou(AVISOU_RESPOSTA, "não vou conseguir ir", _sit(AVISOU))


def test_turno_o_modelo_manda_ligar_e_o_motor_refaz(erp, monkeypatch):  # noqa: F811
    erp.rotas["familia"] = _Resp(200, ATRASADA)
    boa = "Obrigada por avisar, Dayana! Já avisei a equipe. Venha com calma."
    reply, visto = _turno(monkeypatch, [RESPOSTA_DE_14_12, boa], texto="Mas, ja estou chegando")
    assert reply.brakes_fired == ["sends_to_call"] and reply.text == boa
    assert "JÁ FOI AVISADA" in visto["prompts"][0][0]["content"]


def test_turno_sem_aviso_segue_como_sempre(erp, monkeypatch):  # noqa: F811
    erp.rotas["familia"] = _Resp(200, FUTURA)
    reply, _ = _turno(monkeypatch, [RESPOSTA_DE_14_12], texto="Mas, ja estou chegando")
    assert reply.brakes_fired == [] and reply.text == RESPOSTA_DE_14_12
