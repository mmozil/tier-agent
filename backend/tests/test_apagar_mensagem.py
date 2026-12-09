"""«Apagar para todos» (09/12/2026): quem pode, o quê e até quando.

O WhatsApp só apaga para todos a mensagem que saiu do nosso número, por ~2 dias; a Meta (oficial)
não tem apagar. Atendente apaga só a própria; dono e administrador apagam a de qualquer um.
"""

from datetime import datetime, timedelta
from types import SimpleNamespace

from services.apagar_mensagem import JANELA_APAGAR, motivo_para_nao_apagar, quem_apagou

AGORA = datetime(2026, 12, 9, 20, 0, 0)


def _msg(**k):
    base = dict(role="agent", wa_message_id="ABC", wa_from_me=True, member_id=7, created_at=AGORA, apagada_em=None)
    base.update(k)
    return SimpleNamespace(**base)


def _user(member_id=7, role="atendente", is_admin=False, nome="Karol"):
    return SimpleNamespace(member_id=member_id, role=role, is_admin=is_admin, member_name=nome)


def test_quem_mandou_apaga_a_propria():
    assert motivo_para_nao_apagar(_msg(), _user(), "whatsapp", AGORA) is None


def test_atendente_nao_apaga_a_de_outra_pessoa():
    assert "Só quem enviou" in motivo_para_nao_apagar(_msg(member_id=9), _user(), "whatsapp", AGORA)


def test_dono_e_admin_apagam_a_de_qualquer_um_inclusive_do_celular():
    assert motivo_para_nao_apagar(_msg(member_id=9), _user(member_id=None, role="owner"), "whatsapp", AGORA) is None
    assert motivo_para_nao_apagar(_msg(member_id=None), _user(member_id=3, role="admin"), "whatsapp", AGORA) is None


def test_mensagem_do_contato_e_da_ia_sem_chave_nao_apagam():
    dono = _user(member_id=None, role="owner")
    assert motivo_para_nao_apagar(_msg(role="user", wa_from_me=False), dono, "whatsapp", AGORA)
    assert motivo_para_nao_apagar(_msg(role="assistant", wa_message_id=None), dono, "whatsapp", AGORA)
    assert motivo_para_nao_apagar(_msg(wa_from_me=False), dono, "whatsapp", AGORA)


def test_oficial_nao_tem_apagar_e_diz_o_caminho():
    m = motivo_para_nao_apagar(_msg(), _user(), "whatsapp_cloud", AGORA)
    assert "Meta" in m and "responda" in m


def test_prazo_de_dois_dias():
    dentro = _msg(created_at=AGORA - JANELA_APAGAR + timedelta(minutes=1))
    fora = _msg(created_at=AGORA - JANELA_APAGAR - timedelta(minutes=1))
    assert motivo_para_nao_apagar(dentro, _user(), "whatsapp", AGORA) is None
    assert "2 dias" in motivo_para_nao_apagar(fora, _user(), "whatsapp", AGORA)


def test_ja_apagada_nao_apaga_de_novo():
    assert "já foi apagada" in motivo_para_nao_apagar(_msg(apagada_em=AGORA), _user(), "whatsapp", AGORA)


def test_registro_de_quem_apagou():
    assert quem_apagou(_user(), AGORA) == {"member_id": 7, "nome": "Karol", "em": AGORA.isoformat()}
    assert quem_apagou(_user(member_id=None, role="owner", nome=None), AGORA)["nome"] == "Dono da conta"


def test_balao_que_saiu_em_partes_nao_apaga_pela_metade():
    """Documento + texto no QR saem em duas mensagens e só guardamos a chave de uma (revisão de 09/12)."""
    doc_e_texto = _msg(content="Segue o contrato", attachments_json=[{"kind": "document", "url": "u"}])
    dois_arquivos = _msg(content="", attachments_json=[{"kind": "image", "url": "a"}, {"kind": "image", "url": "b"}])
    foto_com_legenda = _msg(content="Olha a foto", attachments_json=[{"kind": "image", "url": "a"}])
    # no QR só a foto leva legenda: vídeo com texto também sai em duas mensagens
    video_e_texto = _msg(content="Olha o vídeo", attachments_json=[{"kind": "video", "url": "v"}])
    assert "mais de uma parte" in motivo_para_nao_apagar(video_e_texto, _user(), "whatsapp", AGORA)
    doc_sozinho = _msg(content="[document]", attachments_json=[{"kind": "document", "url": "u"}])
    assert "mais de uma parte" in motivo_para_nao_apagar(doc_e_texto, _user(), "whatsapp", AGORA)
    assert "mais de uma parte" in motivo_para_nao_apagar(dois_arquivos, _user(), "whatsapp", AGORA)
    assert motivo_para_nao_apagar(foto_com_legenda, _user(), "whatsapp", AGORA) is None  # a legenda vai junto
    assert motivo_para_nao_apagar(doc_sozinho, _user(), "whatsapp", AGORA) is None
