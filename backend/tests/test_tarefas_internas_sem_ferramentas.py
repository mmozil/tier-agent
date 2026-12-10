"""Tarefas internas da IA (memória, tom, roteador) nunca recebem as ferramentas do agente.

🚨 10/12/2026: `send_message` sem `tools` entrega as ferramentas do agente a quem chamar. A extração de
memória roda a cada mensagem e recebia a de AGENDAR VISITA — sem o telefone da família."""

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest


def test_extracao_de_memoria_sem_ferramentas(monkeypatch):
    from services import memory_service, tier_engine

    feitas = []

    async def _send(*args, **kwargs):
        feitas.append(kwargs)
        return SimpleNamespace(text="[]", tokens_in=0, tokens_out=0)

    async def _cfg(db, tenant_id):
        return {"enabled": True}

    monkeypatch.setattr(tier_engine, "send_message", _send)
    monkeypatch.setattr(memory_service, "_get_config", _cfg)
    monkeypatch.setattr(memory_service, "_eval_mode", lambda: False)
    asyncio.new_event_loop().run_until_complete(
        memory_service.add(
            None,
            tenant_id=1,
            agent_id=26,
            external_chat_id="5511988887777",
            user_text="sim, às 14",
            assistant_text="ok",
        )
    )
    assert feitas and feitas[0]["tools"] == []


@pytest.mark.parametrize("arquivo", ["services/style_adapter.py", "services/playbook_nodes/routing.py"])
def test_classificacao_sem_ferramentas(arquivo):
    """Os dois classificadores passam `tools=[]` — o porquê está no comentário ao lado."""
    fonte = (Path(__file__).resolve().parent.parent / arquivo).read_text(encoding="utf-8")
    trecho = fonte.split("tier_engine.send_message(", 1)[1].split("except", 1)[0]
    assert "tools=[]" in trecho
