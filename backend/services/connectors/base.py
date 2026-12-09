"""Protocol BaseConnector — adapter de canal de comunicação.

Espelha o pattern de PaymentProvider do Tier Finance. Cada canal (WhatsApp,
Telegram, Email, etc) implementa essas 4 ops e se registra no registry.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol, runtime_checkable


@dataclass
class ConnectorAttachment:
    kind: str  # 'image' | 'audio' | 'video' | 'document' | 'link' (capinha do link)
    url: str | None = None  # URL pública (R2) ou caminho local
    mime: str | None = None
    size_bytes: int | None = None
    raw_bytes: bytes | None = None  # quando inline
    name: str | None = None  # nome do arquivo (documento)
    # capinha do link (kind='link'): o que o WhatsApp desenha em cima do texto
    title: str | None = None
    description: str | None = None
    thumb: str | None = None  # miniatura em data URI (jpeg base64)
    # mídia que chegou mas NÃO baixou: entra assim mesmo, para não sumir sem rastro
    erro: str | None = None


@dataclass
class InboundMessage:
    connector_kind: str
    agent_id: int
    tenant_id: int
    external_chat_id: str  # número WhatsApp, chat_id Telegram, email From, etc
    sender_name: str | None
    content: str
    attachments: list[ConnectorAttachment] = field(default_factory=list)
    received_at: datetime | None = None
    raw_payload: dict | None = None  # payload cru do canal


@dataclass
class OutboundMessage:
    external_chat_id: str
    content: str
    attachments: list[ConnectorAttachment] = field(default_factory=list)
    # 09/12/2026 — responder citando um balão: {"id", "remote_jid", "from_me", "texto"}
    # (a chave da mensagem citada no WhatsApp). Canal que não cita, ignora.
    responder_a: dict | None = None
    # 09/12/2026 — encaminhar pelo painel: no QR o contato vê «Encaminhada» em cima do balão.
    # O oficial não tem essa marca (a Meta não oferece); lá sai como mensagem nova.
    encaminhada: bool = False


@dataclass
class ConnectorConfig:
    """Config decifrada (vem do TaConnector.config_json_enc)."""
    # WhatsApp: {instance_id, api_key, phone_number}
    # Telegram: {bot_token, allowed_users}
    # Email: {imap_host, imap_user, imap_pass, smtp_host, smtp_user, smtp_pass}
    # Web form: {webhook_secret}
    data: dict


class ConnectorError(Exception):
    """Erro genérico do connector.

    11/11/2026 — `meta_code`/`detalhe`: o código e o texto do erro que a Meta devolveu (Cloud API),
    para o disparo saber se o erro é do NÚMERO inteiro (parar) ou só daquele contato (seguir).
    Opcionais: quem só lê a mensagem ou o `status_code` continua igual.
    """

    def __init__(
        self,
        message: str,
        *,
        kind: str,
        status_code: int | None = None,
        meta_code: int | None = None,
        detalhe: str | None = None,
    ):
        super().__init__(message)
        self.kind = kind
        self.status_code = status_code
        self.meta_code = meta_code
        self.detalhe = detalhe


@runtime_checkable
class BaseConnector(Protocol):
    """Protocol que todo adapter de canal precisa implementar."""

    kind: str  # 'whatsapp' | 'telegram' | 'email' | 'web_form'

    async def send(self, config: ConnectorConfig, msg: OutboundMessage) -> dict:
        """Envia mensagem pelo canal. Retorna payload de confirmação."""
        ...

    async def validate_config(self, config: ConnectorConfig) -> bool:
        """Valida que credenciais funcionam (chamada no save do painel)."""
        ...
