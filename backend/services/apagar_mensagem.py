"""«Apagar para todos» pelo painel (09/12/2026) — menu do clique direito no balão.

O WhatsApp só deixa apagar para todos a mensagem que NÓS mandamos, e por pouco mais de 2 dias.
No número oficial a Meta não oferece apagar: lá a correção é responder citando.

O texto não some do banco: o contato passa a ver «Esta mensagem foi apagada», a equipe continua
vendo o que foi dito (com quem apagou e quando) — é o registro do atendimento.
"""

from datetime import datetime, timedelta

# O WhatsApp aceita por ~2 dias e 12 h; a margem cobre relógio e fila do motor. Passar do prazo lá
# é silencioso (o contato continuaria vendo a mensagem), por isso o corte é nosso, antes.
JANELA_APAGAR = timedelta(hours=48)

PAPEIS_QUE_APAGAM_DE_OUTROS = ("owner", "admin")


_PLACEHOLDER = ("[image]", "[audio]", "[video]", "[document]", "[sticker]", "[file]")


def saiu_em_varias_partes(msg) -> bool:
    """O balão do painel virou mais de uma mensagem no WhatsApp? Só guardamos a chave de UMA delas.

    No QR só a FOTO leva legenda (`anexo_oficial.legenda_vai_junto`); vídeo, documento e áudio com texto
    saem em duas mensagens, e o encaminhamento de vários arquivos sai em várias. Documento com legenda
    mandado pelo CELULAR é uma mensagem só, mas daqui não dá para distinguir — por isso a recusa diz
    «pode ter chegado» (recusar é o lado seguro: apagar pela metade diria «apagada» sem ser). Apagar «para todos» aí apagaria só um pedaço e o
    painel diria que apagou tudo (revisão de 09/12)."""
    anexos = [a for a in (getattr(msg, "attachments_json", None) or []) if isinstance(a, dict) and a.get("kind") != "link"]
    if len(anexos) > 1:
        return True
    texto = (getattr(msg, "content", None) or "").strip()
    tem_texto = bool(texto) and texto.lower() not in _PLACEHOLDER
    return bool(anexos) and tem_texto and anexos[0].get("kind") != "image"


def motivo_para_nao_apagar(msg, user, canal: str | None, agora: datetime | None = None) -> str | None:
    """Por que esta pessoa NÃO pode apagar esta mensagem para todos (None = pode).

    Quem mandou apaga a própria; dono e administrador apagam a de qualquer um da equipe
    (inclusive a que saiu pelo celular). Atendente não apaga a fala de outra pessoa."""
    if canal == "whatsapp_cloud":
        return "No número oficial a Meta não deixa apagar. Para corrigir, responda em cima da mensagem."
    if canal != "whatsapp":
        return "Só dá para apagar mensagem de WhatsApp"
    if getattr(msg, "apagada_em", None):
        return "Esta mensagem já foi apagada"
    if msg.role != "agent" or not msg.wa_message_id or not msg.wa_from_me:
        return "Só dá para apagar mensagem que saiu deste número"
    pode_de_outros = bool(getattr(user, "is_admin", False)) or getattr(user, "role", None) in PAPEIS_QUE_APAGAM_DE_OUTROS
    if not pode_de_outros and (not user.member_id or msg.member_id != user.member_id):
        return "Só quem enviou a mensagem (ou um administrador) pode apagar"
    if msg.created_at and (agora or datetime.utcnow()) - msg.created_at > JANELA_APAGAR:
        return "O WhatsApp só deixa apagar para todos até 2 dias depois do envio"
    if saiu_em_varias_partes(msg):
        return (
            "Esta mensagem pode ter chegado ao contato em mais de uma parte (arquivo e texto separados), e daqui "
            "só dá para apagar uma delas. Apague pelo celular do número, tocando em cada parte."
        )
    return None


def quem_apagou(user, agora: datetime | None = None) -> dict:
    """O que fica gravado em `apagada_por` — o balão mostra «apagada por Fulana»."""
    return {
        "member_id": user.member_id,
        "nome": getattr(user, "member_name", None) or ("Dono da conta" if not user.member_id else None),
        "em": (agora or datetime.utcnow()).isoformat(),
    }
