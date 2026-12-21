"""Fila «Precisa de você» calibrada (21/12/2026, CCDA).

A tela mostrava «Não atribuídas = 100» com 851 de verdade (o número era o tamanho da lista, cortada
em 100) e 836 delas já respondidas pela IA ou pela equipe. Agora: conta no banco, sem teto, e
«precisa de você» é a conversa em que o contato falou por último.
"""

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.auth import CurrentUser
from core.db import Base
from models import TaAgent, TaConversation, TaMessageLog, TaNotification, TaTenant
from routes import attention


def _rodar(coro):
    # loop próprio: não mexe no loop global que outros testes (get_event_loop) usam
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


class _Db:
    def __init__(self, s):
        self.s = s

    async def execute(self, q, *a, **k):
        return self.s.execute(q, *a, **k)


@pytest.fixture
def sessao():
    motor = create_engine("sqlite://")
    Base.metadata.create_all(
        motor,
        tables=[m.__table__ for m in (TaTenant, TaAgent, TaConversation, TaMessageLog, TaNotification)],
    )
    with Session(motor, expire_on_commit=False) as s:
        s.add(TaTenant(id=1, nome="Escola", email="escola@exemplo.test"))
        s.add(TaAgent(id=1, tenant_id=1, nome="Agente"))
        s.commit()
        yield s
    motor.dispose()


_seq = iter(range(1, 10_000))


def _conv(s, *, status="active", dono=None, falas=(), dias=0):
    agora = datetime.utcnow() - timedelta(days=dias)
    c = TaConversation(id=next(_seq), agent_id=1, connector_kind="whatsapp_cloud", external_id="5511",
                       status=status, assigned_member_id=dono, last_message_at=agora)
    s.add(c)
    s.flush()
    for i, papel in enumerate(falas):
        s.add(TaMessageLog(conversation_id=c.id, role=papel, content="x",
                           created_at=agora - timedelta(minutes=len(falas) - i)))
    return c


def test_fila_conta_so_quem_espera_resposta_e_sem_teto(sessao):
    s = sessao
    _conv(s, status="handed_off", falas=("assistant", "user"))            # espera — recente
    _conv(s, status="handed_off", falas=("user", "agent"))                # equipe já respondeu
    _conv(s, status="handed_off", falas=("user", "note"))                 # nota interna não é resposta
    _conv(s, status="handed_off", falas=("agent", "user"), dias=20)       # espera — antiga
    _conv(s, falas=("user", "assistant"))                                 # a IA respondeu
    _conv(s, falas=("assistant", "user"), dias=30)                        # sem dono, espera — antiga
    _conv(s, dono=5, falas=("user",))                                     # tem dono: fora
    for _ in range(120):                                                  # mais que o teto da lista
        _conv(s, falas=("user",))
    for _ in range(2):
        s.add(TaNotification(tenant_id=1, category="lead", title="Lead", status="unread"))
    s.commit()

    r = _rodar(attention.attention_queue(user=CurrentUser(1, "dono@x", tenant_id=1), db=_Db(s)))
    c = r["counts"]
    assert (c["aguardando"], c["aguardando_total"], c["aguardando_7d"]) == (3, 4, 2)
    assert (c["nao_atribuidas"], c["nao_atribuidas_total"], c["nao_atribuidas_7d"]) == (121, 122, 120)
    assert c["alertas"] == 2
    assert c["total"] == 3 + 121 + 2
    assert len(r["nao_atribuidas"]) == 100  # a LISTA continua cortada; o número, não
    assert len(r["aguardando"]) == 3
