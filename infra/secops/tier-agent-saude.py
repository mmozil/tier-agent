#!/usr/bin/env python3
"""tier-agent-saude — vigia da IA e dos números do Tier Agent (09/12/2026).

Por que existe: o crédito do OpenRouter da CCDA acabou em 04/12 às 15:02 e a IA do WhatsApp oficial
ficou cinco dias calada. Ninguém da Tier soube — quem avisou foi o cliente.

Roda no SERVIDOR (systemd timer, a cada 5 min), FORA do Agent: se o Agent cair, este aviso ainda sai.
- lê `GET /api/v1/secops/saude` do Agent (assinado: HMAC do horário com SECOPS_WEBHOOK_SECRET);
- cada problema novo vira aviso pelo `tier-secops-alert.py` (e-mail Resend + WhatsApp do motor);
- problema que continua é reavisado no intervalo que o Agent manda (`realerta_min`);
- problema que sumiu manda «Resolvido» uma vez;
- Agent sem responder 2 rodadas seguidas = «Tier Agent fora do ar».

Instalação (no servidor):
    install -m 755 tier-agent-saude.py /usr/local/sbin/tier-agent-saude.py
    install -m 644 tier-agent-saude.service tier-agent-saude.timer /etc/systemd/system/
    systemctl daemon-reload && systemctl enable --now tier-agent-saude.timer

Teste sem enviar nem gravar estado:  /usr/local/sbin/tier-agent-saude.py --seco
"""

from __future__ import annotations

import datetime
import hashlib
import fcntl
import hmac
import json
import os
import re
import subprocess
import sys
import time

CONF = "/etc/tier-secops/alert.conf"
ALERT = "/usr/local/sbin/tier-secops-alert.py"
ESTADO = "/var/lib/tier-secops/agent-saude.json"
HOST = "api-agent.tier.finance"
URL = f"https://{HOST}/api/v1/secops/saude"

FORA_CONFIRMAR = 2  # rodadas seguidas sem resposta antes de avisar «fora do ar»
FORA_REALERTA_MIN = 60
RESOLVER_APOS = 2  # rodadas seguidas sem o problema antes do «Resolvido»

SECO = "--seco" in sys.argv
CFG: dict = {}

# Segunda via ao CLIENTE (e-mail simples, padrão Tier Empresas) — ver tier_agent_saude_cliente.py.
# Importado à parte: se o módulo faltar ou quebrar, o aviso à Tier continua saindo igual.
try:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import tier_agent_saude_cliente as cliente_mod
except Exception as _e:  # noqa: BLE001
    cliente_mod = None
    sys.stderr.write(f"tier-agent-saude: aviso ao cliente desligado ({_e})\n")


def log(msg: str) -> None:
    sys.stderr.write(f"tier-agent-saude: {msg}\n")


def avisar_cliente(p: dict, momento: str, s: dict, agora: float) -> bool:
    """Manda a versão do cliente (se a conta tiver destinatários na conf). Nunca levanta exceção."""
    if cliente_mod is None:
        return False
    try:
        para = cliente_mod.destinatarios(CFG, p.get("tenant_id"))
        if not para:
            return False
        nome = cliente_mod.nome_cliente(CFG, p.get("tenant_id"))
        quando = hora_br(agora if momento == "resolvido" else s.get("primeiro") or agora)
        dur = duracao(agora - (s.get("primeiro") or agora)) if momento != "problema" else ""
        msg = cliente_mod.mensagem(p, momento, nome, quando, dur)
        if SECO:
            print(f"[SECO] cliente {para}: {msg['assunto']}")
            return True
        ok, info = cliente_mod.enviar(CFG, para, msg, nome)
        if not ok:
            log(f"aviso ao cliente falhou ({p.get('chave')}): {info}")
        return ok
    except Exception as e:  # noqa: BLE001
        log(f"aviso ao cliente quebrou ({p.get('chave')}): {e}")
        return False


def _guardar_para_cliente(s: dict, p: dict) -> None:
    """O «Resolvido» ao cliente sai quando o problema já sumiu da lista: guarda o que ele precisa."""
    s["cli"] = {k: p.get(k) for k in ("chave", "tenant_id", "tipo", "numero", "quem", "modo", "pendentes", "titulo", "corpo")}


def load_conf(path: str) -> dict:
    cfg = {}
    try:
        with open(path) as f:
            for linha in f:
                linha = linha.strip()
                if not linha or linha.startswith("#") or "=" not in linha:
                    continue
                k, v = linha.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return cfg


def hora_br(ts: float) -> str:
    br = datetime.datetime.fromtimestamp(
        ts, datetime.timezone(datetime.timedelta(hours=-3))
    )
    return br.strftime("%d/%m %H:%M")


def duracao(seg: float) -> str:
    m = int(seg // 60)
    if m < 60:
        return f"{m} min"
    h, m = divmod(m, 60)
    if h < 48:
        return f"{h} h {m:02d} min"
    return f"{h // 24} dias e {h % 24} h"


def consultar(segredo: str) -> tuple[bool, dict | str]:
    """Pergunta ao Agent pelo Traefik LOCAL (127.0.0.1): mede o Agent, não a rota da Cloudflare."""
    ts = str(int(time.time()))
    assinatura = (
        "sha256=" + hmac.new(segredo.encode(), ts.encode(), hashlib.sha256).hexdigest()
    )
    cmd = [
        "curl",
        "-sS",
        "-k",
        "-m",
        "45",
        "--resolve",
        f"{HOST}:443:127.0.0.1",
        "-H",
        f"X-Secops-Ts: {ts}",
        "-H",
        f"X-Secops-Signature: {assinatura}",
        "-w",
        "\n%{http_code}",
        URL,
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except Exception as e:  # noqa: BLE001
        return False, f"curl não rodou: {e}"
    corpo, _, codigo = r.stdout.rpartition("\n")
    if r.returncode != 0:
        return False, f"sem resposta (curl {r.returncode}: {r.stderr.strip()[:160]})"
    if codigo != "200":
        return False, f"HTTP {codigo}: {corpo.strip()[:160]}"
    try:
        return True, json.loads(corpo)
    except ValueError:
        return False, f"resposta não é JSON: {corpo.strip()[:160]}"


def avisar(titulo: str, corpo: str, sev: str, chave: str) -> bool:
    chave_alerta = "agsaude_" + re.sub(r"[^a-z0-9_]", "_", chave.lower())
    if SECO:
        print(f"[SECO] enviaria ({sev}, {chave_alerta}): {titulo}\n{corpo}\n")
        return True
    try:
        r = subprocess.run(
            [ALERT, titulo, corpo, sev, chave_alerta],
            capture_output=True,
            text=True,
            timeout=90,
        )
        if r.returncode != 0:
            log(f"envio falhou ({r.returncode}) {titulo}: {r.stderr.strip()[-200:]}")
            return False
        return True
    except Exception as e:  # noqa: BLE001
        log(f"envio falhou {titulo}: {e}")
        return False


def carregar_estado() -> dict:
    try:
        with open(ESTADO) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def salvar_estado(estado: dict) -> None:
    if SECO:
        return
    os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
    tmp = ESTADO + ".tmp"
    with open(tmp, "w") as f:
        json.dump(estado, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ESTADO)


def tratar(estado: dict, p: dict, agora: float) -> None:
    chave = p["chave"]
    s = estado.get(chave) or {"primeiro": agora, "vezes": 0, "avisado": None}
    s["vezes"] += 1
    s["ausente"] = 0
    s["titulo"] = p["titulo"]
    if p.get(
        "silenciar"
    ):  # a causa já foi avisada por outra chave: guarda, não repete, não resolve
        estado[chave] = s
        return
    confirmar = int(p.get("confirmar") or 1)
    realerta = int(p.get("realerta_min") or 180) * 60
    sev = p.get("severidade") or "alerta"
    if s["avisado"] is None:
        if s["vezes"] >= confirmar and avisar(p["titulo"], p["corpo"], sev, chave):
            s["avisado"] = agora
            _guardar_para_cliente(s, p)
            if avisar_cliente(p, "problema", s, agora):
                s["cliente_avisado"] = agora
    elif agora - s["avisado"] >= realerta:
        titulo = f"Continua: {p['titulo']}"
        corpo = f"{p['corpo']}\n\nAberto desde {hora_br(s['primeiro'])} ({duracao(agora - s['primeiro'])})."
        if avisar(titulo, corpo, sev, chave):
            s["avisado"] = agora
            _guardar_para_cliente(s, p)
            if avisar_cliente(p, "continua", s, agora):
                s["cliente_avisado"] = agora
    estado[chave] = s


def nao_conferido(chave: str, contagem: dict, problemas: dict) -> bool:
    """Sumir da lista só prova «resolvido» se aquela parte foi LIDA nesta rodada. Leitura que falhou,
    motor fora ou número que o motor não respondeu = não se sabe; o estado fica como está (revisão de
    09/12: motor caído dava «Resolvido: número desconectado»)."""
    if chave.startswith(("llm_", "envio_")):
        return bool(contagem.get("falhas_erro"))
    if chave.startswith("numero_"):
        if contagem.get("numeros_erro") or "motor_whatsapp" in problemas:
            return True
        sem = {f"numero_{i}" for i in contagem.get("numeros_sem_resposta") or []}
        return chave in sem
    if chave.startswith("silencio_"):
        return bool(contagem.get("silencio_erro"))
    return False


def resolver(estado: dict, chave: str, agora: float) -> None:
    """Some da lista: se nunca foi avisado, esquece na hora; se foi, só dá «Resolvido» depois de
    `RESOLVER_APOS` rodadas seguidas fora — contagem que oscila (2↔3 conversas, número reconectando)
    não vira sequência de aviso/resolvido/aviso."""
    s = estado[chave]
    if not s.get("avisado"):
        estado.pop(chave)
        return
    s["ausente"] = s.get("ausente", 0) + 1
    if s["ausente"] < RESOLVER_APOS:
        return
    if avisar(
        f"Resolvido: {s.get('titulo') or chave}",
        f"Voltou ao normal às {hora_br(agora)} (durou {duracao(agora - s['primeiro'])}).",
        "info",
        chave + "_ok",
    ):
        # O cliente só recebe «voltou ao normal» de problema que ele recebeu antes.
        if s.get("cliente_avisado") and s.get("cli"):
            avisar_cliente(s["cli"], "resolvido", s, agora)
        estado.pop(chave)  # «Resolvido» que não saiu tenta de novo na próxima rodada


def teste_cliente(tenant_id: str) -> int:
    """`--teste-cliente 17 [--cc a@b]`: manda o e-mail de TESTE aos destinatários daquela conta."""
    if cliente_mod is None:
        log("módulo do cliente não carregou")
        return 2
    para = cliente_mod.destinatarios(CFG, tenant_id)
    if not para:
        log(f"conta {tenant_id} sem AGENT_SAUDE_CLIENTE_{tenant_id} na conf")
        return 2
    cc = []
    if "--cc" in sys.argv:
        i = sys.argv.index("--cc")
        cc = [e for e in (sys.argv[i + 1] if i + 1 < len(sys.argv) else "").split(",") if "@" in e]
    nome = cliente_mod.nome_cliente(CFG, tenant_id)
    msg = cliente_mod.teste(nome)
    if SECO:
        print(f"[SECO] teste para {para} cc {cc}: {msg['assunto']}")
        return 0
    ok, info = cliente_mod.enviar(CFG, para, msg, nome, cc=cc or None)
    print(("enviado" if ok else "FALHOU") + f" para {para} cc {cc}: {info}")
    return 0 if ok else 1


def main() -> int:
    cfg = load_conf(CONF)
    CFG.update(cfg)
    if "--teste-cliente" in sys.argv:
        i = sys.argv.index("--teste-cliente")
        return teste_cliente(sys.argv[i + 1] if i + 1 < len(sys.argv) else "")
    segredo = cfg.get("SECOPS_WEBHOOK_SECRET") or ""
    if not segredo:
        log("SECOPS_WEBHOOK_SECRET ausente em " + CONF)
        return 2
    # O alerts@ cai num marcador fora da caixa de entrada, junto com o resto do SecOps (em 09/12
    # tinha 434 não lidas) — IA parada lá dentro é o mesmo que nenhum aviso. Estes avisos vão para
    # caixas lidas todo dia (AGENT_SAUDE_EMAIL_TO na conf), SEM o alerts@ junto: ele é apelido da
    # mesma caixa, o Gmail entrega uma cópia só e o filtro dele a tira da entrada.
    destino = (cfg.get("AGENT_SAUDE_EMAIL_TO") or "").strip()
    if destino:
        os.environ["ALERT_EMAIL_TO_OVERRIDE"] = destino
    # A repetição é decidida AQUI (confirmar/reavisar); o throttle do mensageiro carimba antes de
    # enviar e engoliria a nova tentativa de um aviso que falhou.
    os.environ["ALERT_THROTTLE_SEC_OVERRIDE"] = "0"

    # Uma rodada por vez: o timer e uma rodada à mão juntos duplicariam aviso ou perderiam estado.
    trava = None
    if not SECO:
        os.makedirs(os.path.dirname(ESTADO), exist_ok=True)
        trava = open(ESTADO + ".lock", "w")  # noqa: SIM115 — fica aberto a rodada inteira
        try:
            fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("outra rodada em andamento — saindo")
            return 0
    agora = time.time()
    estado = carregar_estado()
    ok, dados = consultar(segredo)

    if not ok:
        log(f"Agent não respondeu: {dados}")
        tratar(
            estado,
            {
                "chave": "agent_fora",
                "severidade": "critico",
                "titulo": "Tier Agent (api-agent.tier.finance) não responde",
                "corpo": (
                    f"O teste de saúde do Tier Agent falhou: {dados}.\n\nSem o Agent, nenhuma IA responde e "
                    "nenhuma conversa entra no painel. O que fazer: ver o container do backend do Agent no "
                    "Coolify e o registro dele."
                ),
                "confirmar": FORA_CONFIRMAR,
                "realerta_min": FORA_REALERTA_MIN,
            },
            agora,
        )
        salvar_estado(
            estado
        )  # os outros problemas ficam como estão: sem resposta não dá para resolvê-los
        return 0

    problemas = {p["chave"]: p for p in dados.get("problemas") or []}
    contagem = dados.get("contagem") or {}
    # Estado salvo a CADA passo: cada aviso pode levar até 90 s, e o systemd mata a rodada em 240 s —
    # salvar só no fim faria os mesmos avisos saírem de novo a cada 5 min.
    for p in problemas.values():
        tratar(estado, p, agora)
        salvar_estado(estado)
    for chave in [c for c in estado if c not in problemas]:
        if chave == "agent_fora" or not nao_conferido(chave, contagem, problemas):
            resolver(estado, chave, agora)
            salvar_estado(estado)
    salvar_estado(estado)
    log(
        f"ok: {len(problemas)} problema(s) · contagem={json.dumps(dados.get('contagem') or {})}"
    )
    if SECO:
        print(
            json.dumps(
                {"problemas": list(problemas), "contagem": dados.get("contagem")},
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
