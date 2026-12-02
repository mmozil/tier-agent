"""«Coisas que o WhatsApp tem» (02/12/2026, o dono): filtro «Lidas», «marcar como não lida» e fixar no topo.

- «Lidas» é o par de «Não lidas»: as duas somam o total, e conversa só de disparo (sem fala do contato) é lida.
- «Marcar como não lida» volta a última mensagem do contato para não lida; a leitura é da EQUIPE (uma marca por
  conversa). Conversa que já está não lida não encolhe a contagem.
- Fixar é por PESSOA, até 3: fica no topo da primeira página (se cabe no filtro) e não se repete nas seguintes.
"""

import asyncio
import re
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.db import Base
from models import TaAgent, TaConnector, TaConversaFixada, TaConversation, TaMessageLog, TaTenant
from routes import conversations
from services import conversa_fixada

T0 = datetime(2026, 12, 2, 10, 0)
DONO = dict(tenant_id=17, member_id=None, role="owner", user_id=5)
DEBORA = dict(tenant_id=17, member_id=23, role="admin", user_id=5)


def _rodar(coro):
    laco = asyncio.new_event_loop()
    try:
        return laco.run_until_complete(coro)
    finally:
        laco.close()


class _Db:
    def __init__(self, s):
        self.s = s

    async def execute(self, q, *a, **k):
        if "ta_connector_membro" in str(q):
            return SimpleNamespace(all=lambda: [])
        return self.s.execute(q, *a, **k)

    def add(self, o):
        self.s.add(o)

    async def commit(self):
        self.s.commit()

    async def rollback(self):
        self.s.rollback()


def _conv(i, minutos, visto=None, **k):
    return TaConversation(
        id=i, agent_id=26, connector_kind="whatsapp_cloud", external_id=f"55119{i:08d}@s.whatsapp.net",
        last_message_at=T0 + timedelta(minutes=minutos), started_at=T0, msg_count=1, status="active",
        csat_state="none", priority="none", followup_step=0, tags=[], visto_equipe_em=visto, **k,
    )  # fmt: skip


def _msg(cid, role, minutos):
    return TaMessageLog(conversation_id=cid, role=role, content=role, created_at=T0 + timedelta(minutes=minutos))


@pytest.fixture
def s(monkeypatch):
    motor = create_engine("sqlite://")
    Base.metadata.create_all(
        motor,
        tables=[m.__table__ for m in (TaTenant, TaAgent, TaConnector, TaConversation, TaMessageLog, TaConversaFixada)],
    )

    async def _nomes(_t, _externos):
        return {}

    async def _sem_agenda(_db, _t, _o):
        return None

    monkeypatch.setattr(conversations.nome_crm, "nomes_do_crm", _nomes)
    monkeypatch.setattr(conversations, "_completar_com_agenda", _sem_agenda)
    with Session(motor, expire_on_commit=False) as sess:
        sess.add(TaTenant(id=17, nome="CCDA", email="x@x"))
        sess.add(TaAgent(id=26, tenant_id=17, nome="Nathalia"))
        # 1: lida (vista depois da fala) · 2: não lida (2 do contato depois de vista) · 3: só disparo (lida)
        # 4, 5, 6: lidas, mais antigas
        sess.add_all([
            _conv(1, 50, visto=T0 + timedelta(minutes=60)), _conv(2, 40, visto=T0), _conv(3, 30),
            _conv(4, 20, visto=T0 + timedelta(hours=2)), _conv(5, 10, visto=T0 + timedelta(hours=2)),
            _conv(6, 5, visto=T0 + timedelta(hours=2)),
        ])  # fmt: skip
        sess.add_all([
            _msg(1, "user", 45), _msg(2, "user", 35), _msg(2, "user", 38), _msg(3, "agent", 30),
            _msg(4, "user", 15), _msg(5, "user", 8), _msg(6, "user", 3),
        ])  # fmt: skip
        sess.commit()
        yield sess
    motor.dispose()


_PADRAO = dict(
    agent_id=None, status=None, tag=None, scope=None, view=None, de=None, ate=None, responsavel=None, numero=None,
    canal=None, agente=None, time_id=None, fila=None, contato=None, busca=None, antes_de=None, antes_id=None, limit=200,
)  # fmt: skip


def _lista(s, quem=DONO, **k):
    r = _rodar(conversations.list_conversations(**{**_PADRAO, **k}, user=SimpleNamespace(**quem), db=_Db(s)))
    return r


def _ids(s, quem=DONO, **k):
    return [c.id for c in _lista(s, quem, **k)]


def _dona(s):
    async def f(_db, cid, _user):
        c = s.get(TaConversation, cid)
        if c is None:
            raise HTTPException(404, "Conversa não encontrada")
        return c

    return f


def test_lidas_e_nao_lidas_somam_o_total_e_disparo_e_lida(s):
    assert _ids(s, fila="nao_lidas") == [2]
    assert _ids(s, fila="lidas") == [1, 3, 4, 5, 6]
    assert sorted(_ids(s, fila="lidas") + _ids(s, fila="nao_lidas")) == sorted(_ids(s))


def test_marcar_nao_lida_volta_a_ultima_do_contato(s, monkeypatch):
    monkeypatch.setattr(conversations, "_get_owned_conversation", _dona(s))
    u = SimpleNamespace(**DONO)
    r = _rodar(conversations.marcar_nao_lida(1, user=u, db=_Db(s)))
    assert r == {"ok": True, "nao_lidas": 1}
    assert 1 in _ids(s, fila="nao_lidas")
    # já não lida com 2: continua 2 (não encolhe)
    assert _rodar(conversations.marcar_nao_lida(2, user=u, db=_Db(s)))["nao_lidas"] == 2
    # só disparo, sem fala do contato: recusa explicando
    with pytest.raises(HTTPException) as e:
        _rodar(conversations.marcar_nao_lida(3, user=u, db=_Db(s)))
    assert e.value.status_code == 409 and "não tem mensagem do contato" in e.value.detail
    # e «marcar como lida» (o /visto de sempre) desfaz
    _rodar(conversations.marcar_visto(1, user=u, db=_Db(s)))
    assert 1 not in _ids(s, fila="nao_lidas")


def test_fixada_vai_ao_topo_so_para_quem_fixou_e_nao_repete(s, monkeypatch):
    monkeypatch.setattr(conversations, "_get_owned_conversation", _dona(s))
    _rodar(conversations.fixar_conversa(5, user=SimpleNamespace(**DONO), db=_Db(s)))
    r = _lista(s)
    assert [c.id for c in r] == [5, 1, 2, 3, 4, 6]
    assert [c.fixada for c in r] == [True, False, False, False, False, False]
    # a Débora não fixou nada: a lista dela não muda
    assert _ids(s, DEBORA) == [1, 2, 3, 4, 5, 6]
    # página seguinte depois da 3: a fixada não reaparece
    pag = _ids(s, antes_de=T0 + timedelta(minutes=30), antes_id=3)
    assert pag == [4, 6]
    # a página normal encolhe pelo número de fixadas: limite 3 = 1 fixada + 2
    assert _ids(s, limit=3) == [5, 1, 2]
    # e nunca passa do limite, mesmo só com a fixada
    assert _ids(s, limit=1) == [5]
    # «outras conversas do contato» é histórico: o pino não entra
    assert [c.fixada for c in _lista(s, contato=s.get(TaConversation, 5).external_id)] == [False]
    # em «Não lidas» a fixada lida não entra
    assert _ids(s, fila="nao_lidas") == [2]
    # desafixar devolve ao lugar
    _rodar(conversations.desafixar_conversa(5, user=SimpleNamespace(**DONO), db=_Db(s)))
    assert _ids(s) == [1, 2, 3, 4, 5, 6]


def test_limite_de_3_explica_e_pino_que_nao_enxerga_libera_vaga(s, monkeypatch):
    monkeypatch.setattr(conversations, "_get_owned_conversation", _dona(s))
    u = SimpleNamespace(**DONO)
    for i in (4, 5, 6):
        _rodar(conversations.fixar_conversa(i, user=u, db=_Db(s)))
    _rodar(conversations.fixar_conversa(6, user=u, db=_Db(s)))  # de novo: nada muda
    with pytest.raises(HTTPException) as e:
        _rodar(conversations.fixar_conversa(1, user=u, db=_Db(s)))
    assert e.value.status_code == 409 and "desafixe uma delas" in e.value.detail
    # a 6 foi apagada: o pino dela não ocupa mais vaga
    s.delete(s.get(TaConversation, 6))
    s.commit()
    _rodar(conversations.fixar_conversa(1, user=u, db=_Db(s)))
    assert _ids(s)[:3] == [1, 4, 5]
    assert {f.conversation_id for f in s.query(TaConversaFixada).all()} == {1, 4, 5}


def test_quem_e_por_pessoa():
    assert conversa_fixada.quem(SimpleNamespace(member_id=23, user_id=5)) == "m23"
    assert conversa_fixada.quem(SimpleNamespace(member_id=None, user_id=5)) == "u5"


def _nao_lidas(s, cid):
    return _rodar(conversations._nao_lidas(_Db(s), [cid])).get(cid, 0)


def test_resposta_de_pessoa_da_equipe_marca_como_lida(s):
    """M7, 02/12: 90 das 197 «não lidas» já tinham resposta pelo celular. Respondeu = leu, como no WhatsApp."""
    assert _nao_lidas(s, 2) == 2
    # a IA respondeu: continua não lida (régua de 13/11)
    s.add(TaMessageLog(conversation_id=2, role="assistant", content="ia", created_at=T0 + timedelta(minutes=39)))
    s.commit()
    assert _nao_lidas(s, 2) == 2
    # disparo depois da fala da família: ninguém leu nada — continua não lida
    s.add(TaMessageLog(conversation_id=2, role="agent", content="d", member_id=None, model_used="Disparo · x",
                       created_at=T0 + timedelta(minutes=40)))  # fmt: skip
    s.add(TaMessageLog(conversation_id=2, role="agent", content="d", member_id=7, model_used="Disparo · x",
                       created_at=T0 + timedelta(minutes=41)))  # fmt: skip
    s.commit()
    assert _nao_lidas(s, 2) == 2
    # a consultora respondeu pelo celular: lida
    s.add(TaMessageLog(conversation_id=2, role="agent", content="oi", member_id=7, wa_from_me=True,
                       created_at=T0 + timedelta(minutes=42)))  # fmt: skip
    s.commit()
    assert _nao_lidas(s, 2) == 0
    s.refresh(s.get(TaConversation, 2))
    assert s.get(TaConversation, 2).visto_equipe_em == T0 + timedelta(minutes=42)
    # a família volta a falar depois: 1 não lida, como no WhatsApp
    s.add(_msg(2, "user", 43))
    s.commit()
    assert _nao_lidas(s, 2) == 1
    # o celular de número SEM dono (eco gravado sem membro) também conta
    s.add(TaMessageLog(conversation_id=2, role="agent", content="eco", member_id=None, wa_from_me=True,
                       created_at=T0 + timedelta(minutes=44)))  # fmt: skip
    s.commit()
    assert _nao_lidas(s, 2) == 0
    s.refresh(s.get(TaConversation, 2))
    assert s.get(TaConversation, 2).visto_equipe_em == T0 + timedelta(minutes=44)
    # resposta com hora ANTERIOR ao visto não faz o visto voltar
    s.add(TaMessageLog(conversation_id=2, role="agent", content="x", member_id=7, created_at=T0))
    s.commit()
    s.refresh(s.get(TaConversation, 2))
    assert s.get(TaConversation, 2).visto_equipe_em == T0 + timedelta(minutes=44)


def test_resposta_humana_regra():
    from models import resposta_humana
    from services.crm_primeira_resposta import e_resposta_humana

    casos = [("agent", None), ("agent", ""), ("agent", "Modelo · lembrete"), ("agent", "Disparo · campanha"),
             ("assistant", "openai/gpt-4o"), ("assistant", "Callback · tour"), ("user", None), ("note", None)]  # fmt: skip
    # a mesma régua de «pessoa» do CRM (primeira resposta): as duas não podem divergir
    assert [resposta_humana(*c) for c in casos] == [e_resposta_humana(*c) for c in casos]
    assert resposta_humana("agent", None)  # o dono, ou o celular de número sem dono
    assert not resposta_humana("agent", "Disparo · campanha")
    assert not resposta_humana("assistant", "openai/gpt-4o") and not resposta_humana("note", None)


def test_botao_de_cima_soma_com_a_lateral(s):
    # «Não lidas» de cima + nada na lateral = a fila de sempre; com «Lidas», o par
    assert _ids(s, leitura="nao_lidas") == [2]
    assert _ids(s, leitura="lidas") == [1, 3, 4, 5, 6]
    # lateral «Não lidas» + botão «Não lidas»: não duplica a condição nem muda o resultado
    assert _ids(s, fila="nao_lidas", leitura="nao_lidas") == [2]
    # contraditório (lateral «Não lidas» + «Lidas»): vazio, sem erro
    assert _ids(s, fila="nao_lidas", leitura="lidas") == []


# ── «Marcar como lida» em lote (02/12/2026, o Augusto): todas as não lidas do filtro, ou as escolhidas ──
_PADRAO_LOTE = dict(
    agent_id=None, status=None, tag=None, scope=None, view=None, de=None, ate=None, responsavel=None, numero=None,
    canal=None, agente=None, time_id=None, fila=None, leitura=None, busca=None,
)  # fmt: skip


def _lote(s, ids=None, quem=DONO, vistas_ate=None, **k):
    body = conversations.MarcarLidasIn(ids=ids, vistas_ate=vistas_ate)
    return _rodar(conversations.marcar_lidas(body, **{**_PADRAO_LOTE, **k}, user=SimpleNamespace(**quem), db=_Db(s)))


def test_marcar_todas_como_lidas_vale_para_o_filtro_da_tela(s):
    # com o botão «Lidas» escolhido não há não lida na tela: nada muda
    assert _lote(s, leitura="lidas")["marcadas"] == 0
    assert _ids(s, fila="nao_lidas") == [2]
    # «Tudo»: só a 2 estava não lida — as lidas não são tocadas
    r = _lote(s)
    assert r["marcadas"] == 1 and r["ids"] == [2]
    assert _ids(s, fila="nao_lidas") == []
    # Lidas + Não lidas continua somando o total
    assert sorted(_ids(s, fila="lidas")) == sorted(_ids(s))


def test_marcar_escolhidas_so_toca_as_escolhidas_nao_lidas_e_da_conta(s, monkeypatch):
    monkeypatch.setattr(conversations, "_get_owned_conversation", _dona(s))
    u = SimpleNamespace(**DONO)
    _rodar(conversations.marcar_nao_lida(1, user=u, db=_Db(s)))
    assert sorted(_ids(s, fila="nao_lidas")) == [1, 2]
    # conversa de OUTRA conta no meio das escolhidas: fica como está
    s.add(TaConversation(
        id=9, agent_id=99, connector_kind="whatsapp_cloud", external_id="5511900000009@s.whatsapp.net",
        last_message_at=T0, started_at=T0, msg_count=1, status="active", csat_state="none", priority="none",
        followup_step=0, tags=[], visto_equipe_em=None,
    ))  # fmt: skip
    s.add(_msg(9, "user", 1))
    s.commit()
    r = _lote(s, ids=[1, 4, 9])
    assert r["marcadas"] == 1 and r["ids"] == [1]  # a 4 já era lida; a 9 não é desta conta
    assert _ids(s, fila="nao_lidas") == [2]
    assert s.get(TaConversation, 9).visto_equipe_em is None
    # lista vazia: nada a fazer, sem erro
    assert _lote(s, ids=[])["marcadas"] == 0


def _conv_nao_lida(s, i, minutos_da_fala, **k):
    s.add(_conv(i, minutos_da_fala, **k))
    s.add(_msg(i, "user", minutos_da_fala))
    s.commit()


def test_o_que_chega_depois_da_tela_continua_nao_lido(s):
    """Revisão 02/12/2026: o lote gravava `now()` e levava junto o que o contato mandou DEPOIS de a tela carregar
    (inclusive durante o «confirm»). Agora a tela manda o relógio do servidor da última carga (`agora` do /resumo)."""
    corte = T0 + timedelta(minutes=65)
    _conv_nao_lida(s, 7, 50)  # não lida, tudo antes do corte → fica lida
    s.add_all([_msg(2, "user", 70), _msg(1, "user", 70)])  # a 2 (não lida) e a 1 (lida) recebem fala DEPOIS
    # a 8 foi aberta por alguém depois do corte e já tem fala nova: o visto não volta para trás
    s.add(_conv(8, 95, visto=T0 + timedelta(minutes=90)))
    s.add(_msg(8, "user", 95))
    s.commit()
    r = _lote(s, vistas_ate=corte)
    assert r["ids"] == [7] and r["marcadas"] == 1
    # o que chegou depois continua não lido — e a 2 andou até o corte (o que a tela mostrou virou lido)
    assert sorted(_ids(s, fila="nao_lidas")) == [1, 2, 8]
    assert s.get(TaConversation, 2).visto_equipe_em == corte
    assert s.get(TaConversation, 8).visto_equipe_em == T0 + timedelta(minutes=90)
    # o mesmo vale para as escolhidas
    _conv_nao_lida(s, 11, 66)
    r = _lote(s, ids=[11], vistas_ate=corte)
    assert r["ids"] == [] and 11 in _ids(s, fila="nao_lidas")
    # corte com fuso vira UTC: 08:10 em Brasília = 11:10 UTC = depois da fala das 11:06 → agora a 11 fica lida
    corte_br = conversations.MarcarLidasIn(vistas_ate="2026-12-02T08:10:00-03:00").vistas_ate
    assert _lote(s, ids=[11], vistas_ate=corte_br)["ids"] == [11]
    assert s.get(TaConversation, 11).visto_equipe_em == T0 + timedelta(minutes=70)
    # corte no futuro vale como «agora»
    r = _lote(s, vistas_ate=datetime(2999, 1, 1))
    assert sorted(r["ids"]) == [1, 2, 8] and _ids(s, fila="nao_lidas") == []
    assert s.get(TaConversation, 2).visto_equipe_em < datetime(2999, 1, 1)


def _jsonb_no_sqlite(monkeypatch):
    real = conversations.text

    def _texto(sql):  # `tags @> CAST(:x AS jsonb)` do Postgres → o equivalente SQLite, só no teste
        m = re.search(r"ta_conversation\.tags @> CAST\(:(\w+) AS jsonb\)", sql)
        if not m:
            return real(sql)
        return real(
            "EXISTS (SELECT 1 FROM json_each(ta_conversation.tags) "
            f"WHERE json_each.value = json_extract(:{m.group(1)}, '$[0]'))"
        )

    monkeypatch.setattr(conversations, "text", _texto)


def test_etiqueta_do_lote_e_a_mesma_regua_da_lista(s, monkeypatch):
    """Revisão 02/12/2026: a lista filtra a etiqueta no SQL em minúsculas e DEPOIS exata em Python; o lote só fazia
    a primeira — «VIP» ou « » marcavam o que a lista não mostra."""
    _jsonb_no_sqlite(monkeypatch)
    _conv_nao_lida(s, 7, 50)
    s.get(TaConversation, 2).tags = ["vip"]
    s.commit()
    for tag in ("VIP", " "):
        assert _ids(s, tag=tag) == []
        assert _lote(s, tag=tag)["marcadas"] == 0
    assert _ids(s, tag="vip") == [2]
    r = _lote(s, tag="vip")
    assert r["ids"] == [2]
    assert _ids(s, fila="nao_lidas") == [7]


def test_lote_grande_vai_em_pedacos(s, monkeypatch):
    # o asyncpg recusa mais de 32.767 parâmetros: o UPDATE vai em pedaços (aqui, de 1 em 1)
    monkeypatch.setattr(conversations, "_LOTE_DO_UPDATE", 1)
    for i in (7, 8, 9):
        _conv_nao_lida(s, i, 50 + i)
    r = _lote(s)
    assert sorted(r["ids"]) == [2, 7, 8, 9] and _ids(s, fila="nao_lidas") == []
