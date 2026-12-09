"""Saúde da IA e dos números — o que o vigia do servidor lê para avisar por e-mail e WhatsApp (09/12/2026).

Incidente: o crédito do OpenRouter da CCDA acabou em 04/12 às 15:02 (Brasília) e a IA do WhatsApp
oficial ficou cinco dias calada — 85 mensagens de famílias em 40 conversas, 34 sem resposta de
ninguém. Ninguém da Tier soube: o 402 só ia para o registro do container (que o Docker gira em
~10 h) e o runtime devolvia `engine_error` sem avisar ninguém. Quem percebeu foi o cliente.

Duas metades, de propósito em lugares diferentes:
- AQUI (Agent) mora o ESTADO. Cada falha de modelo e de envio fica gravada em `ta_saude` com o
  tipo (crédito, chave, limite, provedor fora…); a primeira chamada boa depois zera. `problemas()`
  junta isso com o estado dos números no motor e com o vigia de silêncio.
- NO SERVIDOR mora o MENSAGEIRO (`infra/secops/tier-agent-saude.py`, timer de 5 min): lê
  `GET /secops/saude` e manda pelo `tier-secops-alert.py` (e-mail Resend + WhatsApp). Fora do Agent
  para que o aviso «Agent fora do ar» ainda saia quando o Agent cair.

Gravar nunca atrasa nem derruba o atendimento: roda em tarefa de fundo, com sessão própria, e erro
vira linha de registro.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta

logger = logging.getLogger(__name__)

# ── tipos de falha ───────────────────────────────────────────────────────────────────────────
# Os que NÃO se resolvem sozinhos avisam na primeira falha; os passageiros, só se repetirem
# sem nenhuma chamada boa no meio (a chamada boa zera a contagem).
TIPOS_DEFINITIVOS = {"credito", "chave", "modelo"}
MIN_FALHAS_PASSAGEIRO = 3
MIN_FALHAS_ENVIO = 3

# Falha registrada há mais tempo que isto sem nenhuma tentativa nova = registro velho (provedor
# trocado, número abandonado): não vira aviso eterno.
JANELA_REGISTRO = timedelta(days=7)

# Vigia de silêncio: conversa parada esperando a IA.
SILENCIO_ESPERA_MIN = timedelta(minutes=15)  # a família falou há pelo menos isto…
SILENCIO_JANELA = timedelta(hours=24)  # …e há no máximo isto (o que é mais velho não é «agora»)
SILENCIO_MIN_CONVERSAS = 3
SILENCIO_SEM_RESPOSTA = timedelta(minutes=30)  # e a IA não respondeu NINGUÉM nesse tempo

_RE_STATUS = re.compile(r"retornou (\d{3})")
_RE_SEGREDO = re.compile(r"(sk-[A-Za-z0-9_\-]{6})[A-Za-z0-9_\-]+")
# A moderação do provedor devolve o TEXTO da família no erro (`flagged_input`); ele não pode ir para
# e-mail, WhatsApp de alerta nem banco (revisão de 09/12).
# (aspas de fechamento opcionais: o corpo do erro pode vir cortado no meio do texto)
_RE_TEXTO_DO_CLIENTE = re.compile(r'("flagged_input"\s*:\s*)("(?:\\.|[^"\\])*"?|\[[^\]]*\]?)')

# Erro do PEDIDO (uma conversa longa demais, um texto barrado pela moderação), não da conta: passa
# na próxima mensagem — conta como passageiro, nunca como «chave» ou «modelo» (que avisam na 1ª).
_SINAIS_DO_PEDIDO = (
    "moderation",
    "flagged",
    "context length",
    "context_length",
    "maximum context",
    "too many tokens",
    "prompt is too long",
)
_SINAIS_DE_MODELO = (
    "model not found",
    "does not exist",
    "invalid model",
    "not a valid model",
    "no endpoints found",
    "unknown model",
    "model_not_found",
    "decommissioned",
    "deprecated",
    "not supported",
)

_BG: set = set()
_OK_VISTO: dict[str, float] = {}
_OK_INTERVALO_S = 60.0
_VIVO_VISTO: dict[str, float] = {}


def classificar_erro_llm(err: BaseException | str) -> str:
    """Tipo da falha a partir do erro do provedor. Ordem importa: crédito antes de 429/400,
    porque a OpenAI manda falta de crédito como 429 `insufficient_quota` e a Anthropic como 400
    «credit balance is too low»."""
    s = str(err)
    baixo = s.lower()
    m = _RE_STATUS.search(s)
    code = int(m.group(1)) if m else None
    if (
        code == 402
        or "insufficient_quota" in baixo
        or "requires more credits" in baixo
        or "credit balance" in baixo
        or "openrouter_credits" in baixo
    ):
        return "credito"
    if any(k in baixo for k in _SINAIS_DO_PEDIDO):
        return "outro"
    if code in (401, 403):
        return "chave"
    if code == 429:
        return "limite"
    if code in (400, 404) and any(k in baixo for k in _SINAIS_DE_MODELO):
        return "modelo"
    if code is not None and code >= 500:
        return "provedor_fora"
    nome = type(err).__name__.lower() if not isinstance(err, str) else ""
    if "timeout" in nome or "timeout" in baixo or "connecterror" in nome or "connect" in nome:
        return "provedor_fora"
    return "outro"


def _limpo(detalhe: str | None) -> str:
    s = _RE_TEXTO_DO_CLIENTE.sub(r'\1"…"', (detalhe or "").strip())
    return _RE_SEGREDO.sub(r"\1…", s)[:300]


def _disparar(coro) -> None:
    try:
        tarefa = asyncio.get_running_loop().create_task(coro)
    except RuntimeError:  # sem laço (teste síncrono): não grava, não quebra
        coro.close()
        return
    _BG.add(tarefa)
    tarefa.add_done_callback(_BG.discard)


def falha(chave: str, tenant_id: int | None, tipo: str, detalhe: str | None) -> None:
    """Registra uma falha (fogo e esquece). `chave` = «llm:<provider_id>» ou «envio:<connector_id>»."""
    if not chave:
        return
    _OK_VISTO.pop(chave, None)  # a próxima chamada boa zera na hora, sem esperar o intervalo
    _disparar(_gravar_falha(chave, tenant_id, tipo, _limpo(detalhe)))


def ok(chave: str) -> None:
    """Registra que funcionou. No máximo uma escrita por minuto por chave e por processo — e a
    escrita só toca a linha se ela estiver em falha (UPDATE … WHERE falhas > 0)."""
    if not chave:
        return
    agora = time.monotonic()
    if agora - _OK_VISTO.get(chave, -1e12) < _OK_INTERVALO_S:
        return
    _OK_VISTO[chave] = agora
    _disparar(_gravar_ok(chave))


def vivo(agent_id: int | None) -> None:
    """Sinal de vida do agente quando ele decide NÃO responder (persona com `[SILENCIO]`, LLM desligada
    de propósito). Sem isso o vigia lê a falta de resposta como IA calada (revisão de 09/12: a M7 à
    noite daria aviso crítico falso). No máximo uma escrita por minuto por agente e por processo."""
    if not agent_id:
        return
    chave = f"vivo:{agent_id}"
    agora = time.monotonic()
    if agora - _VIVO_VISTO.get(chave, -1e12) < _OK_INTERVALO_S:
        return
    _VIVO_VISTO[chave] = agora
    _disparar(_gravar_vivo(chave))


async def _gravar_vivo(chave: str) -> None:
    try:
        from sqlalchemy import text

        from core.db import db_context

        async with db_context() as db:
            await db.execute(
                text(
                    "INSERT INTO ta_saude (chave, tipo, falhas, ultimo_ok_em) VALUES (:c, 'vivo', 0, :agora)"
                    " ON CONFLICT (chave) DO UPDATE SET ultimo_ok_em = EXCLUDED.ultimo_ok_em"
                ),
                {"c": chave, "agora": datetime.utcnow()},
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("saude: sinal de vida não gravado chave=%s", chave, exc_info=True)


async def _gravar_falha(chave: str, tenant_id: int | None, tipo: str, detalhe: str) -> None:
    try:
        from sqlalchemy import text

        from core.db import db_context

        agora = datetime.utcnow()
        async with db_context() as db:
            await db.execute(
                text(
                    "INSERT INTO ta_saude (chave, tenant_id, tipo, falhas, primeira_falha_em, ultimo_erro_em, detalhe)"
                    " VALUES (:c, :t, :tipo, 1, :agora, :agora, :d)"
                    " ON CONFLICT (chave) DO UPDATE SET"
                    "  tenant_id = EXCLUDED.tenant_id, tipo = EXCLUDED.tipo,"
                    "  primeira_falha_em = CASE WHEN ta_saude.falhas = 0 THEN EXCLUDED.primeira_falha_em"
                    "                           ELSE ta_saude.primeira_falha_em END,"
                    "  falhas = ta_saude.falhas + 1,"
                    "  ultimo_erro_em = EXCLUDED.ultimo_erro_em, detalhe = EXCLUDED.detalhe"
                ),
                {"c": chave, "t": tenant_id, "tipo": tipo, "agora": agora, "d": detalhe},
            )
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("saude: falha não gravada chave=%s", chave, exc_info=True)


async def _gravar_ok(chave: str) -> None:
    try:
        from sqlalchemy import text

        from core.db import db_context

        async with db_context() as db:
            r = await db.execute(
                text(
                    "UPDATE ta_saude SET falhas = 0, primeira_falha_em = NULL, ultimo_ok_em = :agora"
                    " WHERE chave = :c AND falhas > 0"
                ),
                {"c": chave, "agora": datetime.utcnow()},
            )
            await db.commit()
            if r.rowcount:
                logger.info("saude: %s voltou a funcionar", chave)
    except Exception:  # noqa: BLE001
        logger.warning("saude: ok não gravado chave=%s", chave, exc_info=True)


# ── decisões puras (testáveis sem banco) ─────────────────────────────────────────────────────

_NOME_TIPO = {
    "credito": "sem crédito",
    "chave": "com a chave recusada",
    "modelo": "com o modelo recusado",
    "limite": "barrada por limite de uso",
    "provedor_fora": "sem resposta do provedor",
    "outro": "falhando",
}

_O_QUE_FAZER = {
    "credito": "Recarregar o crédito na conta do provedor{url}. A IA volta sozinha na próxima mensagem.",
    "chave": "A chave foi recusada (revogada ou trocada). Colocar uma chave válida em Agent → Modelos.",
    "modelo": "O provedor recusou o modelo (retirado ou com nome errado). Trocar o modelo em Agent → Modelos.",
    "limite": "O provedor está limitando as chamadas. Ver o limite da conta ou reduzir o volume.",
    "provedor_fora": "O provedor não respondeu. Ver o status dele; se durar, configurar um modelo de reserva.",
    "outro": "Ver o erro abaixo e o registro do backend do Agent.",
}

_URL_CREDITO = {"openrouter": " (openrouter.ai/settings/credits)"}


def _hora_br(dt: datetime | None) -> str:
    if not dt:
        return "?"
    return (dt - timedelta(hours=3)).strftime("%d/%m %H:%M")


def problema_de_falha(r: dict) -> dict | None:
    """Uma linha de `ta_saude` (já juntada com provedor/conector/tenant) vira aviso — ou não."""
    tipo, falhas = r.get("tipo") or "outro", int(r.get("falhas") or 0)
    chave = r["chave"]
    tenant = r.get("tenant_nome") or f"tenant {r.get('tenant_id')}"
    desde = _hora_br(r.get("primeira_falha_em"))
    detalhe = (r.get("detalhe") or "").strip()

    if chave.startswith("llm:"):
        if not r.get("ativo", True):
            return None  # provedor desligado/trocado: falha velha, não é problema de agora
        minimo = 1 if tipo in TIPOS_DEFINITIVOS else MIN_FALHAS_PASSAGEIRO
        if falhas < minimo:
            return None
        provedor = r.get("provedor") or "provedor"
        modelo = r.get("modelo") or "?"
        fazer = _O_QUE_FAZER.get(tipo, _O_QUE_FAZER["outro"]).format(url=_URL_CREDITO.get(provedor, ""))
        return {
            "chave": chave.replace(":", "_"),
            "tenant_id": r.get("tenant_id"),
            "tipo": tipo,
            "severidade": "critico" if tipo in TIPOS_DEFINITIVOS else "alerta",
            "titulo": f"IA de {tenant} parada — {provedor} {_NOME_TIPO.get(tipo, 'falhando')}",
            "corpo": (
                f"Desde {desde} a IA de {tenant} não consegue responder: o {provedor} recusou "
                f"{falhas} chamada(s) seguidas (modelo {modelo}).\n\n"
                f"O que fazer: {fazer}\n\nErro: {detalhe[:220]}"
            ),
            "confirmar": 1,
            "realerta_min": 360,
        }

    if chave.startswith("envio:"):
        if not r.get("ativo", True) or falhas < MIN_FALHAS_ENVIO:
            return None
        numero = r.get("numero") or "?"
        return {
            "chave": chave.replace(":", "_"),
            "tenant_id": r.get("tenant_id"),
            "agent_id": r.get("agent_id"),  # explica o silêncio só DESTE agente, não do tenant inteiro
            "tipo": "envio",
            "numero": r.get("numero"),  # campos soltos: o e-mail ao cliente (vigia) não lê o título
            "severidade": "critico",
            "titulo": f"Respostas não saem pelo número {numero} de {tenant}",
            "corpo": (
                f"Desde {desde}, {falhas} respostas da IA foram geradas e NÃO saíram pelo número "
                f"{numero} ({tenant}).\n\nO que fazer: abrir agent.tier.finance → Números. "
                f"Oficial: conferir o token/conta na Meta. QR: reconectar.\n\nErro: {detalhe[:220]}"
            ),
            "confirmar": 1,
            "realerta_min": 180,
        }
    return None


def problema_de_numero(c: dict) -> dict | None:
    """Número do motor (QR) ligado que não está conectado."""
    status = c.get("status")
    if not status or status in ("connected", "open"):
        return None
    tenant = c.get("tenant_nome") or f"tenant {c.get('tenant_id')}"
    quem = c.get("dono") or c.get("perfil") or "sem dono"
    agente = c.get("modo") == "agente"
    efeito = (
        "A IA não recebe nem responde por ele." if agente else "As conversas deste número não estão sendo registradas."
    )
    return {
        "chave": f"numero_{c['id']}",
        "tenant_id": c.get("tenant_id"),
        "tipo": "numero",
        "numero": c.get("numero"),
        "quem": c.get("dono") or c.get("perfil"),
        "modo": c.get("modo"),
        "severidade": "critico" if agente else "alerta",
        "titulo": f"Número {c.get('numero') or '?'} de {tenant} desconectado ({status})",
        "corpo": (
            f"O WhatsApp do número {c.get('numero') or '?'} ({quem}, {tenant}) está «{status}» no motor. "
            f"{efeito}\n\nO que fazer: agent.tier.finance → Números → escanear o QR. "
            f"Se o número não é mais usado, desligue-o lá e o aviso para."
        ),
        "confirmar": 2,  # 2 rodadas seguidas (~10 min): reconexão rápida não vira alarme
        "realerta_min": 720,
    }


def problema_do_motor(total: int, sem_resposta: int) -> dict | None:
    """Motor do WhatsApp (QR) sem responder a nenhuma consulta de status."""
    if total == 0 or sem_resposta < total:
        return None
    return {
        "chave": "motor_whatsapp",
        "tenant_id": None,
        "tipo": "motor",
        "severidade": "critico",
        "titulo": "Motor do WhatsApp (whats.tier.finance) não responde",
        "corpo": (
            f"Nenhuma das {total} consultas de status ao motor respondeu. Os números por QR de todos os "
            "clientes podem estar sem receber nem enviar.\n\nO que fazer: ver o container do motor "
            "(CPU/memória) e o registro dele no servidor."
        ),
        "confirmar": 2,
        "realerta_min": 60,
    }


def contar_sem_resposta(falas: list[datetime], sinal_de_vida: datetime | None) -> tuple[int, datetime | None]:
    """Conversas que chegaram DEPOIS do último sinal de vida do agente (resposta ou silêncio de
    propósito). O que chegou antes não prova que a IA está calada AGORA: ela viveu depois — é fila
    antiga (ex.: as conversas que ficaram para trás antes de recarregar o crédito) ou silêncio
    escolhido. Devolve (quantas, a mais antiga)."""
    depois = [f for f in falas if sinal_de_vida is None or f > sinal_de_vida]
    return len(depois), (min(depois) if depois else None)


def problema_de_silencio(a: dict) -> dict | None:
    """Agente com conversas esperando e nenhuma resposta da IA há um tempo — a rede de segurança
    para a causa que não deixou falha gravada."""
    pendentes = int(a.get("pendentes") or 0)
    if pendentes < SILENCIO_MIN_CONVERSAS:
        return None
    ultima = a.get("ultima_resposta")
    agora = a.get("agora") or datetime.utcnow()
    if ultima and agora - ultima < SILENCIO_SEM_RESPOSTA:
        return None
    vivo_em = a.get("vivo_em")
    if vivo_em and agora - vivo_em < SILENCIO_SEM_RESPOSTA:
        return None
    tenant = a.get("tenant_nome") or f"tenant {a.get('tenant_id')}"
    espera = a.get("mais_antiga")
    espera_txt = f"{int((agora - espera).total_seconds() // 60)} min" if espera else "?"
    ultima_txt = _hora_br(ultima) if ultima else "nenhuma nas últimas 24 h"
    if a.get("tenant_status") == "suspended":
        causa = (
            "A conta está SUSPENSA por orçamento de IA (`budget_guard`): a IA para de propósito. "
            "O que fazer: rever a cota/plano em /admin/cobranca e reativar."
        )
    else:
        causa = (
            "Nenhuma falha de modelo ou de envio foi registrada, então a causa é outra. "
            "O que fazer: abrir as conversas no Agent e ver o registro do backend."
        )
    return {
        "chave": f"silencio_{a['agent_id']}",
        "tenant_id": a.get("tenant_id"),
        "tipo": "silencio",
        "pendentes": pendentes,
        "severidade": "critico",
        "titulo": f"IA de {tenant} sem responder — {pendentes} conversas esperando",
        "corpo": (
            f"{pendentes} conversas do agente «{a.get('agente') or a['agent_id']}» ({tenant}) têm a última "
            f"mensagem do cliente sem resposta (a mais antiga espera há {espera_txt}). Última resposta da IA: "
            f"{ultima_txt}.\n\n{causa}"
        ),
        "confirmar": 1,
        "realerta_min": 180,
    }


def silencios_para_problemas(
    silencios: list[dict], tenants_explicados: set, agentes_explicados: set | None = None
) -> list[dict]:
    """Silêncio que JÁ tem a causa avisada continua na lista com `silenciar`: o vigia guarda o estado
    sem avisar de novo. Tirar da lista faria o vigia ler «sumiu» e mandar um «Resolvido» falso no
    minuto em que o 402 fosse gravado (visto no ensaio de 09/12).

    A causa explica: falha de MODELO → todos os agentes do tenant (a credencial é do tenant); falha de
    ENVIO → só o agente daquele número (revisão de 09/12: o número A caído escondia o agente B)."""
    agentes_explicados = agentes_explicados or set()
    out = []
    for a in silencios:
        p = problema_de_silencio(a)
        if p:
            if a.get("tenant_id") in tenants_explicados or a.get("agent_id") in agentes_explicados:
                p["silenciar"] = True
            out.append(p)
    return out


# ── leitura (banco + motor) ──────────────────────────────────────────────────────────────────


async def _falhas(db) -> list[dict]:
    from sqlalchemy import text

    rows = (
        (
            await db.execute(
                text(
                    "SELECT s.chave, s.tenant_id, s.tipo, s.falhas, s.primeira_falha_em, s.ultimo_erro_em, s.detalhe,"
                    "       t.nome AS tenant_nome, p.provider AS provedor, p.default_model AS modelo,"
                    # Provedor só conta se ainda está EM USO: o padrão do tenant (mesma ordem do
                    # `_load_provider`) ou o escolhido por um agente ativo. Credencial trocada e deixada
                    # ligada não fica 7 dias avisando «sem crédito» nem escondendo o silêncio do tenant.
                    "       CASE WHEN s.chave LIKE 'llm:%' THEN COALESCE(p.active, FALSE) AND ("
                    "                 EXISTS (SELECT 1 FROM ta_agent ag"
                    "                          WHERE ag.active IS TRUE AND ag.llm_provider_id = p.id)"
                    "              OR p.id = (SELECT p2.id FROM ta_llm_provider p2"
                    "                          WHERE p2.tenant_id = p.tenant_id AND p2.active IS TRUE"
                    "                          ORDER BY p2.priority ASC, p2.id DESC LIMIT 1))"
                    "            WHEN s.chave LIKE 'envio:%' THEN COALESCE(c.enabled, FALSE) ELSE TRUE END AS ativo,"
                    "       c.agent_id AS agent_id, c.kind AS conector_tipo, c.config_json_enc AS conector_cfg"
                    "  FROM ta_saude s"
                    "  LEFT JOIN ta_tenant t ON t.id = s.tenant_id"
                    "  LEFT JOIN ta_llm_provider p ON s.chave = 'llm:' || p.id::text"
                    "  LEFT JOIN ta_connector c ON s.chave = 'envio:' || c.id::text"
                    " WHERE s.falhas > 0 AND s.ultimo_erro_em > :limite AND s.tipo <> 'vivo'"
                ),
                {"limite": datetime.utcnow() - JANELA_REGISTRO},
            )
        )
        .mappings()
        .all()
    )
    out = []
    for r in rows:
        d = dict(r)
        cfg_enc = d.pop("conector_cfg", None)
        if cfg_enc:
            d["numero"] = _numero_do_cfg(cfg_enc)
        out.append(d)
    return out


def _numero_do_cfg(cfg_enc: str) -> str | None:
    try:
        from core.encryption import decrypt

        cfg = json.loads(decrypt(cfg_enc))
        return cfg.get("phone") or cfg.get("display_phone") or cfg.get("instance_id")
    except Exception:  # noqa: BLE001
        return None


async def _numeros(db) -> tuple[list[dict], int, list[int]]:
    """Estado real, no motor, de cada número por QR ligado. Só leitura (não grava o status).
    Devolve (números com estado, total consultado, ids que o motor NÃO respondeu) — o vigia não dá
    «Resolvido» para quem não conseguiu consultar."""
    from sqlalchemy import text

    from core.encryption import decrypt
    from services import engine_client

    rows = (
        (
            await db.execute(
                text(
                    "SELECT c.id, c.modo, c.perfil_whatsapp AS perfil, c.config_json_enc, a.tenant_id,"
                    "       t.nome AS tenant_nome, m.nome AS dono"
                    "  FROM ta_connector c JOIN ta_agent a ON a.id = c.agent_id"
                    "  LEFT JOIN ta_tenant t ON t.id = a.tenant_id"
                    "  LEFT JOIN ta_member m ON m.id = c.member_id"
                    " WHERE c.kind = 'whatsapp' AND c.enabled IS TRUE"
                    "   AND a.active IS TRUE AND COALESCE(t.status, 'active') IN ('active', 'suspended')"
                )
            )
        )
        .mappings()
        .all()
    )
    alvos = []
    for r in rows:
        try:
            cfg = json.loads(decrypt(r["config_json_enc"]))
        except Exception:  # noqa: BLE001
            continue
        if cfg.get("instance_id") and cfg.get("api_key"):
            d = {k: r[k] for k in ("id", "modo", "perfil", "tenant_id", "tenant_nome", "dono")}
            d["numero"] = cfg.get("phone")
            alvos.append((d, cfg))

    async def _um(cfg: dict) -> str | None:
        try:
            st = await asyncio.wait_for(engine_client.get_status(cfg["instance_id"], cfg["api_key"]), timeout=5)
            return str(st.get("status") or "desconhecido").lower()
        except engine_client.EngineError as e:
            if e.status == 404:
                return "disconnected"
            if e.status in (401, 403):
                return "chave_recusada"  # a chave guardada no conector não vale mais: a IA também não envia
            return None
        except Exception:  # noqa: BLE001 — timeout/rede: o motor não respondeu
            return None

    estados = await asyncio.gather(*(_um(cfg) for _, cfg in alvos))
    out, sem_resposta = [], []
    for (d, _), st in zip(alvos, estados, strict=True):
        if st is None:
            sem_resposta.append(d["id"])
            continue
        d["status"] = st
        out.append(d)
    return out, len(alvos), sem_resposta


async def _silencios(db) -> list[dict]:
    """Por agente que responde (número em modo «agente», IA ligada e no horário dela quando a família
    escreveu): conversas abertas cuja última fala é do cliente, entre 15 min e 24 h atrás."""
    from types import SimpleNamespace
    from zoneinfo import ZoneInfo

    from sqlalchemy import text

    from services.agent_runtime import ia_no_horario

    agora = datetime.utcnow()
    rows = (
        (
            await db.execute(
                text(
                    "SELECT cv.agent_id, a.tenant_id, a.nome AS agente, t.nome AS tenant_nome, t.status AS tenant_status,"
                    "       cn.ia_horario,"
                    "       lm.created_at AS ultima_fala"
                    "  FROM ta_conversation cv"
                    "  JOIN ta_connector cn ON cn.id = cv.connector_id"
                    "  JOIN ta_agent a ON a.id = cv.agent_id"
                    "  JOIN ta_tenant t ON t.id = a.tenant_id"
                    "  JOIN LATERAL ("
                    "       SELECT m.role, m.created_at FROM ta_message_log m"
                    "        WHERE m.conversation_id = cv.id AND m.role IN ('user', 'assistant', 'agent')"
                    "        ORDER BY m.created_at DESC LIMIT 1) lm ON TRUE"
                    " WHERE cv.status = 'active' AND cv.last_message_at > :desde"
                    "   AND cn.enabled IS TRUE AND cn.modo = 'agente' AND cn.ia_ligada IS NOT FALSE"
                    "   AND a.active IS TRUE AND t.status IN ('active', 'suspended')"
                    "   AND lm.role = 'user' AND lm.created_at > :desde AND lm.created_at < :ate"
                ),
                {"desde": agora - SILENCIO_JANELA, "ate": agora - SILENCIO_ESPERA_MIN},
            )
        )
        .mappings()
        .all()
    )

    sp = ZoneInfo("America/Sao_Paulo")
    por_agente: dict[int, dict] = {}
    for r in rows:
        quando_sp = r["ultima_fala"].replace(tzinfo=ZoneInfo("UTC")).astimezone(sp)
        if not ia_no_horario(SimpleNamespace(ia_horario=r["ia_horario"]), agora=quando_sp):
            continue  # chegou fora do horário da IA deste número: silêncio é de propósito
        a = por_agente.setdefault(
            r["agent_id"],
            {
                "agent_id": r["agent_id"],
                "tenant_id": r["tenant_id"],
                "agente": r["agente"],
                "tenant_nome": r["tenant_nome"],
                "tenant_status": r["tenant_status"],
                "falas": [],
                "agora": agora,
            },
        )
        a["falas"].append(r["ultima_fala"])

    candidatos = [a for a in por_agente.values() if len(a["falas"]) >= SILENCIO_MIN_CONVERSAS]
    if candidatos:
        ids = [a["agent_id"] for a in candidatos]
        ult = (
            await db.execute(
                text(
                    "SELECT cv.agent_id, MAX(m.created_at) AS ultima"
                    "  FROM ta_message_log m JOIN ta_conversation cv ON cv.id = m.conversation_id"
                    " WHERE m.role = 'assistant' AND cv.agent_id = ANY(:ids) AND m.created_at > :desde"
                    " GROUP BY cv.agent_id"
                ),
                {"ids": ids, "desde": agora - SILENCIO_JANELA},
            )
        ).all()
        mapa = {row[0]: row[1] for row in ult}
        vivos = (
            await db.execute(
                text("SELECT chave, ultimo_ok_em FROM ta_saude WHERE chave = ANY(:chaves)"),
                {"chaves": [f"vivo:{i}" for i in ids]},
            )
        ).all()
        mapa_vivo = {int(row[0].split(":", 1)[1]): row[1] for row in vivos}
        for a in candidatos:
            a["ultima_resposta"] = mapa.get(a["agent_id"])
            a["vivo_em"] = mapa_vivo.get(a["agent_id"])
            sinal = max([x for x in (a["ultima_resposta"], a["vivo_em"]) if x], default=None)
            a["pendentes"], a["mais_antiga"] = contar_sem_resposta(a.pop("falas"), sinal)
    return [a for a in candidatos if a["pendentes"] >= SILENCIO_MIN_CONVERSAS]


async def problemas(db) -> dict:
    """Tudo o que está errado agora, já com título e texto prontos para o aviso."""
    lista: list[dict] = []
    contagem = {}

    try:
        falhas = await _falhas(db)
        contagem["falhas_gravadas"] = len(falhas)
        for r in falhas:
            p = problema_de_falha(r)
            if p:
                lista.append(p)
    except Exception:  # noqa: BLE001 — sem a tabela (ou com erro), números e silêncio ainda saem
        logger.warning("saude: leitura das falhas gravadas falhou", exc_info=True)
        contagem["falhas_erro"] = True
        await db.rollback()
    # até aqui a lista só tem falhas de modelo/envio
    tenants_com_falha_de_ia = {p["tenant_id"] for p in lista if p["tipo"] != "envio"}
    agentes_com_falha_de_envio = {p.get("agent_id") for p in lista if p["tipo"] == "envio"} - {None}

    try:
        numeros, total, sem_resposta = await _numeros(db)
        contagem.update(numeros_qr=total, motor_sem_resposta=len(sem_resposta), numeros_sem_resposta=sem_resposta)
        motor = problema_do_motor(total, len(sem_resposta))
        if motor:
            lista.append(motor)
        for c in numeros:
            p = problema_de_numero(c)
            if p:
                lista.append(p)
    except Exception:  # noqa: BLE001
        logger.warning("saude: consulta dos números falhou", exc_info=True)
        contagem["numeros_erro"] = True
        await db.rollback()

    try:
        silencios = await _silencios(db)
        contagem["agentes_com_espera"] = len(silencios)
        lista.extend(silencios_para_problemas(silencios, tenants_com_falha_de_ia, agentes_com_falha_de_envio))
    except Exception:  # noqa: BLE001
        logger.warning("saude: vigia de silêncio falhou", exc_info=True)
        contagem["silencio_erro"] = True
        await db.rollback()

    return {"agora": datetime.utcnow().isoformat(), "problemas": lista, "contagem": contagem}
