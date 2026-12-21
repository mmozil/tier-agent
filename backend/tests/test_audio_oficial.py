"""Áudio do número oficial (WhatsApp Cloud), 21/12/2026 — caso do CCDA relatado pelo Augusto.

Uma família mandou 9 áudios curtos que o Whisper não transcreveu: na conversa ficava só o texto
«[áudio não compreendido]», o áudio NÃO era guardado (ninguém conseguia ouvir) e a IA respondeu
«não consegui entender» 8 vezes seguidas. Agora o áudio fica na conversa como anexo, e do 2º áudio
que não transcreve em diante a IA para e chama a equipe.
"""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from core.db import Base
from models import TaAgent, TaConnector, TaConversation, TaMessageLog, TaTenant
from routes import webhooks
from services import agent_runtime
from services.agent_runtime import AUDIO_NAO_COMPREENDIDO

WA = "5511987654321"


def _rodar(coro):
    return asyncio.get_event_loop().run_until_complete(coro)


# ─── o áudio é guardado ────────────────────────────────────────────────────


def _storage(monkeypatch, *, url=None, quebra=False):
    from services import storage_service

    subidos = []

    def _upload(content, **kw):
        if quebra:
            raise RuntimeError("R2 fora")
        subidos.append((len(content), kw))
        return {"url": url, "storage": "r2" if (url or "").startswith("http") else "filesystem"}

    monkeypatch.setattr(storage_service.storage, "upload", _upload)
    return subidos


def test_audio_guardado_vira_anexo_que_toca(monkeypatch):
    subidos = _storage(monkeypatch, url="https://cdn.exemplo/inbound/whatsapp-cloud/a.ogg")
    a = _rodar(webhooks._guardar_midia_cloud(b"OGG!!", kind="audio", mime="audio/ogg; codecs=opus"))
    assert (a.kind, a.url, a.size_bytes, a.erro) == ("audio", "https://cdn.exemplo/inbound/whatsapp-cloud/a.ogg", 5, None)
    # a extensão sai do mime sem o «; codecs=…»
    assert subidos[0][1]["folder"] == "inbound/whatsapp-cloud"
    assert subidos[0][1]["filename"] == "audio.ogg"


def test_armazenamento_fora_entra_marcado_e_nao_quebra(monkeypatch):
    _storage(monkeypatch, quebra=True)
    a = _rodar(webhooks._guardar_midia_cloud(b"OGG!!", kind="audio", mime="audio/ogg"))
    assert (a.kind, a.url, a.erro) == ("audio", None, "nao_baixada")


def _fluxo_audio(monkeypatch, *, transcreve: str | None, baixa: bytes | None = b"OGG!!"):
    """Roda o processamento do oficial com um áudio; devolve o que chegou ao runtime."""
    recebido = {}

    @asynccontextmanager
    async def _banco():
        yield SimpleNamespace(rollback=None)

    async def _inbound(_db, **kw):
        recebido.update(kw)

    async def _conn(*_a, **_k):
        return SimpleNamespace(id=56, config_json_enc="x")

    async def _sem_espera(*_a):
        return None

    class _Cloud:
        async def mark_read_and_typing(self, cfg, mid):
            return None

        async def download_media(self, token, media_id):
            assert media_id == "MIDA"
            return baixa

    async def _transcreve(_b, language="pt"):
        return SimpleNamespace(ok=bool(transcreve), text=transcreve or "", error=None if transcreve else "vazio",
                               duration_seconds=2.0)

    import importlib

    import core.db as core_db
    import core.encryption as cripto
    from services.voice import whisper_local

    registro = importlib.import_module("services.connectors.registry")
    monkeypatch.setattr(core_db, "db_context", _banco)
    monkeypatch.setattr(agent_runtime, "handle_inbound_message", _inbound)
    monkeypatch.setattr(agent_runtime, "resolve_connector_by_instance", _conn)
    monkeypatch.setattr(cripto, "decrypt", lambda _x: '{"token": "TOKEN"}')
    monkeypatch.setattr(registro.registry, "get", lambda _k: _Cloud())
    monkeypatch.setattr(whisper_local, "transcribe_bytes", _transcreve)
    monkeypatch.setattr(asyncio, "sleep", _sem_espera)
    _storage(monkeypatch, url="https://cdn.exemplo/inbound/whatsapp-cloud/b.ogg")
    _rodar(webhooks._process_cloud_message_humanized(
        phone_number_id="pnid", mid="a1", from_id=WA, sender_name="Maria", text_content="[audio]",
        attachments=[], audio_media_id="MIDA", audio_mime="audio/ogg",
    ))
    return recebido


def test_audio_que_nao_transcreve_fica_na_conversa_para_ouvir(monkeypatch):
    r = _fluxo_audio(monkeypatch, transcreve=None)
    assert r["text_content"] == AUDIO_NAO_COMPREENDIDO
    [a] = r["attachments"]
    assert (a.kind, a.url, a.erro) == ("audio", "https://cdn.exemplo/inbound/whatsapp-cloud/b.ogg", None)


def test_audio_que_transcreve_tambem_fica_guardado(monkeypatch):
    r = _fluxo_audio(monkeypatch, transcreve="Qual o valor da mensalidade?")
    assert r["text_content"] == "Qual o valor da mensalidade?"
    assert [(a.kind, bool(a.url)) for a in r["attachments"]] == [("audio", True)]


def test_audio_que_nao_baixa_entra_marcado(monkeypatch):
    r = _fluxo_audio(monkeypatch, transcreve=None, baixa=None)
    [a] = r["attachments"]
    assert (a.kind, a.url, a.erro) == ("audio", None, "nao_baixada")


# ─── do 2º áudio que não transcreve em diante, chama a equipe ──────────────


class _Db:
    def __init__(self, s):
        self.s = s

    async def execute(self, q, *a, **k):
        return self.s.execute(q, *a, **k)


@pytest.fixture
def sessao():
    motor = create_engine("sqlite://")
    Base.metadata.create_all(
        motor, tables=[m.__table__ for m in (TaTenant, TaAgent, TaConnector, TaConversation, TaMessageLog)]
    )
    with Session(motor, expire_on_commit=False) as s:
        yield s
    motor.dispose()


def _msg(s, conv, role, content, minutos_atras):
    s.add(TaMessageLog(conversation_id=conv, role=role, content=content,
                       created_at=datetime.utcnow() - timedelta(minutes=minutos_atras)))


def test_conta_so_os_audios_do_contato_na_janela(sessao):
    _msg(sessao, 7, "user", AUDIO_NAO_COMPREENDIDO, 1)       # o que acabou de chegar
    _msg(sessao, 7, "user", AUDIO_NAO_COMPREENDIDO, 30)      # o anterior → 2
    _msg(sessao, 7, "user", AUDIO_NAO_COMPREENDIDO, 60 * 5)  # fora da janela de 2 h
    _msg(sessao, 7, "assistant", AUDIO_NAO_COMPREENDIDO, 2)  # não é do contato
    _msg(sessao, 7, "user", "Bom dia", 3)
    _msg(sessao, 8, "user", AUDIO_NAO_COMPREENDIDO, 1)       # outra conversa
    sessao.commit()
    assert _rodar(agent_runtime.audios_nao_compreendidos_recentes(_Db(sessao), 7)) == 2
    assert _rodar(agent_runtime.audios_nao_compreendidos_recentes(_Db(sessao), 8)) == 1


def test_conta_recomeca_quando_a_equipe_escreve(sessao):
    _msg(sessao, 9, "user", AUDIO_NAO_COMPREENDIDO, 40)
    _msg(sessao, 9, "agent", "Oi, aqui é a Clebia", 20)    # a equipe respondeu
    _msg(sessao, 9, "user", AUDIO_NAO_COMPREENDIDO, 1)
    sessao.commit()
    assert _rodar(agent_runtime.audios_nao_compreendidos_recentes(_Db(sessao), 9)) == 1


def test_conta_recomeca_depois_que_a_ia_ja_passou_por_audio(sessao):
    _msg(sessao, 10, "user", AUDIO_NAO_COMPREENDIDO, 50)
    _msg(sessao, 10, "user", AUDIO_NAO_COMPREENDIDO, 45)
    _msg(sessao, 10, "assistant", agent_runtime.AUDIO_FALHOU_REPLY, 44)  # passou; depois devolveram
    _msg(sessao, 10, "user", AUDIO_NAO_COMPREENDIDO, 1)
    sessao.commit()
    assert _rodar(agent_runtime.audios_nao_compreendidos_recentes(_Db(sessao), 10)) == 1
