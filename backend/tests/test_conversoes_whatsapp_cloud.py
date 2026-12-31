"""Conversões do anúncio de WhatsApp (CAPI for Business Messaging) — rota chamada pelo ERP (31/12/2026).

O ERP manda os eventos; aqui entram só a WABA e o token do número. O conjunto de dados é do cliente:
sem `criar_dataset` a rota NUNCA cria (só consulta).
"""

import asyncio
import json

import pytest
from fastapi import HTTPException

from routes import integrations_tier as it


class _Resp:
    def __init__(self, status, data):
        self.status_code = status
        self._data = data

    def json(self):
        if self._data is None:
            raise ValueError("sem json")
        return self._data


class _Cli:
    def __init__(self, datasets, post_dataset=None, eventos=(200, {"events_received": 1})):
        self.datasets = datasets
        self.post_dataset = post_dataset
        self.eventos = eventos
        self.chamadas = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url, params=None):
        self.chamadas.append(("GET", url, None))
        return _Resp(200, {"data": [{"id": d} for d in self.datasets]})

    async def post(self, url, params=None, data=None):
        self.chamadas.append(("POST", url, data))
        if url.endswith("/dataset"):
            return _Resp(*self.post_dataset)
        if isinstance(self.eventos, Exception):
            raise self.eventos
        return _Resp(*self.eventos)


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


@pytest.fixture
def ambiente(monkeypatch):
    estado = {}

    async def cfg(db, tenant_id, agent_id):
        return "TOKEN", "555"

    monkeypatch.setattr(it, "_cfg_conversao", cfg)
    monkeypatch.setattr(it, "_DATASET_POR_WABA", {})
    monkeypatch.setattr(it, "_check_secret", lambda s: None)

    def instalar(cli):
        import httpx

        monkeypatch.setattr(httpx, "AsyncClient", lambda timeout=None: cli)
        estado["cli"] = cli
        return cli

    return instalar


def _corpo(**kw):
    ev = {"event_name": "QualifiedLead", "event_time": 1767196800, "event_id": "AR:x",
          "user_data": {"ctwa_clid": "AR", "whatsapp_business_account_id": "999"}}
    return it.CloudConversaoIn(tenant_id=17, events=[ev], **kw)


def test_poe_a_waba_do_tenant_e_o_canal_e_repassa_a_resposta_crua(ambiente):
    cli = ambiente(_Cli(["DS1"]))
    r = _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    assert r == {"status_http": 200, "corpo": {"events_received": 1}, "dataset_id": "DS1"}
    metodo, url, data = cli.chamadas[-1]
    assert url.endswith("/DS1/events")
    ev = json.loads(data["data"])[0]
    assert ev["user_data"]["whatsapp_business_account_id"] == "555"  # nunca a que veio de fora
    assert ev["action_source"] == "business_messaging" and ev["messaging_channel"] == "whatsapp"


def test_sem_dataset_e_sem_criar_nao_cria_nada(ambiente):
    cli = ambiente(_Cli([], post_dataset=(200, {"id": "NOVO"})))
    with pytest.raises(HTTPException) as e:
        _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    assert e.value.status_code == 409
    assert [c[0] for c in cli.chamadas] == ["GET"]


def test_com_criar_cria_o_dataset_e_envia(ambiente):
    cli = ambiente(_Cli([], post_dataset=(200, {"id": "NOVO"})))
    r = _rodar(it.cloud_conversion_events(_corpo(criar_dataset=True), x_tier_integration_secret="s", db=None))
    assert r["dataset_id"] == "NOVO"
    assert [(c[0], c[1].rsplit("/", 1)[-1]) for c in cli.chamadas] == [("GET", "dataset"), ("POST", "dataset"), ("POST", "events")]


def test_erro_ao_criar_dataset_volta_no_envelope(ambiente):
    ambiente(_Cli([], post_dataset=(403, {"error": {"code": 200, "message": "sem permissão"}})))
    r = _rodar(it.cloud_conversion_events(_corpo(criar_dataset=True), x_tier_integration_secret="s", db=None))
    assert r["status_http"] == 403 and r["etapa"] == "dataset" and r["dataset_id"] is None


def test_limite_de_eventos():
    with pytest.raises(HTTPException):
        _rodar(it.cloud_conversion_events(it.CloudConversaoIn(tenant_id=1, events=[]), x_tier_integration_secret=None, db=None))


def test_consulta_do_dataset_so_le(ambiente):
    cli = ambiente(_Cli(["DS9"]))
    r = _rodar(it.cloud_conversion_dataset(tenant_id=17, x_tier_integration_secret="s", db=None))
    assert r == {"waba_id": "555", "dataset_id": "DS9", "erro": None}
    assert [c[0] for c in cli.chamadas] == ["GET"]


def test_dataset_fica_guardado_e_nao_e_consultado_de_novo(ambiente):
    cli = ambiente(_Cli(["DS1"]))
    _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    assert [c[0] for c in cli.chamadas] == ["GET", "POST", "POST"]


def test_saiu_e_nao_voltou_e_incerto_e_nao_saiu_nao_e(ambiente):
    import httpx

    ambiente(_Cli(["DS1"], eventos=httpx.ReadTimeout("lento")))
    r = _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    assert r["incerto"] is True and r["status_http"] is None
    ambiente(_Cli(["DS1"], eventos=httpx.ConnectError("recusou")))
    r = _rodar(it.cloud_conversion_events(_corpo(), x_tier_integration_secret="s", db=None))
    assert "incerto" not in r and r["status_http"] is None
