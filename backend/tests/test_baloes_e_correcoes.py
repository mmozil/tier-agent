"""02/12/2026 (CCDA, Augusto): balões por parágrafo no WhatsApp oficial e a trava do Ensino Médio sem valor no link.

Os textos são os das conversas reais 2920 (Daniela, só Ensino Médio) e 2945 (ConsulAli, 8º ano + Ensino Médio).
"""

from services import correcoes_resposta as C
from services.agent_runtime import _baloes_do_canal

OUTROS_LINKS = [
    "valor-1_ano", "valor-2_ano", "valor-3_ano", "valor-4_ano", "valor-5_ano", "valor-6_ano", "valor-7_ano",
    "valor-8_ano", "valor-9_ano", "valor-jardim-l", "valor-jardim-ll", "valor-periodo_integral",
]
TEXTO_EM = (
    "Os valores para o Ensino Médio são informados presencialmente pela nossa equipe de atendimento. "
    "Mas, para que você tenha uma ideia, as mensalidades para o Ensino Médio não ficam abaixo de R$2.000,00."
)
REGRA_EM = {
    "id": "em_sem_valor_no_link",
    "quando_contem": ["valor-1_2_3_serie"],
    "exceto_se_contem": OUTROS_LINKS,
    "tirar_frases_com": ["encontrará o valor", "encontrar o valor", "verificar o valor", "valor da mensalidade"],
    "acrescentar_se_faltar": {"marca": "não ficam abaixo de", "texto": TEXTO_EM},
}

DANIELA = (
    "https://www.ccda.com.br/valor-1_2_3_serie/\n\n"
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
    assert novo.rstrip().endswith("R$2.000,00.")
    # o resto fica como estava, nos mesmos parágrafos
    assert novo.startswith("https://www.ccda.com.br/valor-1_2_3_serie/\n\nNosso Ensino Médio é único")
    assert "https://youtu.be/7zjVB2Z1Ah4" in novo


def test_resposta_com_duas_series_nao_e_mexida():
    # 8º ano + Médio: a frase do valor é do 8º — a trava não pode tirar
    texto = CONSULALI.replace("valor-8_ano", "valor-8_ano") + "\nhttps://www.ccda.com.br/valor-1_2_3_serie/"
    assert C.aplicar(texto, [REGRA_EM]) == (texto, [])


def test_medio_certo_nao_muda_nada():
    certo = "https://www.ccda.com.br/valor-1_2_3_serie/\n\n" + TEXTO_EM
    assert C.aplicar(certo, [REGRA_EM]) == (certo, [])


def test_sem_regra_ou_regra_ruim_nada_muda():
    assert C.aplicar(DANIELA, []) == (DANIELA, [])
    assert C.aplicar(DANIELA, [{"id": "x"}, "lixo", {"quando_contem": []}]) == (DANIELA, [])


def test_nunca_deixa_a_resposta_vazia():
    so_frase = "No link você encontrará o valor da mensalidade. https://www.ccda.com.br/valor-1_2_3_serie/"
    regra = {**REGRA_EM, "acrescentar_se_faltar": None, "tirar_frases_com": ["valor"]}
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


def test_marca_com_espaco_nao_separavel_nao_duplica_o_texto():
    # a persona do CCDA tem NBSP no meio da frase do Médio: a resposta que já trouxe o texto não pode ganhar outro
    com_nbsp = "https://www.ccda.com.br/valor-1_2_3_serie/\n\nAs mensalidades não ficam\u00a0abaixo de R$2.000,00."
    assert C.aplicar(com_nbsp, [REGRA_EM]) == (com_nbsp, [])
