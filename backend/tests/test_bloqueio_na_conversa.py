"""«Bloquear» no topo da conversa do Atendimento (23/12/2026, CCDA — áudio do Augusto).

O botão já existia no card do CRM (22/12). Agora a conversa também bloqueia, pelo MESMO serviço
(`services/bloqueio_whatsapp`): mesma tabela, mesmas recusas da Meta, e os lembretes param igual.
"""

import ast
import pathlib
from types import SimpleNamespace

ROTAS = pathlib.Path(__file__).resolve().parents[1] / "routes" / "conversations.py"
FONTE = ROTAS.read_text(encoding="utf-8")
ARVORE = ast.parse(FONTE)


def _funcao(nome: str) -> str:
    for no in ast.walk(ARVORE):
        if isinstance(no, (ast.FunctionDef, ast.AsyncFunctionDef)) and no.name == nome:
            return ast.unparse(no)
    raise AssertionError(f"{nome} nao encontrado")


def test_as_duas_rotas_passam_pela_regua_de_acesso_da_conversa():
    for nome in ("bloqueio_da_conversa", "bloquear_conversa"):
        corpo = _funcao(nome)
        assert "_get_owned_conversation(" in corpo, nome
        assert "_oficial_da_conversa(" in corpo, nome


def test_bloquear_usa_o_servico_do_card_e_devolve_a_recusa_com_o_porque():
    corpo = _funcao("bloquear_conversa")
    assert "B.bloquear(" in corpo
    assert "except B.Recusa" in corpo and "422" in corpo
    # bloqueia e desbloqueia pelo número da conversa, o mesmo de onde o estado é lido
    assert "conector_do_registro(" not in corpo


def test_estado_e_o_do_numero_da_conversa_e_nao_do_tenant():
    corpo = _funcao("bloqueio_da_conversa")
    assert "esta_bloqueado(db, conn.id" in corpo


async def test_conversa_fora_do_oficial_nao_oferece_bloqueio():
    from routes.conversations import _oficial_da_conversa

    conv = SimpleNamespace(connector_kind="whatsapp", connector_id=5, agent_id=1)
    assert await _oficial_da_conversa(None, conv, 17) is None
