"""De onde a pessoa chegou: o fato do anúncio e o bloco do prompt (22/12/2026, M7)."""

from datetime import datetime

from services.contexto_anuncio import bloco_do_anuncio, fato_do_anuncio

QUANDO = datetime(2026, 12, 22, 15, 24)


def test_anuncio_do_oficial_vira_frase_com_texto_e_app():
    origem = {
        "anuncio_id": "52570538475415",
        "anuncio_app": "instagram",
        "anuncio_texto": "O equilíbrio perfeito entre design, conforto e concentração.  #cabineacustica",
        "ctwa": True,
    }
    fato = fato_do_anuncio(origem, QUANDO)
    assert fato == (
        "Chegou clicando em um anúncio do Instagram em 22/12/2026 às 15:24. "
        "Texto do anúncio: «O equilíbrio perfeito entre design, conforto e concentração. #cabineacustica»"
    )


def test_clique_sem_texto_ainda_conta_e_diz_que_o_texto_nao_veio():
    fato = fato_do_anuncio({"ctwa": True}, QUANDO)
    assert fato == "Chegou clicando em um anúncio em 22/12/2026 às 15:24. O texto do anúncio não veio."


def test_mensagem_sem_anuncio_nao_vira_fato():
    assert fato_do_anuncio(None, QUANDO) is None
    assert fato_do_anuncio({}, QUANDO) is None
    # Entrada pelo link do site ou pela busca do WhatsApp: tem origem, mas não é anúncio.
    assert fato_do_anuncio({"entrada": "click_to_chat_link"}, QUANDO) is None
    # Publicação impulsionada sem texto não diz o produto.
    assert fato_do_anuncio({"publicacao": True, "anuncio_url": "https://fb.me/x"}, QUANDO) is None


def test_bloco_vazio_sem_fato_e_com_instrucao_quando_ha():
    assert bloco_do_anuncio(None) == ""
    assert bloco_do_anuncio("") == ""
    blk = bloco_do_anuncio("Chegou clicando em um anúncio do Instagram em 22/12/2026 às 15:24.")
    assert blk.startswith("# De onde esta pessoa chegou")
    assert "Confirme o produto do anúncio" in blk
    assert "Não copie o texto do anúncio" in blk
