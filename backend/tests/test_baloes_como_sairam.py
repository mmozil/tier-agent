"""18/12/2026 (CCDA, Augusto: «tem que ficar fiel ao WhatsApp») — a tela de Conversas desenha um balão por
mensagem que saiu. O envio grava `_o_que_saiu(...)`; as respostas antigas são reconstruídas por
`baloes_como_sairam(...)`. Os dois têm de dar exatamente o que o envio manda.

O texto principal é o da conversa real do vídeo (17/12, 2º ano do Médio + 7º + 3º, irmãos), sem o nome da família.
"""

from contextlib import asynccontextmanager

from sqlalchemy.dialects import postgresql

from services.agent_runtime import (
    _baloes_do_canal,
    _gravar_baloes,
    _format_for_whatsapp,
    _o_que_saiu,
    _sanitize_reply,
    _sem_travessao,
    _texto_do_canal,
    baloes_como_sairam,
)

TRES_SERIES = (
    "Para o 2º ano do Ensino Médio, utilizamos o material ETAPA com o Novo Ensino Médio. Os valores são informados "
    "presencialmente, mas não ficam abaixo de R$2.000,00.\n\n"
    "Vc pode ver os detalhes e a qualidade do nosso ensino médio nesse vídeo:\nhttps://youtu.be/7zjVB2Z1Ah4\n\n"
    "Para o 7º ano, aqui está o link com as informações:\nhttps://www.ccda.com.br/valor-7_ano/\n"
    "No link que enviei, você encontrará o valor da mensalidade.\n\n"
    "Para o 3º ano do Ensino Fundamental, aqui está o link com as informações:\n"
    "https://www.ccda.com.br/valor-3_ano/\nNo link que enviei, você encontrará o valor da mensalidade.\n\n"
    "Ficou claro? Se quiser, já vejo um horário pra vcs virem conhecer o colégio."
)


def _envio_antigo(texto: str, kind: str) -> str:
    """O acabamento como estava escrito no envio até 18/12 — o refactor não pode mudar o que sai."""
    limpo = _sem_travessao(_sanitize_reply(texto))
    if kind in ("whatsapp", "whatsapp_cloud"):
        limpo = _format_for_whatsapp(limpo)
    return limpo


def test_acabamento_igual_ao_do_envio():
    for kind in ("whatsapp_cloud", "whatsapp", "webchat", "telegram"):
        for texto in (TRES_SERIES, "**Oi** — tudo bem?\n\n- item", "", "só uma frase"):
            assert _texto_do_canal(texto, kind) == _envio_antigo(texto, kind)
    assert _texto_do_canal(None, "whatsapp_cloud") == ""


def test_o_caso_do_video_com_3_baloes_junta_o_resto_no_ultimo():
    b = baloes_como_sairam(TRES_SERIES, "whatsapp_cloud", max_baloes=3)
    assert len(b) == 3
    assert b[0].startswith("Para o 2º ano do Ensino Médio")
    assert b[1].startswith("Vc pode ver")
    assert "7º ano" in b[2] and "3º ano" in b[2] and b[2].endswith("conhecer o colégio.")


def test_com_4_baloes_e_um_paragrafo_por_serie_cada_serie_sai_sozinha():
    por_serie = (
        "Para o 2º ano do Ensino Médio, os valores não ficam abaixo de R$2.000,00.\n"
        "Vídeo: https://youtu.be/7zjVB2Z1Ah4\n\n"
        "Para o 7º ano, aqui está o link: https://www.ccda.com.br/valor-7_ano/\n\n"
        "Para o 3º ano, aqui está o link: https://www.ccda.com.br/valor-3_ano/\n"
        "Nos links enviados, você encontrará o valor da mensalidade de cada série."
    )
    b = baloes_como_sairam(por_serie, "whatsapp_cloud", max_baloes=4)
    assert [x.split(",")[0] for x in b] == ["Para o 2º ano do Ensino Médio", "Para o 7º ano", "Para o 3º ano"]


def test_sem_divisao_vai_inteiro_e_ja_formatado():
    b = baloes_como_sairam("**Olá!** Tudo bem — posso ajudar?", "whatsapp_cloud", max_baloes=1)
    assert b == ["*Olá!* Tudo bem, posso ajudar?"]  # o que o contato viu: negrito do WhatsApp, sem travessão


def test_um_paragrafo_so_e_um_balao_mesmo_com_varios_permitidos():
    assert baloes_como_sairam("Oi, tudo bem?", "whatsapp_cloud", max_baloes=4) == ["Oi, tudo bem?"]


def test_webchat_vai_sempre_inteiro():
    assert baloes_como_sairam(TRES_SERIES, "webchat", max_baloes=4) == [_texto_do_canal(TRES_SERIES, "webchat")]


def test_whatsapp_qr_segue_a_rajada():
    limpo = _texto_do_canal(TRES_SERIES, "whatsapp")
    assert baloes_como_sairam(TRES_SERIES, "whatsapp") == _baloes_do_canal(limpo, "whatsapp")
    assert len(baloes_como_sairam(TRES_SERIES, "whatsapp")) > 1


def test_vazio_nao_vira_balao():
    assert baloes_como_sairam("", "whatsapp_cloud", max_baloes=4) == []
    assert baloes_como_sairam("   ", "whatsapp", max_baloes=1) == []
    assert _o_que_saiu("", [], "whatsapp_cloud") == []


def test_o_que_saiu_espelha_o_envio():
    # o envio: webchat ou um balão (ou nenhum) → manda o texto inteiro; senão, um envio por balão
    assert _o_que_saiu("abc", ["abc"], "whatsapp_cloud") == ["abc"]
    assert _o_que_saiu("a\n\nb", [], "whatsapp_cloud") == ["a\n\nb"]
    assert _o_que_saiu("a\n\nb", ["a", "b"], "webchat") == ["a\n\nb"]
    assert _o_que_saiu("a\n\nb", ["a", "b"], "whatsapp_cloud") == ["a", "b"]


# ── Gravação (revisão de 18/12/2026): o registro já foi gravado pelo log_message e quem chama o turno fecha a
# sessão SEM commit — então os balões vão numa sessão própria, com commit próprio, e nunca derrubam o turno.


class _SessaoFalsa:
    def __init__(self, falha: bool = False):
        self.executados, self.commits, self.falha = [], 0, falha

    async def execute(self, stmt):
        if self.falha:
            raise RuntimeError("banco fora")
        self.executados.append(stmt)

    async def commit(self):
        self.commits += 1


def _troca_sessao(monkeypatch, sessao):
    import core.db

    abertas = []

    @asynccontextmanager
    async def _ctx():
        abertas.append(sessao)
        yield sessao

    monkeypatch.setattr(core.db, "db_context", _ctx)
    return abertas


async def test_grava_em_sessao_propria_com_commit(monkeypatch):
    sessao = _SessaoFalsa()
    _troca_sessao(monkeypatch, sessao)
    await _gravar_baloes(51263, ["um", "dois"])
    assert sessao.commits == 1
    trava, stmt = sessao.executados
    assert "lock_timeout" in str(trava)  # não espera para sempre por trava na linha
    params = stmt.compile(dialect=postgresql.dialect()).params
    assert stmt.table.name == "ta_message_log"
    assert params["baloes_json"] == ["um", "dois"]
    assert 51263 in params.values()


async def test_sem_registro_ou_sem_balao_nao_abre_sessao(monkeypatch):
    abertas = _troca_sessao(monkeypatch, _SessaoFalsa())
    await _gravar_baloes(None, ["um"])
    await _gravar_baloes(7, [])
    assert abertas == []


async def test_banco_fora_nao_derruba_o_turno(monkeypatch):
    sessao = _SessaoFalsa(falha=True)
    _troca_sessao(monkeypatch, sessao)
    await _gravar_baloes(7, ["um"])  # não levanta
    assert sessao.commits == 0
