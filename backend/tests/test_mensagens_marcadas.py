"""Fixar e favoritar mensagem (09/12/2026): o pino é da conversa (equipe toda), a estrela é da pessoa."""

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.db import Base
from models import TaAgent, TaConversation, TaMensagemMarcada, TaMessageLog, TaTenant
from services import mensagens_marcadas as mm


def _rodar(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Db:
    """O que o serviço usa de uma AsyncSession, por cima de uma sessão síncrona de SQLite."""

    def __init__(self, s):
        self.s = s

    async def execute(self, q, *a, **k):
        return self.s.execute(q, *a, **k)

    async def get(self, modelo, chave):
        return self.s.get(modelo, chave)

    def add(self, obj):
        self.s.add(obj)

    async def commit(self):
        self.s.commit()

    async def rollback(self):
        self.s.rollback()


@pytest.fixture
def db():
    motor = create_engine("sqlite://")
    Base.metadata.create_all(
        motor, tables=[m.__table__ for m in (TaTenant, TaAgent, TaConversation, TaMessageLog, TaMensagemMarcada)]
    )
    with Session(motor, expire_on_commit=False) as s:
        s.add_all(
            [
                TaConversation(id=1, agent_id=1, connector_kind="whatsapp", external_id="5511"),
                TaConversation(id=2, agent_id=1, connector_kind="whatsapp", external_id="5522"),
            ]
        )
        t = datetime(2026, 12, 9, 10, 0)
        s.add_all(
            [TaMessageLog(id=i, conversation_id=1, role="agent", content=f"msg {i}", created_at=t) for i in range(1, 6)]
            + [
                TaMessageLog(
                    id=6, conversation_id=1, role="user", content="[image]", created_at=t,
                    attachments_json=[{"kind": "image", "url": "https://r2/a.jpg"}],
                ),
                TaMessageLog(id=9, conversation_id=2, role="agent", content="de outra conversa", created_at=t),
            ]
        )
        s.commit()
        yield _Db(s)
    motor.dispose()


def _user(member_id, nome="Karol"):
    return SimpleNamespace(member_id=member_id, member_name=nome, user_id=50, tenant_id=17)


def _msg(db, mid):
    return db.s.get(TaMessageLog, mid)


def test_fixada_e_da_equipe_e_favorita_e_da_pessoa(db):
    karol, debora = _user(7, "Karol"), _user(8, "Débora")
    _rodar(mm.fixar(db, karol, _msg(db, 2), True))
    _rodar(mm.favoritar(db, karol, _msg(db, 3), True))
    da_karol = _rodar(mm.da_conversa(db, karol, 1))
    da_debora = _rodar(mm.da_conversa(db, debora, 1))
    assert [f["message_id"] for f in da_karol["fixadas"]] == [2] == [f["message_id"] for f in da_debora["fixadas"]]
    assert da_karol["fixadas"][0]["por_nome"] == "Karol" and da_karol["fixadas"][0]["trecho"] == "msg 2"
    assert da_karol["favoritas"] == [3] and da_debora["favoritas"] == []  # a estrela da colega não aparece


def test_ate_tres_fixadas_e_desafixar_libera_a_vaga(db):
    u = _user(7)
    for mid in (1, 2, 3):
        _rodar(mm.fixar(db, u, _msg(db, mid), True))
    with pytest.raises(mm.LimiteDeFixadas):
        _rodar(mm.fixar(db, u, _msg(db, 4), True))
    _rodar(mm.fixar(db, u, _msg(db, 1), False))
    _rodar(mm.fixar(db, u, _msg(db, 4), True))
    assert [f["message_id"] for f in _rodar(mm.da_conversa(db, u, 1))["fixadas"]] == [2, 3, 4]


def test_marcar_duas_vezes_nao_duplica_e_fixar_de_novo_nao_conta_vaga(db):
    u = _user(7)
    for _ in range(2):
        _rodar(mm.favoritar(db, u, _msg(db, 2), True))
        _rodar(mm.fixar(db, u, _msg(db, 2), True))
    assert db.s.query(TaMensagemMarcada).count() == 2
    for mid in (3, 4):
        _rodar(mm.fixar(db, u, _msg(db, mid), True))  # 2 já fixada conta uma vez só: cabem 3 e 4
    assert len(_rodar(mm.da_conversa(db, u, 1))["fixadas"]) == 3


def test_tirar_dos_favoritos_e_so_da_pessoa(db):
    karol, debora = _user(7), _user(8)
    _rodar(mm.favoritar(db, karol, _msg(db, 2), True))
    _rodar(mm.favoritar(db, debora, _msg(db, 2), True))
    _rodar(mm.favoritar(db, karol, _msg(db, 2), False))
    assert _rodar(mm.da_conversa(db, karol, 1))["favoritas"] == []
    assert _rodar(mm.da_conversa(db, debora, 1))["favoritas"] == [2]


def test_dono_sem_member_id_tem_as_proprias_favoritas(db):
    dono = SimpleNamespace(member_id=None, member_name=None, user_id=50, tenant_id=17)
    _rodar(mm.favoritar(db, dono, _msg(db, 5), True))
    _rodar(mm.fixar(db, dono, _msg(db, 5), True))
    r = _rodar(mm.da_conversa(db, dono, 1))
    assert r["favoritas"] == [5] and r["fixadas"][0]["por_nome"] == "Dono da conta"


def test_trecho_de_foto_e_marca_de_outra_conversa_nao_vaza(db):
    u = _user(7)
    _rodar(mm.fixar(db, u, _msg(db, 6), True))
    assert _rodar(mm.da_conversa(db, u, 1))["fixadas"][0]["trecho"] == "📷 Foto"
    _rodar(mm.fixar(db, u, _msg(db, 9), True))
    assert [f["message_id"] for f in _rodar(mm.da_conversa(db, u, 1))["fixadas"]] == [6]
    assert [f["message_id"] for f in _rodar(mm.da_conversa(db, u, 2))["fixadas"]] == [9]
