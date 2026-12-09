"""Rotas do menu do balão (09/12/2026): «Apagar para todos» e «Encaminhar», sem banco nem WhatsApp.

- Apagar chama o motor com a chave da NOSSA mensagem (fromMe) e grava quem apagou; o texto fica.
- Encaminhar manda cada destino por si (um que falha não para os outros), com a marca «Encaminhada»,
  e a legenda vai junto só onde o canal aceita.
"""

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from routes import conversas_acoes as rotas


def _rodar(coro):
    # Loop próprio, sem mexer no loop compartilhado: `asyncio.run` o zera no fim e derruba os testes
    # que vêm depois e usam `get_event_loop()`.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Db:
    def __init__(self, msg=None, ultima_da_familia="agora"):
        self.msg = msg
        self.commits = 0
        self.rollbacks = 0
        # última mensagem do contato na conversa de destino (a janela de 24 h do oficial)
        self.ultima = datetime.utcnow() if ultima_da_familia == "agora" else ultima_da_familia

    async def get(self, _model, _id):
        return self.msg

    async def execute(self, *_a, **_k):
        ultima = self.ultima
        return SimpleNamespace(scalar=lambda: ultima)

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def refresh(self, _obj):
        return None


def _user(member_id=7, role="atendente"):
    return SimpleNamespace(member_id=member_id, role=role, is_admin=False, member_name="Karol", tenant_id=17)


def _msg(**k):
    base = dict(
        id=50, conversation_id=1, role="agent", content="Oi, tudo bem?", wa_message_id="WA1", wa_remote_jid=None,
        wa_from_me=True, member_id=7, created_at=datetime.utcnow(), apagada_em=None, apagada_por=None,
        attachments_json=None,
    )
    base.update(k)
    return SimpleNamespace(**base)


# ── apagar ───────────────────────────────────────────────────────────────────


def _canal(kind="whatsapp"):
    conv = SimpleNamespace(id=1, external_id="5511987654321@s.whatsapp.net", contact_name="Família")
    conn = SimpleNamespace(kind=kind, config_json_enc="x")
    return conv, conn


def test_apagar_chama_o_motor_com_a_nossa_chave_e_guarda_quem(monkeypatch):
    conv, conn = _canal()
    chamadas = []

    async def _cr(*_a, **_k):
        return conv, conn, False

    async def _revoke(inst, key, *, chave):
        chamadas.append((inst, key, chave))

    monkeypatch.setattr(rotas, "_canal_da_resposta", _cr)
    monkeypatch.setattr(rotas, "decrypt", lambda _x: json.dumps({"instance_id": "i1", "api_key": "k1"}))
    monkeypatch.setattr(rotas.engine_client, "send_revoke", _revoke)
    msg = _msg()
    db = _Db(msg)
    _rodar(rotas.apagar_mensagem(1, 50, user=_user(), db=db))
    assert chamadas == [("i1", "k1", {"id": "WA1", "remoteJid": conv.external_id, "fromMe": True})]
    assert msg.apagada_em is not None and msg.apagada_por["nome"] == "Karol"
    assert msg.content == "Oi, tudo bem?"  # o texto fica para a equipe
    assert db.commits == 1


def test_apagar_no_oficial_recusa_sem_chamar_nada(monkeypatch):
    conv, conn = _canal("whatsapp_cloud")

    async def _cr(*_a, **_k):
        return conv, conn, False

    async def _revoke(*_a, **_k):
        raise AssertionError("não devia chamar o motor")

    monkeypatch.setattr(rotas, "_canal_da_resposta", _cr)
    monkeypatch.setattr(rotas.engine_client, "send_revoke", _revoke)
    with pytest.raises(HTTPException) as e:
        _rodar(rotas.apagar_mensagem(1, 50, user=_user(), db=_Db(_msg())))
    assert e.value.status_code == 422 and "Meta" in e.value.detail


def test_apagar_falha_do_motor_nao_marca_apagada(monkeypatch):
    conv, conn = _canal()

    async def _cr(*_a, **_k):
        return conv, conn, False

    async def _revoke(*_a, **_k):
        raise RuntimeError("409 nao conectada")

    monkeypatch.setattr(rotas, "_canal_da_resposta", _cr)
    monkeypatch.setattr(rotas, "decrypt", lambda _x: json.dumps({"instance_id": "i1", "api_key": "k1"}))
    monkeypatch.setattr(rotas.engine_client, "send_revoke", _revoke)
    msg = _msg()
    with pytest.raises(HTTPException) as e:
        _rodar(rotas.apagar_mensagem(1, 50, user=_user(), db=_Db(msg)))
    assert e.value.status_code == 502
    assert msg.apagada_em is None


# ── encaminhar ───────────────────────────────────────────────────────────────


def test_o_que_encaminhar_tira_marcador_link_e_midia_quebrada():
    m = _msg(
        content="[image]",
        attachments_json=[
            {"kind": "image", "url": "https://r2/a.jpg"},
            {"kind": "link", "url": "https://site"},
            {"kind": "image", "url": None, "erro": "nao_baixada"},
        ],
    )
    texto, anexos = rotas.o_que_encaminhar(m)
    assert texto == "" and anexos == [{"kind": "image", "url": "https://r2/a.jpg"}]


@pytest.fixture
def envio(monkeypatch):
    """Finge o canal de cada destino; devolve a lista do que «saiu» por destino."""
    saidas: dict[int, list] = {}
    kinds = {}

    async def _cr(_db, destino, _user):
        if destino == 99:
            raise HTTPException(404, "Conversa não encontrada")
        conv = SimpleNamespace(id=destino, external_id=f"55119{destino}", contact_name=f"Contato {destino}")
        return conv, SimpleNamespace(kind=kinds.get(destino, "whatsapp"), config_json_enc="x"), False

    class _Impl:
        def __init__(self, destino):
            self.destino = destino

        async def send(self, _cfg, out):
            saidas.setdefault(int(out.external_chat_id[5:]), []).append(out)
            return {"waMessageId": "NOVO"}

    gravadas = []

    async def _grava(_db, conv, _user, **k):
        m = SimpleNamespace(id=900 + conv.id, conversation_id=conv.id, **{x: k.get(x) for x in ("content",)})
        m.anexos = k.get("anexos")
        gravadas.append(m)
        return m

    async def _nada(*_a, **_k):
        return None

    async def _orig(_db, _cid, _user):
        return SimpleNamespace(id=1)

    monkeypatch.setattr(rotas, "_canal_da_resposta", _cr)
    monkeypatch.setattr(rotas, "_get_owned_conversation", _orig)
    monkeypatch.setattr(rotas, "_gravar_resposta", _grava)
    monkeypatch.setattr(rotas, "_guardar_chave_do_envio", _nada)
    monkeypatch.setattr(rotas, "decrypt", lambda _x: "{}")
    monkeypatch.setattr(rotas.registry, "get", lambda _k: _Impl(None))
    monkeypatch.setattr("services.proactive.marcar_eco_do_envio", _nada)

    async def _tam(_url):
        return 1000

    monkeypatch.setattr(rotas, "_tamanho", _tam)
    return saidas, gravadas, kinds


def test_encaminhar_foto_com_texto_no_qr_vai_num_balao_so_e_marcado(envio):
    saidas, gravadas, _ = envio
    msg = _msg(content="Segue o boleto", attachments_json=[{"kind": "image", "url": "https://r2/a.jpg", "mime": "image/jpeg"}])
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(msg)))
    assert r["resultados"] == [{"conversa": 2, "ok": True, "nome": "Contato 2"}]
    (out,) = saidas[2]
    assert out.encaminhada is True and out.content == "Segue o boleto" and out.attachments[0].kind == "image"
    assert gravadas[0].encaminhada is True


def test_encaminhar_documento_com_texto_no_qr_manda_o_texto_depois(envio):
    saidas, _, _ = envio
    msg = _msg(
        content="Contrato", attachments_json=[{"kind": "document", "url": "https://r2/c.pdf", "mime": "application/pdf", "name": "c.pdf"}]
    )
    _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(msg)))
    doc, txt = saidas[2]
    assert doc.attachments[0].name == "c.pdf" and doc.content == ""
    assert txt.content == "Contrato" and txt.encaminhada is True


def test_no_oficial_a_legenda_vai_junto_do_documento(envio):
    saidas, _, kinds = envio
    kinds[3] = "whatsapp_cloud"
    msg = _msg(content="Contrato", attachments_json=[{"kind": "document", "url": "https://r2/c.pdf", "mime": "application/pdf"}])
    _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[3]), user=_user(), db=_Db(msg)))
    (doc,) = saidas[3]
    assert doc.content == "Contrato"


def test_um_destino_que_falha_nao_para_os_outros_e_nao_repete(envio):
    saidas, _, _ = envio
    db = _Db(_msg())
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2, 99, 2, 4]), user=_user(), db=db))
    assert [x["conversa"] for x in r["resultados"]] == [2, 99, 4]
    assert r["resultados"][1] == {"conversa": 99, "ok": False, "erro": "Conversa não encontrada"}
    assert len(saidas[2]) == 1 and len(saidas[4]) == 1
    assert db.rollbacks == 1


def test_nota_e_mensagem_apagada_nao_encaminham(envio):
    with pytest.raises(HTTPException):
        _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(_msg(role="note"))))
    with pytest.raises(HTTPException):
        _rodar(
            rotas.encaminhar_mensagem(
                1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(_msg(apagada_em=datetime.utcnow()))
            )
        )


def test_no_maximo_cinco_destinos():
    with pytest.raises(ValidationError):
        rotas.EncaminharIn(para=[1, 2, 3, 4, 5, 6])


def test_no_oficial_com_janela_fechada_nao_sai_e_explica(envio):
    saidas, gravadas, kinds = envio
    kinds[3] = "whatsapp_cloud"
    db = _Db(_msg(), ultima_da_familia=datetime.utcnow() - timedelta(hours=30))
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[3, 2]), user=_user(), db=db))
    assert r["resultados"][0]["ok"] is False and "24 h" in r["resultados"][0]["erro"]
    assert r["resultados"][1]["ok"] is True  # o QR não tem janela
    assert 3 not in saidas and len(gravadas) == 1


def test_audio_vai_sem_a_transcricao():
    """O texto do áudio é a transcrição da máquina: encaminhar não pode mandá-lo como se fosse digitado."""
    m = _msg(content="oi eu queria saber da matricula", attachments_json=[{"kind": "audio", "url": "https://r2/a.ogg"}])
    texto, anexos = rotas.o_que_encaminhar(m)
    assert texto == "" and [a["kind"] for a in anexos] == ["audio"]


def test_documento_sem_nome_ganha_o_nome_do_baixar():
    m = _msg(attachments_json=[{"kind": "document", "url": "https://r2/x.pdf", "mime": "application/pdf"}])
    _texto, (doc,) = rotas.o_que_encaminhar(m)
    assert doc["name"] == "documento-50.pdf"


def _impl_que_falha_na(vez: int, saidas: list):
    class _Impl:
        n = 0

        async def send(self, _cfg, out):
            _Impl.n += 1
            if _Impl.n == vez:
                raise RuntimeError("caiu no meio")
            saidas.append(out)
            return {"waMessageId": f"W{_Impl.n}"}

    return _Impl()


def test_parte_que_saiu_fica_gravada_e_a_tela_nao_oferece_repetir(envio, monkeypatch):
    _saidas, gravadas, _ = envio
    foram = []
    monkeypatch.setattr(rotas.registry, "get", lambda _k: _impl_que_falha_na(2, foram))
    msg = _msg(content="Contrato", attachments_json=[{"kind": "document", "url": "https://r2/c.pdf", "name": "c.pdf"}])
    db = _Db(msg)
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=db))
    (res,) = r["resultados"]
    assert res["ok"] is False and res["parcial"] is True and "não encaminhe de novo" in res["erro"].lower()
    assert len(foram) == 1 and foram[0].attachments[0].name == "c.pdf"  # o documento chegou
    assert len(gravadas) == 1 and gravadas[0].content == "[document]" and gravadas[0].encaminhada is True
    # o que saiu já teve commit; o rollback só limpa a sessão para o próximo destino
    assert db.rollbacks == 1


def test_se_nada_saiu_a_recusa_e_inteira_e_nada_fica_gravado(envio, monkeypatch):
    _saidas, gravadas, _ = envio
    foram = []
    monkeypatch.setattr(rotas.registry, "get", lambda _k: _impl_que_falha_na(1, foram))
    db = _Db(_msg())
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=db))
    (res,) = r["resultados"]
    assert res["ok"] is False and "parcial" not in res
    assert foram == [] and gravadas == [] and db.rollbacks == 1


def test_audio_nao_compreendido_do_oficial_nao_vira_texto_encaminhado(envio):
    """No oficial o áudio recebido não vira anexo: sobra só o marcador da transcrição que falhou."""
    with pytest.raises(HTTPException) as e:
        _rodar(
            rotas.encaminhar_mensagem(
                1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(_msg(role="user", content="[áudio não compreendido]"))
            )
        )
    assert e.value.status_code == 422


def test_enviada_mas_nao_gravada_nao_oferece_repetir(envio, monkeypatch):
    saidas, _gravadas, _ = envio

    async def _quebra(*_a, **_k):
        raise RuntimeError("banco caiu")

    monkeypatch.setattr(rotas, "_gravar_resposta", _quebra)
    r = _rodar(rotas.encaminhar_mensagem(1, 50, rotas.EncaminharIn(para=[2]), user=_user(), db=_Db(_msg())))
    (res,) = r["resultados"]
    assert len(saidas[2]) == 1  # chegou ao contato
    assert res["ok"] is False and res["parcial"] is True and "não encaminhe de novo" in res["erro"].lower()

