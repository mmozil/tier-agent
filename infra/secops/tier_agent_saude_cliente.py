"""Aviso ao CLIENTE (e-mail no padrão Tier Empresas) — complemento do tier-agent-saude (09/12/2026).

Por que existe: o dono pediu que os avisos da CCDA (número que cai, crédito que acaba, IA parada) cheguem
também a quem cuida do atendimento lá — Rodrigo e Augusto —, por e-mail e em linguagem de quem NÃO é
técnico. O aviso técnico continua indo para a Tier como antes; este é uma segunda via, mais simples.

Configuração (em /etc/tier-secops/alert.conf):
    AGENT_SAUDE_CLIENTE_17=rodrigo@esneper.com.br,augusto@ccda.com.br   # destinatários da conta 17
    AGENT_SAUDE_CLIENTE_NOME_17=CCDA                                     # nome que aparece no e-mail
    AGENT_SAUDE_CLIENTE_REPLY_TO=marcelo@tier.finance                    # resposta cai com a Tier

Só usa a biblioteca padrão (roda no Python do servidor). Falha aqui NUNCA bloqueia o aviso à Tier.
"""

from __future__ import annotations

import html
import json
import re
import urllib.request

CABECALHO = "https://pub-a73ae1e9fc9d48f788f4b3fc57c2e7e6.r2.dev/logos/email-cabecalho-tier-empresas-20261209.png"
LOGO = "https://pub-a73ae1e9fc9d48f788f4b3fc57c2e7e6.r2.dev/logos/email-logo-tier-empresas-20261209.png"
SISTEMA = "https://agent.tier.finance"
REMETENTE = "Tier Empresas <nao-responda@tier.finance>"

# Chip do topo: (texto, cor do ponto)
_CHIP = {
    "problema": ("Precisa de atenção", "#E5484D"),
    "continua": ("Ainda não voltou", "#F5A524"),
    "resolvido": ("Resolvido", "#30A46C"),
    "teste": ("Teste", "#71717A"),
}


def destinatarios(cfg: dict, tenant_id) -> list[str]:
    """E-mails do cliente daquela conta. Problema sem conta (motor, Agent fora) vale para todos."""
    if tenant_id is None:
        brutos = ",".join(v for k, v in cfg.items() if re.fullmatch(r"AGENT_SAUDE_CLIENTE_\d+", k))
    else:
        brutos = cfg.get(f"AGENT_SAUDE_CLIENTE_{tenant_id}") or ""
    vistos, out = set(), []
    for e in re.split(r"[,;\s]+", brutos):
        e = e.strip().lower()
        if e and "@" in e and e not in vistos:
            vistos.add(e)
            out.append(e)
    return out


def contas_configuradas(cfg: dict) -> list[str]:
    return [k.rsplit("_", 1)[1] for k in cfg if re.fullmatch(r"AGENT_SAUDE_CLIENTE_\d+", k)]


def nome_cliente(cfg: dict, tenant_id) -> str:
    if tenant_id is None:
        nomes = [cfg.get(f"AGENT_SAUDE_CLIENTE_NOME_{t}") for t in contas_configuradas(cfg)]
        nomes = [n for n in nomes if n]
        return nomes[0] if len(nomes) == 1 else ""
    return cfg.get(f"AGENT_SAUDE_CLIENTE_NOME_{tenant_id}") or ""


def telefone(numero) -> str:
    """5511941452082 → (11) 94145-2082. O que não parecer telefone volta como veio."""
    d = re.sub(r"\D", "", str(numero or ""))
    if d.startswith("55") and len(d) in (12, 13):
        d = d[2:]
    if len(d) == 11:
        return f"({d[:2]}) {d[2:7]}-{d[7:]}"
    if len(d) == 10:
        return f"({d[:2]}) {d[2:6]}-{d[6:]}"
    return str(numero or "").strip() or "?"


def _numero_do_titulo(titulo: str) -> str:
    m = re.search(r"[Nn]úmero (\d{8,15})", titulo or "")
    return m.group(1) if m else ""


def _quem_do_corpo(corpo: str) -> str:
    # corpo do Agent: «O WhatsApp do número N (QUEM, CONTA) está …»
    m = re.search(r"\(([^,()]+), [^()]+\) está", corpo or "")
    q = (m.group(1).strip() if m else "")
    return "" if q in ("sem dono", "?") else q


def _pendentes_do_titulo(titulo: str) -> int:
    m = re.search(r"(\d+) conversas esperando", titulo or "")
    return int(m.group(1)) if m else 0


def campos(p: dict) -> dict:
    """O que o e-mail precisa saber do problema. Usa o campo que o Agent manda; se for de uma versão
    sem ele, tira do título/corpo (mesmo texto que o Agent monta em services/saude.py)."""
    titulo, corpo = p.get("titulo") or "", p.get("corpo") or ""
    chave = p.get("chave") or ""
    tipo = p.get("tipo") or ""
    if not tipo:
        if chave == "agent_fora":
            tipo = "agent_fora"
        elif chave == "motor_whatsapp":
            tipo = "motor"
        elif chave.startswith("numero_"):
            tipo = "numero"
        elif chave.startswith("silencio_"):
            tipo = "silencio"
        elif chave.startswith("envio_"):
            tipo = "envio"
    return {
        "tipo": tipo,
        "numero": p.get("numero") or _numero_do_titulo(titulo),
        "quem": p.get("quem") or _quem_do_corpo(corpo),
        "modo": p.get("modo") or "",
        "pendentes": int(p.get("pendentes") or _pendentes_do_titulo(titulo) or 0),
    }


def voltou(c: dict) -> str:
    """Frase do «voltou ao normal», no mesmo vocabulário do aviso."""
    tipo, quem, fone = c["tipo"], c["quem"], telefone(c["numero"])
    if tipo == "numero":
        return f"O WhatsApp de {quem} voltou a funcionar" if quem else f"O WhatsApp {fone} voltou a funcionar"
    if tipo == "envio":
        return "As respostas voltaram a chegar às famílias"
    if tipo in ("credito", "chave", "modelo", "limite", "provedor_fora", "outro", "silencio"):
        return "A assistente virtual voltou a responder"
    if tipo == "motor":
        return "Os WhatsApps conectados por QR Code voltaram"
    if tipo == "agent_fora":
        return "O sistema de atendimento voltou"
    return "O atendimento voltou ao normal"


def texto(c: dict, cliente: str) -> dict:
    """Título curto, o que aconteceu e o que fazer — em palavras de quem atende, sem termo técnico."""
    tipo, fone, quem = c["tipo"], telefone(c["numero"]), c["quem"]
    da = f" da {cliente}" if cliente else ""
    ia = f"A assistente virtual{da}"
    tier_resolve = "A Tier já foi avisada e está resolvendo. Não precisa fazer nada."
    if tipo == "numero":
        dono = quem or "a pessoa responsável"
        efeito = (
            "a assistente virtual não recebe nem responde as mensagens que chegam nele."
            if c["modo"] == "agente"
            else "as conversas desse WhatsApp não aparecem no sistema."
        )
        return {
            "titulo": f"O WhatsApp de {quem} desconectou" if quem else f"O WhatsApp {fone} desconectou",
            "curto": f"WhatsApp de {quem} desconectado" if quem else f"WhatsApp {fone} desconectado",
            "o_que": f"O número {fone}, usado por {dono}, saiu do sistema. Enquanto estiver desconectado, {efeito}",
            "passos": [
                f"No computador, entre em {SISTEMA.replace('https://', '')} e abra «Canais».",
                f"No número {fone}, clique em «Escanear QR».",
                f"No celular de {dono}, abra o WhatsApp → Configurações → Aparelhos conectados → "
                "Conectar um aparelho, e aponte a câmera para o código.",
            ],
            "linhas": [("Número", fone), ("Quem usa", quem)] if quem else [("Número", fone)],
            "botao": ("Abrir os Canais", f"{SISTEMA}/admin/canais"),
        }
    if tipo == "credito":
        return {
            "titulo": "A assistente virtual parou: acabou o crédito",
            "curto": "Assistente virtual sem crédito",
            "o_que": f"{ia} não está respondendo porque o crédito da conta de inteligência artificial acabou. "
            "As mensagens continuam chegando, mas ficam sem resposta automática.",
            "passos": [
                f"Colocar crédito na conta OpenRouter{da} (openrouter.ai → Credits).",
                "Pronto: a assistente volta a responder sozinha na próxima mensagem.",
                "Enquanto isso, a equipe pode responder as conversas pelo sistema.",
            ],
            "linhas": [],
            "botao": ("Abrir a conta OpenRouter", "https://openrouter.ai/settings/credits"),
        }
    if tipo in ("chave", "modelo", "limite", "provedor_fora", "outro"):
        return {
            "titulo": "A assistente virtual parou de responder",
            "curto": "Assistente virtual parada",
            "o_que": f"{ia} não está conseguindo responder as mensagens.",
            "passos": [tier_resolve, "Enquanto isso, a equipe pode responder as conversas pelo sistema."],
            "linhas": [],
            "botao": ("Abrir as conversas", f"{SISTEMA}/admin/conversas"),
        }
    if tipo == "envio":
        alvo = f" pelo WhatsApp {fone}" if c["numero"] else ""
        return {
            "titulo": "As respostas não estão chegando às famílias",
            "curto": "Respostas sem sair pelo WhatsApp",
            "o_que": f"{ia} está respondendo, mas as respostas não estão saindo{alvo}. "
            "Quem mandou mensagem ainda não recebeu a resposta.",
            "passos": [tier_resolve, "Enquanto isso, vale responder as famílias que estão esperando."],
            "linhas": [("Número", fone)] if c["numero"] else [],
            "botao": ("Abrir as conversas", f"{SISTEMA}/admin/conversas"),
        }
    if tipo == "silencio":
        n = c["pendentes"]
        qtas = f"{n} conversas estão" if n else "Há conversas"
        return {
            "titulo": "A assistente virtual está sem responder",
            "curto": "Assistente virtual sem responder",
            "o_que": f"{qtas} esperando resposta da assistente virtual há mais de 30 minutos.",
            "passos": [
                "A Tier já foi avisada e está verificando.",
                "Enquanto isso, a equipe pode responder essas conversas pelo sistema.",
            ],
            "linhas": [("Conversas esperando", str(n))] if n else [],
            "botao": ("Abrir as conversas", f"{SISTEMA}/admin/conversas"),
        }
    if tipo == "motor":
        return {
            "titulo": "Os WhatsApps conectados por QR Code estão fora do ar",
            "curto": "WhatsApps por QR Code fora do ar",
            "o_que": "Os números conectados por QR Code (os das consultoras) não estão recebendo nem enviando "
            "pelo sistema. É um problema do lado da Tier.",
            "passos": [tier_resolve],
            "linhas": [],
            "botao": None,
        }
    if tipo == "agent_fora":
        return {
            "titulo": "O sistema de atendimento está fora do ar",
            "curto": "Sistema de atendimento fora do ar",
            "o_que": "O painel e a assistente virtual não estão respondendo. É um problema do lado da Tier.",
            "passos": [tier_resolve],
            "linhas": [],
            "botao": None,
        }
    return {
        "titulo": "Algo parou no atendimento",
        "curto": "Algo parou no atendimento",
        "o_que": "Uma parte do atendimento parou de funcionar.",
        "passos": [tier_resolve],
        "linhas": [],
        "botao": None,
    }


# ── HTML (tabelas e estilo inline: é o que todo cliente de e-mail entende) ────────────────────────

# 09/12/2026 (2ª versão, a pedido do dono: «muito peso nos títulos e pouco nos textos»). Inter carrega
# onde o cliente de e-mail aceita fonte (Apple Mail, iPhone, Outlook do Mac); o Gmail não carrega fonte
# nenhuma e cai na reserva: Helvetica Neue no Mac/iPhone, Roboto no Android, Segoe UI no Windows.
# O equilíbrio vem do PESO, não da fonte: título 400 maior (não 700), corpo mais escuro, valor sem negrito.
# Nada de 500 no título: a Segoe UI (reserva do Windows) desenha 500 quase como seminegrito.
_F = "'Inter','Helvetica Neue',Roboto,'Segoe UI',Helvetica,Arial,sans-serif"
_FONTE_WEB = "https://fonts.googleapis.com/css2?family=Inter:wght@400;500&display=swap"
_TINTA = "#18181B"  # título e valores
_TEXTO = "#3F3F46"  # corpo — mais escuro que antes (#52525B): o texto precisa de presença
_APOIO = "#8B8B94"  # rótulos e notas
_LINHA = "#EEEEF0"


def _e(s) -> str:
    return html.escape(str(s or ""), quote=True)


def montar_html(*, estado: str, titulo: str, o_que: str, linhas: list, passos: list, botao, rodape: str,
                rotulo_passos: str = "O que fazer", numerado: bool = True) -> str:
    chip_txt, chip_cor = _CHIP.get(estado, _CHIP["problema"])
    linhas_html = "".join(
        f'<tr><td style="padding:11px 0;border-top:1px solid {_LINHA};color:{_APOIO};font-size:13px;width:140px;'
        f'font-weight:400;font-family:{_F};">{_e(k)}</td><td style="padding:11px 0;border-top:1px solid {_LINHA};'
        f'color:{_TINTA};font-size:14px;font-weight:400;font-family:{_F};">{_e(v)}</td></tr>'
        for k, v in linhas
        if v
    )
    if linhas_html:
        linhas_html = (
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:0 0 28px 0;border-bottom:1px solid {_LINHA};">{linhas_html}</table>'
        )
    passos_html = ""
    if passos:
        def marca(i: int) -> str:
            if numerado:
                return (f'<div style="width:22px;height:22px;line-height:20px;border-radius:11px;border:1px solid #E4E4E7;'
                        f'background:#FAFAFA;color:#52525B;font-size:12px;font-weight:400;text-align:center;'
                        f'box-sizing:border-box;font-family:{_F};">{i}</div>')
            return '<div style="width:5px;height:5px;border-radius:3px;background:#A1A1AA;margin:9px 0 0 8px;"></div>'

        itens = "".join(
            f'<tr><td valign="top" style="width:34px;padding:0 0 14px 0;">{marca(i)}</td><td style="padding:1px 0 14px 0;'
            f'color:{_TEXTO};font-size:15px;line-height:23px;font-weight:400;font-family:{_F};">{_e(t)}</td></tr>'
            for i, t in enumerate(passos, 1)
        )
        passos_html = (
            f'<p style="margin:0 0 14px 0;color:{_TINTA};font-size:16px;line-height:22px;font-weight:400;'
            f'font-family:{_F};">{_e(rotulo_passos)}</p>'
            '<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" '
            f'style="margin:0 0 10px 0;">{itens}</table>'
        )
    botao_html = ""
    if botao:
        txt, url = botao
        botao_html = (
            '<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:6px 0 8px 0;">'
            f'<tr><td style="border-radius:999px;background:{_TINTA};"><a href="{_e(url)}" '
            f'style="display:inline-block;padding:12px 24px;color:#ffffff;font-size:14px;font-weight:500;'
            f'letter-spacing:.005em;text-decoration:none;border-radius:999px;font-family:{_F};">{_e(txt)}</a></td></tr></table>'
        )
    return f"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="light"><title>{_e(titulo)}</title>
<link rel="stylesheet" href="{_FONTE_WEB}"></head>
<body style="margin:0;padding:0;background:#F4F4F5;-webkit-font-smoothing:antialiased;">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#F4F4F5;">
<tr><td align="center" style="padding:28px 12px;">
<table role="presentation" width="600" cellpadding="0" cellspacing="0" border="0"
 style="width:100%;max-width:600px;background:#ffffff;border:1px solid #E8E8EB;border-radius:16px;overflow:hidden;">
<tr><td style="padding:0;line-height:0;font-size:0;">
<img src="{CABECALHO}" width="600" alt="Tier Empresas" style="display:block;width:100%;max-width:600px;height:auto;border:0;">
</td></tr>
<tr><td style="padding:10px 36px 32px 36px;">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="margin:0 0 18px 0;"><tr>
<td style="border:1px solid #E8E8EB;border-radius:999px;padding:4px 11px 4px 9px;font-size:12px;color:#52525B;font-weight:400;font-family:{_F};">
<span style="display:inline-block;width:6px;height:6px;border-radius:3px;background:{chip_cor};margin-right:7px;vertical-align:middle;"></span><span style="vertical-align:middle;">{_e(chip_txt)}</span></td>
</tr></table>
<h1 style="margin:0 0 12px 0;color:{_TINTA};font-size:26px;line-height:34px;font-weight:400;letter-spacing:-0.02em;font-family:{_F};">{_e(titulo)}</h1>
<p style="margin:0 0 28px 0;color:{_TEXTO};font-size:15.5px;line-height:25px;font-weight:400;font-family:{_F};">{_e(o_que)}</p>
{linhas_html}{passos_html}{botao_html}
<p style="margin:22px 0 0 0;color:{_APOIO};font-size:13px;line-height:20px;font-weight:400;font-family:{_F};">Ficou alguma dúvida? É só responder este e-mail.</p>
</td></tr>
<tr><td style="padding:18px 36px 22px 36px;border-top:1px solid {_LINHA};">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>
<td style="color:#A1A1AA;font-size:12px;line-height:18px;font-weight:400;font-family:{_F};">{_e(rodape)}</td>
<td align="right" style="width:120px;"><img src="{LOGO}" width="104" alt="Tier Empresas" style="display:block;width:104px;height:auto;border:0;opacity:.75;"></td>
</tr></table>
</td></tr>
</table>
</td></tr></table>
</body></html>"""


def montar_texto(*, titulo: str, o_que: str, linhas: list, passos: list, botao, rodape: str,
                 rotulo_passos: str = "O que fazer", numerado: bool = True) -> str:
    partes = [titulo, "", o_que, ""]
    partes += [f"{k}: {v}" for k, v in linhas if v]
    if passos:
        partes += ["", rotulo_passos + ":"] + [f"{i}. {t}" if numerado else f"- {t}" for i, t in enumerate(passos, 1)]
    if botao:
        partes += ["", f"{botao[0]}: {botao[1]}"]
    partes += ["", "Ficou alguma dúvida? É só responder este e-mail.", "", "—", rodape, "Tier Empresas"]
    return "\n".join(partes)


def rodape(cliente: str) -> str:
    alvo = f"do atendimento da {cliente}" if cliente else "do atendimento"
    return f"Você recebe este e-mail porque está na lista de avisos {alvo}."


def mensagem(p: dict, momento: str, cliente: str, quando: str, duracao: str = "") -> dict:
    """momento: «problema» (1º aviso), «continua» (lembrete) ou «resolvido»."""
    c = campos(p)
    t = texto(c, cliente)
    prefixo = f"{cliente} · " if cliente else ""
    linhas = list(t["linhas"])
    if momento == "resolvido":
        frase = voltou(c)
        return {
            "assunto": f"{prefixo}Resolvido: {frase}",
            "html_args": dict(
                estado="resolvido",
                titulo=frase,
                o_que=f"Está tudo funcionando de novo desde {quando}"
                + (f" (ficou parado por {duracao})." if duracao else ".")
                + " Não precisa fazer nada.",
                linhas=linhas,
                passos=[],
                botao=None,
            ),
        }
    if momento == "continua":
        linhas.append(("Desde", quando))
        if duracao:
            linhas.append(("Parado há", duracao))
        return {
            "assunto": f"{prefixo}Ainda não voltou: {t['curto']}",
            "html_args": dict(estado="continua", titulo=t["titulo"], o_que=t["o_que"], linhas=linhas,
                              passos=t["passos"], botao=t["botao"]),
        }
    linhas.append(("Desde", quando))
    return {
        "assunto": f"{prefixo}{t['titulo']}",
        "html_args": dict(estado="problema", titulo=t["titulo"], o_que=t["o_que"], linhas=linhas,
                          passos=t["passos"], botao=t["botao"]),
    }


def teste(cliente: str) -> dict:
    alvo = f"do atendimento da {cliente}" if cliente else "do atendimento"
    return {
        "assunto": f"{cliente + ' · ' if cliente else ''}Teste: os avisos {alvo} agora chegam por e-mail",
        "html_args": dict(
            estado="teste",
            titulo=f"Os avisos {alvo} agora chegam por aqui",
            o_que="Este é um e-mail de teste e não precisa de nenhuma ação. A partir de agora, sempre que algo "
            "parar no atendimento, vocês recebem um aviso neste endereço, dizendo o que aconteceu e o que fazer. "
            "Quando voltar ao normal, chega um segundo e-mail avisando.",
            linhas=[],
            passos=[
                "Um WhatsApp das consultoras desconectar do sistema.",
                "Acabar o crédito da assistente virtual.",
                "A assistente virtual parar de responder as famílias.",
                "As respostas não chegarem às famílias.",
            ],
            rotulo_passos="Vocês serão avisados quando",
            numerado=False,
            botao=None,
        ),
    }


def enviar(cfg: dict, para: list[str], msg: dict, cliente: str, cc: list[str] | None = None) -> tuple[bool, str]:
    chave = cfg.get("RESEND_API_KEY") or ""
    if not chave:
        return False, "RESEND_API_KEY ausente"
    if not para:
        return False, "sem destinatário"
    args = dict(msg["html_args"], rodape=rodape(cliente))
    payload = {
        "from": cfg.get("AGENT_SAUDE_CLIENTE_FROM") or REMETENTE,
        "to": para,
        "subject": msg["assunto"],
        "html": montar_html(**args),
        "text": montar_texto(**{k: v for k, v in args.items() if k != "estado"}),
    }
    reply = (cfg.get("AGENT_SAUDE_CLIENTE_REPLY_TO") or "").strip()
    if reply:
        payload["reply_to"] = [reply]
    if cc:
        payload["cc"] = cc
    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            # User-Agent próprio: o Resend (atrás da Cloudflare) recusa o «Python-urllib» com 403.
            "User-Agent": "tier-agent-saude/1.0",
            "Authorization": f"Bearer {chave}",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            corpo = r.read().decode(errors="replace")
            return 200 <= r.status < 300, corpo[:200]
    except Exception as e:  # noqa: BLE001
        return False, str(e)[:200]
