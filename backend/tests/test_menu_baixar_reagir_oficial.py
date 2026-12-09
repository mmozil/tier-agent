"""Menu do balão, fase 1 (09/12/2026): «Baixar» o anexo e reagir também no número OFICIAL.

- O armazenamento público não manda CORS: o navegador não baixa direto, o servidor busca e
  entrega como arquivo. A rota só busca no host do NOSSO armazenamento (senão vira proxy aberto).
- A reação no oficial sai pela Graph API (`type: reaction`); emoji vazio tira.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routes import conversations as rotas
from services.connectors.adapters import whatsapp_cloud
from services.connectors.base import ConnectorConfig


def _rodar(coro):
    return asyncio.run(coro)


# ── nome do arquivo ──────────────────────────────────────────────────────────


def test_nome_do_documento_e_mantido_e_sem_barra():
    a = {"kind": "document", "name": "boleto/dez\\2026.pdf", "url": "https://x/y.pdf"}
    assert rotas.nome_para_baixar(a, 10, 0) == "boleto_dez_2026.pdf"


def test_foto_sem_nome_ganha_extensao_pelo_mime():
    a = {"kind": "image", "mime": "image/png", "url": "https://x/abc"}
    assert rotas.nome_para_baixar(a, 77, 0) == "foto-77.png"


def test_sem_mime_usa_a_extensao_da_url_e_o_indice():
    a = {"kind": "audio", "url": "https://x/pasta/voz.ogg?sig=1"}
    assert rotas.nome_para_baixar(a, 5, 2) == "audio-5-3.ogg"


def test_sem_mime_nem_extensao_cai_no_tipo():
    a = {"kind": "video", "url": "https://x/semextensao"}
    assert rotas.nome_para_baixar(a, 9, 0) == "video-9.mp4"


def test_content_disposition_leva_o_nome_com_acento():
    h = rotas._content_disposition("Matrícula 2027.pdf")
    assert h.startswith('attachment; filename="Matricula 2027.pdf"')
    assert "filename*=UTF-8''Matr%C3%ADcula%202027.pdf" in h


# ── a trava do download ──────────────────────────────────────────────────────


@pytest.fixture
def rota_baixar(monkeypatch):
    """Roda `baixar_anexo` sem banco: conversa 1, mensagem 2 com os anexos dados."""

    def montar(anexos, r2="https://pub-tier.r2.dev"):
        conv = SimpleNamespace(id=1)
        msg = SimpleNamespace(id=2, conversation_id=1, attachments_json=anexos)

        async def _conv(*_a, **_k):
            return conv

        class _Db:
            async def get(self, _model, _id):
                return msg

        registros = []

        async def _registrar(*_a, **k):
            registros.append(k)

        monkeypatch.setattr(rotas, "_get_owned_conversation", _conv)
        monkeypatch.setattr("core.config.get_settings", lambda: SimpleNamespace(r2_public_url=r2))
        monkeypatch.setattr("services.acesso_conversa.registrar", _registrar)
        user = SimpleNamespace(tenant_id=17, member_id=3, role="admin")
        return (lambda i: rotas.baixar_anexo(1, 2, i, user=user, db=_Db())), registros

    return montar


def test_nao_busca_url_de_fora_do_armazenamento(rota_baixar):
    baixar, registros = rota_baixar([{"kind": "image", "url": "https://evil.example.com/a.jpg"}])
    with pytest.raises(HTTPException) as e:
        _rodar(baixar(0))
    assert e.value.status_code == 422
    assert registros == []  # recusou antes de registrar acesso


def test_nao_busca_http_nem_link_nem_midia_com_erro(rota_baixar):
    baixar, _ = rota_baixar(
        [
            {"kind": "image", "url": "http://pub-tier.r2.dev/a.jpg"},
            {"kind": "link", "url": "https://pub-tier.r2.dev/x"},
            {"kind": "image", "url": "https://pub-tier.r2.dev/b.jpg", "erro": "baixar falhou"},
        ]
    )
    for i in range(3):
        with pytest.raises(HTTPException) as e:
            _rodar(baixar(i))
        assert e.value.status_code == 422


def test_indice_fora_da_lista_e_404(rota_baixar):
    baixar, _ = rota_baixar([{"kind": "image", "url": "https://pub-tier.r2.dev/a.jpg"}])
    with pytest.raises(HTTPException) as e:
        _rodar(baixar(3))
    assert e.value.status_code == 404


def test_baixa_do_armazenamento_com_nome_e_sem_cache(rota_baixar, monkeypatch):
    baixar, registros = rota_baixar([{"kind": "image", "mime": "image/jpeg", "url": "https://pub-tier.r2.dev/a.jpg"}])

    class _Resp:
        status_code = 200
        headers = {"content-type": "image/jpeg"}

        async def aiter_bytes(self):
            yield b"\xff\xd8"
            yield b"\xff\xd9"

    class _Stream:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *a):
            return False

    class _Cli:
        def __init__(self, **k):
            assert k.get("follow_redirects") is False  # redirecionamento levaria para fora do armazenamento

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, metodo, url):
            assert (metodo, url) == ("GET", "https://pub-tier.r2.dev/a.jpg")
            return _Stream()

    monkeypatch.setattr("httpx.AsyncClient", _Cli)
    r = _rodar(baixar(0))
    assert r.body == b"\xff\xd8\xff\xd9"
    assert r.media_type == "image/jpeg"
    assert 'filename="foto-2.jpg"' in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "private, no-store"
    assert registros and registros[0]["via"] == "baixar_anexo"


# ── reação no oficial ────────────────────────────────────────────────────────


def _cloud_cfg():
    return ConnectorConfig(data={"phone_number_id": "123", "access_token": "tok"})


def test_reacao_oficial_manda_o_formato_da_graph_api(monkeypatch):
    enviados = []

    class _R:
        status_code = 200
        text = "{}"

        def json(self):
            return {"messages": [{"id": "wamid.R"}]}

    class _Cli:
        def __init__(self, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            enviados.append((url, json))
            return _R()

    monkeypatch.setattr(whatsapp_cloud.httpx, "AsyncClient", _Cli)
    monkeypatch.setattr(whatsapp_cloud, "resolve_cloud_creds", lambda _c: ("123", "tok"))
    conn = whatsapp_cloud.WhatsAppCloudConnector()
    _rodar(conn.send_reaction(_cloud_cfg(), "5511987654321", "wamid.ABC", "👍"))
    _rodar(conn.send_reaction(_cloud_cfg(), "5511987654321", "wamid.ABC", ""))
    url, corpo = enviados[0]
    assert url.endswith("/123/messages")
    assert corpo["type"] == "reaction"
    assert corpo["reaction"] == {"message_id": "wamid.ABC", "emoji": "👍"}
    assert enviados[1][1]["reaction"]["emoji"] == ""  # vazio = tirar a reação


def test_reacao_oficial_recusada_vira_erro_com_codigo_da_meta(monkeypatch):
    class _R:
        status_code = 400
        text = '{"error":{"code":131047,"message":"Re-engagement message"}}'

        def json(self):
            return {"error": {"code": 131047, "message": "Re-engagement message"}}

    class _Cli:
        def __init__(self, **_k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *_a, **_k):
            return _R()

    monkeypatch.setattr(whatsapp_cloud.httpx, "AsyncClient", _Cli)
    monkeypatch.setattr(whatsapp_cloud, "resolve_cloud_creds", lambda _c: ("123", "tok"))
    conn = whatsapp_cloud.WhatsAppCloudConnector()
    with pytest.raises(Exception) as e:
        _rodar(conn.send_reaction(_cloud_cfg(), "5511987654321", "wamid.ABC", "👍"))
    assert getattr(e.value, "meta_code", None) == 131047
