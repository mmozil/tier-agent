"""WhatsApp Cloud API (oficial Meta) — connector.

Diferente do Baileys: SEM QR, SEM sessão, SEM socket — REST puro com a Graph API
+ webhook inbound da Meta. Zero risco de ban por automação.

config (TaConnector.config_json_enc):
  {
    "phone_number_id": "<id do número na WABA>",   # usado como instance_id
    "token": "<system user token permanente>",
    "waba_id": "<id da WhatsApp Business Account>", # opcional
    "display_phone": "+55 11 ...."                  # opcional, só pra UI
  }

Envio:  POST https://graph.facebook.com/v21.0/{phone_number_id}/messages
Janela 24h: dentro dela manda texto livre; fora, só template aprovado.
"""

import logging
import os

import httpx

from services.connectors.base import ConnectorConfig, ConnectorError, OutboundMessage

logger = logging.getLogger(__name__)

GRAPH_VERSION = "v21.0"
GRAPH_BASE = f"https://graph.facebook.com/{GRAPH_VERSION}"


def resolve_cloud_creds(config: ConnectorConfig) -> tuple[str | None, str | None]:
    """Resolve (phone_number_id, token) do conector COM fallback pra env.

    O token Cloud (System User permanente) só vive no config criptografado do
    conector — se o conector é apagado, o token some junto e o canal morre calado.
    O fallback via env (`WHATSAPP_CLOUD_TOKEN` / `WHATSAPP_CLOUD_PHONE_NUMBER_ID`,
    setados no Coolify) mantém o número oficial vivo mesmo nesse cenário. Config
    sempre tem prioridade; env é só rede de segurança.
    """
    pnid = config.data.get("phone_number_id") or os.getenv("WHATSAPP_CLOUD_PHONE_NUMBER_ID")
    token = config.data.get("token") or os.getenv("WHATSAPP_CLOUD_TOKEN")
    if not config.data.get("token") and token:
        logger.warning("Cloud API usando TOKEN de fallback (env) — conector sem token próprio")
    return pnid, token


def normalize_wa_number(chat_id: str | None) -> str:
    """Cloud API espera só dígitos (E.164 sem '+'). O remoteJid pode vir como
    '5511999999999@s.whatsapp.net' ou já como wa_id — fica só os dígitos."""
    return "".join(c for c in (chat_id or "") if c.isdigit())


def erro_da_meta(r: httpx.Response) -> tuple[int | None, str | None]:
    """(código, texto) do erro que a Graph API devolveu (11/11/2026).

    Formato: `{"error": {"code": 131026, "message": "(#131026) …", "error_user_msg"?,
    "error_data": {"details": "…"}}}`. O texto prefere o que é escrito para gente
    (`error_user_msg`), depois o detalhe, depois a mensagem técnica. Resposta que não é JSON
    devolve (None, None) — quem chama cai no texto cru, como antes.
    """
    try:
        e = (r.json() or {}).get("error") or {}
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(e, dict):
        return None, None
    try:
        code = int(e["code"]) if e.get("code") is not None else None
    except (TypeError, ValueError):
        code = None
    det = (e.get("error_data") or {}).get("details") if isinstance(e.get("error_data"), dict) else None
    texto = e.get("error_user_msg") or det or e.get("message")
    return code, (str(texto) if texto else None)


class WhatsAppCloudConnector:
    kind = "whatsapp_cloud"

    async def send(self, config: ConnectorConfig, msg: OutboundMessage) -> dict:
        phone_number_id, token = resolve_cloud_creds(config)
        if not phone_number_id or not token:
            raise ConnectorError(
                "Config Cloud API incompleta (phone_number_id + token)", kind=self.kind
            )

        url = f"{GRAPH_BASE}/{phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        to = normalize_wa_number(msg.external_chat_id)

        image = next((a for a in msg.attachments if a.kind == "image" and a.url), None)
        document = next((a for a in msg.attachments if a.kind == "document" and a.url), None)
        audio = next((a for a in msg.attachments if a.kind == "audio" and a.url), None)
        # 14/11/2026 — vídeo pelo painel (anexo no número oficial); antes caía no texto vazio.
        video = next((a for a in msg.attachments if a.kind == "video" and a.url), None)

        if image:
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "image",
                "image": {"link": image.url, "caption": msg.content or ""},
            }
        elif document:
            doc = {"link": document.url, "caption": msg.content or ""}
            if document.name:
                # sem `filename` o contato recebe «Sem título» — o nome do arquivo vai junto
                doc["filename"] = document.name
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "document",
                "document": doc,
            }
        elif video:
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "video",
                "video": {"link": video.url, "caption": msg.content or ""},
            }
        elif audio:
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "audio",
                "audio": {"link": audio.url},
            }
        else:
            # Página sem imagem de prévia → link limpo, sem o ícone do site esticado e borrado
            # (11/11/2026, CCDA). Sem link, ou página que não deu para ler: prévia ligada, como antes.
            from services.previa_link import pagina_tem_imagem

            previa = (await pagina_tem_imagem(msg.content)) is not False
            body = {
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"preview_url": previa, "body": msg.content or ""},
            }
        # Responder citando (09/12/2026): a Meta monta o quote com a chave da citada.
        if (msg.responder_a or {}).get("id"):
            body["context"] = {"message_id": str(msg.responder_a["id"])}

        async with httpx.AsyncClient(timeout=30) as cli:
            r = await cli.post(url, json=body, headers=headers)
        if r.status_code >= 400:
            # 470/131047 = fora da janela 24h (precisa template). Erro claro pro caller.
            code, detalhe = erro_da_meta(r)
            raise ConnectorError(
                f"Cloud API retornou {r.status_code}: {r.text[:300]}",
                kind=self.kind,
                status_code=r.status_code,
                meta_code=code,
                detalhe=detalhe,
            )
        return r.json()

    async def send_reaction(self, config: ConnectorConfig, to: str, message_id: str, emoji: str) -> dict:
        """Reação com emoji a uma mensagem (09/12/2026). Emoji vazio tira a reação — é assim
        que a Graph API desfaz. Segue a janela de 24 h como qualquer mensagem livre."""
        phone_number_id, token = resolve_cloud_creds(config)
        if not phone_number_id or not token:
            raise ConnectorError("Config Cloud API incompleta (phone_number_id + token)", kind=self.kind)
        body = {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": normalize_wa_number(to),
            "type": "reaction",
            "reaction": {"message_id": str(message_id), "emoji": emoji or ""},
        }
        async with httpx.AsyncClient(timeout=30) as cli:
            r = await cli.post(
                f"{GRAPH_BASE}/{phone_number_id}/messages",
                json=body,
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            )
        if r.status_code >= 400:
            code, detalhe = erro_da_meta(r)
            raise ConnectorError(
                f"Cloud API retornou {r.status_code}: {r.text[:300]}",
                kind=self.kind,
                status_code=r.status_code,
                meta_code=code,
                detalhe=detalhe,
            )
        return r.json()

    async def send_template(
        self, config: ConnectorConfig, to: str, template_name: str, lang: str = "pt_BR",
        components: list | None = None,
    ) -> dict:
        """Envia template aprovado (pra fora da janela 24h / disparo ativo)."""
        phone_number_id, token = resolve_cloud_creds(config)
        if not phone_number_id or not token:
            raise ConnectorError("Config Cloud API incompleta", kind=self.kind)
        url = f"{GRAPH_BASE}/{phone_number_id}/messages"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        body = {
            "messaging_product": "whatsapp",
            "to": normalize_wa_number(to),
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": lang},
            },
        }
        if components:
            body["template"]["components"] = components
        async with httpx.AsyncClient(timeout=30) as cli:
            r = await cli.post(url, json=body, headers=headers)
        if r.status_code >= 400:
            code, detalhe = erro_da_meta(r)
            raise ConnectorError(
                f"Cloud API template {r.status_code}: {r.text[:300]}",
                kind=self.kind,
                status_code=r.status_code,
                meta_code=code,
                detalhe=detalhe,
            )
        return r.json()

    async def list_templates(self, config: ConnectorConfig) -> list[dict]:
        """Lista os templates APROVADOS da WABA — usados em disparo ATIVO (fora da
        janela 24h). Precisa do `waba_id` no config + token. Só devolve status=APPROVED
        (é o único que a Meta deixa enviar)."""
        _pnid, token = resolve_cloud_creds(config)
        waba_id = config.data.get("waba_id")
        if not token or not waba_id:
            raise ConnectorError(
                "Config Cloud incompleta (waba_id + token) pra listar templates",
                kind=self.kind,
            )
        url = f"{GRAPH_BASE}/{waba_id}/message_templates"
        params = {"fields": "name,status,language,category,components", "limit": "200"}
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(timeout=30) as cli:
            r = await cli.get(url, params=params, headers=headers)
        if r.status_code >= 400:
            raise ConnectorError(
                f"Cloud API templates {r.status_code}: {r.text[:300]}",
                kind=self.kind,
                status_code=r.status_code,
            )
        data = r.json().get("data", []) or []
        return [t for t in data if str(t.get("status", "")).upper() == "APPROVED"]

    async def mark_read_and_typing(self, config: ConnectorConfig, message_id: str) -> None:
        """Marca a mensagem como lida (tique azul) + mostra 'digitando…' pro cliente.

        O indicador some quando você responde OU após 25s (o que vier antes).
        Best practice da Meta: só mostrar digitando se VAI responder. Fire-and-forget.
        """
        pnid, token = resolve_cloud_creds(config)
        if not pnid or not token or not message_id:
            return
        body = {
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        }
        try:
            async with httpx.AsyncClient(timeout=10) as cli:
                await cli.post(
                    f"{GRAPH_BASE}/{pnid}/messages",
                    json=body,
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                )
        except Exception as e:
            logger.debug("mark_read_and_typing falhou (ignorando): %s", e)

    async def resolve_media_url(self, token: str, media_id: str) -> str | None:
        """Resolve a URL temporária de uma mídia recebida (precisa do token pra baixar)."""
        try:
            async with httpx.AsyncClient(timeout=15) as cli:
                r = await cli.get(
                    f"{GRAPH_BASE}/{media_id}", headers={"Authorization": f"Bearer {token}"}
                )
                if r.status_code != 200:
                    return None
                return r.json().get("url")
        except Exception as e:
            logger.warning("resolve_media_url falhou: %s", e)
            return None

    async def download_media(self, token: str, media_id: str) -> bytes | None:
        """Baixa os bytes de uma mídia recebida (áudio/imagem). Resolve o id → URL
        temporária da Meta e baixa COM o token (a URL exige Authorization)."""
        url = await self.resolve_media_url(token, media_id)
        if not url:
            return None
        try:
            async with httpx.AsyncClient(timeout=30) as cli:
                r = await cli.get(url, headers={"Authorization": f"Bearer {token}"})
            if r.status_code != 200:
                logger.warning("download_media HTTP %s", r.status_code)
                return None
            return r.content
        except Exception as e:
            logger.warning("download_media falhou: %s", e)
            return None

    async def validate_config(self, config: ConnectorConfig) -> bool:
        phone_number_id, token = resolve_cloud_creds(config)
        if not phone_number_id or not token:
            return False
        try:
            async with httpx.AsyncClient(timeout=10) as cli:
                r = await cli.get(
                    f"{GRAPH_BASE}/{phone_number_id}",
                    headers={"Authorization": f"Bearer {token}"},
                )
            return r.status_code == 200
        except Exception as e:
            logger.warning("Cloud API validate falhou: %s", e)
            return False
