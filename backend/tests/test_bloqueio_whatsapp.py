"""Bloqueio no WhatsApp oficial (22/12/2026, CCDA): leitura da resposta da Meta e as recusas."""

import asyncio
from types import SimpleNamespace

import pytest

from services import bloqueio_whatsapp as B


def test_ler_resposta_da_meta():
    ok = {
        "messaging_product": "whatsapp",
        "block_users": {"added_users": [{"input": "+5511987654321", "wa_id": "5511987654321"}]},
    }
    assert B.ler_resposta(ok, desbloquear=False) is None
    # desbloquear devolve `removed_users`, não `added_users`
    assert B.ler_resposta(ok, desbloquear=True) == 0
    tirado = {"block_users": {"removed_users": [{"input": "+5511987654321", "wa_id": "5511987654321"}]}}
    assert B.ler_resposta(tirado, desbloquear=True) is None
    parcial = {
        "block_users": {"added_users": [], "failed_users": [{"input": "+5511987654321", "errors": [{"code": 131047}]}]},
        "error": {"code": 139100},
    }
    assert B.ler_resposta(parcial, desbloquear=False) == 131047  # o do número vale mais que o do lote
    assert B.ler_resposta({"error": {"code": 130429}}, desbloquear=False) == 130429
    assert B.ler_resposta({}, desbloquear=False) == 0


class _Resp:
    def __init__(self, dados):
        self._dados = dados
        self.content = b"x"

    def json(self):
        return self._dados


class _Cli:
    chamadas: list = []
    resposta: dict = {}

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, metodo, url, headers=None, json=None):
        _Cli.chamadas.append((metodo, url, json))
        return _Resp(_Cli.resposta)


class _Res:
    def __init__(self, v):
        self.v = v

    def scalars(self):
        return self

    def first(self):
        return self.v


class _Db:
    def __init__(self, registro=None):
        self.adicionados, self.commits, self.execs = [], 0, 0
        self.registro = registro

    async def execute(self, *a, **k):
        self.execs += 1
        return _Res(self.registro)

    def add(self, o):
        self.adicionados.append(o)

    async def commit(self):
        self.commits += 1


def _rodar(monkeypatch, resposta, *, conv="5511987654321", desbloquear=False, registro=None):
    _Cli.chamadas, _Cli.resposta = [], resposta
    monkeypatch.setattr(B.httpx, "AsyncClient", _Cli)

    async def _conv(db, connector_id, numero):
        return SimpleNamespace(id=4280, external_id=conv) if conv else None

    monkeypatch.setattr(B, "conversa_do_numero", _conv)
    db = _Db(registro)
    # laço próprio: `asyncio.run` desliga o laço padrão, que os testes dos callbacks reaproveitam
    laco = asyncio.new_event_loop()
    try:
        r = laco.run_until_complete(
            B.bloquear(
                db,
                tenant_id=17,
                conn=SimpleNamespace(id=56),
                cfg={"phone_number_id": "123", "token": "t"},
                numero="(11) 8765-4321",
                desbloquear=desbloquear,
                motivo="Clicou errado",
                quem="Augusto",
            )
        )
    finally:
        laco.close()
    return r, db


def test_bloqueia_pelo_numero_da_conversa_e_registra(monkeypatch):
    r, db = _rodar(monkeypatch, {"block_users": {"added_users": [{"input": "+5511987654321"}]}})
    metodo, url, corpo = _Cli.chamadas[0]
    assert metodo == "POST" and url.endswith("/123/block_users")
    # vai o wa_id da conversa (com o 9º dígito), não o telefone do cadastro
    assert corpo == {"messaging_product": "whatsapp", "block_users": [{"user": "+5511987654321"}]}
    assert r == {"ok": True, "bloqueado": True, "conversation_id": 4280}
    assert len(db.adicionados) == 1 and db.adicionados[0].quem == "Augusto" and db.commits == 1


def test_desbloquear_usa_delete_e_apaga_o_registro(monkeypatch):
    r, db = _rodar(monkeypatch, {"block_users": {"removed_users": [{"input": "+5511987654321"}]}}, desbloquear=True)
    assert _Cli.chamadas[0][0] == "DELETE" and r["bloqueado"] is False
    # 1 leitura do registro + 1 delete pela chave
    assert db.adicionados == [] and db.execs == 2 and db.commits == 1


def test_desbloquear_vai_pelo_numero_gravado_mesmo_sem_conversa(monkeypatch):
    # revisão 22/12: sem conversa, ia o telefone do cadastro («(11) 8765-4321» → +118765…, número dos EUA)
    reg = SimpleNamespace(id=9, numero="5511987654321")
    r, db = _rodar(
        monkeypatch, {"block_users": {"removed_users": [{"input": "+5511987654321"}]}}, conv=None, desbloquear=True, registro=reg
    )
    metodo, _url, corpo = _Cli.chamadas[0]
    assert metodo == "DELETE" and corpo["block_users"] == [{"user": "+5511987654321"}]
    assert r["bloqueado"] is False and db.execs == 3  # leitura + delete pela chave + delete do registro


def test_desbloquear_sem_registro_nem_conversa_explica(monkeypatch):
    with pytest.raises(B.Recusa) as e:
        _rodar(monkeypatch, {}, conv=None, desbloquear=True)
    assert e.value.codigo == "nao_bloqueado" and _Cli.chamadas == []


class _DbGet:
    def __init__(self, objs):
        self.objs = objs

    async def get(self, modelo, id_):
        return self.objs.get((modelo.__name__, id_))


def _numero(objs, conversa_id, numero="(11) 8765-4321"):
    laco = asyncio.new_event_loop()
    try:
        return laco.run_until_complete(B.numero_do_contato(_DbGet(objs), 17, conversa_id, numero))
    finally:
        laco.close()


def test_numero_sai_do_ponteiro_do_card_quando_e_telefone():
    ag = SimpleNamespace(tenant_id=17)
    conv = SimpleNamespace(agent_id=26, connector_kind="whatsapp", external_id="5511912345678@s.whatsapp.net")
    objs = {("TaConversation", 7): conv, ("TaAgent", 26): ag}
    assert _numero(objs, 7) == "5511912345678"
    # @lid do Baileys não é telefone: cai no cadastro
    conv.external_id = "123456789012345@lid"
    assert _numero(objs, 7) == "(11) 8765-4321"
    # conversa de outro tenant: cai no cadastro
    conv.external_id, ag.tenant_id = "5511912345678", 3
    assert _numero(objs, 7) == "(11) 8765-4321"
    # sem ponteiro / ponteiro que não existe
    assert _numero(objs, None) == "(11) 8765-4321" and _numero(objs, 99) == "(11) 8765-4321"


def test_fora_da_janela_explica_o_que_fazer(monkeypatch):
    falha = {"block_users": {"failed_users": [{"input": "+5511987654321", "errors": [{"code": 131047}]}]}}
    with pytest.raises(B.Recusa) as e:
        _rodar(monkeypatch, falha)
    assert e.value.codigo == "fora_da_janela" and "24 horas" in e.value.mensagem and e.value.meta_code == 131047


def test_quem_nunca_escreveu_nao_vai_a_meta(monkeypatch):
    with pytest.raises(B.Recusa) as e:
        _rodar(monkeypatch, {}, conv=None)
    assert e.value.codigo == "sem_conversa" and _Cli.chamadas == []
