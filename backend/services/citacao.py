"""Responder citando um balão — como no WhatsApp (09/12/2026).

Dois sentidos:
- SAINDO: a pessoa do painel escolhe um balão e responde em cima dele. O WhatsApp
  precisa da chave da mensagem citada (`wa_message_id`): no QR o Engine monta o
  quote nativo (`quoted`), no oficial a Meta recebe `context.message_id`.
- CHEGANDO: o contato (ou a consultora pelo celular) responde citando. O Engine
  manda `contextInfo.stanzaId` + `quotedMessage`; a Meta manda só `context.id`.

O que fica gravado em `ta_message_log.citacao_json`:
  {"wa_id": <chave da citada>, "texto": <trecho>, "message_id"?: <id local>, "quem"?: <rótulo>}
`message_id` existe quando a citada está no nosso histórico (a tela rola até ela).
"""

from __future__ import annotations

TAMANHO_DO_TRECHO = 300

# Mídia citada sem legenda: o rótulo que o WhatsApp também mostra no quote.
_ROTULO_DA_MIDIA = {
    "imageMessage": "📷 Foto",
    "videoMessage": "🎥 Vídeo",
    "audioMessage": "🎤 Áudio",
    "documentMessage": "📄 Documento",
    "stickerMessage": "Figurinha",
    "locationMessage": "📍 Localização",
    "contactMessage": "👤 Contato",
}


def texto_da_mensagem_citada(q: dict | None) -> str:
    """O texto que representa a mensagem citada (Baileys `quotedMessage`)."""
    if not isinstance(q, dict):
        return ""
    if isinstance(q.get("conversation"), str) and q["conversation"].strip():
        return q["conversation"].strip()
    ext = q.get("extendedTextMessage")
    if isinstance(ext, dict) and isinstance(ext.get("text"), str) and ext["text"].strip():
        return ext["text"].strip()
    for tipo, rotulo in _ROTULO_DA_MIDIA.items():
        bloco = q.get(tipo)
        if isinstance(bloco, dict):
            legenda = bloco.get("caption") or (bloco.get("fileName") if tipo == "documentMessage" else None)
            return f"{rotulo} · {legenda.strip()}" if isinstance(legenda, str) and legenda.strip() else rotulo
    return ""


def citacao_do_engine(msg: dict | None) -> dict | None:
    """Citação de uma mensagem que chegou pelo Engine (Baileys), ou None.

    `contextInfo` mora dentro do tipo da mensagem. Só conta quando há `stanzaId` —
    anúncio e encaminhada também trazem `contextInfo`, mas não citam nada."""
    if not isinstance(msg, dict):
        return None
    for bloco in msg.values():
        ctx = bloco.get("contextInfo") if isinstance(bloco, dict) else None
        if not isinstance(ctx, dict) or not ctx.get("stanzaId"):
            continue
        texto = texto_da_mensagem_citada(ctx.get("quotedMessage"))
        return {"wa_id": str(ctx["stanzaId"])[:128], "texto": texto[:TAMANHO_DO_TRECHO] or None}
    return None


def citacao_da_meta(m: dict | None) -> dict | None:
    """Citação de uma mensagem do WhatsApp oficial: a Meta manda só a chave (`context.id`).
    Encaminhada também traz `context` (`forwarded`), sem `id` — não é citação."""
    ctx = m.get("context") if isinstance(m, dict) else None
    if not isinstance(ctx, dict) or not ctx.get("id"):
        return None
    return {"wa_id": str(ctx["id"])[:128], "texto": None}


def trecho_do_balao(content: str | None, anexos: list | None) -> str:
    """O trecho de um balão NOSSO que vai no quote: texto, ou o rótulo da mídia."""
    texto = (content or "").strip()
    if texto and not (texto.startswith("[") and texto.endswith("]")):
        return texto[:TAMANHO_DO_TRECHO]
    for a in anexos or []:
        kind = (a or {}).get("kind") if isinstance(a, dict) else None
        rotulo = {"image": "📷 Foto", "video": "🎥 Vídeo", "audio": "🎤 Áudio", "document": "📄 Documento"}.get(kind)
        if rotulo:
            return rotulo
    return texto[:TAMANHO_DO_TRECHO]
