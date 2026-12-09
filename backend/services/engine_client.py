"""Cliente Tier WhatsApp Engine — provisiona instâncias por tenant.

Engine API (https://whats.tier.finance):
- POST /v1/instances           — cria instance (admin Bearer)
- POST /v1/instances/{id}/connect  — conecta + retorna QR
- GET  /v1/instances/{id}/status   — status + QR
- POST /v1/instances/{id}/disconnect
- DELETE /v1/instances/{id}
"""

import logging

import httpx

from core.config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()


class EngineError(Exception):
    def __init__(self, msg: str, *, status: int | None = None, body: str | None = None):
        super().__init__(msg)
        self.status = status
        self.body = body


def _admin_headers() -> dict:
    return {
        "Authorization": f"Bearer {settings.tier_whatsapp_engine_admin_key}",
        "Content-Type": "application/json",
    }


def _instance_headers(api_key: str) -> dict:
    return {"X-API-Key": api_key, "Content-Type": "application/json"}


async def create_instance(tenant_id: int, name: str) -> dict:
    """Cria nova instância WhatsApp na Engine (schema camelCase Fastify).

    Retorna: { id, apiKey, status, ... }
    """
    if not settings.tier_whatsapp_engine_tenant_id:
        raise EngineError("TIER_WHATSAPP_ENGINE_TENANT_ID não configurado")

    url = f"{settings.tier_whatsapp_engine_url}/v1/instances"
    payload = {
        "tenantId": settings.tier_whatsapp_engine_tenant_id,
        "name": name,
        "webhookUrl": "https://api-agent.tier.finance/api/v1/webhooks/whatsapp-engine",
    }
    # A instância PRECISA nascer com o webhook_secret setado, senão o Engine assina
    # o webhook com o global (WEBHOOK_HMAC_SECRET) e o tier-agent rejeita com 401
    # (routes/webhooks.py verifica HMAC com TIER_WHATSAPP_WEBHOOK_SECRET). Todas as
    # instâncias do tier-agent batem no mesmo receiver, então usam o mesmo secret.
    # Sem isto, todo cliente/número novo nasce mudo até alguém corrigir no DB.
    if settings.tier_whatsapp_webhook_secret:
        payload["webhookSecret"] = settings.tier_whatsapp_webhook_secret
    async with httpx.AsyncClient(timeout=12) as cli:
        r = await cli.post(url, json=payload, headers=_admin_headers())
    if r.status_code >= 400:
        raise EngineError(
            f"create_instance falhou: {r.status_code} {r.text[:200]}",
            status=r.status_code,
            body=r.text[:400],
        )
    return r.json()


async def connect_instance(instance_id: str, api_key: str) -> dict:
    """Inicia conexão + gera QR code. Body {} obrigatório (Fastify reject empty)."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/connect"
    async with httpx.AsyncClient(timeout=12) as cli:
        r = await cli.post(url, json={}, headers=_instance_headers(api_key))
    if r.status_code >= 400:
        raise EngineError(
            f"connect falhou: {r.status_code} {r.text[:200]}",
            status=r.status_code,
            body=r.text[:400],
        )
    return r.json()


async def on_whatsapp(instance_id: str, api_key: str, numero: str) -> dict | None:
    """O número tem WhatsApp? Devolve {checked, exists, jid} — o `jid` é o endereço
    como o WhatsApp o conhece (com ou sem o 9). `None` = não deu para perguntar."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/on-whatsapp"
    try:
        async with httpx.AsyncClient(timeout=10) as cli:
            r = await cli.post(url, headers=_instance_headers(api_key), json={"number": numero})
        return r.json() if r.status_code < 400 else None
    except Exception:  # noqa: BLE001 — sem a conferência, o envio tenta pelo número digitado
        return None


async def send_reaction(instance_id: str, api_key: str, *, chave: dict, emoji: str) -> None:
    """Reage (emoji embaixo do balão, no WhatsApp do contato) — vazio tira a reação.

    `chave` = {id, remoteJid, fromMe} da mensagem, como o WhatsApp a conhece."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/messages/reaction"
    corpo = {"to": chave["remoteJid"], "messageKey": chave, "emoji": emoji}
    async with httpx.AsyncClient(timeout=15) as cli:
        r = await cli.post(url, headers=_instance_headers(api_key), json=corpo)
    if r.status_code >= 400:
        raise EngineError(f"reação falhou: {r.status_code}", status=r.status_code, body=r.text[:200])


async def send_edit(instance_id: str, api_key: str, *, chave: dict, texto: str) -> None:
    """Edita uma mensagem já enviada (o contato vê «Editada»). O WhatsApp só aceita
    até 15 minutos depois do envio — quem chama confere o prazo antes.

    `chave` = {id, remoteJid, fromMe} da mensagem, como o WhatsApp a conhece."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/messages/edit"
    corpo = {"to": chave["remoteJid"], "messageKey": chave, "text": texto}
    async with httpx.AsyncClient(timeout=15) as cli:
        r = await cli.post(url, headers=_instance_headers(api_key), json=corpo)
    if r.status_code >= 400:
        raise EngineError(f"edição falhou: {r.status_code}", status=r.status_code, body=r.text[:200])


async def send_revoke(instance_id: str, api_key: str, *, chave: dict) -> None:
    """Apaga para todos (09/12/2026): o contato passa a ver «Esta mensagem foi apagada». O WhatsApp
    só deixa apagar a mensagem que NÓS mandamos, e só por uns 2 dias — quem chama confere antes.

    `chave` = {id, remoteJid, fromMe} da mensagem, como o WhatsApp a conhece."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/messages/revoke"
    corpo = {"to": chave["remoteJid"], "messageKey": chave}
    async with httpx.AsyncClient(timeout=15) as cli:
        r = await cli.post(url, headers=_instance_headers(api_key), json=corpo)
    if r.status_code >= 400:
        raise EngineError(f"apagar falhou: {r.status_code}", status=r.status_code, body=r.text[:200])


async def get_status(instance_id: str, api_key: str) -> dict:
    """Status atual + QR code (se aguardando pairing)."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/status"
    async with httpx.AsyncClient(timeout=6) as cli:
        r = await cli.get(url, headers=_instance_headers(api_key))
    if r.status_code >= 400:
        raise EngineError(f"status falhou: {r.status_code}", status=r.status_code, body=r.text[:200])
    return r.json()


async def get_qr(instance_id: str, api_key: str) -> dict:
    """Pega QR code diretamente."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/qr"
    async with httpx.AsyncClient(timeout=6) as cli:
        r = await cli.get(url, headers=_instance_headers(api_key))
    if r.status_code >= 400:
        raise EngineError(f"qr falhou: {r.status_code}", status=r.status_code, body=r.text[:200])
    return r.json()


async def disconnect_instance(instance_id: str, api_key: str) -> dict:
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/disconnect"
    async with httpx.AsyncClient(timeout=8) as cli:
        r = await cli.post(url, json={}, headers=_instance_headers(api_key))
    if r.status_code >= 400:
        raise EngineError(
            f"disconnect falhou: {r.status_code}", status=r.status_code, body=r.text[:200]
        )
    return r.json()


async def logout_instance(instance_id: str, api_key: str) -> dict:
    """Logout de verdade: encerra E apaga a sessão Baileys na Engine.

    `disconnect` só fecha o socket — o vigia da Engine religa sessão válida e a
    instância volta como zumbi, recebendo mensagem sem conector (incidente 31/08:
    a órfã do tenant 17 roubava as mensagens do tenant 15 no mesmo número)."""
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/logout"
    async with httpx.AsyncClient(timeout=15) as cli:
        r = await cli.post(url, json={}, headers=_instance_headers(api_key))
    if r.status_code >= 400:
        raise EngineError(
            f"logout falhou: {r.status_code}", status=r.status_code, body=r.text[:200]
        )
    return r.json()


async def delete_instance(instance_id: str) -> None:
    url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}"
    async with httpx.AsyncClient(timeout=8) as cli:
        r = await cli.delete(url, headers=_admin_headers())
    if r.status_code >= 400 and r.status_code != 404:
        raise EngineError(f"delete falhou: {r.status_code}", status=r.status_code, body=r.text[:200])
