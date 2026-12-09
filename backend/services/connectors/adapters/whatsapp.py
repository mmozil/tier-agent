"""WhatsApp via Tier WhatsApp Engine.

Tier Engine é multi-instance multi-tenant em prod (whats.tier.finance).
Cada agent tem 1 instância Engine. Outbound = POST REST. Inbound = webhook.
"""

import logging

import httpx

from core.config import get_settings
from services.connectors.base import (
    BaseConnector,
    ConnectorConfig,
    ConnectorError,
    OutboundMessage,
)

logger = logging.getLogger(__name__)
settings = get_settings()


def quoted_do_engine(responder_a: dict | None) -> dict | None:
    """Mensagem citada no formato do Engine (09/12/2026): a chave + o conteúdo.

    O Baileys monta o quote nativo com a chave (`stanzaId`) e mostra o conteúdo que
    vai em `message`. Guardamos só o texto da citada — mídia vai pelo rótulo
    («📷 Foto»), que é o que o WhatsApp também desenha no quote."""
    r = responder_a or {}
    if not r.get("id"):
        return None
    return {
        "key": {"id": str(r["id"]), "remoteJid": str(r.get("remote_jid") or ""), "fromMe": bool(r.get("from_me"))},
        "message": {"conversation": str(r.get("texto") or "")},
    }


class WhatsAppConnector:
    kind = "whatsapp"

    async def send(self, config: ConnectorConfig, msg: OutboundMessage) -> dict:
        instance_id = config.data.get("instance_id")
        api_key = config.data.get("api_key")
        if not instance_id or not api_key:
            raise ConnectorError("Config WhatsApp incompleta (instance_id + api_key)", kind=self.kind)

        base = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/messages"
        headers = {"X-API-Key": api_key, "Content-Type": "application/json"}

        # Se tiver áudio anexo, envia áudio (com texto vai no caption se Engine suportar)
        audio = next((a for a in msg.attachments if a.kind == "audio"), None)
        image = next((a for a in msg.attachments if a.kind == "image"), None)
        # Documento (07/10/2026, clipe do inbox). O Engine não tem rota de vídeo:
        # vídeo vai como documento — chega como arquivo, não como vídeo na conversa.
        documento = next((a for a in msg.attachments if a.kind in ("document", "video") and a.url), None)
        # Responder citando (09/12/2026): texto, imagem e documento. Áudio o Engine não cita.
        quoted = quoted_do_engine(msg.responder_a)

        # O eco deste envio volta como `fromMe` — anotado ANTES de postar, senão o eco pode chegar
        # primeiro e ser gravado como fala do celular (ver services/eco_envio.py). O texto é o que o
        # webhook vai extrair do eco: legenda, ou `[tipo]` quando a mídia vai sem legenda.
        from services import eco_envio

        if audio and audio.url:
            _eco = "[audio]"
        elif image:
            _eco = msg.content or "[image]"
        elif documento:
            _eco = "[document]"
        else:
            _eco = msg.content
        await eco_envio.anotar(instance_id, _eco)

        async with httpx.AsyncClient(timeout=60) as cli:
            if audio and audio.url:
                # Mesmo contrato da imagem: o Engine valida `{to, mediaUrl}` e
                # NÃO aceita base64 neste endpoint (`audio_base64`/`audio_url`/
                # `mime` davam 422). Áudio só como bytes cai no `else` e sai
                # como texto — melhor que 422 silencioso.
                body = {"to": msg.external_chat_id, "mediaUrl": audio.url}
                if msg.encaminhada:
                    body["forwarded"] = True
                r = await cli.post(f"{base}/audio", json=body, headers=headers)
            elif image:
                # 🚨 O Engine espera `mediaUrl` (camelCase) — `image_url` levava
                # 422 validation_error. Só apareceu quando o envio proativo com
                # imagem estreou; até então este ramo nunca tinha rodado em prod.
                # Contrato: POST /messages/image {to, mediaUrl, caption?}.
                body = {
                    "to": msg.external_chat_id,
                    "mediaUrl": image.url,
                    "caption": msg.content,
                }
                if quoted:
                    body["quoted"] = quoted
                if msg.encaminhada:
                    body["forwarded"] = True  # o contato vê «Encaminhada» (09/12/2026)
                r = await cli.post(f"{base}/image", json=body, headers=headers)
            elif documento:
                # Contrato: POST /messages/document {to, mediaUrl, fileName, mimeType?}.
                # SEM legenda — quem envia texto junto manda em seguida (ver
                # routes/conversations.py, resposta com anexo).
                body = {
                    "to": msg.external_chat_id,
                    "mediaUrl": documento.url,
                    "fileName": documento.name or "arquivo",
                }
                if documento.mime:
                    body["mimeType"] = documento.mime
                if quoted:
                    body["quoted"] = quoted
                if msg.encaminhada:
                    body["forwarded"] = True  # o contato vê «Encaminhada» (09/12/2026)
                r = await cli.post(f"{base}/document", json=body, headers=headers)
            else:
                body = {"to": msg.external_chat_id, "text": msg.content}
                if quoted:
                    body["quoted"] = quoted
                if msg.encaminhada:
                    body["forwarded"] = True  # o contato vê «Encaminhada» (09/12/2026)
                r = await cli.post(f"{base}/text", json=body, headers=headers)

        if r.status_code >= 400:
            raise ConnectorError(
                f"Tier Engine retornou {r.status_code}: {r.text[:200]}",
                kind=self.kind,
                status_code=r.status_code,
            )
        return r.json()

    async def send_typing(self, config: ConnectorConfig, to: str, state: str = "composing") -> None:
        """Envia presença pro contato. `composing` = o cliente vê '…digitando' no
        WhatsApp dele. Best-effort: falha só loga (não bloqueia a resposta)."""
        instance_id = config.data.get("instance_id")
        api_key = config.data.get("api_key")
        if not instance_id or not api_key or not to:
            return
        url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/presence"
        try:
            async with httpx.AsyncClient(timeout=8) as cli:
                await cli.post(
                    url,
                    json={"to": to, "state": state},
                    headers={"X-API-Key": api_key, "Content-Type": "application/json"},
                )
        except Exception as e:
            logger.debug("send_typing falhou (ignora): %s", e)

    async def validate_config(self, config: ConnectorConfig) -> bool:
        instance_id = config.data.get("instance_id")
        api_key = config.data.get("api_key")
        if not instance_id or not api_key:
            return False
        url = f"{settings.tier_whatsapp_engine_url}/v1/instances/{instance_id}/status"
        try:
            async with httpx.AsyncClient(timeout=5) as cli:
                r = await cli.get(url, headers={"X-API-Key": api_key})
            return r.status_code == 200
        except Exception as e:
            logger.warning("WhatsApp validate falhou: %s", e)
            return False
