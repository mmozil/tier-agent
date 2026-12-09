"""Responder citando um balão, como no WhatsApp (09/12/2026).

Saindo: o painel cita pela chave da mensagem — o Engine recebe `quoted`, a Meta `context`.
Chegando: o contato cita — o Engine traz `contextInfo.stanzaId`, a Meta só `context.id`.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routes import conversations
from services.citacao import citacao_da_meta, citacao_do_engine, texto_da_mensagem_citada, trecho_do_balao
from services.connectors.adapters import whatsapp, whatsapp_cloud
from services.connectors.base import ConnectorAttachment, ConnectorConfig, OutboundMessage


def _rodar(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


@pytest.fixture(autouse=True)
def _sem_redis_do_eco(monkeypatch):
    """O adaptador do Engine anota o eco no Redis antes de postar — aqui não há Redis."""
    from services import eco_envio

    async def _nada(*a, **k):
        return None

    monkeypatch.setattr(eco_envio, "anotar", _nada)


# ─── o que chega ────────────────────────────────────────────────────────────


def test_texto_citado_do_engine():
    msg = {
        "extendedTextMessage": {
            "text": "Sim, pode ser às 15h",
            "contextInfo": {"stanzaId": "3EB0ABC", "quotedMessage": {"conversation": "Qual horário fica bom?"}},
        }
    }
    assert citacao_do_engine(msg) == {"wa_id": "3EB0ABC", "texto": "Qual horário fica bom?"}


def test_foto_citada_vira_rotulo_com_legenda():
    q = {"imageMessage": {"caption": "uniforme", "mimetype": "image/jpeg"}}
    assert texto_da_mensagem_citada(q) == "📷 Foto · uniforme"
    assert texto_da_mensagem_citada({"audioMessage": {"seconds": 4}}) == "🎤 Áudio"
    assert texto_da_mensagem_citada({"documentMessage": {"fileName": "boleto.pdf"}}) == "📄 Documento · boleto.pdf"


def test_anuncio_e_encaminhada_nao_sao_citacao():
    """`contextInfo` também vem em anúncio e em encaminhada — sem `stanzaId` não cita nada."""
    anuncio = {"extendedTextMessage": {"text": "oi", "contextInfo": {"externalAdReply": {"sourceId": "1"}}}}
    encaminhada = {"conversation": "x", "extendedTextMessage": {"text": "x", "contextInfo": {"isForwarded": True}}}
    assert citacao_do_engine(anuncio) is None
    assert citacao_do_engine(encaminhada) is None
    assert citacao_do_engine({"conversation": "oi"}) is None
    assert citacao_do_engine(None) is None


def test_meta_manda_so_a_chave():
    assert citacao_da_meta({"id": "wamid.B", "context": {"from": "5511", "id": "wamid.A"}}) == {
        "wa_id": "wamid.A",
        "texto": None,
    }
    assert citacao_da_meta({"context": {"forwarded": True}}) is None
    assert citacao_da_meta({"text": {"body": "oi"}}) is None


def test_trecho_do_balao_usa_o_rotulo_da_midia():
    assert trecho_do_balao("Bom dia", None) == "Bom dia"
    assert trecho_do_balao("[image]", [{"kind": "image"}]) == "📷 Foto"
    assert trecho_do_balao("", [{"kind": "document"}]) == "📄 Documento"
    assert len(trecho_do_balao("a" * 900, None)) == 300


# ─── o que sai ──────────────────────────────────────────────────────────────


def _cliente_que_guarda(guardado, resposta):
    class _Resp:
        status_code = 200
        text = ""

        def json(self):
            return resposta

    class _Cli:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            guardado.append((url, json))
            return _Resp()

    return _Cli


CITADA = {"id": "3EB0ABC", "remote_jid": "5511999990000@s.whatsapp.net", "from_me": False, "texto": "Qual horário?"}


def test_engine_leva_o_quote_no_texto(monkeypatch):
    guardado = []
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", _cliente_que_guarda(guardado, {"waMessageId": "X"}))
    cfg = ConnectorConfig(data={"instance_id": "inst", "api_key": "k"})
    msg = OutboundMessage(external_chat_id="5511999990000", content="Às 15h", responder_a=CITADA)
    _rodar(whatsapp.WhatsAppConnector().send(cfg, msg))
    url, corpo = guardado[-1]
    assert url.endswith("/messages/text")
    assert corpo["quoted"] == {
        "key": {"id": "3EB0ABC", "remoteJid": "5511999990000@s.whatsapp.net", "fromMe": False},
        "message": {"conversation": "Qual horário?"},
    }


def test_engine_sem_citacao_segue_igual(monkeypatch):
    guardado = []
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", _cliente_que_guarda(guardado, {"waMessageId": "X"}))
    cfg = ConnectorConfig(data={"instance_id": "inst", "api_key": "k"})
    _rodar(whatsapp.WhatsAppConnector().send(cfg, OutboundMessage(external_chat_id="5511", content="oi")))
    assert guardado[-1][1] == {"to": "5511", "text": "oi"}


def test_engine_cita_tambem_na_foto(monkeypatch):
    guardado = []
    monkeypatch.setattr(whatsapp.httpx, "AsyncClient", _cliente_que_guarda(guardado, {"waMessageId": "X"}))
    cfg = ConnectorConfig(data={"instance_id": "inst", "api_key": "k"})
    foto = ConnectorAttachment(kind="image", url="https://r2/f.jpg", mime="image/jpeg")
    _rodar(whatsapp.WhatsAppConnector().send(cfg, OutboundMessage("5511", "olha", [foto], responder_a=CITADA)))
    url, corpo = guardado[-1]
    assert url.endswith("/messages/image") and corpo["quoted"]["key"]["id"] == "3EB0ABC"


def test_meta_leva_o_context(monkeypatch):
    guardado = []
    monkeypatch.setattr(
        whatsapp_cloud.httpx, "AsyncClient", _cliente_que_guarda(guardado, {"messages": [{"id": "wamid.Y"}]})
    )
    cfg = ConnectorConfig(data={"phone_number_id": "PID", "token": "TOK"})
    citada = {**CITADA, "id": "wamid.A"}
    foto = ConnectorAttachment(kind="image", url="https://r2/f.jpg", mime="image/jpeg")
    _rodar(
        whatsapp_cloud.WhatsAppCloudConnector().send(cfg, OutboundMessage("5511", "olha", [foto], responder_a=citada))
    )
    assert guardado[-1][1]["context"] == {"message_id": "wamid.A"}
    guardado.clear()
    _rodar(whatsapp_cloud.WhatsAppCloudConnector().send(cfg, OutboundMessage("5511", "", [foto])))
    assert "context" not in guardado[-1][1]


# ─── a rota: o que dá para citar ───────────────────────────────────────────


class _Db:
    def __init__(self, msg):
        self.msg = msg

    async def get(self, _model, _id):
        return self.msg


def _conv():
    return SimpleNamespace(id=10, external_id="5511999990000")


def _msg(**kw):
    base = dict(
        id=77,
        conversation_id=10,
        role="user",
        content="Qual horário?",
        attachments_json=None,
        wa_message_id="3EB0ABC",
        wa_remote_jid="5511999990000@s.whatsapp.net",
        wa_from_me=False,
        member_id=None,
    )
    return SimpleNamespace(**{**base, **kw})


def test_cita_a_mensagem_do_contato():
    canal, gravado = _rodar(
        conversations._citacao_para_envio(_Db(_msg()), _conv(), SimpleNamespace(kind="whatsapp"), 77)
    )
    assert canal == CITADA
    assert gravado == {"wa_id": "3EB0ABC", "texto": "Qual horário?", "message_id": 77, "role": "user"}


def test_mensagem_sem_chave_explica_por_que_nao():
    with pytest.raises(HTTPException) as e:
        _rodar(
            conversations._citacao_para_envio(
                _Db(_msg(role="assistant", wa_message_id=None)), _conv(), SimpleNamespace(kind="whatsapp_cloud"), 77
            )
        )
    assert e.value.status_code == 422 and "sem citar" in e.value.detail


def test_mensagem_de_outra_conversa_nao():
    with pytest.raises(HTTPException) as e:
        _rodar(
            conversations._citacao_para_envio(
                _Db(_msg(conversation_id=99)), _conv(), SimpleNamespace(kind="whatsapp"), 77
            )
        )
    assert e.value.status_code == 404


def test_canal_que_nao_cita_recusa():
    with pytest.raises(HTTPException) as e:
        _rodar(conversations._citacao_para_envio(_Db(_msg()), _conv(), SimpleNamespace(kind="telegram"), 77))
    assert e.value.status_code == 422 and "WhatsApp" in e.value.detail


def test_nota_interna_nao_se_cita():
    with pytest.raises(HTTPException):
        _rodar(conversations._citacao_para_envio(_Db(_msg(role="note")), _conv(), SimpleNamespace(kind="whatsapp"), 77))


# ─── oficial: a mensagem NOSSA ganha a chave pelo status de entrega (09/12/2026) ───


def test_oficial_cita_a_nossa_pela_chave_do_status(monkeypatch):
    from services import entrega_whatsapp

    async def _achou(_db, _conv, alvo):
        assert alvo.id == 77
        return "wamid.NOSSA"

    monkeypatch.setattr(entrega_whatsapp, "wamid_da_nossa", _achou)
    alvo = _msg(role="agent", content="Visita às 9h", wa_message_id=None, wa_remote_jid=None, member_id=5)
    canal, gravado = _rodar(
        conversations._citacao_para_envio(_Db(alvo), _conv(), SimpleNamespace(kind="whatsapp_cloud"), 77)
    )
    assert canal["id"] == "wamid.NOSSA" and canal["from_me"] is True
    assert gravado["wa_id"] == "wamid.NOSSA" and gravado["role"] == "agent" and gravado["member_id"] == 5


def test_oficial_sem_status_explica(monkeypatch):
    from services import entrega_whatsapp

    async def _nada(*_a):
        return None

    monkeypatch.setattr(entrega_whatsapp, "wamid_da_nossa", _nada)
    alvo = _msg(role="assistant", wa_message_id=None)
    with pytest.raises(HTTPException) as e:
        _rodar(conversations._citacao_para_envio(_Db(alvo), _conv(), SimpleNamespace(kind="whatsapp_cloud"), 77))
    assert e.value.status_code == 422 and "sem citar" in e.value.detail


def test_qr_nao_procura_chave_no_status(monkeypatch):
    from services import entrega_whatsapp

    async def _nao_devia(*_a):
        raise AssertionError("no QR a chave vem da própria mensagem")

    monkeypatch.setattr(entrega_whatsapp, "wamid_da_nossa", _nao_devia)
    with pytest.raises(HTTPException):
        _rodar(
            conversations._citacao_para_envio(
                _Db(_msg(role="agent", wa_message_id=None)), _conv(), SimpleNamespace(kind="whatsapp"), 77
            )
        )


def test_wamid_por_mensagem_casa_como_os_tiques():
    from datetime import datetime, timedelta

    from services.entrega_whatsapp import wamid_por_mensagem

    t = datetime(2026, 12, 9, 15, 0, 0)
    nossas = [(1, t, None), (2, t + timedelta(seconds=90), None)]
    statuses = [
        ("w1a", t + timedelta(seconds=2), 3, None, None),  # 1º balão da mensagem 1
        ("w1b", t + timedelta(seconds=4), 3, None, None),  # 2º balão da mensagem 1
        ("w2", t + timedelta(seconds=91), 2, None, None),  # o vizinho fica com a 2
        ("w9", t + timedelta(minutes=10), 3, None, None),  # longe demais: de ninguém
    ]
    assert wamid_por_mensagem(nossas, statuses) == {1: "w1a", 2: "w2"}


def test_wamid_por_mensagem_ignora_o_que_falhou():
    from datetime import datetime, timedelta

    from services.entrega_whatsapp import wamid_por_mensagem

    t = datetime(2026, 12, 9, 15, 0, 0)
    assert wamid_por_mensagem([(1, t, None)], [("wf", t + timedelta(seconds=1), 9, 131047, "x")]) == {}
    # a chave já gravada na mensagem vence o casamento por hora
    assert wamid_por_mensagem([(1, t, "wx")], [("wx", t + timedelta(minutes=30), 2, None, None)]) == {1: "wx"}


def test_mensagem_apagada_nao_se_cita():
    """Citar traria de volta, no balão do contato, o texto que acabou de ser apagado (revisão de 09/12)."""
    with pytest.raises(HTTPException) as e:
        _rodar(
            conversations._citacao_para_envio(
                _Db(_msg(apagada_em="2026-12-09")), _conv(), SimpleNamespace(kind="whatsapp"), 77
            )
        )
    assert e.value.status_code == 422 and "apagada" in e.value.detail
