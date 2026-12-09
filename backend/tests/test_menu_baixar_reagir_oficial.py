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
    # Loop próprio, sem mexer no loop compartilhado: `asyncio.run` o zera no fim e derruba os testes
    # que vêm depois e usam `get_event_loop()`.
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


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


def _cliente_falso(monkeypatch, *, status=200, headers=None, blocos=(b"\xff\xd8", b"\xff\xd9")):
    """`httpx.AsyncClient` de mentira no formato que a rota usa: `send(build_request(...), stream=True)`."""
    estado = {"fechado_resp": False, "fechado_cli": False, "pedido": None}

    class _Resp:
        status_code = status

        def __init__(self):
            self.headers = dict(headers or {"content-type": "image/jpeg"})

        async def aiter_bytes(self):
            for b in blocos:
                yield b

        async def aclose(self):
            estado["fechado_resp"] = True

    class _Cli:
        def __init__(self, **k):
            assert k.get("follow_redirects") is False  # redirecionamento levaria para fora do armazenamento

        def build_request(self, metodo, url):
            estado["pedido"] = (metodo, url)
            return (metodo, url)

        async def send(self, _req, stream=False):
            assert stream is True  # em blocos: nunca juntar o arquivo inteiro na memória
            return _Resp()

        async def aclose(self):
            estado["fechado_cli"] = True

    monkeypatch.setattr("httpx.AsyncClient", _Cli)
    return estado


def _consumir(resp):
    async def _ler():
        partes = [b async for b in resp.body_iterator]
        if resp.background:
            await resp.background()
        return b"".join(partes)

    return _rodar(_ler())


def test_baixa_do_armazenamento_com_nome_e_sem_cache(rota_baixar, monkeypatch):
    baixar, registros = rota_baixar([{"kind": "image", "mime": "image/jpeg", "url": "https://pub-tier.r2.dev/a.jpg"}])
    estado = _cliente_falso(monkeypatch)
    r = _rodar(baixar(0))
    assert estado["pedido"] == ("GET", "https://pub-tier.r2.dev/a.jpg")
    assert _consumir(r) == b"\xff\xd8\xff\xd9"
    assert r.media_type == "image/jpeg"
    assert 'filename="foto-2.jpg"' in r.headers["content-disposition"]
    assert r.headers["cache-control"] == "private, no-store"
    assert registros and registros[0]["via"] == "baixar_anexo"
    assert estado["fechado_resp"] and estado["fechado_cli"]  # a conexão fecha no fim da entrega


def test_arquivo_grande_pelo_cabecalho_e_recusado_antes_de_baixar(rota_baixar, monkeypatch):
    baixar, _ = rota_baixar([{"kind": "document", "url": "https://pub-tier.r2.dev/grande.pdf"}])
    estado = _cliente_falso(monkeypatch, headers={"content-length": str(rotas._LIMITE_DOWNLOAD + 1)})
    with pytest.raises(HTTPException) as e:
        _rodar(baixar(0))
    assert e.value.status_code == 413
    assert estado["fechado_resp"] and estado["fechado_cli"]


def test_armazenamento_sem_o_arquivo_vira_502_e_fecha(rota_baixar, monkeypatch):
    baixar, _ = rota_baixar([{"kind": "image", "url": "https://pub-tier.r2.dev/sumiu.jpg"}])
    estado = _cliente_falso(monkeypatch, status=404)
    with pytest.raises(HTTPException) as e:
        _rodar(baixar(0))
    assert e.value.status_code == 502
    assert estado["fechado_resp"] and estado["fechado_cli"]


def test_mime_estranho_vira_octet_stream(rota_baixar, monkeypatch):
    # o tipo vem do aparelho de quem mandou; quebra de linha no cabeçalho seria injeção
    mime_ruim = "text/plain" + chr(13) + chr(10) + "X-Evil: 1"
    baixar, _ = rota_baixar([{"kind": "document", "mime": mime_ruim, "url": "https://pub-tier.r2.dev/a"}])
    _cliente_falso(monkeypatch)
    r = _rodar(baixar(0))
    assert r.media_type == "application/octet-stream"
    _consumir(r)


def test_sem_cabecalho_de_tamanho_corta_no_teto(rota_baixar, monkeypatch):
    baixar, _ = rota_baixar([{"kind": "document", "url": "https://pub-tier.r2.dev/a.bin"}])
    monkeypatch.setattr(rotas, "_LIMITE_DOWNLOAD", 3)
    estado = _cliente_falso(monkeypatch, headers={}, blocos=(b"ab", b"cd", b"ef"))
    r = _rodar(baixar(0))
    # interrompe em vez de fechar o arquivo «completo»: um PDF cortado não pode parecer inteiro
    with pytest.raises(RuntimeError):
        _consumir(r)
    assert estado["fechado_resp"] and estado["fechado_cli"]


def test_arquivo_comprimido_sai_sem_o_tamanho_do_armazenamento(rota_baixar, monkeypatch):
    baixar, _ = rota_baixar([{"kind": "document", "url": "https://pub-tier.r2.dev/a.txt", "mime": "text/plain"}])
    _cliente_falso(monkeypatch, headers={"content-length": "2", "content-encoding": "gzip"}, blocos=(b"descomprimido",))
    r = _rodar(baixar(0))
    assert r.headers.get("content-length") is None  # o «2» do armazenamento cortaria o arquivo no navegador
    assert _consumir(r) == b"descomprimido"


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


# ── janela da reação no oficial (revisão de 09/12) ──────────────────────────


@pytest.fixture
def rota_reagir(monkeypatch):
    """Roda `reagir_mensagem` no número oficial sem banco: a última da família e a idade do balão são dados."""
    from datetime import datetime, timedelta

    def montar(*, horas_desde_familia, dias_do_balao=0):
        agora = datetime.utcnow()
        conv = SimpleNamespace(id=1, external_id="5511987654321")
        conn = SimpleNamespace(id=56, kind="whatsapp_cloud", config_json_enc="x")
        msg = SimpleNamespace(
            id=2, conversation_id=1, role="user", wa_message_id="wamid.ALVO", reacoes_json=None,
            created_at=agora - timedelta(days=dias_do_balao),
        )
        ultima = None if horas_desde_familia is None else agora - timedelta(hours=horas_desde_familia)

        class _Res:
            def scalar(self):
                return ultima

        class _Db:
            commits = 0

            async def get(self, _m, _i):
                return msg

            async def execute(self, *_a, **_k):
                return _Res()

            async def commit(self):
                _Db.commits += 1

        enviados, separados = [], []

        class _Impl:
            async def send_reaction(self, _cfg, to, wa_id, emoji):
                enviados.append((to, wa_id, emoji))
                return {"messages": [{"id": "wamid.REACAO"}]}

        async def _canal(*_a, **_k):
            return conv, conn, False

        async def _fora(_db, wamid, tenant_id, connector_id=None):
            separados.append((wamid, tenant_id, connector_id))

        monkeypatch.setattr(rotas, "_canal_da_resposta", _canal)
        monkeypatch.setattr(rotas, "decrypt", lambda _x: "{}")
        monkeypatch.setattr(rotas.registry, "get", lambda _k: _Impl())
        monkeypatch.setattr("services.entrega_whatsapp.fora_do_casamento", _fora)
        user = SimpleNamespace(tenant_id=17, member_id=3, member_name="Ana", role="admin")
        corpo = rotas.ReacaoIn(emoji="👍")
        return (lambda: rotas.reagir_mensagem(1, 2, corpo, user=user, db=_Db())), enviados, separados, msg

    return montar


def test_reacao_oficial_fora_das_24h_nao_sai(rota_reagir):
    reagir, enviados, _, _ = rota_reagir(horas_desde_familia=25)
    with pytest.raises(HTTPException) as e:
        _rodar(reagir())
    assert e.value.status_code == 422 and "24 h" in e.value.detail
    assert enviados == []  # nada foi mandado à Meta


def test_reacao_oficial_sem_mensagem_da_familia_nao_sai(rota_reagir):
    reagir, enviados, _, _ = rota_reagir(horas_desde_familia=None)
    with pytest.raises(HTTPException) as e:
        _rodar(reagir())
    assert e.value.status_code == 422
    assert enviados == []


def test_reacao_oficial_em_balao_de_mais_de_30_dias_nao_sai(rota_reagir):
    reagir, enviados, _, _ = rota_reagir(horas_desde_familia=1, dias_do_balao=31)
    with pytest.raises(HTTPException) as e:
        _rodar(reagir())
    assert e.value.status_code == 422 and "30 dias" in e.value.detail
    assert enviados == []


def test_reacao_oficial_dentro_da_janela_sai_e_separa_o_wamid_da_reacao(rota_reagir):
    reagir, enviados, separados, msg = rota_reagir(horas_desde_familia=2)
    r = _rodar(reagir())
    assert enviados == [("5511987654321", "wamid.ALVO", "👍")]
    assert separados == [("wamid.REACAO", 17, 56)]  # o status da reação não vira o tique de outra mensagem
    assert r["reacoes"]["nosso"]["emoji"] == "👍"
    assert msg.reacoes_json["nosso"]["nome"] == "Ana"


def test_mensagem_apagada_nao_recebe_reacao(rota_reagir):
    reagir, enviados, _, msg = rota_reagir(horas_desde_familia=1)
    msg.apagada_em = "2026-12-09"
    with pytest.raises(HTTPException) as e:
        _rodar(reagir())
    assert e.value.status_code == 422 and "apagada" in e.value.detail
    assert enviados == []
