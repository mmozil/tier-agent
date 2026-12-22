"""Callbacks por agente (11/11/2026, CCDA) — mensagens com hora marcada depois de uma fala do agente.

Cobre: a configuração do CCDA validando sem erro, cada gatilho (link do valor, Ensino Médio, silêncio
do contato, depois do tour), o relógio (antes/no prazo/atrasado), cancelamento quando o contato ou a
equipe escreve, frase que encerra a conversa, intervalo entre dois passos vencidos juntos, link virando
duas mensagens na ordem, e o ciclo contra um SQLite de verdade: uma vez por conversa por passo,
conversa assumida (e contato com conversa assumida), IA desligada, descadastro, janela de 24 h do
oficial, visita marcada, falha de envio sem repetição, corrida de reserva e a cascata ignorando o
callback ao ler a última fala.

🚨 `asyncio.get_event_loop().run_until_complete(...)`, nunca `asyncio.run()`: o `run` fecha o laço
global e quebra os testes vizinhos que usam o mesmo padrão.
"""

import asyncio
import json
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

import scheduler
from core.db import Base
from models import (
    TaAgent,
    TaCallbackEnvio,
    TaConnector,
    TaConversation,
    TaMessageLog,
    TaRuntimeParam,
    TaTenant,
    TaWaBloqueio,
    TaWaDescadastro,
)
from services import callbacks as C
from services import proactive

# A configuração que vai para o agente 26 (ta_runtime_param escopo='agent', key='callbacks').
CCDA = json.loads(
    r"""{
  "ativo": true,
  "tolerancia_min": 30,
  "intervalo_minimo_min": 10,
  "janela": {"inicio": "08:00", "fim": "21:30", "tz": "America/Sao_Paulo", "dias": [1, 2, 3, 4, 5]},
  "parar_se_visita_marcada": true,
  "parar_se_agente_disse": [
    "Trabalhe Conosco",
    "vagas.solides.com.br",
    "apenas para informação de matrículas novas",
    "assunto pedagógico",
    "horário vc agendou",
    "horário você agendou",
    "agendou a visita",
    "Obrigada pela confirmação",
    "sua visita está agendada",
    "sua visita ao CCDA está confirmada",
    "fez a matrícula",
    "alunos já matriculados",
    "nova escola",
    "outra escola"
  ],
  "passos": [
    {
      "id": "ensino_medio_video",
      "gatilho": {"tipo": "fala_do_agente", "contem": ["valor-1_2_3_serie", "não ficam abaixo de R$2.000"]},
      "atraso_min": 30,
      "mensagens": [
        "Vou te mandar um vídeo super legal e completo que explica um pouquinho mais sobre o nosso Ensino Médio.",
        "https://youtu.be/7zjVB2Z1Ah4"
      ],
      "pular_se_ja_enviado": "youtu.be/7zjVB2Z1Ah4"
    },
    {
      "id": "proposta",
      "gatilho": {
        "tipo": "fala_do_agente",
        "contem": ["ccda.com.br/valor-"],
        "nao_contem": ["valor-1_2_3_serie", "não ficam abaixo de R$2.000"]
      },
      "atraso_min": 30,
      "mensagens": [
        "A proposta fez sentido para você? Conseguiu verificar todos os benefícios oferecidos e valor de investimento? Conseguiu agendar a sua visita? 🥰"
      ]
    },
    {
      "id": "tour",
      "gatilho": {"tipo": "silencio_do_contato"},
      "so_conversa_iniciada_pelo_contato": true,
      "exige_fala_do_agente": ["ccda.com.br/valor-", "não ficam abaixo de R$2.000"],
      "atraso_min": 60,
      "mensagens": [
        "Temos muitas outras novidades que você conhecerá pessoalmente, mas vou te passar um vídeo com uma completa apresentação do nosso Colégio, é muito importante que assista, lhe esclarecerá algumas dúvidas e é bem rapidinho.",
        "https://youtu.be/yJ9lZV-6_P8"
      ],
      "pular_se_ja_enviado": "youtu.be/yJ9lZV-6_P8"
    },
    {
      "id": "fechamento",
      "gatilho": {"tipo": "depois_do_passo", "passo": "tour"},
      "so_conversa_iniciada_pelo_contato": true,
      "atraso_min": 30,
      "mensagens": [
        "Antes de matricular o seu filho(a) em qualquer outro Colégio, venha nos fazer uma visita, sem compromisso, tenho certeza que você irá Amar nossa Infraestrutura, Atendimento, Ensino, Diferenciais e Benefícios, oferecemos um ensino que nenhum outro Colégio da região oferecerá."
      ]
    },
    {
      "id": "saudacao_1",
      "gatilho": {"tipo": "fala_do_agente", "contem": ["trabalho no relacionamento com os pais"], "primeira_resposta": true},
      "so_conversa_iniciada_pelo_contato": true,
      "atraso_min": 60,
      "mensagens": [
        "Oi meu nome é Nathalia trabalho no relacionamento com os pais aqui no CCDA. Para qual ano vc gostaria de informações?"
      ],
      "pular_se_ja_enviado": ["ccda.com.br/valor-", "não ficam abaixo de R$2.000"]
    },
    {
      "id": "saudacao_2",
      "gatilho": {"tipo": "depois_do_passo", "passo": "saudacao_1"},
      "atraso_min": 60,
      "mensagens": [
        "Oi meu nome é Nathalia trabalho no relacionamento com os pais aqui no CCDA. Para qual ano vc gostaria de informações?"
      ]
    },
    {
      "id": "sem_retorno",
      "gatilho": {"tipo": "depois_do_passo", "passo": "saudacao_2"},
      "atraso_min": 180,
      "mensagens": [
        "Recebemos a mensagem acima enviada do seu telefone, por isso estamos retornando o contato, mas como não tivemos retorno, entendemos que você não tenha mais interesse em nossos serviços, ficamos à disposição."
      ]
    }
  ]
}"""
)
# A mesma, sem a janela e sem a exigência do link do valor no tour: os testes de MECÂNICA (relógio,
# cancelamento, ciclo) não dependem da hora em que a suíte roda nem do caminho da proposta. As travas
# de «quem recebe» têm os testes delas, com a configuração do CCDA inteira (seção 6).
BASE = json.loads(json.dumps(CCDA))
del BASE["janela"]
BASE["passos"] = BASE["passos"][:4]  # a saudação repetida (16/11) tem a seção 9, com a configuração inteira
for _p in BASE["passos"]:
    _p.pop("exige_fala_do_agente", None)

ABERTURA = "Oi meu nome é Cinthia trabalho no relacionamento com os pais aqui no CCDA. Para qual ano vc gostaria de informações?"
LINK_7 = (
    "https://www.ccda.com.br/valor-7_ano/\n\nNo 7º ano, aprofundamos os conteúdos e desenvolvemos o pensamento "
    "analítico.\n\nNo link que enviei vc conseguirá verificar o valor da mensalidade, benefícios, diferenciais e "
    "agendar a sua visita, só clicar."
)
LINK_EM = (
    "https://www.ccda.com.br/valor-1_2_3_serie/\n\nNosso Ensino Médio é único na região: utilizamos o material "
    "ETAPA com o Novo Ensino Médio."
)
T0 = datetime(2026, 11, 11, 14, 0)


def _cfg(bruto=None):
    cfg, erros = C.carregar_config(bruto if bruto is not None else BASE)
    assert erros == [], erros
    return cfg


def _m(role, texto, minutos, model_used=None):
    return C.Msg(role=role, content=texto, model_used=model_used, em=T0 + timedelta(minutes=minutos))


def _cb(passo, texto, minutos):
    return _m("assistant", texto, minutos, f"Callback · {passo}")


def _vencido(msgs, minutos, enviados=None, cfg=None):
    av = C.avaliar(cfg or _cfg(), msgs, enviados or {}, T0 + timedelta(minutes=minutos))
    return (av.vencido.passo.id if av.vencido else None), av.motivos


# ─── 1. Configuração ─────────────────────────────────────────────────────────


def test_configuracao_do_ccda_valida_sem_erro():
    cfg = _cfg(CCDA)
    assert [p.id for p in cfg.passos] == [
        "ensino_medio_video",
        "proposta",
        "tour",
        "fechamento",
        "saudacao_1",
        "saudacao_2",
        "sem_retorno",
    ]
    assert cfg.passos[3].gatilho.passo == "tour"
    # o texto do cliente, literal
    assert cfg.passos[1].mensagens[0].endswith("Conseguiu agendar a sua visita? 🥰")
    # quem recebe: tour, fechamento e a saudação repetida só em conversa aberta pelo contato; tour só
    # depois do valor
    assert [p.so_conversa_iniciada_pelo_contato for p in cfg.passos] == [False, False, True, True, True, True, True]
    assert cfg.passos[2].exige_fala_do_agente == ("ccda.com.br/valor-", "não ficam abaixo de R$2.000")
    assert (str(cfg.janela.inicio), str(cfg.janela.fim), cfg.janela.tz) == ("08:00:00", "21:30:00", "America/Sao_Paulo")
    assert cfg.janela.dias == frozenset({1, 2, 3, 4, 5})  # regra escrita do CCDA: não manda no fim de semana


def test_configuracao_vem_do_banco_como_texto():
    cfg, erros = C.carregar_config(json.dumps(CCDA, ensure_ascii=False))
    assert erros == [] and len(cfg.passos) == 7


@pytest.mark.parametrize(
    ("bruto", "pedaco"),
    [
        ("", "vazia"),
        ("{nao e json", "JSON inválido"),
        ([], "objeto JSON"),
        ({"passos": []}, "ao menos um passo"),
        (
            {"passos": [{"id": "x", "gatilho": {"tipo": "qualquer"}, "atraso_min": 5, "mensagens": ["oi"]}]},
            "gatilho.tipo",
        ),
        (
            {"passos": [{"id": "x", "gatilho": {"tipo": "fala_do_agente"}, "atraso_min": 5, "mensagens": ["oi"]}]},
            "contem",
        ),
        ({"passos": [{"id": "x", "gatilho": {"tipo": "silencio_do_contato"}, "mensagens": ["oi"]}]}, "atraso_min"),
        (
            {"passos": [{"id": "x", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 5, "mensagens": []}]},
            "mensagens",
        ),
        (
            {
                "passos": [
                    {"id": "X y", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 5, "mensagens": ["a"]}
                ]
            },
            ".id",
        ),
        (
            {
                "passos": [
                    {"id": "x", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 2000, "mensagens": ["a"]}
                ]
            },
            "atraso_min",
        ),
    ],
)
def test_configuracao_invalida_diz_o_que_esta_errado(bruto, pedaco):
    cfg, erros = C.carregar_config(bruto)
    assert cfg is None
    assert any(pedaco in e for e in erros), erros


def test_passo_invalido_cai_e_os_outros_seguem():
    bruto = {
        "passos": [
            {"id": "bom", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 60, "mensagens": ["a"]},
            {
                "id": "ruim",
                "gatilho": {"tipo": "depois_do_passo", "passo": "nao_existe"},
                "atraso_min": 5,
                "mensagens": ["b"],
            },
        ]
    }
    cfg, erros = C.carregar_config(bruto)
    assert [p.id for p in cfg.passos] == ["bom"]
    assert any("gatilho.passo" in e for e in erros)


def test_dependente_de_passo_invalido_e_avisado():
    bruto = {
        "passos": [
            {"id": "tour", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 60, "mensagens": []},
            {
                "id": "fim",
                "gatilho": {"tipo": "depois_do_passo", "passo": "tour"},
                "atraso_min": 30,
                "mensagens": ["b"],
            },
        ]
    }
    cfg, erros = C.carregar_config(bruto)
    assert [p.id for p in cfg.passos] == ["fim"]
    assert any("depende de «tour»" in e for e in erros)


# ─── 2. Gatilhos e relógio ──────────────────────────────────────────────────


def test_proposta_sai_30_min_depois_do_link_do_valor():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1), _m("user", "7 ano", 2), _m("assistant", LINK_7, 2.1)]
    assert _vencido(msgs, 2.1 + 29.9)[0] is None
    assert _vencido(msgs, 2.1 + 29.9)[1]["proposta"] == "aguardando"
    assert _vencido(msgs, 2.1 + 30)[0] == "proposta"


def test_ensino_medio_manda_o_video_e_nao_a_pergunta_da_proposta():
    msgs = [_m("user", "1 ano do medio", 0), _m("assistant", LINK_EM, 0.1)]
    passo, motivos = _vencido(msgs, 30.2)
    assert passo == "ensino_medio_video"
    # a fala do EM tem o link do valor, mas a proposta não dispara nela
    av = C.avaliar(
        _cfg(),
        msgs,
        {"ensino_medio_video": C.Envio("enviado", T0 + timedelta(minutes=30.2))},
        T0 + timedelta(minutes=45),
    )
    assert av.motivos["proposta"] == "sem_gatilho"


def test_ensino_medio_pela_mensagem_do_valor_sem_link():
    fala = "Mas, para que você tenha uma ideia, as mensalidades para o Ensino Médio não ficam abaixo de R$2.000,00."
    msgs = [_m("user", "e o valor?", 0), _m("assistant", fala, 0.1)]
    assert _vencido(msgs, 31)[0] == "ensino_medio_video"


def test_video_do_ensino_medio_ja_mandado_pela_ia_nao_repete():
    fala = (
        LINK_EM
        + "\n\nVc pode ver os detalhes e a qualidade do nosso ensino médio nesse video:\nhttps://youtu.be/7zjVB2Z1Ah4"
    )
    msgs = [_m("user", "medio", 0), _m("assistant", fala, 0.1)]
    passo, motivos = _vencido(msgs, 31)
    assert passo is None and motivos["ensino_medio_video"] == "ja_enviado"


def test_comparacao_sem_acento_e_sem_caixa():
    fala = "Mas as mensalidades para o Ensino Médio NAO FICAM ABAIXO DE R$2.000,00."
    assert _vencido([_m("user", "x", 0), _m("assistant", fala, 0.1)], 31)[0] == "ensino_medio_video"


def test_contato_respondeu_depois_do_link_cancela_a_proposta():
    msgs = [
        _m("user", "7", 0),
        _m("assistant", LINK_7, 0.1),
        _m("user", "vou ver", 5),
        _m("assistant", "Combinado!", 5.1),
    ]
    passo, motivos = _vencido(msgs, 31)
    assert passo is None and motivos["proposta"] == "respondeu_depois"


def test_link_reenviado_mais_tarde_arma_de_novo():
    msgs = [
        _m("user", "7", 0),
        _m("assistant", LINK_7, 0.1),
        _m("user", "e o valor?", 10),
        _m("assistant", LINK_7, 10.1),
    ]
    assert _vencido(msgs, 31)[0] is None  # 30 min do PRIMEIRO link não vale: houve resposta
    assert _vencido(msgs, 40.2)[0] == "proposta"


def test_equipe_escreveu_depois_do_link_cancela():
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1), _m("agent", "Oi, aqui é a Débora", 3)]
    assert _vencido(msgs, 31)[1]["proposta"] == "respondeu_depois"


def test_tour_sai_1h_depois_da_ultima_mensagem_do_contato():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1)]
    assert _vencido(msgs, 59.9)[0] is None
    assert _vencido(msgs, 60)[0] == "tour"


def test_tour_nao_sai_se_a_ia_nao_respondeu_o_contato():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1), _m("user", "alguém?", 5)]
    passo, motivos = _vencido(msgs, 70)
    assert passo is None and motivos["tour"] == "ia_nao_respondeu"


def test_tour_nao_sai_se_a_equipe_respondeu_o_contato():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1), _m("agent", "Oi! Sou a Débora", 2)]
    assert _vencido(msgs, 70)[1]["tour"] == "equipe_respondeu"


def test_mensagem_no_mesmo_segundo_conta_pela_ordem_de_gravacao():
    """A resposta da IA cai no mesmo segundo da pergunta: vale a ordem do log, não o relógio."""
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0)]
    assert _vencido(msgs, 60)[0] == "tour"


def test_caminho_completo_do_robo_antigo_proposta_tour_fechamento():
    """Família some depois do link: 30 min proposta, 1 h tour (texto + link), +30 min fechamento."""
    msgs = [_m("user", "7 ano", 0), _m("assistant", LINK_7, 0.1)]
    assert _vencido(msgs, 30.1)[0] == "proposta"
    msgs.append(_cb("proposta", "A proposta fez sentido?", 30.1))
    env = {"proposta": C.Envio("enviado", T0 + timedelta(minutes=30.1))}
    assert _vencido(msgs, 59.9, env)[0] is None
    assert _vencido(msgs, 60, env)[0] == "tour"
    msgs += [_cb("tour", "Temos muitas outras novidades", 60), _cb("tour", "https://youtu.be/yJ9lZV-6_P8", 60.02)]
    env["tour"] = C.Envio("enviado", T0 + timedelta(minutes=60.03))
    assert _vencido(msgs, 89.9, env)[0] is None
    assert _vencido(msgs, 90.02, env)[0] == "fechamento"  # conta do LINK do tour


def test_contato_respondeu_ao_tour_cancela_o_fechamento():
    msgs = [
        _m("user", "oi", 0),
        _m("assistant", ABERTURA, 0.1),
        _cb("tour", "Temos", 60),
        _cb("tour", "https://youtu.be/yJ9lZV-6_P8", 60),
    ]
    msgs.append(_m("user", "vi o vídeo", 70))
    env = {"tour": C.Envio("enviado", T0 + timedelta(minutes=60))}
    assert _vencido(msgs, 95, env)[1]["fechamento"] == "respondeu_depois"


def test_fechamento_nao_sai_sem_o_tour():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1)]
    falhou = {"tour": C.Envio("falhou", None)}
    passo, motivos = _vencido(msgs, 95, falhou)
    assert passo is None and motivos["fechamento"] == "passo_anterior_nao_saiu"


def test_callback_nao_vira_gatilho_dele_mesmo():
    """A mensagem do callback tem link do valor? Não arma a proposta: só fala da IA arma."""
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1), _cb("x", "https://www.ccda.com.br/valor-7_ano/", 61)]
    assert _vencido(msgs, 95)[1]["proposta"] == "sem_gatilho"


# ─── 3. Parada, uma vez só, atraso, cruzamento ───────────────────────────────


def test_uma_vez_por_conversa_por_passo():
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1)]
    env = {"proposta": C.Envio("falhou", None)}
    passo, motivos = _vencido(msgs, 31, env)
    assert passo is None and motivos["proposta"] == "ja_feito"


@pytest.mark.parametrize(
    "fala",
    [
        "Por favor, envie seu currículo em nosso site na área Trabalhe Conosco acessando o link abaixo.",
        "Esse WhatsApp é apenas para informação de matrículas novas, para outras informações, ligue 4 043 0461.",
        "Como esse é um assunto pedagógico, sugiro ligar no 4 043 0461.",
        "Ótimo! Pra qual horário vc agendou a visita?",
        "Obrigada pela confirmação! Te esperamos.",
    ],
)
def test_frase_que_encerra_cala_todos_os_passos(fala):
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1), _m("user", "x", 1), _m("assistant", fala, 1.1)]
    passo, motivos = _vencido(msgs, 70)
    assert passo is None and motivos == {"*": "encerrada"}


def test_modelo_de_visita_da_equipe_tambem_encerra():
    msgs = [
        _m(
            "agent",
            "Olá, Maria! Aqui é a Nathalia do CCDA. Passando para confirmar que sua visita está agendada para 12/11",
            -60,
            "Disparo · confirmacao",
        ),
        _m("user", "obrigada", 0),
        _m("assistant", "Obrigada! Se tiver alguma dúvida sobre a visita, é só me falar.", 0.1),
    ]
    assert _vencido(msgs, 70)[1] == {"*": "encerrada"}


def test_passo_vencido_ha_mais_que_a_tolerancia_nao_sai():
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1)]
    assert _vencido(msgs, 0.1 + 30 + 30)[0] == "proposta"  # no limite ainda vale
    passo, motivos = _vencido(msgs, 0.1 + 30 + 30.1)
    assert motivos["proposta"] == "atrasado"
    assert passo == "tour"  # o tour (1 h) ainda está no prazo


def test_dois_vencidos_juntos_saem_um_por_vez_com_intervalo():
    """IA desligada segurou a proposta; ela e o tour vencem juntos — sai a proposta, o tour espera."""
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1)]
    assert _vencido(msgs, 60.05)[0] == "proposta"
    msgs.append(_cb("proposta", "A proposta fez sentido?", 60.05))
    env = {"proposta": C.Envio("enviado", T0 + timedelta(minutes=60.05))}
    passo, motivos = _vencido(msgs, 61, env)
    assert passo is None and motivos["tour"] == "intervalo"
    assert _vencido(msgs, 70.1, env)[0] == "tour"


def test_desligado_nao_avalia_nada():
    cfg = _cfg({**CCDA, "ativo": False})
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1)]
    assert C.avaliar(cfg, msgs, {}, T0 + timedelta(minutes=31)).motivos == {"*": "desligado"}


def test_janela_de_24h_do_oficial():
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1)]
    assert C.janela_aberta(msgs, T0 + timedelta(hours=23, minutes=59))
    assert not C.janela_aberta(msgs, T0 + timedelta(hours=24))
    assert not C.janela_aberta([_m("agent", "modelo", 0)], T0)  # contato nunca escreveu: sem janela


# ─── 4. Texto e link separados ───────────────────────────────────────────────


def test_texto_com_link_vira_duas_mensagens_na_ordem():
    saida = C.separar_links(["Vc pode ver nesse vídeo: https://youtu.be/7zjVB2Z1Ah4", "Até já!"])
    assert saida == ["Vc pode ver nesse vídeo:", "https://youtu.be/7zjVB2Z1Ah4", "Até já!"]


def test_link_sozinho_e_texto_sem_link_ficam_como_estao():
    msgs = ["Temos muitas outras novidades.", "https://youtu.be/yJ9lZV-6_P8"]
    assert C.separar_links(msgs) == msgs


def test_pontuacao_colada_no_link_fica_no_texto():
    assert C.separar_links(["Veja https://youtu.be/x."]) == ["Veja.", "https://youtu.be/x"]


def test_nome_do_contato():
    assert C.com_nome("Oi, {nome}! Tudo bem?", "Maria Silva") == "Oi, Maria! Tudo bem?"
    assert C.com_nome("Oi, {nome}! Tudo bem?", None) == "Oi! Tudo bem?"


# ─── 5. O ciclo contra um banco de verdade (SQLite) ──────────────────────────

WA = "5511987654321"
TABELAS = [
    TaTenant,
    TaAgent,
    TaConnector,
    TaConversation,
    TaMessageLog,
    TaRuntimeParam,
    TaWaDescadastro,
    TaWaBloqueio,
    TaCallbackEnvio,
]


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


class _Db:
    """AsyncSession de mentira por cima de um SQLite em memória: a consulta roda de verdade."""

    def __init__(self, sessao):
        self.s = sessao

    async def execute(self, q, *a, **k):
        return self.s.execute(q, *a, **k)

    def add(self, obj):
        self.s.add(obj)

    async def commit(self):
        self.s.commit()

    async def rollback(self):
        self.s.rollback()

    async def get(self, modelo, id_):
        return self.s.get(modelo, id_)

    def get_bind(self):
        return self.s.get_bind()


@pytest.fixture
def sessao():
    motor = create_engine("sqlite://")
    Base.metadata.create_all(motor, tables=[m.__table__ for m in TABELAS])
    with Session(motor, expire_on_commit=False) as s:
        yield s
    motor.dispose()


@pytest.fixture
def envios(monkeypatch):
    """Envios pelo conector, gravados em vez de sair. `falhar` = posições (0, 1…) que falham."""
    reg = {"textos": [], "falhar": set()}

    async def _send(conn, chat, texto, imagem_url=None):
        i = len(reg["textos"])
        reg["textos"].append((conn.id, chat, texto))
        return i not in reg["falhar"]

    monkeypatch.setattr(proactive, "send_text_via_connector", _send)
    monkeypatch.setattr(C, "PAUSA_ENTRE_MENSAGENS_S", 0)
    C._avisados.clear()
    return reg


def _semear(s, *, falas, kind="whatsapp_cloud", status="active", ia_ligada=True, modo="agente", cfg=None, agora=None):
    """Tenant 17, agente 26, número 56, uma conversa com as falas [(role, texto, minutos_atras[, model_used])]."""
    agora = agora or datetime.utcnow()
    s.add(TaTenant(id=17, nome="CCDA", email="ccda@x"))
    s.add(TaAgent(id=26, tenant_id=17, nome="Cinthia", active=True, template_kind=""))
    s.add(TaConnector(id=56, agent_id=26, kind=kind, config_json_enc="x", enabled=True, modo=modo, ia_ligada=ia_ligada))
    s.add(
        TaRuntimeParam(escopo="agent", escopo_id=26, key="callbacks", value=json.dumps(cfg or BASE, ensure_ascii=False))
    )
    ultima_user = min((f[2] for f in falas if f[0] == "user"), default=0)
    s.add(
        TaConversation(
            id=500,
            agent_id=26,
            connector_kind=kind,
            external_id=WA,
            connector_id=56,
            status=status,
            contact_name="Maria Silva",
            msg_count=len(falas),
            last_message_at=agora - timedelta(minutes=ultima_user),
        )
    )
    s.commit()
    for role, texto, atras, *mu in falas:
        s.add(
            TaMessageLog(
                conversation_id=500,
                role=role,
                content=texto,
                model_used=mu[0] if mu else None,
                created_at=agora - timedelta(minutes=atras),
            )
        )
        s.commit()  # um commit por fala: o id segue a ordem


def _log(s):
    return [
        (m.role, m.model_used, m.content) for m in s.execute(select(TaMessageLog).order_by(TaMessageLog.id)).scalars()
    ]


def _linhas(s):
    return [
        (r.passo, r.status, r.motivo) for r in s.execute(select(TaCallbackEnvio).order_by(TaCallbackEnvio.id)).scalars()
    ]


def test_ciclo_manda_a_proposta_grava_na_conversa_e_nao_repete(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["enviados"] == 1
    assert envios["textos"] == [(56, WA, CCDA["passos"][1]["mensagens"][0])]
    assert _log(sessao)[-1] == ("assistant", "Callback · proposta", CCDA["passos"][1]["mensagens"][0])
    assert _linhas(sessao) == [("proposta", "enviado", None)]
    r = _rodar(C.rodar_ciclo(_Db(sessao)))  # minuto seguinte
    assert r["enviados"] == 0 and len(envios["textos"]) == 1


def test_ciclo_tour_sai_em_duas_mensagens_texto_e_link(sessao, envios):
    _semear(sessao, falas=[("user", "oi", 61), ("assistant", ABERTURA, 60.9)])
    _rodar(C.rodar_ciclo(_Db(sessao)))
    assert [t for _c, _w, t in envios["textos"]] == CCDA["passos"][2]["mensagens"]
    assert [x[1] for x in _log(sessao)[-2:]] == ["Callback · tour", "Callback · tour"]
    # 31 min depois: o fechamento, contado do link do tour
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=datetime.utcnow() + timedelta(minutes=31)))
    assert r["enviados"] == 1 and envios["textos"][-1][2] == CCDA["passos"][3]["mensagens"][0]
    assert _linhas(sessao) == [("tour", "enviado", None), ("fechamento", "enviado", None)]


def test_ciclo_cascata_ignora_o_callback_ao_ler_a_ultima_fala(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    _rodar(C.rodar_ciclo(_Db(sessao)))
    assert _rodar(scheduler._ultima_fala_do_agente(_Db(sessao), 500)) == LINK_7


@pytest.mark.parametrize(
    ("kw", "motivo"),
    [
        ({"ia_ligada": False}, "ia_desligada_ou_fora_do_horario"),
        ({"modo": "registro"}, "numero_em_registro"),
    ],
)
def test_ciclo_numero_sem_ia_nao_manda_nem_consome_o_passo(sessao, envios, kw, motivo):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)], **kw)
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["enviados"] == 0 and r["bloqueados"] == {motivo: 1}
    assert envios["textos"] == [] and _linhas(sessao) == []  # religou no prazo: ainda sai


def test_ciclo_conversa_assumida_nao_entra(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)], status="handed_off")
    assert _rodar(C.rodar_ciclo(_Db(sessao)))["conversas"] == 0
    assert envios["textos"] == []


def test_ciclo_contato_com_outra_conversa_assumida_nao_recebe(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    sessao.add(
        TaConversation(
            id=499,
            agent_id=26,
            connector_kind="whatsapp_cloud",
            external_id=WA,
            connector_id=56,
            status="handed_off",
            msg_count=9,
            last_message_at=datetime.utcnow() - timedelta(days=1),
        )
    )
    sessao.commit()
    assert _rodar(C.rodar_ciclo(_Db(sessao)))["conversas"] == 0
    assert envios["textos"] == []


def test_ciclo_descadastrado_nao_recebe(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    sessao.add(TaWaDescadastro(tenant_id=17, numero="551187654321", chave="1187654321", texto="Parar Mensagem"))
    sessao.commit()
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["bloqueados"] == {"descadastrado": 1} and envios["textos"] == []


def test_ciclo_numero_bloqueado_nao_recebe(sessao, envios):
    # 22/12/2026 (CCDA): a equipe bloqueou o número no oficial — nenhum lembrete sai, sem perguntar à Meta.
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    conn = sessao.query(TaConnector).first()
    sessao.add(TaWaBloqueio(tenant_id=17, connector_id=conn.id, numero=WA, chave="1187654321", quem="Augusto"))
    sessao.commit()
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["bloqueados"] == {"bloqueado": 1} and envios["textos"] == []


def test_ciclo_contato_descartado_no_crm_nao_recebe(sessao, envios, monkeypatch):
    # 22/12/2026 (CCDA): card perdido como «Clicou errado» (ou na lixeira) e nenhum aberto — o CRM diz «descartado».
    async def _descartado(_db, _conv):
        return True

    monkeypatch.setattr(C, "_contato_descartado", _descartado)
    _semear(sessao, falas=[("user", "oi", 61), ("assistant", ABERTURA, 60.9)])
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["bloqueados"] == {"contato_descartado": 1} and envios["textos"] == []


def test_ciclo_oficial_fora_da_janela_de_24h_nao_manda_e_loga(sessao, envios, caplog):
    longo = {
        **BASE,
        "tolerancia_min": 120,
        "passos": [
            {"id": "tarde", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 1440, "mensagens": ["Oi de novo"]}
        ],
    }
    _semear(sessao, falas=[("user", "oi", 24 * 60 + 5), ("assistant", ABERTURA, 24 * 60 + 4.9)], cfg=longo)
    with caplog.at_level("INFO", logger="services.callbacks"):
        r = _rodar(C.rodar_ciclo(_Db(sessao)))
        _rodar(C.rodar_ciclo(_Db(sessao)))  # o aviso não se repete a cada minuto
    assert r["bloqueados"] == {"janela_24h_fechada": 1} and envios["textos"] == []
    assert sum("janela_24h_fechada" in m for m in caplog.messages) == 1


def test_ciclo_baileys_nao_tem_janela_de_24h(sessao, envios):
    longo = {
        **BASE,
        "tolerancia_min": 120,
        "passos": [
            {"id": "tarde", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 1440, "mensagens": ["Oi de novo"]}
        ],
    }
    _semear(
        sessao, falas=[("user", "oi", 24 * 60 + 5), ("assistant", ABERTURA, 24 * 60 + 4.9)], cfg=longo, kind="whatsapp"
    )
    assert _rodar(C.rodar_ciclo(_Db(sessao)))["enviados"] == 1


def test_ciclo_visita_marcada_no_crm_nao_recebe(sessao, envios, monkeypatch):
    async def _ctx(_db, _conv):
        return {"visita_marcada": True}

    monkeypatch.setattr(scheduler, "_cascata_contexto", _ctx)
    _semear(sessao, falas=[("user", "oi", 61), ("assistant", ABERTURA, 60.9)])
    r = _rodar(C.rodar_ciclo(_Db(sessao)))
    assert r["bloqueados"] == {"visita_marcada": 1} and envios["textos"] == []


def test_ciclo_falha_no_link_nao_repete_e_nao_arma_o_fechamento(sessao, envios):
    envios["falhar"] = {1}  # o texto sai, o link falha
    _semear(sessao, falas=[("user", "oi", 61), ("assistant", ABERTURA, 60.9)])
    _rodar(C.rodar_ciclo(_Db(sessao)))
    assert _linhas(sessao) == [("tour", "falhou", "envio_parcial")]
    assert [x[2] for x in _log(sessao) if x[1]] == [CCDA["passos"][2]["mensagens"][0]]
    _rodar(C.rodar_ciclo(_Db(sessao), agora=datetime.utcnow() + timedelta(minutes=31)))
    assert len(envios["textos"]) == 2  # nada novo: nem tour de novo, nem fechamento


def test_ciclo_falha_no_primeiro_envio_nao_grava_mensagem(sessao, envios):
    envios["falhar"] = {0}
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    _rodar(C.rodar_ciclo(_Db(sessao)))
    assert _linhas(sessao) == [("proposta", "falhou", "envio_falhou")]
    assert all(x[1] is None for x in _log(sessao))


def test_ciclo_passo_ja_reservado_por_outro_processo_nao_sai(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    sessao.add(TaCallbackEnvio(conversation_id=500, agent_id=26, passo="proposta", status="enviando"))
    sessao.commit()
    assert _rodar(C.rodar_ciclo(_Db(sessao)))["enviados"] == 0 and envios["textos"] == []


def test_ciclo_corrida_na_reserva_nao_manda_duas_vezes(sessao, envios, monkeypatch):
    """Dois containers no deploy: os dois avaliam «vencido»; o único da tabela deixa só um enviar."""
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])

    async def _nada_enviado(_db, _cid):
        return {}  # o outro processo ainda não tinha gravado quando este leu

    monkeypatch.setattr(C, "_enviados", _nada_enviado)
    _rodar(C.rodar_ciclo(_Db(sessao)))
    _rodar(C.rodar_ciclo(_Db(sessao)))
    assert len(envios["textos"]) == 1 and _linhas(sessao) == [("proposta", "enviado", None)]


def test_ciclo_sem_configuracao_nao_olha_conversa(sessao, envios):
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)])
    sessao.query(TaRuntimeParam).delete()
    sessao.commit()
    assert _rodar(C.rodar_ciclo(_Db(sessao))) == {"conversas": 0, "enviados": 0, "bloqueados": {}}


# ─── 6. Quem recebe (12/11/2026) ─────────────────────────────────────────────
# Na véspera o CCDA mandou «visita_perdida_reagendar» a 87 famílias de visita perdida. Das que
# responderam, duas já tinham matriculado, uma escolheu outra escola e duas eram resposta automática
# do WhatsApp comercial do pai — e o tour sairia para todas. Os textos abaixo são as falas reais.

DISPARO = (
    "Olá, Julio! Tudo bem? Aqui é a Nathalia, do CCDA 📚 Vi que vocês não conseguiram vir na visita que estava "
    "agendada, e sentimos a sua falta por aqui. Ainda tenho alguns horários disponíveis em nossa agenda. Segue um "
    "link com os dias, é bem rápido e simples para reagendar: 📅 https://www.ccda.com.br/agendamento-de-visita/ "
    "Algum desses dias fica bom para você?"
)
RESPOSTA_AUTOMATICA = "Olá! Seja bem vindo a Leo Madeiras Diadema ✨ Não estamos disponíveis no momento mas te retorno assim que possivel."
SEM_LINK = "Oi, Jessica! Aqui é a Nathalia, do CCDA. Para qual ano você gostaria de informações?"


def test_marcas_de_modelo_sao_as_do_disparo_oficial():
    from services import disparo_oficial

    assert C.MARCAS_MODELO == (disparo_oficial.MARCA_DISPARO, disparo_oficial.MARCA_MODELO)


@pytest.mark.parametrize("marca", ["Disparo · visita_perdida_reagendar", "Modelo · visita_perdida_reagendar"])
def test_quem_respondeu_ao_modelo_nao_recebe_tour_nem_fechamento(marca):
    msgs = [_m("agent", DISPARO, -5, marca), _m("user", RESPOSTA_AUTOMATICA, 0), _m("assistant", SEM_LINK, 0.1)]
    for cfg in (_cfg(), _cfg(CCDA)):
        passo, motivos = _vencido(msgs, 61, cfg=cfg)
        assert passo is None
        assert motivos["tour"] == motivos["fechamento"] == "aberta_por_nos"


def test_conversa_do_contato_reaberta_por_modelo_nao_recebe_tour():
    """Conversa 1337: o contato abriu, recebeu o valor, depois a equipe mandou o modelo e ele respondeu."""
    msgs = [
        _m("user", "Boa noite", 0),
        _m("assistant", ABERTURA, 0.1),
        _m("user", "8", 3),
        _m("assistant", LINK_7, 3.1),
        _m("agent", DISPARO, 70, "Modelo · visita_perdida_reagendar"),
        _m("user", "Neste momento não tenho interesse.", 95),
        _m("assistant", "Tudo bem, se precisar de mais informações no futuro, estou aqui para ajudar.", 95.1),
    ]
    assert not C.aberta_pelo_contato(msgs)
    assert _vencido(msgs, 156, cfg=_cfg(CCDA))[1]["tour"] == "aberta_por_nos"


def test_equipe_que_abre_a_conversa_tambem_conta_como_nossa():
    msgs = [_m("agent", "Oi, aqui é a Débora do CCDA", 0), _m("user", "oi", 5), _m("assistant", ABERTURA, 5.1)]
    assert _vencido(msgs, 66)[1]["tour"] == "aberta_por_nos"


def test_conversa_aberta_pelo_contato_continua_recebendo():
    msgs = [_m("user", "7 ano", 0), _m("assistant", LINK_7, 0.1), _m("user", "vou ver", 5), _m("assistant", "Ok!", 5.1)]
    assert C.aberta_pelo_contato(msgs)
    assert _vencido(msgs, 65, cfg=_cfg(CCDA))[0] == "tour"


def test_callback_nosso_nao_tira_a_conversa_do_contato():
    msgs = [_m("user", "7 ano", 0), _m("assistant", LINK_7, 0.1), _cb("proposta", "A proposta fez sentido?", 30.1)]
    assert C.aberta_pelo_contato(msgs)


def test_fala_do_agente_ainda_sai_em_conversa_aberta_por_modelo():
    """A trava vale por padrão só para os passos de silêncio: o valor pedido depois do modelo segue o caminho."""
    msgs = [_m("agent", DISPARO, -5, "Disparo · visita_perdida_reagendar"), _m("user", "7 ano", 0)]
    msgs.append(_m("assistant", LINK_7, 0.1))
    assert _vencido(msgs, 30.2, cfg=_cfg(CCDA))[0] == "proposta"


def test_padrao_da_trava_por_tipo_de_gatilho_e_explicito_vence():
    bruto = {
        "passos": [
            {"id": "fala", "gatilho": {"tipo": "fala_do_agente", "contem": ["x"]}, "atraso_min": 5, "mensagens": ["a"]},
            {"id": "silencio", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 60, "mensagens": ["b"]},
            {
                "id": "depois",
                "gatilho": {"tipo": "depois_do_passo", "passo": "silencio"},
                "atraso_min": 5,
                "mensagens": ["c"],
            },
        ]
    }
    cfg = _cfg(bruto)
    assert [p.so_conversa_iniciada_pelo_contato for p in cfg.passos] == [False, True, True]
    bruto["passos"][0]["so_conversa_iniciada_pelo_contato"] = True
    bruto["passos"][1]["so_conversa_iniciada_pelo_contato"] = False
    cfg = _cfg(bruto)
    assert [p.so_conversa_iniciada_pelo_contato for p in cfg.passos] == [True, False, True]
    msgs = [_m("agent", DISPARO, -5, "Disparo · x"), _m("user", "oi", 0), _m("assistant", SEM_LINK, 0.1)]
    assert _vencido(msgs, 61, cfg=cfg)[0] == "silencio"  # desligada de propósito no passo


def test_aberta_vinda_do_banco_vale_sobre_o_historico_cortado():
    """Conversa longa: as últimas mensagens lidas podem começar no meio. O ciclo confere no banco."""
    cfg = _cfg()
    so_o_fim = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1)]
    agora = T0 + timedelta(minutes=61)
    assert C.avaliar(cfg, so_o_fim, {}, agora, aberta=False).motivos["tour"] == "aberta_por_nos"
    fim_com_ia_antes = [_m("assistant", "...", -1), *so_o_fim]
    assert C.avaliar(cfg, fim_com_ia_antes, {}, agora, aberta=True).vencido.passo.id == "tour"


def test_tour_do_ccda_exige_o_link_do_valor():
    sem_valor = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1)]
    passo, motivos = _vencido(sem_valor, 61, cfg=_cfg(CCDA))
    # sem o valor, quem sai é a saudação repetida (16/11), não o tour
    assert passo == "saudacao_1" and motivos["tour"] == "sem_fala_exigida"
    com_valor = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1), _m("user", "vou ver", 5), _m("assistant", "Ok", 5.1)]
    assert _vencido(com_valor, 65.1, cfg=_cfg(CCDA))[0] == "tour"


@pytest.mark.parametrize("role", ["callback", "agent"])
def test_exigencia_de_fala_so_conta_a_ia(role):
    """O link do valor num callback nosso ou numa mensagem da equipe não abre o tour: só a fala da IA."""
    link = "Segue o valor: https://www.ccda.com.br/valor-7_ano/"
    fala = _cb("x", link, 1) if role == "callback" else _m("agent", link, 1)
    msgs = [_m("user", "oi", 0), _m("assistant", ABERTURA, 0.1), fala]
    assert _vencido(msgs, 61, cfg=_cfg(CCDA))[1]["tour"] == "sem_fala_exigida"


def test_exige_passo_so_sai_depois_do_passo_enviado():
    bruto = {
        "passos": [
            {
                "id": "a",
                "gatilho": {"tipo": "fala_do_agente", "contem": ["valor-"]},
                "atraso_min": 30,
                "mensagens": ["x"],
            },
            {
                "id": "b",
                "gatilho": {"tipo": "silencio_do_contato"},
                "exige_passo": "a",
                "atraso_min": 60,
                "mensagens": ["y"],
            },
        ]
    }
    cfg = _cfg(bruto)
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1)]
    assert _vencido(msgs, 61, cfg=cfg)[1]["b"] == "sem_passo_exigido"  # «a» venceu e passou do prazo
    falhou = {"a": C.Envio("falhou", None)}
    assert _vencido(msgs, 61, falhou, cfg=cfg)[1]["b"] == "sem_passo_exigido"
    msgs.append(_cb("a", "x", 30.1))
    enviado = {"a": C.Envio("enviado", T0 + timedelta(minutes=30.1))}
    assert _vencido(msgs, 60, enviado, cfg=cfg)[0] == "b"


@pytest.mark.parametrize(
    ("passo_extra", "pedaco"),
    [
        ({"so_conversa_iniciada_pelo_contato": "sim"}, "so_conversa_iniciada_pelo_contato"),
        ({"exige_passo": "nao_existe"}, "exige_passo"),
        ({"exige_passo": "x"}, "exige_passo"),  # ele mesmo
        ({"exige_fala_do_agente": []}, "exige_fala_do_agente"),
        ({"exige_fala_do_agente": "valor-"}, "exige_fala_do_agente"),
    ],
)
def test_trava_invalida_derruba_o_passo(passo_extra, pedaco):
    passo = {"id": "x", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 60, "mensagens": ["a"]}
    cfg, erros = C.carregar_config({"passos": [{**passo, **passo_extra}]})
    assert cfg is None and any(pedaco in e for e in erros), erros


def test_exigencia_de_passo_invalido_e_avisada():
    bruto = {
        "passos": [
            {"id": "a", "gatilho": {"tipo": "silencio_do_contato"}, "atraso_min": 60, "mensagens": []},
            {
                "id": "b",
                "gatilho": {"tipo": "silencio_do_contato"},
                "exige_passo": "a",
                "atraso_min": 60,
                "mensagens": ["y"],
            },
        ]
    }
    cfg, erros = C.carregar_config(bruto)
    assert [p.id for p in cfg.passos] == ["b"] and any("depende de «a»" in e for e in erros)


@pytest.mark.parametrize(
    "fala",
    [
        # conversas 1349 e 1417 (já matriculadas) e 1393 (outra escola), como o agente 26 respondeu
        "Que ótimo saber que você já fez a matrícula do seu filho, Julio! Para assuntos relacionados a alunos já "
        "matriculados, você pode entrar em contato com a secretaria pelo telefone 4 043 0461.",
        "Que ótimo, Bárbara! Fico muito feliz em saber que você já fez a matrícula. Seja bem-vinda ao CCDA!",
        "Entendo, Juscilene. Espero que tudo dê certo com a nova escola. Se no futuro você quiser conhecer mais "
        "sobre o CCDA, estaremos de braços abertos para recebê-los.",
        "Que pena! Espero que a outra escola atenda bem vocês.",
    ],
)
def test_familia_matriculada_ou_de_outra_escola_encerra(fala):
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1), _m("user", "x", 1), _m("assistant", fala, 1.1)]
    assert _vencido(msgs, 70, cfg=_cfg(CCDA))[1] == {"*": "encerrada"}


@pytest.mark.parametrize(
    "fala",
    [
        # respostas comuns de venda do agente 26 (e o modelo do disparo): não podem encerrar
        "Entendo! Para garantir o agendamento, você pode ligar para a secretaria do colégio no número 4 043 0461.",
        "Para matricular no Jardim I, a criança precisa ter 4 anos completos até 31 de março de 2027. Como seu filho "
        "tem 3 anos, ele ainda não pode ser matriculado.",
        "Antes de matricular o seu filho(a) em qualquer outro Colégio, venha nos fazer uma visita, sem compromisso.",
        "Atenção: existe outro colégio abaixo do nosso, não confunda. 😊",
        DISPARO,
    ],
)
def test_resposta_comum_de_venda_nao_encerra(fala):
    msgs = [_m("user", "7", 0), _m("assistant", LINK_7, 0.1), _m("user", "x", 1), _m("assistant", fala, 1.1)]
    assert "*" not in _vencido(msgs, 70, cfg=_cfg(CCDA))[1]


def _brasilia(dia, hhmm):
    """Hora de Brasília (UTC-3, sem horário de verão desde 2019) → UTC sem fuso, como o ciclo usa."""
    h, m = map(int, hhmm.split(":"))
    return datetime(2026, 11, dia, h, m) + timedelta(hours=3)


@pytest.mark.parametrize(
    ("hhmm", "dentro"),
    [("07:59", False), ("08:00", True), ("12:00", True), ("21:29", True), ("21:30", False), ("23:20", False)],
)
def test_janela_08h_as_21h30_de_brasilia(hhmm, dentro):
    janela = _cfg(CCDA).janela
    assert C.dentro_da_janela(janela, _brasilia(12, hhmm)) is dentro
    assert C.dentro_da_janela(None, _brasilia(12, hhmm))  # sem janela: qualquer hora


def test_passo_que_vence_fora_da_janela_nao_sai_nem_depois():
    """Proposta vence 21:40: não sai; às 08:00 já passou da tolerância. Não fica guardada."""
    cfg = _cfg(CCDA)
    link = _brasilia(12, "21:10")
    msgs = [C.Msg("user", "7", None, link), C.Msg("assistant", LINK_7, None, link)]
    av = C.avaliar(cfg, msgs, {}, _brasilia(12, "21:40"))
    assert av.vencido is None and av.motivos["proposta"] == "fora_da_janela"
    assert C.avaliar(cfg, msgs, {}, _brasilia(13, "08:00")).motivos["proposta"] == "atrasado"


def test_passo_que_vence_antes_das_8h_sai_as_8h_se_ainda_no_prazo():
    cfg = _cfg(CCDA)
    link = _brasilia(12, "07:15")
    msgs = [C.Msg("user", "7", None, link), C.Msg("assistant", LINK_7, None, link)]
    assert C.avaliar(cfg, msgs, {}, _brasilia(12, "07:45")).motivos["proposta"] == "fora_da_janela"
    assert C.avaliar(cfg, msgs, {}, _brasilia(12, "08:00")).vencido.passo.id == "proposta"


@pytest.mark.parametrize(
    ("janela", "pedaco"),
    [
        ("08:00-21:30", "janela"),
        ({"inicio": "8h", "fim": "21:30"}, "HH:MM"),
        ({"inicio": "21:30", "fim": "08:00"}, "antes do fim"),
        ({"inicio": "08:00", "fim": "21:30", "tz": "Brasil/Diadema"}, "fuso"),
    ],
)
def test_janela_invalida_derruba_a_configuracao(janela, pedaco):
    """Janela ilegível ignorada = mandar a qualquer hora. Melhor não mandar nada e avisar."""
    cfg, erros = C.carregar_config({**CCDA, "janela": janela})
    assert cfg is None and any(pedaco in e for e in erros), erros


# ─── 7. Quem recebe, no ciclo ────────────────────────────────────────────────

MEIO_DIA = _brasilia(12, "12:00")


def test_ciclo_quem_respondeu_ao_disparo_nao_recebe_o_tour(sessao, envios):
    _semear(
        sessao,
        falas=[
            ("agent", DISPARO, 70, "Disparo · visita_perdida_reagendar"),
            ("user", "Sexta feira ok", 61),
            ("assistant", "Para garantir o horário, é só escolher no link.", 60.9),
        ],
        cfg=CCDA,
        agora=MEIO_DIA,
    )
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=MEIO_DIA))
    assert r["enviados"] == 0 and envios["textos"] == [] and _linhas(sessao) == []


def test_ciclo_ccda_manda_o_tour_a_quem_abriu_e_recebeu_o_valor(sessao, envios):
    _semear(
        sessao,
        falas=[("user", "7 ano", 95), ("assistant", LINK_7, 94.9), ("user", "vou ver", 61), ("assistant", "Ok!", 60.9)],
        cfg=CCDA,
        agora=MEIO_DIA,
    )
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=MEIO_DIA))
    assert r["enviados"] == 1 and [t for _c, _w, t in envios["textos"]] == CCDA["passos"][2]["mensagens"]


def test_ciclo_fora_da_janela_nao_manda_nem_reserva(sessao, envios):
    noite = _brasilia(12, "22:00")
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)], cfg=CCDA, agora=noite)
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=noite))
    assert r["enviados"] == 0 and envios["textos"] == [] and _linhas(sessao) == []


@pytest.mark.parametrize(
    ("primeira", "sai"),
    [(("agent", DISPARO, 200, "Disparo · x"), False), (("user", "oi", 200), True)],
)
def test_ciclo_conversa_longa_confere_quem_abriu_no_banco(sessao, envios, monkeypatch, primeira, sai):
    """O ciclo lê as últimas N mensagens; a 1ª da conversa (o disparo) ficou de fora do que leu."""
    monkeypatch.setattr(C, "LIMITE_HISTORICO", 2)
    _semear(
        sessao,
        falas=[primeira, ("assistant", "Oi!", 150), ("user", "tudo bem?", 61), ("assistant", "Tudo!", 60.9)],
        agora=MEIO_DIA,
    )
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=MEIO_DIA))
    assert (r["enviados"] == 1) is sai


# ─── 8. Dias da semana na janela e o tour do Ensino Médio (12/11/2026) ───────


def test_tour_do_ccda_tambem_abre_pela_frase_do_valor_do_ensino_medio():
    """O Ensino Médio não manda link do valor: a frase do preço é o caminho da proposta dele."""
    fala = "Para que você tenha uma ideia, as mensalidades para o Ensino Médio não ficam abaixo de R$2.000,00."
    msgs = [_m("user", "e o médio?", 0), _m("assistant", fala, 0.1), _m("user", "vou ver", 5)]
    msgs.append(_m("assistant", "Combinado!", 5.1))
    passo, motivos = _vencido(msgs, 65.1, cfg=_cfg(CCDA))
    assert passo == "tour" and motivos["ensino_medio_video"] == "respondeu_depois"


@pytest.mark.parametrize(
    ("dia", "hhmm", "dentro"),
    [
        (12, "12:00", True),  # quinta
        (13, "21:00", True),  # sexta 21:00 em Brasília = sábado 00:00 em UTC: vale o dia do fuso
        (13, "21:30", False),  # sexta, fora do horário
        (14, "12:00", False),  # sábado
        (15, "12:00", False),  # domingo
        (16, "08:00", True),  # segunda
    ],
)
def test_janela_do_ccda_so_em_dia_util(dia, hhmm, dentro):
    assert C.dentro_da_janela(_cfg(CCDA).janela, _brasilia(dia, hhmm)) is dentro


def test_janela_sem_dias_vale_todos_os_dias():
    sem_dias = {k: v for k, v in CCDA["janela"].items() if k != "dias"}
    janela = _cfg({**CCDA, "janela": sem_dias}).janela
    assert janela.dias is None
    assert all(C.dentro_da_janela(janela, _brasilia(d, "12:00")) for d in range(12, 19))


def test_passo_que_vence_no_fim_de_semana_nao_sai_nem_na_segunda():
    """Proposta vence sábado 12:00: não sai; na segunda já passou da tolerância. Não fica guardada."""
    cfg = _cfg(CCDA)
    link = _brasilia(14, "11:30")
    msgs = [C.Msg("user", "7", None, link), C.Msg("assistant", LINK_7, None, link)]
    av = C.avaliar(cfg, msgs, {}, _brasilia(14, "12:00"))
    assert av.vencido is None and av.motivos["proposta"] == "fora_da_janela"
    assert C.avaliar(cfg, msgs, {}, _brasilia(16, "08:00")).motivos["proposta"] == "atrasado"


@pytest.mark.parametrize("dias", [[], [0], [8], "1-5", [1, "2"], [True], [1.0], {"seg": 1}])
def test_dias_ilegiveis_derrubam_a_configuracao(dias):
    cfg, erros = C.carregar_config({**CCDA, "janela": {**CCDA["janela"], "dias": dias}})
    assert cfg is None and any("janela.dias" in e for e in erros), erros


def test_ciclo_no_sabado_nao_manda_nem_reserva(sessao, envios):
    sabado = _brasilia(14, "12:00")
    _semear(sessao, falas=[("user", "7 ano", 31), ("assistant", LINK_7, 30.9)], cfg=CCDA, agora=sabado)
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=sabado))
    assert r["enviados"] == 0 and envios["textos"] == [] and _linhas(sessao) == []


# ─── 9. Quem só recebeu a saudação (16/11/2026) ──────────────────────────────
# Pedido do CCDA: a família escreveu (provável clique errado no anúncio), recebeu «Oi meu nome é
# Nathalia… Para qual ano vc gostaria de informações?» e não respondeu mais. Repete a saudação em 1 h,
# de novo 1 h depois e, 3 h depois, avisa que entendemos que não há interesse.

SAUDACAO = (
    "Oi meu nome é Nathalia trabalho no relacionamento com os pais aqui no CCDA. "
    "Para qual ano vc gostaria de informações?"
)
SEM_RETORNO = (
    "Recebemos a mensagem acima enviada do seu telefone, por isso estamos retornando o contato, mas como não "
    "tivemos retorno, entendemos que você não tenha mais interesse em nossos serviços, ficamos à disposição."
)


# Só os três passos novos e sem a janela: isola a regra da saudação dos passos do valor e deixa o ciclo
# rodar no relógio de verdade (o envio carimba a hora real, e o passo seguinte conta dela).
SO_SAUDACAO = {k: v for k, v in CCDA.items() if k != "janela"}
SO_SAUDACAO["passos"] = CCDA["passos"][4:]


def _enviado(minutos):
    return C.Envio("enviado", T0 + timedelta(minutes=minutos))


def test_saudacao_configuracao_com_o_texto_do_cliente():
    cfg = _cfg(CCDA)
    s1, s2, fim = cfg.passos[4:]
    assert s1.gatilho.tipo == "fala_do_agente" and s1.gatilho.primeira_resposta is True
    assert s1.pular_se_ja_enviado == ("ccda.com.br/valor-", "não ficam abaixo de R$2.000")
    assert (s2.gatilho.passo, fim.gatilho.passo) == ("saudacao_1", "saudacao_2")
    assert [p.atraso_min for p in (s1, s2, fim)] == [60, 60, 180]
    assert s1.mensagens == s2.mensagens == (SAUDACAO,)
    assert fim.mensagens == (SEM_RETORNO,)


def test_saudacao_caminho_inteiro_1h_1h_3h():
    """T0 = quarta 11/11, 11:00 de Brasília: os três cabem na janela (o último sai às 16:00)."""
    cfg = _cfg(CCDA)
    msgs = [_m("user", "Olá! Tenho interesse e queria mais informações, por favor.", 0), _m("assistant", SAUDACAO, 0.1)]
    assert _vencido(msgs, 60, cfg=cfg)[1]["saudacao_1"] == "aguardando"
    assert _vencido(msgs, 60.1, cfg=cfg)[0] == "saudacao_1"
    msgs.append(_cb("saudacao_1", SAUDACAO, 60.1))
    env = {"saudacao_1": _enviado(60.1)}
    assert _vencido(msgs, 120, env, cfg=cfg)[1]["saudacao_2"] == "aguardando"
    assert _vencido(msgs, 120.1, env, cfg=cfg)[0] == "saudacao_2"
    msgs.append(_cb("saudacao_2", SAUDACAO, 120.1))
    env["saudacao_2"] = _enviado(120.1)
    assert _vencido(msgs, 300, env, cfg=cfg)[1]["sem_retorno"] == "aguardando"
    assert _vencido(msgs, 300.1, env, cfg=cfg)[0] == "sem_retorno"
    msgs.append(_cb("sem_retorno", SEM_RETORNO, 300.1))
    env["sem_retorno"] = _enviado(300.1)
    # depois do aviso, mais nada: nem o tour (não houve valor) nem outra volta da saudação
    passo, motivos = _vencido(msgs, 400, env, cfg=cfg)
    assert passo is None and motivos["tour"] == "sem_fala_exigida"


def test_saudacao_com_as_palavras_da_outra_frase_da_persona():
    fala = (
        "Oi, eu sou a Nathalia, trabalho no relacionamento com os pais no CCDA. Qual é o seu nome? "
        "E pra qual série você deseja receber informações"
    )
    msgs = [_m("user", "oi", 0), _m("assistant", fala, 0.1)]
    assert _vencido(msgs, 60.1, cfg=_cfg(CCDA))[0] == "saudacao_1"


@pytest.mark.parametrize("quem", ["user", "agent"])
def test_saudacao_nao_repete_se_alguem_escreveu_depois(quem):
    msgs = [_m("user", "oi", 0), _m("assistant", SAUDACAO, 0.1), _m(quem, "?", 3)]
    passo, motivos = _vencido(msgs, 61, cfg=_cfg(CCDA))
    assert passo is None and motivos["saudacao_1"] == "respondeu_depois"


def test_resposta_a_primeira_saudacao_para_a_segunda():
    cfg = _cfg(CCDA)
    msgs = [
        _m("user", "oi", 0),
        _m("assistant", SAUDACAO, 0.1),
        _cb("saudacao_1", SAUDACAO, 60.1),
        _m("user", "2 ano", 70),
        _m("assistant", "Do Fundamental ou do Médio?", 70.1),
    ]
    passo, motivos = _vencido(msgs, 121, {"saudacao_1": _enviado(60.1)}, cfg=cfg)
    assert passo is None and motivos["saudacao_2"] == "respondeu_depois"


def test_nathalia_se_apresentando_no_meio_da_conversa_nao_repete_a_saudacao():
    """Quem já disse o ano não pode receber «Para qual ano…?» porque a IA se apresentou de novo."""
    msgs = [
        _m("user", "oi", 0),
        _m("assistant", SAUDACAO, 0.1),
        _m("user", "7 ano", 2),
        _m("assistant", "Perfeito! Vou te passar as informações do 7º ano.", 2.1),
        _m("user", "quem está falando?", 5),
        _m("assistant", "Sou a Nathalia, trabalho no relacionamento com os pais aqui no CCDA.", 5.1),
    ]
    passo, motivos = _vencido(msgs, 66, cfg=_cfg(CCDA))
    assert passo is None and motivos["saudacao_1"] == "respondeu_depois"


@pytest.mark.parametrize("valor", [LINK_7, "Para o Ensino Médio as mensalidades não ficam abaixo de R$2.000,00."])
def test_saudacao_nao_repete_se_a_ia_ja_mandou_o_valor_na_primeira_resposta(valor):
    msgs = [_m("user", "quanto custa o 7 ano?", 0), _m("assistant", SAUDACAO, 0.1), _m("assistant", valor, 0.2)]
    passo, motivos = _vencido(msgs, 61, cfg=_cfg(SO_SAUDACAO))
    assert passo is None and motivos["saudacao_1"] == "ja_enviado"
    # com a configuração inteira, quem segue é o caminho do valor (o tour), nunca a saudação
    assert _vencido(msgs, 61, cfg=_cfg(CCDA))[0] in ("tour", "ensino_medio_video", "proposta")


def test_saudacao_nao_sai_se_a_primeira_resposta_nao_foi_ela():
    msgs = [_m("user", "oi", 0), _m("assistant", "Oi! Tudo bem? Como posso te ajudar?", 0.1)]
    assert _vencido(msgs, 61, cfg=_cfg(CCDA))[1]["saudacao_1"] == "sem_gatilho"


def test_saudacao_nao_vai_para_quem_respondeu_a_um_modelo_nosso():
    msgs = [_m("agent", DISPARO, -5, "Disparo · x"), _m("user", "oi", 0), _m("assistant", SAUDACAO, 0.1)]
    assert _vencido(msgs, 61, cfg=_cfg(CCDA))[1]["saudacao_1"] == "aberta_por_nos"


def test_saudacao_que_vence_a_noite_nao_sai_e_o_aviso_final_fica_para_ninguem():
    """Saudação às 19:00: repete 20:00 e 21:00; o aviso de 00:00 cai fora da janela e não fica guardado."""
    cfg = _cfg(CCDA)
    t = _brasilia(12, "19:00")
    msgs = [C.Msg("user", "oi", None, t), C.Msg("assistant", SAUDACAO, None, t)]
    env = {}
    for passo, hhmm in (("saudacao_1", "20:00"), ("saudacao_2", "21:00")):
        agora = _brasilia(12, hhmm)
        assert C.avaliar(cfg, msgs, env, agora).vencido.passo.id == passo
        msgs.append(C.Msg("assistant", SAUDACAO, f"Callback · {passo}", agora))
        env[passo] = C.Envio("enviado", agora)
    assert C.avaliar(cfg, msgs, env, _brasilia(13, "00:00")).motivos["sem_retorno"] == "fora_da_janela"
    assert C.avaliar(cfg, msgs, env, _brasilia(13, "08:00")).motivos["sem_retorno"] == "atrasado"


@pytest.mark.parametrize(
    ("gatilho_extra", "passo_extra", "pedaco"),
    [
        ({"primeira_resposta": "sim"}, {}, "primeira_resposta"),
        ({}, {"pular_se_ja_enviado": []}, "pular_se_ja_enviado"),
        ({}, {"pular_se_ja_enviado": ["valor-", 2]}, "pular_se_ja_enviado"),
        ({}, {"pular_se_ja_enviado": 3}, "pular_se_ja_enviado"),
    ],
)
def test_saudacao_configuracao_ilegivel_derruba_o_passo(gatilho_extra, passo_extra, pedaco):
    passo = {
        "id": "x",
        "gatilho": {"tipo": "fala_do_agente", "contem": ["relacionamento"], **gatilho_extra},
        "atraso_min": 60,
        "mensagens": ["a"],
        **passo_extra,
    }
    cfg, erros = C.carregar_config({"passos": [passo]})
    assert cfg is None and any(pedaco in e for e in erros), erros


def test_primeira_resposta_so_vale_na_fala_do_agente():
    passo = {
        "id": "x",
        "gatilho": {"tipo": "silencio_do_contato", "primeira_resposta": True},
        "atraso_min": 60,
        "mensagens": ["a"],
    }
    cfg, erros = C.carregar_config({"passos": [passo]})
    assert cfg is None and any("só vale no gatilho fala_do_agente" in e for e in erros), erros


def test_pular_se_ja_enviado_em_texto_continua_valendo():
    assert _cfg(CCDA).passos[0].pular_se_ja_enviado == ("youtu.be/7zjVB2Z1Ah4",)


def _ciclo_no_relogio(sessao, quando):
    """Roda o ciclo em `quando` e põe nessa hora o carimbo do que ele mandou: o envio grava a hora REAL
    (em produção é a mesma), e aqui o relógio só avança no papel — sem isto o passo seguinte contaria
    da hora real e venceria cedo demais ou passaria da tolerância."""
    antes = sessao.execute(select(TaMessageLog.id).order_by(TaMessageLog.id.desc())).scalars().first() or 0
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=quando))
    for m in sessao.execute(select(TaMessageLog).where(TaMessageLog.id > antes)).scalars():
        m.created_at = quando
    for e in sessao.execute(select(TaCallbackEnvio).where(TaCallbackEnvio.enviado_em.is_not(None))).scalars():
        if e.enviado_em > quando:
            e.enviado_em = quando
    sessao.commit()
    return r


def test_ciclo_saudacao_sai_tres_vezes_e_para(sessao, envios):
    """Agora, +61 min e +242 min: as duas voltas da saudação e o aviso, nessa ordem, uma vez cada."""
    _semear(sessao, falas=[("user", "Olá! Quero informações.", 61), ("assistant", SAUDACAO, 60.9)], cfg=SO_SAUDACAO)
    agora = datetime.utcnow()

    def textos():
        return [t for _c, _w, t in envios["textos"]]

    r = _ciclo_no_relogio(sessao, agora)
    assert r["enviados"] == 1 and textos() == [SAUDACAO]
    assert _ciclo_no_relogio(sessao, agora + timedelta(minutes=30))["enviados"] == 0
    assert _ciclo_no_relogio(sessao, agora + timedelta(minutes=59))["enviados"] == 0  # 1 h conta da 1ª volta
    _ciclo_no_relogio(sessao, agora + timedelta(minutes=61))
    assert textos() == [SAUDACAO, SAUDACAO]
    assert _ciclo_no_relogio(sessao, agora + timedelta(minutes=61 + 179))["enviados"] == 0  # 3 h da 2ª volta
    _ciclo_no_relogio(sessao, agora + timedelta(minutes=61 + 181))
    assert textos() == [SAUDACAO, SAUDACAO, SEM_RETORNO]
    assert _linhas(sessao) == [
        ("saudacao_1", "enviado", None),
        ("saudacao_2", "enviado", None),
        ("sem_retorno", "enviado", None),
    ]
    assert [x[1] for x in _log(sessao)[-3:]] == [
        "Callback · saudacao_1",
        "Callback · saudacao_2",
        "Callback · sem_retorno",
    ]
    assert _ciclo_no_relogio(sessao, agora + timedelta(minutes=400))["enviados"] == 0


def test_ciclo_contato_respondeu_depois_da_1a_volta_para_tudo(sessao, envios):
    _semear(sessao, falas=[("user", "oi", 61), ("assistant", SAUDACAO, 60.9)], cfg=SO_SAUDACAO)
    agora = datetime.utcnow()
    _rodar(C.rodar_ciclo(_Db(sessao), agora=agora))
    sessao.add(TaMessageLog(conversation_id=500, role="user", content="2 ano", created_at=agora + timedelta(minutes=5)))
    sessao.commit()
    for minutos in (61, 61 + 181):
        assert _rodar(C.rodar_ciclo(_Db(sessao), agora=agora + timedelta(minutes=minutos)))["enviados"] == 0
    assert [t for _c, _w, t in envios["textos"]] == [SAUDACAO]


def test_ciclo_conversa_de_disparo_sem_resposta_nao_ocupa_vaga(sessao, envios):
    """Disparo sem resposta não dispara nada: não entra na conta das 200 candidatas do ciclo."""
    _semear(sessao, falas=[("agent", DISPARO, 30, "Disparo · x")], cfg=CCDA, agora=MEIO_DIA)
    r = _rodar(C.rodar_ciclo(_Db(sessao), agora=MEIO_DIA))
    assert r["conversas"] == 0 and r["enviados"] == 0


# ─── 10. Espera a janela abrir + a cadeia de quem só recebeu a saudação (23/11/2026) ─────────────────
#
# Lilian, domingo 22/11/2026 12:53: recebeu a saudação e mais nada, porque o passo que vencia fora da
# janela se perdia. `adiar_para_a_janela` (por passo, padrão desligado) faz ele esperar. E a cadeia do
# áudio do Augusto tem 6 falas: a da IA + saudação 2× + «Recebemos…» + vídeo + «Antes de matricular…».

_TOUR, _FECHAMENTO = (next(p for p in CCDA["passos"] if p["id"] == i) for i in ("tour", "fechamento"))
CADEIA = json.loads(json.dumps(CCDA))
CADEIA["passos"] += [
    {
        "id": "sem_retorno_video",
        "gatilho": {"tipo": "depois_do_passo", "passo": "sem_retorno"},
        "atraso_min": 60,
        "mensagens": _TOUR["mensagens"],
        "pular_se_ja_enviado": ["youtu.be/yJ9lZV-6_P8"],
    },
    {
        "id": "sem_retorno_fechamento",
        "gatilho": {"tipo": "depois_do_passo", "passo": "sem_retorno_video"},
        "atraso_min": 30,
        "mensagens": _FECHAMENTO["mensagens"],
    },
]
for _p in CADEIA["passos"][4:]:
    _p["adiar_para_a_janela"] = True
CADEIA_7_DIAS = json.loads(json.dumps(CADEIA))
del CADEIA_7_DIAS["janela"]["dias"]

_DIA_SEMANA = ("seg", "ter", "qua", "qui", "sex", "sab", "dom")


def _brt(dia, hhmm):
    """Dia de novembro/2026 e hora de Brasília → UTC sem fuso (como o banco guarda)."""
    h, m = (int(x) for x in hhmm.split(":"))
    return datetime(2026, 11, dia, h, m) + timedelta(hours=3)


def _andar(cfg_bruta, abriu, ate, *, oficial=True, falas_extra=()):
    """Minuto a minuto, do oi até `ate`: o que sairia e quando (hora de Brasília)."""
    cfg = _cfg(cfg_bruta)
    msgs = [
        C.Msg(role="user", content="3. Ensino Fundamental I", model_used=None, em=abriu),
        C.Msg(role="assistant", content=SAUDACAO, model_used="x", em=abriu + timedelta(seconds=10)),
    ]
    enviados, saiu, barrado = {}, [], set()
    agora = abriu
    while agora <= ate:
        agora += timedelta(minutes=1)
        for role, texto, em in falas_extra:
            if agora - timedelta(minutes=1) < em <= agora:
                msgs.append(C.Msg(role=role, content=texto, model_used=None, em=em))
        v = C.avaliar(cfg, msgs, enviados, agora).vencido
        if v is None:
            continue
        pid = v.passo.id
        if oficial and not C.janela_aberta(msgs, agora):
            barrado.add(pid)
            continue
        enviados[pid] = C.Envio("enviado", agora)
        for t in v.passo.mensagens:
            msgs.append(C.Msg(role="assistant", content=t, model_used=f"Callback · {pid}", em=agora))
        local = agora - timedelta(hours=3)
        saiu.append((pid, f"{_DIA_SEMANA[local.weekday()]} {local:%H:%M}"))
    return saiu, barrado


def test_adiar_e_desligado_por_padrao_e_so_aceita_verdadeiro_ou_falso():
    assert not any(p.adiar_para_a_janela for p in _cfg(CCDA).passos)
    assert [p.adiar_para_a_janela for p in _cfg(CADEIA).passos] == [False] * 4 + [True] * 5
    ruim = json.loads(json.dumps(CADEIA))
    ruim["passos"][4]["adiar_para_a_janela"] = "sim"
    cfg, erros = C.carregar_config(ruim)
    # passo inválido sai, com o erro dito; os outros ficam
    assert any("adiar_para_a_janela: true ou false" in e for e in erros), erros
    assert "saudacao_1" not in [p.id for p in cfg.passos] and "proposta" in [p.id for p in cfg.passos]


@pytest.mark.parametrize(
    "dia,hhmm,esperado",
    [
        (18, "12:00", (18, "12:00")),  # quarta, dentro: o próprio momento
        (18, "07:10", (18, "08:00")),  # cedo: hoje às 8
        (18, "21:30", (19, "08:00")),  # o fim não entra na janela
        (18, "23:50", (19, "08:00")),
        (20, "22:00", (23, "08:00")),  # sexta à noite → segunda
        (21, "09:00", (23, "08:00")),  # sábado
        (22, "12:53", (23, "08:00")),  # domingo (a Lilian)
        (22, "23:59", (23, "08:00")),
    ],
)
def test_proxima_abertura(dia, hhmm, esperado):
    assert C.proxima_abertura(_cfg(CCDA).janela, _brt(dia, hhmm)) == _brt(*esperado)


def test_proxima_abertura_sem_janela_e_todos_os_dias():
    assert C.proxima_abertura(None, _brt(22, "03:00")) == _brt(22, "03:00")
    assert C.proxima_abertura(_cfg(CADEIA_7_DIAS).janela, _brt(21, "22:00")) == _brt(22, "08:00")


def test_proxima_abertura_com_um_dia_so_por_semana_acha_o_da_semana_que_vem():
    janela = _cfg({**CCDA, "janela": {**CCDA["janela"], "dias": [7]}}).janela
    assert C.proxima_abertura(janela, _brt(22, "21:40")) == datetime(2026, 11, 29, 11, 0)


def test_lilian_sem_a_espera_nao_recebe_nada():
    saiu, _ = _andar(CCDA, _brt(22, "12:53"), _brt(23, "20:00"))
    assert saiu == []


def test_lilian_com_todos_os_dias_recebe_as_seis():
    """A fala da IA (12:53) + cinco: a ordem e os intervalos do áudio (1 h, 1 h, 3 h, vídeo, encerramento)."""
    saiu, barrado = _andar(CADEIA_7_DIAS, _brt(22, "12:53"), _brt(23, "20:00"))
    assert saiu == [
        ("saudacao_1", "dom 13:54"),
        ("saudacao_2", "dom 14:54"),
        ("sem_retorno", "dom 17:54"),
        ("sem_retorno_video", "dom 18:54"),
        ("sem_retorno_fechamento", "dom 19:24"),
    ]
    assert not barrado


def test_lilian_so_em_dia_util_espera_a_segunda_e_para_nas_24h():
    saiu, barrado = _andar(CADEIA, _brt(22, "12:53"), _brt(23, "20:00"))
    assert saiu == [("saudacao_1", "seg 08:00"), ("saudacao_2", "seg 09:00"), ("sem_retorno", "seg 12:00")]
    assert barrado == {"sem_retorno_video"}  # 13:00 de segunda: passou das 24 h das 12:53 de domingo


def test_quem_escreve_a_noite_continua_de_manha():
    saiu, barrado = _andar(CADEIA, _brt(18, "20:50"), _brt(19, "21:29"))
    assert [h for _, h in saiu] == ["qui 08:00", "qui 09:00", "qui 12:00", "qui 13:00", "qui 13:30"]
    assert not barrado


def test_sexta_a_noite_so_em_dia_util_as_24h_fecham_antes_da_segunda():
    saiu, barrado = _andar(CADEIA, _brt(20, "21:00"), _brt(23, "20:00"))
    assert saiu == [] and barrado == {"saudacao_1"}
    saiu, barrado = _andar(CADEIA_7_DIAS, _brt(20, "21:00"), _brt(23, "20:00"))
    assert [h for _, h in saiu] == ["sab 08:00", "sab 09:00", "sab 12:00", "sab 13:00", "sab 13:30"]


@pytest.mark.parametrize("quem", ["user", "agent"])
def test_esperando_a_janela_resposta_de_qualquer_lado_cancela(quem):
    """Alguém escreveu segunda 07:40, antes das 8: a saudação guardada não sai."""
    extra = [(quem, "Bom dia!", _brt(23, "07:40"))]
    saiu, _ = _andar(CADEIA, _brt(22, "12:53"), _brt(23, "20:00"), falas_extra=extra)
    assert saiu == []


def test_resposta_no_meio_da_cadeia_para_o_video_e_o_encerramento():
    extra = [("user", "boa noite", _brt(22, "18:10"))]
    saiu, _ = _andar(CADEIA_7_DIAS, _brt(22, "12:53"), _brt(23, "20:00"), falas_extra=extra)
    assert [p for p, _ in saiu] == ["saudacao_1", "saudacao_2", "sem_retorno"]


def test_video_da_cadeia_nao_repete_o_que_a_conversa_ja_tem():
    cfg = _cfg(CADEIA_7_DIAS)
    msgs = [
        _m("user", "oi", 0),
        _m("assistant", SAUDACAO, 0.1),
        _cb("tour", "https://youtu.be/yJ9lZV-6_P8", 30),
        _cb("sem_retorno", SEM_RETORNO, 60),
    ]
    _, motivos = _vencido(msgs, 121, {"sem_retorno": _enviado(60)}, cfg=cfg)
    assert motivos["sem_retorno_video"] == "ja_enviado"


def test_adiado_tambem_tem_tolerancia_a_partir_da_abertura():
    cfg = _cfg(CADEIA)
    msgs = [
        C.Msg(role="user", content="oi", model_used=None, em=_brt(18, "21:00")),
        C.Msg(role="assistant", content=SAUDACAO, model_used="x", em=_brt(18, "21:00")),
    ]
    assert C.avaliar(cfg, msgs, {}, _brt(19, "07:59")).motivos["saudacao_1"] == "aguardando"
    assert C.avaliar(cfg, msgs, {}, _brt(19, "08:00")).vencido.passo.id == "saudacao_1"
    assert C.avaliar(cfg, msgs, {}, _brt(19, "08:30")).vencido.passo.id == "saudacao_1"
    assert C.avaliar(cfg, msgs, {}, _brt(19, "08:31")).motivos["saudacao_1"] == "atrasado"


def test_ligar_a_cadeia_nova_nao_muda_o_caminho_do_valor():
    """Quem recebeu o valor segue no tour de antes: a saudação não volta, a cadeia não começa."""
    for bruta in (CCDA, CADEIA, CADEIA_7_DIAS):
        msgs = [_m("user", "7 ano", 0), _m("assistant", "https://www.ccda.com.br/valor-7_ano/", 0.1)]
        passo, motivos = _vencido(msgs, 60.2, cfg=_cfg(bruta))
        assert passo == "tour", (passo, motivos)
        assert not any(k.startswith("sem_retorno") and v == "vencido" for k, v in motivos.items())


# ─── 15/12/2026 — «não tem mais interesse» para quem perguntou o valor (conversa 3799) ───


def _cfg_sem_retorno():
    bruto = json.loads(json.dumps(CCDA))
    passo = next(p for p in bruto["passos"] if p["id"] == "sem_retorno")
    passo["pular_se_contato_disse"] = ["valor", "mensalidade", "unidade", "meu filho"]
    return _cfg(bruto), _cfg(CCDA)


@pytest.mark.parametrize(
    ("fala", "sai"),
    [
        ("Quero saber se vocês têm unidade aqui, qual é o valor da mensalidade? Meu filho tem seis anos.", False),
        ("Olá! Posso ter mais informações sobre isso?", True),
        ("Olá, cheguei através do botão de WhatsApp no Google e gostaria de tirar dúvidas sobre matrícula.", True),
        ("1. Período Integral", True),
    ],
)
def test_quem_fez_pergunta_de_verdade_nao_ouve_que_perdeu_o_interesse(fala, sai):
    nova, antiga = _cfg_sem_retorno()
    saud = "Oi meu nome é Nathalia trabalho no relacionamento com os pais aqui no CCDA. Para qual ano vc gostaria de informações?"
    msgs = [_m("user", fala, 0), _m("assistant", saud, 1), _cb("saudacao_1", saud, 61), _cb("saudacao_2", saud, 121)]
    enviados = {p: C.Envio("enviado", T0 + timedelta(minutes=m)) for p, m in (("saudacao_1", 61), ("saudacao_2", 121))}
    atraso = next(p.atraso_min for p in nova.passos if p.id == "sem_retorno")
    passo, motivos = _vencido(msgs, 121 + atraso, enviados, nova)
    assert (passo == "sem_retorno") is sai
    if not sai:
        assert motivos["sem_retorno"] == "contato_disse"
        assert _vencido(msgs, 121 + atraso, enviados, antiga)[0] == "sem_retorno"  # sem a opção, sai como antes


def test_pular_se_contato_disse_invalido_derruba_o_passo():
    bruto = json.loads(json.dumps(CCDA))
    next(p for p in bruto["passos"] if p["id"] == "sem_retorno")["pular_se_contato_disse"] = []
    cfg, erros = C.carregar_config(bruto)
    assert "sem_retorno" not in [p.id for p in cfg.passos] and any("pular_se_contato_disse" in e for e in erros)
