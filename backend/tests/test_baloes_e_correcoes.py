"""02/12/2026 (CCDA, Augusto): balões por parágrafo no WhatsApp oficial e a trava do Ensino Médio sem valor no link.

Os textos são os das conversas reais 2920 (Daniela, só Ensino Médio) e 2945 (ConsulAli, 8º ano + Ensino Médio), mais
os cenários da revisão independente do mesmo dia (link na frase errada, pergunta dupla, plural, negrito, 8º ano).
"""

from services import correcoes_resposta as C
from services.agent_runtime import _baloes_do_canal

OUTRAS_SERIES = [
    "valor-1_ano", "valor-2_ano", "valor-3_ano", "valor-4_ano", "valor-5_ano", "valor-6_ano", "valor-7_ano",
    "valor-8_ano", "valor-9_ano", "valor-jardim-l", "valor-jardim-ll", "valor-periodo_integral",
    "fundamental", "jardim", "infantil", "4º ano", "5º ano", "6º ano", "7º ano", "8º ano", "9º ano",
]
TEXTO_EM = (
    "Os valores para o Ensino Médio são informados presencialmente pela nossa equipe de atendimento. "
    "Mas, para que você tenha uma ideia, as mensalidades para o Ensino Médio não ficam abaixo de R$2.000,00. "
    "Quando seria um bom dia pra você vir nos visitar?"
)
REGRA_EM = {
    "id": "em_sem_valor_no_link",
    "quando_contem": ["valor-1_2_3_serie"],
    "exceto_se_contem": OUTRAS_SERIES,
    "tirar_frases_com": [
        "encontrará o valor", "encontrar o valor", "verificar o valor", "conferir o valor", "ver o valor",
        "valor da mensalidade", "encontrará os valores", "ver os valores", "valores das mensalidades",
    ],
    "acrescentar_se_faltar": {"marca": ["abaixo de R$", "abaixo de 2.000"], "texto": TEXTO_EM},
}
LINK_EM = "https://www.ccda.com.br/valor-1_2_3_serie/"

DANIELA = (
    f"{LINK_EM}\n\n"
    "Nosso Ensino Médio é único na região: utilizamos o material ETAPA com o Novo Ensino Médio.\n\n"
    "No link que enviei, você encontrará o valor da mensalidade do curso que deseja com o Plano de Bolsas que "
    "oferecemos, saiba que valerá a pena o investimento, garantimos a satisfação e qualidade.\n\n"
    "Vc pode ver os detalhes e a qualidade do nosso ensino médio nesse vídeo:\nhttps://youtu.be/7zjVB2Z1Ah4"
)

CONSULALI = (
    "Para o 8º ano, aqui está o link: https://www.ccda.com.br/valor-8_ano/. No link que enviei, vc conseguirá "
    "verificar o valor da mensalidade, benefícios e agendar a sua visita, só clicar.\n\n"
    "Para o 1º ano do Ensino Médio, utilizamos o material ETAPA. Vc pode ver nesse vídeo: https://youtu.be/7zjVB2Z1Ah4.\n\n"
    "Os valores para o Ensino Médio são informados presencialmente. As mensalidades não ficam abaixo de R$2.000,00.\n\n"
    "Ficou claro? Se quiser, já vejo um horário pra vcs virem conhecer o colégio."
)


def test_daniela_tira_a_frase_do_valor_e_acrescenta_o_texto_do_medio():
    novo, aplicadas = C.aplicar(DANIELA, [REGRA_EM])
    assert aplicadas == ["em_sem_valor_no_link"]
    assert "encontrará o valor" not in novo
    assert novo.rstrip().endswith("vir nos visitar?")
    assert novo.startswith(f"{LINK_EM}\n\nNosso Ensino Médio é único")
    assert "https://youtu.be/7zjVB2Z1Ah4" in novo


def test_link_na_frase_errada_continua_indo():
    texto = f"Segue o link onde você pode conferir o valor e os benefícios: {LINK_EM}"
    novo, aplicadas = C.aplicar(texto, [REGRA_EM])
    assert aplicadas and novo.startswith(LINK_EM) and "conferir o valor" not in novo


def test_ia_que_nao_errou_nao_ganha_texto():
    # repetir o link, ou confirmar visita com o link: nada a corrigir, nada a acrescentar
    for t in (f"Claro! Segue o link de novo: {LINK_EM}", f"Sua visita está confirmada para quinta. Conheça: {LINK_EM}"):
        assert C.aplicar(t, [REGRA_EM]) == (t, [])


def test_sem_pergunta_dupla_quando_a_resposta_ja_pergunta():
    texto = f"{LINK_EM}\n\nNo link você encontrará o valor.\n\nQuer agendar uma visita?"
    novo, _ = C.aplicar(texto, [REGRA_EM])
    assert novo.count("?") == 1 and novo.rstrip().endswith("Quer agendar uma visita?")
    assert "não ficam abaixo de R$2.000,00." in novo


def test_plural_e_negrito_tambem_sao_corrigidos():
    for frase in ("No link você encontrará os valores das mensalidades.", "No link você encontrará o *valor*."):
        novo, aplicadas = C.aplicar(f"{LINK_EM}\n\n{frase}", [REGRA_EM])
        assert aplicadas and frase not in novo


def test_frase_de_outra_serie_nao_e_apagada():
    texto = f"O valor do 8º ano você consegue ver o valor no link que te mandei antes. Para o Médio, segue: {LINK_EM}"
    assert C.aplicar(texto, [REGRA_EM]) == (texto, [])


def test_resposta_com_duas_series_nao_e_mexida():
    texto = CONSULALI + f"\n{LINK_EM}"
    assert C.aplicar(texto, [REGRA_EM]) == (texto, [])


def test_texto_do_medio_que_a_ia_ja_mandou_nao_duplica():
    # singular, com espaço não-separável, e a marca curta
    for t in (f"{LINK_EM}\n\nNo link você vê o valor. A mensalidade não fica abaixo de R$ 2.000,00.",):
        novo, _ = C.aplicar(t, [REGRA_EM])
        assert novo.count("2.000") == 1


def test_emoji_ou_numero_solto_nao_vira_balao():
    texto = f"{LINK_EM}\n\nNo link você encontrará o valor. 😊\n\n1. No link você encontrará o valor."
    novo, _ = C.aplicar(texto, [REGRA_EM])
    pars = [p for p in novo.split("\n\n") if p.strip()]
    assert "😊" not in pars and "1." not in pars


def test_sem_regra_ou_regra_ruim_nada_muda():
    assert C.aplicar(DANIELA, []) == (DANIELA, [])
    assert C.aplicar(DANIELA, [{"id": "x"}, "lixo", {"quando_contem": []}]) == (DANIELA, [])


def test_nunca_deixa_a_resposta_vazia():
    so_frase = "No link você encontrará o valor da mensalidade (valor-1_2_3_serie)."
    regra = {**REGRA_EM, "acrescentar_se_faltar": None}
    assert C.aplicar(so_frase, [regra]) == (so_frase, [])


def test_oficial_por_paragrafo_ate_tres_e_o_resto_no_ultimo():
    b = _baloes_do_canal(CONSULALI, "whatsapp_cloud", max_baloes=3)
    assert len(b) == 3
    assert b[0].startswith("Para o 8º ano") and b[1].startswith("Para o 1º ano do Ensino Médio")
    assert b[2].startswith("Os valores para o Ensino Médio") and b[2].endswith("conhecer o colégio.")
    # nada se perde: só saem as linhas em branco ENTRE os balões (o último guarda as dele)
    assert "\n\n".join(b) == CONSULALI


def test_oficial_sem_parametro_segue_um_balao():
    assert _baloes_do_canal(CONSULALI, "whatsapp_cloud") == [CONSULALI]
    assert _baloes_do_canal(CONSULALI, "whatsapp_cloud", max_baloes=1) == [CONSULALI]


def test_poucos_paragrafos_um_balao_por_paragrafo():
    assert _baloes_do_canal("Oi!\n\nTudo bem?", "whatsapp_cloud", max_baloes=3) == ["Oi!", "Tudo bem?"]
    assert _baloes_do_canal("Uma frase só.", "whatsapp_cloud", max_baloes=3) == ["Uma frase só."]


def test_balao_grande_ainda_respeita_o_limite_da_api():
    grande = "a" * 9000
    b = _baloes_do_canal(f"curto\n\n{grande}", "whatsapp_cloud", max_baloes=3)
    assert b[0] == "curto" and all(len(x) <= 4000 for x in b) and "".join(b[1:]) == grande


VIDEO_EM = "Vc pode ver os detalhes e a qualidade do nosso ensino médio nesse vídeo:\nhttps://youtu.be/7zjVB2Z1Ah4"
REGRA_VIDEO = {
    "id": "em_video_junto",
    "quando_contem": ["valor-1_2_3_serie", "abaixo de R$"],
    "acrescentar_se_faltar": {"marca": ["7zjVB2Z1Ah4"], "texto": VIDEO_EM, "sempre": True},
}


def test_video_do_medio_vai_junto_com_o_valor_mesmo_sem_erro():
    texto = f"{LINK_EM}\n\nAs mensalidades do Médio não ficam abaixo de R$2.000,00.\n\nQuer marcar uma visita?"
    novo, aplicadas = C.aplicar(texto, [REGRA_EM, REGRA_VIDEO])
    assert aplicadas == ["em_video_junto"]
    assert novo.count("7zjVB2Z1Ah4") == 1 and novo.rstrip().endswith("Quer marcar uma visita?")
    # já tem o vídeo: nada muda e nada é registrado
    assert C.aplicar(novo, [REGRA_EM, REGRA_VIDEO]) == (novo, [])


def test_sem_sempre_a_regra_que_so_acrescenta_nao_age():
    regra = {**REGRA_VIDEO, "acrescentar_se_faltar": {**REGRA_VIDEO["acrescentar_se_faltar"], "sempre": False}}
    texto = f"{LINK_EM}\n\nAs mensalidades não ficam abaixo de R$2.000,00."
    assert C.aplicar(texto, [regra]) == (texto, [])
