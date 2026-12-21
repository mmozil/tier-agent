"""CRUD de conectores (canais) + provisionamento WhatsApp via Tier Engine."""

import asyncio
import json
import logging
import re as _re
import secrets as _secrets
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import CurrentUser, get_current_user
from core.config import get_settings
from core.db import get_db
from core.encryption import decrypt, encrypt
from models import TaAgent, TaConnector, TaNotification
from services import engine_client
from services import visao_conversas as visao

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/connectors", tags=["connectors"])


class ConnectorOut(BaseModel):
    id: int
    agent_id: int
    kind: str
    enabled: bool
    config_summary: dict
    last_event_at: str | None = None
    modo: str = "agente"

    model_config = {"from_attributes": True}


def _summary(kind: str, cfg: dict) -> dict:
    """Resumo seguro pra UI (NUNCA expor api_key/token)."""
    if kind == "whatsapp":
        return {
            "instance_id": cfg.get("instance_id"),
            "phone": cfg.get("phone") or "—",
            "status": cfg.get("status") or "pending",
            "tipo": "WhatsApp (Baileys)",
            "oficial": False,
            "transporte": "Tier WhatsApp Engine (Baileys / WhatsApp Web)",
            "host": "whats.tier.finance",
            "webhook": "https://api-agent.tier.finance/api/v1/webhooks/whatsapp-engine",
            "pareamento": "QR Code (vincula como aparelho)",
        }
    if kind == "whatsapp_cloud":
        return {
            "phone": cfg.get("phone") or cfg.get("display_phone") or "—",
            "phone_number_id": cfg.get("phone_number_id"),
            "waba_id": cfg.get("waba_id"),
            # Cloud não pareia (OAuth): tem token => conectado. Respeita um
            # status explícito (ex: "disconnected" gravado no /disconnect).
            "status": cfg.get("status") or ("connected" if cfg.get("token") else "pending"),
            "tipo": "WhatsApp Cloud API (oficial)",
            "oficial": True,
            "transporte": "Meta Graph API v21.0",
            "host": "graph.facebook.com",
            "webhook": "Meta → webhook oficial (Cloud API)",
            "pareamento": "Login Facebook / Embedded Signup (sem QR)",
            "janela": "Janela 24h: texto livre dentro; fora, só template aprovado",
            "tem_token": bool(cfg.get("token")),
        }
    if kind == "webchat":
        slug = str(cfg.get("slug") or "")
        return {
            "tipo": "Demonstração (link público)",
            # Não pareia com nada: existindo o link, ele responde. Só sai do ar
            # no /disconnect, que grava status explícito e desliga o conector.
            "status": cfg.get("status") or "connected",
            "slug": slug,
            "url": _url_publica(slug) if slug else "—",
            "transporte": "Página pública no próprio domínio",
            "pareamento": "Nenhum — basta abrir o link",
        }
    if kind == "telegram":
        return {"bot_username": cfg.get("bot_username") or "—", "tipo": "Telegram"}
    if kind == "email":
        return {"email": cfg.get("email") or "—", "tipo": "E-mail"}
    if kind == "instagram":
        return {
            "tipo": "Instagram Direct",
            "conta": cfg.get("username") or cfg.get("ig_user_id") or "—",
            "ig_user_id": cfg.get("ig_user_id"),
            # Não pareia: tendo token e a página assinada nos eventos, responde.
            "status": cfg.get("status") or ("connected" if cfg.get("page_access_token") else "pending"),
            "oficial": True,
            "transporte": "Meta Graph API",
            "webhook": "Callback única do app da Tier (roteada pelo ID da conta)",
            "pareamento": "Token da página (sem QR)",
            "janela": "Janela 24h: só dá pra responder até 24h da última mensagem da pessoa",
            "eventos_assinados": bool(cfg.get("subscribed_at")),
        }
    if kind == "slack":
        return {"tipo": "Slack", "team": cfg.get("team") or cfg.get("team_id") or "—"}
    if kind == "discord":
        return {
            "tipo": "Discord",
            "bot": cfg.get("bot_username") or "—",
            "transporte": "Gateway (websocket)",
        }
    return {}


def _ia_horario_de(c: TaConnector) -> dict | None:
    bruto = getattr(c, "ia_horario", None)
    if not bruto:
        return None
    try:
        return json.loads(bruto)
    except Exception:  # noqa: BLE001
        return None


def _serialize(c: TaConnector) -> dict:
    try:
        cfg = json.loads(decrypt(c.config_json_enc))
    except Exception:
        cfg = {}
    return {
        "id": c.id,
        "agent_id": c.agent_id,
        "kind": c.kind,
        "enabled": c.enabled,
        "config_summary": _summary(c.kind, cfg),
        "last_event_at": c.last_event_at.isoformat() if c.last_event_at else None,
        # 21/12/2026 (CCDA) — desde quando o número está no Agent. Gravado em UTC sem fuso: sai com
        # «+00:00» para o navegador converter para a hora local (sem isso lê como hora local e erra 3 h).
        "ativo_desde": (c.created_at.isoformat() + ("+00:00" if c.created_at.tzinfo is None else ""))
        if getattr(c, "created_at", None) else None,
        "modo": getattr(c, "modo", None) or "agente",
        "member_id": getattr(c, "member_id", None),  # Etapa 2: de quem é o número
        "assinar_nome": bool(getattr(c, "assinar_nome", False)),  # «*Nome:*» na resposta do painel
        "ia_ligada": bool(getattr(c, "ia_ligada", True)),  # botão «IA ligada» (10/11/2026)
        "ia_horario": _ia_horario_de(c),  # horário da IA do número (10/11/2026) — None = sempre
        "perfil_whatsapp": getattr(c, "perfil_whatsapp", None),  # perfil visto nas mensagens que saem
    }


async def _ensure_agent_owned(db: AsyncSession, agent_id: int, user: CurrentUser) -> TaAgent:
    agent = await db.get(TaAgent, agent_id)
    if not agent:
        raise HTTPException(404, "Agente não encontrado")
    if not user.is_admin and agent.tenant_id != user.tenant_id:
        raise HTTPException(403, "Agente de outro tenant")
    return agent


async def _exigir_numero_seu(db: AsyncSession, conn: TaConnector, user: CurrentUser) -> None:
    """Atendente só mexe nos números DELE (21/10/2026): os que é responsável ou da
    equipe. Antes bastava ser do tenant — qualquer atendente desconectava ou APAGAVA
    qualquer número da conta, e só a tela escondia. Dono/admin seguem com todos."""
    if visao.ve_tudo(user.role):
        return
    if conn.id not in await visao.conectores_do_membro(db, user.tenant_id, user.member_id):
        raise HTTPException(403, "Este número não é seu — peça ao administrador")


async def _status_ao_vivo(db: AsyncSession, conns: list[TaConnector]) -> None:
    """Pergunta ao motor o estado REAL de cada número por QR e grava (28/10/2026).

    A lista mostrava o `status` gravado na última vez que alguém abriu o QR, e nada
    o atualiza quando o número cai. Medido em 28/10: 2 números diziam «Conectado»
    com o WhatsApp fora (um da M7 desde 25/10, outro desde 19/07) — e o «Escanear
    QR» só aparece fora do «connected», então quem precisava reler o QR não tinha
    onde clicar. Motor lento ou fora do ar = fica o gravado, a tela não trava."""
    alvos = []
    for c in conns:
        if c.kind != "whatsapp":
            continue
        try:
            cfg = json.loads(decrypt(c.config_json_enc))
        except Exception:
            continue
        if cfg.get("instance_id") and cfg.get("api_key"):
            alvos.append((c, cfg))
    if not alvos:
        return

    async def _um(cfg: dict) -> str | None:
        try:
            r = await asyncio.wait_for(engine_client.get_status(cfg["instance_id"], cfg["api_key"]), timeout=4)
            return r.get("status")
        except engine_client.EngineError as e:
            # Instância que o motor não conhece mais = caiu de vez; o «Escanear QR» cria outra.
            return "disconnected" if e.status == 404 else None
        except Exception:
            return None

    novos = await asyncio.gather(*(_um(cfg) for _, cfg in alvos))
    for (c, cfg), st in zip(alvos, novos, strict=True):
        if not st or st == cfg.get("status"):
            continue
        # 28/11/2026 (revisão do APP-682): relê a linha TRAVADA antes de gravar. Enquanto o motor
        # respondia (até 4 s), o «Escanear QR» pode ter trocado a instância; gravar o JSON lido
        # antes devolveria a instância antiga, já apagada, e o QR lido não conectaria nada.
        # Uma trava por vez, solta no commit de cada número — duas leituras simultâneas não se
        # travam em ordens diferentes (sem deadlock).
        await db.refresh(c, attribute_names=["config_json_enc"], with_for_update=True)
        try:
            atual = json.loads(decrypt(c.config_json_enc))
        except Exception:
            atual = None
        if atual and atual.get("instance_id") == cfg.get("instance_id") and atual.get("status") != st:
            atual["status"] = st
            c.config_json_enc = encrypt(json.dumps(atual))
        await db.commit()


# Última vez que cada número foi perguntado ao motor, neste processo. A lateral das Conversas
# pede o estado a cada minuto por pessoa com a tela aberta; sem isto, cada uma bateria no motor.
_CONSULTADO_EM: dict[int, float] = {}


async def status_ao_vivo_recente(db: AsyncSession, conns: list[TaConnector], intervalo: float = 60) -> None:
    """`_status_ao_vivo` só para os números não perguntados no último `intervalo` (27/11/2026).
    Número desligado («Desconectar») não é perguntado: não há o que conferir."""
    agora = time.monotonic()
    alvos = [
        c
        for c in conns
        if c.kind == "whatsapp" and c.enabled and agora - _CONSULTADO_EM.get(c.id, -1e9) >= intervalo
    ]
    for c in alvos:
        _CONSULTADO_EM[c.id] = agora
    if alvos:
        await _status_ao_vivo(db, alvos)


@router.get("")
async def list_connectors(
    agent_id: int | None = None,
    ao_vivo: bool = False,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    stmt = select(TaConnector)
    if agent_id:
        await _ensure_agent_owned(db, agent_id, user)
        stmt = stmt.where(TaConnector.agent_id == agent_id)
    else:
        # Lista todos do tenant: join com agent
        if not user.tenant_id:
            return []
        stmt = stmt.join(TaAgent, TaAgent.id == TaConnector.agent_id).where(
            TaAgent.tenant_id == user.tenant_id
        )
    if not visao.ve_tudo(user.role):
        # Atendente vê só os números dele — é onde ele reconecta (lê o QR) quando cai.
        stmt = stmt.where(TaConnector.id.in_(await visao.conectores_do_membro(db, user.tenant_id, user.member_id)))
    result = await db.execute(stmt.order_by(TaConnector.id.desc()))
    conns = list(result.scalars().all())
    if ao_vivo:  # a página de números pede; as listas de escolher número não esperam o motor
        await _status_ao_vivo(db, conns)
    saida = [_serialize(c) for c in conns]
    # De quem é o chip (31/10/2026): o perfil do WhatsApp visto nas mensagens que saem pelo
    # número, conferido contra a pessoa a quem o número foi atribuído.
    if user.tenant_id and any(c.get("perfil_whatsapp") for c in saida):
        from services import perfil_numero

        equipe = await perfil_numero.equipe_do_tenant(db, user.tenant_id)
        for c in saida:
            r = perfil_numero.conferir(c.get("perfil_whatsapp"), c.get("member_id"), equipe)
            c["perfil_confere"], c["perfil_aviso"] = r["confere"], r["motivo"]
    return saida


# Canais "traga sua chave" conectáveis pelo form genérico (token → valida → cria).
_TOKEN_CHANNELS = {"slack", "telegram", "discord", "instagram"}
# Permissões do convite Discord: View Channels + Send + Read History + Embed + Attach + Reactions.
_DISCORD_INVITE_PERMS = 117824


class ConnectorCreateIn(BaseModel):
    agent_id: int
    kind: str
    config: dict


@router.post("", status_code=201)
async def create_connector(
    payload: ConnectorCreateIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria um conector 'traga sua chave' (Slack, Telegram) a partir de kind + config.

    Valida as credenciais no adapter ANTES de salvar. Retorna o conector + a URL de
    webhook que o usuário configura no app do canal."""
    visao.exigir_gestor(user, "conectar canais")
    agent = await _ensure_agent_owned(db, payload.agent_id, user)
    kind = (payload.kind or "").strip().lower()
    if kind not in _TOKEN_CHANNELS:
        raise HTTPException(400, f"Canal não suportado por este fluxo. Use: {sorted(_TOKEN_CHANNELS)}")
    # Slack: o Signing Secret é OBRIGATÓRIO — o webhook autentica cada evento com ele
    # (sem ele qualquer um forja um POST pro connector_id e queima LLM / injeta prompt).
    if kind == "slack" and not str((payload.config or {}).get("signing_secret") or "").strip():
        raise HTTPException(400, "Slack exige o Signing Secret (autentica os eventos do webhook).")
    # Instagram: os dois campos vêm do painel da Meta e o webhook resolve o
    # conector pelo ig_user_id — sem ele a mensagem chega e não acha o agente.
    if kind == "instagram":
        cfg_in = payload.config or {}
        if not str(cfg_in.get("page_access_token") or "").strip():
            raise HTTPException(400, "Instagram exige o token de acesso da página (page_access_token).")
        if not str(cfg_in.get("ig_user_id") or "").strip():
            raise HTTPException(400, "Instagram exige o ID da conta profissional (ig_user_id).")

    from services.connectors import registry
    from services.connectors.base import ConnectorConfig

    try:
        impl = registry.get(kind)
        cfg_val = ConnectorConfig(data=payload.config or {})
        # Adapter que sabe explicar a falha (Instagram) devolve o motivo: "confira o
        # token" é resposta errada quando o token está certo e o que falta é Advanced
        # Access nas permissões do app — manda quem depura pro lugar errado.
        diagnosticar = getattr(impl, "diagnosticar", None)
        if diagnosticar is not None:
            ok, motivo = await diagnosticar(cfg_val)
        else:
            ok = await impl.validate_config(cfg_val)
            motivo = "Credenciais inválidas — confira o token."
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"Falha ao validar credenciais: {e}")
    if not ok:
        raise HTTPException(400, motivo or "Credenciais inválidas — confira o token.")

    cfg = dict(payload.config or {})
    # Discord: guarda a identidade do bot (id vira client_id do convite; username pro resumo).
    if kind == "discord":
        from services.connectors.adapters.discord import DiscordConnector

        ident = await DiscordConnector().get_bot_identity(cfg.get("bot_token") or "")
        if ident:
            cfg["bot_id"] = ident.get("id")
            cfg["bot_username"] = ident.get("username")

    # Instagram: assina a página nos eventos. Sem isso a Meta NÃO entrega nada —
    # é o modo de falha "conectou, validou e nunca chega mensagem".
    if kind == "instagram":
        assinar = getattr(impl, "assinar_webhook", None)
        if assinar is not None:
            assinou, motivo_assinatura = await assinar(ConnectorConfig(data=cfg))
            if not assinou:
                raise HTTPException(400, motivo_assinatura)
            from datetime import datetime as _dt

            cfg["subscribed_at"] = _dt.utcnow().isoformat()

    # Reconectar a MESMA conta atualiza o conector em vez de criar outro: com dois
    # conectores do mesmo ig_user_id, resolve_connector_by_instance devolve um
    # qualquer (não há ORDER BY) e metade das mensagens iria pro token velho.
    conn = None
    if kind == "instagram":
        ig_novo = str(cfg.get("ig_user_id") or "").strip()
        existentes = (
            await db.execute(
                select(TaConnector).where(
                    TaConnector.agent_id == agent.id, TaConnector.kind == "instagram"
                )
            )
        ).scalars().all()
        for c in existentes:
            try:
                if str((json.loads(decrypt(c.config_json_enc)) or {}).get("ig_user_id") or "") == ig_novo:
                    conn = c
                    break
            except Exception:  # noqa: BLE001
                continue

    if conn is not None:
        conn.config_json_enc = encrypt(json.dumps(cfg))
        conn.enabled = True
    else:
        conn = TaConnector(
            agent_id=agent.id,
            kind=kind,
            config_json_enc=encrypt(json.dumps(cfg)),
            enabled=True,
        )
        db.add(conn)
    await db.commit()
    await db.refresh(conn)

    out = _serialize(conn)
    base = "https://api-agent.tier.finance/api/v1/webhooks"
    if kind == "slack":
        out["webhook_url"] = f"{base}/slack/{conn.id}"
    elif kind == "telegram":
        token = (payload.config or {}).get("bot_token") or ""
        bot_id = token.split(":")[0] if ":" in token else ""
        out["webhook_url"] = f"{base}/telegram/{bot_id}" if bot_id else None
    elif kind == "instagram":
        # URL FIXA e informativa: a Meta só aceita UMA Callback URL + UM Verify
        # Token por objeto `instagram`, no App Dashboard do app da Tier — e não
        # tem override por conta como o WhatsApp. Quem configura isso é a Tier,
        # uma vez; o cliente não cola nada. O roteamento sai do entry[].id.
        out["webhook_url"] = f"{base}/instagram"
        out["webhook_gerenciado"] = True
    elif kind == "discord":
        # Discord é Gateway (sem webhook). Devolve o convite pra adicionar o bot ao servidor.
        bid = cfg.get("bot_id")
        if bid:
            out["invite_url"] = (
                f"https://discord.com/oauth2/authorize?client_id={bid}"
                f"&scope=bot&permissions={_DISCORD_INVITE_PERMS}"
            )
        out["bot_username"] = cfg.get("bot_username")
        out["gateway"] = True
    return out


class WhatsAppProvisionIn(BaseModel):
    # `agent_id` só é obrigatório no modo `agente`. No modo `registro` o número
    # não tem IA: fica sob o agente-sistema «Registro (sem IA)» do tenant.
    agent_id: int | None = None
    label: str | None = None
    modo: str = "agente"  # agente | registro


NOME_AGENTE_REGISTRO = "Registro (sem IA)"


async def agente_registro_do_tenant(db: AsyncSession, tenant_id: int) -> TaAgent:
    """Etapa 1 do caminho A (09/09/2026): o agente-sistema que segura os números em
    modo registro. Existe porque ~20 pontos do código assumem `connector.agent_id`
    → agente → tenant; em vez de tornar a coluna nula em todos, o número sem IA
    fica sob este agente, que nunca responde (o motor desvia ANTES da LLM pelo
    `modo` do conector). Um por tenant, criado na primeira vez."""
    row = await db.execute(
        select(TaAgent).where(TaAgent.tenant_id == tenant_id, TaAgent.template_kind == "registro")
    )
    agent = row.scalars().first()
    if agent:
        return agent
    agent = TaAgent(tenant_id=tenant_id, nome=NOME_AGENTE_REGISTRO, template_kind="registro", active=True)
    db.add(agent)
    await db.commit()
    await db.refresh(agent)
    return agent


async def _encerrar_instancia(instance_id: str | None, api_key: str | None) -> None:
    """Derruba de verdade a sessão antiga de um número: LOGOUT (apaga o pareamento) e
    apaga a instância no motor. Qualquer erro vira log — nunca impede o número novo.

    🚨 Sessão escondida (incidente da M7, 30/10/2026): cada «Conectar» cria uma
    instância nova e o canal passa a apontar para ela; a antiga ficava viva. Se o QR
    antigo fosse lido, aquela sessão pareava SEM canal nenhum — não aparecia em Canais
    e seguia conectada (o 19 99701‑2137 do «M7 Agent» ficou assim de 25/10 a 30/10).
    `disconnect` não basta: só fecha o socket e o vigia do motor religa.
    """
    if not instance_id:
        return
    if api_key:
        try:
            await engine_client.logout_instance(instance_id, api_key)
        except Exception:  # noqa: BLE001 — já caída ou fora do ar: segue para apagar
            logger.warning("logout da instância antiga %s falhou", instance_id, exc_info=True)
    try:
        await engine_client.delete_instance(instance_id)
    except Exception:  # noqa: BLE001
        logger.warning("apagar a instância antiga %s falhou", instance_id, exc_info=True)


@router.post("/whatsapp/provision")
async def provision_whatsapp(
    payload: WhatsAppProvisionIn,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria instância WhatsApp na Engine + grava TaConnector."""
    visao.exigir_gestor(user, "conectar números novos")
    modo = (payload.modo or "agente").strip()
    if modo not in ("agente", "registro"):
        raise HTTPException(422, "modo deve ser 'agente' ou 'registro'")
    if modo == "registro":
        if not user.tenant_id:
            raise HTTPException(403, "Sem tenant")
        agent = await agente_registro_do_tenant(db, user.tenant_id)
    else:
        if payload.agent_id is None:
            raise HTTPException(422, "agent_id é obrigatório no modo agente")
        agent = await _ensure_agent_owned(db, payload.agent_id, user)
    label = payload.label or f"tier-agent-{agent.tenant_id}-{agent.id}"

    try:
        instance = await engine_client.create_instance(agent.tenant_id, label)
    except engine_client.EngineError as e:
        raise HTTPException(502, f"Tier Engine: {e}")

    # Tier Engine retorna { id, apiKey } (camelCase Fastify)
    instance_id = instance.get("id") or instance.get("instance_id")
    api_key = instance.get("apiKey") or instance.get("api_key")
    if not instance_id or not api_key:
        raise HTTPException(502, f"Engine não retornou instance_id/api_key: {instance}")

    cfg = {
        "instance_id": instance_id,
        "api_key": api_key,
        "label": label,
        "status": "pending",
    }

    # Upsert connector — só no modo agente (1 número por agente de IA). No modo
    # registro cada número é um conector próprio: N consultoras, N números, todos
    # sob o mesmo agente-sistema — o upsert por (agent, kind) engoliria o anterior.
    conn = None
    if modo == "agente":
        existing = await db.execute(
            select(TaConnector).where(
                TaConnector.agent_id == agent.id, TaConnector.kind == "whatsapp"
            )
        )
        conn = existing.scalars().first()
    antiga: tuple[str | None, str | None] = (None, None)
    numero_trocado = None
    if conn:
        try:
            _cfg_antiga = json.loads(decrypt(conn.config_json_enc))
            antiga = (_cfg_antiga.get("instance_id"), _cfg_antiga.get("api_key"))
            numero_trocado = _cfg_antiga.get("phone")
        except Exception:  # noqa: BLE001
            antiga = (None, None)
        conn.config_json_enc = encrypt(json.dumps(cfg))
        conn.enabled = True
        conn.modo = modo
    else:
        conn = TaConnector(
            agent_id=agent.id, kind="whatsapp", config_json_enc=encrypt(json.dumps(cfg)), enabled=True, modo=modo
        )
        db.add(conn)
    await db.commit()
    await db.refresh(conn)
    if antiga[0] and antiga[0] != instance_id:
        await _encerrar_instancia(*antiga)
    # Registro de atividades (11/11/2026): no modo agente o QR novo SUBSTITUI o número que o
    # agente tinha — foi assim que o número de teste do CCDA caiu. O registro diz qual saiu.
    request.state.atividade = {
        "alvo": (f"agente {agent.nome}" + (f" · substituiu o número {numero_trocado}" if numero_trocado else ""))[:255],
        "connector_id": conn.id,
        "numero_substituido": numero_trocado,
    }
    return _serialize(conn)


@router.post("/{connector_id}/connect")
async def connect(
    connector_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Inicia pairing + retorna QR code (base64).

    Se a instância atual já está conectada, retorna sem recriar. Caso contrário
    **reprovisiona uma instância fresca** antes de gerar o QR — uma sessão Baileys
    nova sempre devolve um QR válido que pareia de primeira. Reusar a instância
    antiga (sessão expirada/meio-pareada) faz a Engine servir um QR velho que não
    conecta ("não foi possível conectar o dispositivo"). É o mesmo comportamento
    do Tier Empresas, que cria instância nova a cada tentativa de pairing.
    """
    conn = await db.get(TaConnector, connector_id)
    if not conn:
        raise HTTPException(404, "Conector não encontrado")
    agent = await _ensure_agent_owned(db, conn.agent_id, user)
    await _exigir_numero_seu(db, conn, user)  # o número caiu: quem é dele relê o QR

    cfg = json.loads(decrypt(conn.config_json_enc))

    # Já conectado? Não recria — devolve direto.
    if cfg.get("instance_id") and cfg.get("api_key"):
        try:
            st = await engine_client.get_status(cfg["instance_id"], cfg["api_key"])
            if (st.get("status") or "").lower() in ("connected", "open"):
                return {"qr_code": None, "status": "connected"}
        except engine_client.EngineError:
            # Instância sumiu/stale na Engine — segue pro reprovisionamento.
            pass

    old_instance_id = cfg.get("instance_id")
    old_api_key = cfg.get("api_key")
    label = cfg.get("label") or f"tier-agent-{agent.tenant_id}-{agent.id}"

    # Instância FRESCA → socket Baileys novo → QR que pareia de primeira.
    try:
        instance = await engine_client.create_instance(agent.tenant_id, label)
    except engine_client.EngineError as e:
        raise HTTPException(502, f"Tier Engine: {e}")

    instance_id = instance.get("id") or instance.get("instance_id")
    api_key = instance.get("apiKey") or instance.get("api_key")
    if not instance_id or not api_key:
        raise HTTPException(502, f"Engine não retornou instance_id/api_key: {instance}")

    cfg.update({"instance_id": instance_id, "api_key": api_key, "label": label, "status": "pending"})
    conn.config_json_enc = encrypt(json.dumps(cfg))
    conn.enabled = True
    await db.commit()

    # Derruba a instância antiga DE VERDADE (logout + apagar) — senão um QR antigo
    # lido depois pareia uma sessão sem canal, escondida (30/10/2026).
    if old_instance_id and old_instance_id != instance_id:
        await _encerrar_instancia(old_instance_id, old_api_key)

    try:
        await engine_client.connect_instance(instance_id, api_key)
        # QR pode demorar 1-2s — busca em endpoint separado
        qr_result = {}
        try:
            qr_result = await engine_client.get_qr(instance_id, api_key)
        except engine_client.EngineError:
            pass
    except engine_client.EngineError as e:
        raise HTTPException(502, f"Tier Engine: {e}")
    return {
        "qr_code": qr_result.get("qr") or qr_result.get("qrCode") or qr_result.get("qr_code"),
        "status": qr_result.get("status") or "pending",
    }


@router.get("/{connector_id}/status")
async def status(
    connector_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conn = await db.get(TaConnector, connector_id)
    if not conn:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, conn.agent_id, user)
    await _exigir_numero_seu(db, conn, user)  # o status traz o QR

    cfg = json.loads(decrypt(conn.config_json_enc))
    # Cloud API (Meta) não tem instância na Engine — devolve status local (sem QR).
    if conn.kind == "whatsapp_cloud" or not cfg.get("instance_id"):
        st = cfg.get("status") or ("connected" if cfg.get("token") else "pending")
        return {"status": st, "phone": cfg.get("display_phone") or cfg.get("phone"), "qr_code": None}
    try:
        result = await engine_client.get_status(cfg["instance_id"], cfg["api_key"])
    except engine_client.EngineError as e:
        raise HTTPException(502, f"Tier Engine: {e}")

    # Atualiza status local se mudou
    new_status = result.get("status") or "unknown"
    new_phone = result.get("phoneNumber") or result.get("phone") or cfg.get("phone")
    if new_status != cfg.get("status") or new_phone != cfg.get("phone"):
        cfg["status"] = new_status
        cfg["phone"] = new_phone
        conn.config_json_enc = encrypt(json.dumps(cfg))
        await db.commit()

    qr = result.get("qr") or result.get("qrCode") or result.get("qr_code")
    # Se status pending mas QR não veio inline, busca dedicado
    if not qr and new_status in {"pending", "qr", "connecting"}:
        try:
            qr_result = await engine_client.get_qr(cfg["instance_id"], cfg["api_key"])
            qr = qr_result.get("qr") or qr_result.get("qrCode")
        except engine_client.EngineError:
            pass

    return {"status": new_status, "phone": new_phone, "qr_code": qr}


@router.post("/{connector_id}/disconnect")
async def disconnect(
    connector_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    visao.exigir_gestor(user, "desconectar números")
    conn = await db.get(TaConnector, connector_id)
    if not conn:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, conn.agent_id, user)

    cfg = json.loads(decrypt(conn.config_json_enc))
    # Baileys tem instância remota na Engine pra encerrar; Cloud API (Meta) não.
    # LOGOUT, não disconnect: disconnect só fecha o socket e o vigia da Engine
    # religa a sessão — a instância vira zumbi e continua recebendo mensagem sem
    # conector (e, pareada no mesmo número de outro tenant, rouba a entrega dele
    # via dedupe — incidente 31/08). Desconectou no painel = sessão apagada.
    if conn.kind == "whatsapp" and cfg.get("instance_id"):
        try:
            await engine_client.logout_instance(cfg["instance_id"], cfg["api_key"])
        except engine_client.EngineError:
            # fallback: pelo menos derruba o socket se o logout não estiver disponível
            try:
                await engine_client.disconnect_instance(cfg["instance_id"], cfg["api_key"])
            except engine_client.EngineError as e:
                raise HTTPException(502, f"Tier Engine: {e}") from e
    cfg["status"] = "disconnected"
    conn.config_json_enc = encrypt(json.dumps(cfg))
    conn.enabled = False
    await db.commit()
    return {"status": "disconnected"}


class ConnectorMemberIn(BaseModel):
    member_id: int | None = None  # null = desvincula


@router.put("/{connector_id}/member")
async def set_connector_member(
    connector_id: int,
    body: ConnectorMemberIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Etapa 2 do caminho A (09/09/2026): diz de QUEM é este número. A partir daí a
    conversa que entra por ele nasce atribuída à pessoa e só ela (e dono/admin) a vê."""
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Apenas dono/admin pode vincular números")
    c = await db.get(TaConnector, connector_id)
    if not c:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, c.agent_id, user)
    if body.member_id is None:
        c.member_id = None
    else:
        from models import TaMember

        m = await db.get(TaMember, body.member_id)
        if not m or m.tenant_id != user.tenant_id:
            raise HTTPException(404, "Membro não encontrado")
        c.member_id = m.id
    await db.commit()
    await db.refresh(c)
    return _serialize(c)


async def _numero_e_membro_do_tenant(db: AsyncSession, connector_id: int, member_id: int, user: CurrentUser):
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Apenas dono/admin pode mudar quem vê o número")
    c = await db.get(TaConnector, connector_id)
    if not c:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, c.agent_id, user)
    from models import TaMember

    m = await db.get(TaMember, member_id)
    if not m or m.tenant_id != user.tenant_id:
        raise HTTPException(404, "Membro não encontrado")
    return c, m


@router.post("/{connector_id}/membros/{member_id}")
async def adicionar_pessoa_ao_numero(
    connector_id: int,
    member_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Mais uma pessoa que VÊ as conversas deste número (16/10/2026).

    Padrão Chatwoot/Zendesk: o número é da EQUIPE (o da Secretaria é das quatro
    pessoas da Secretaria), não de uma pessoa só. O `member_id` do conector segue
    sendo a responsável; estas são as outras. Quem vê o quê: `visao_conversas`."""
    c, m = await _numero_e_membro_do_tenant(db, connector_id, member_id, user)
    if c.member_id != m.id:
        await db.execute(
            text(
                "INSERT INTO ta_connector_membro (connector_id, member_id) VALUES (:c, :m)"
                " ON CONFLICT DO NOTHING"
            ),
            {"c": c.id, "m": m.id},
        )
        await db.commit()
    return {"connector_id": c.id, "member_id": m.id, "compartilhado": c.member_id != m.id}


@router.delete("/{connector_id}/membros/{member_id}")
async def tirar_pessoa_do_numero(
    connector_id: int,
    member_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Tira a pessoa da lista de quem vê este número (não mexe na responsável)."""
    c, m = await _numero_e_membro_do_tenant(db, connector_id, member_id, user)
    await db.execute(
        text("DELETE FROM ta_connector_membro WHERE connector_id = :c AND member_id = :m"),
        {"c": c.id, "m": m.id},
    )
    await db.commit()
    return {"connector_id": c.id, "member_id": m.id, "removido": True}


class ConnectorAssinaturaIn(BaseModel):
    ativo: bool


@router.put("/{connector_id}/assinatura")
async def set_connector_assinatura(
    connector_id: int,
    body: ConnectorAssinaturaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Liga/desliga o «*Nome:*» na frente das respostas dadas pelo painel por este
    número (07/10/2026). Serve ao número DIVIDIDO por várias pessoas — a família vê
    no WhatsApp quem está falando. Só WhatsApp: é a formatação de negrito dele."""
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Apenas dono/admin pode mudar a assinatura do número")
    c = await db.get(TaConnector, connector_id)
    if not c:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, c.agent_id, user)
    if c.kind not in ("whatsapp", "whatsapp_cloud"):
        raise HTTPException(422, "Assinatura com o nome só existe para WhatsApp")
    c.assinar_nome = bool(body.ativo)
    await db.commit()
    await db.refresh(c)
    return _serialize(c)


class ConnectorIaIn(BaseModel):
    ligada: bool


@router.put("/{connector_id}/ia")
async def set_connector_ia(
    connector_id: int,
    body: ConnectorIaIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Liga/desliga a IA neste número SEM desconectar (10/11/2026, M7).

    Pedido do dono: «um switch para ligar ou desligar o número, mas sem que ele perdesse a
    conexão que já tinha feito pelo QR». Desligado, a sessão do WhatsApp segue viva, a
    mensagem entra no Atendimento e o lead continua nascendo no CRM — só a IA não responde
    nem manda follow-up. Antes a única saída era Desconectar, que pede QR novo."""
    from services.visao_conversas import exigir_gestor

    exigir_gestor(user, "ligar ou desligar a IA do número")
    c = await db.get(TaConnector, connector_id)
    if not c:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, c.agent_id, user)
    if (getattr(c, "modo", None) or "agente") == "registro":
        raise HTTPException(422, "Número em modo registro não tem IA")
    c.ia_ligada = bool(body.ligada)
    await db.commit()
    await db.refresh(c)
    logger.info(
        "IA do número %s %s por user=%s", c.id, "LIGADA" if c.ia_ligada else "DESLIGADA", getattr(user, "id", None)
    )
    return _serialize(c)


class ConnectorIaHorarioIn(BaseModel):
    modo: str = "sempre"  # sempre | dentro | fora
    dias: str | None = None  # seg-sex | seg-sab | seg-dom
    inicio: str | None = None  # HH:MM
    fim: str | None = None  # HH:MM


@router.put("/{connector_id}/ia-horario")
async def set_connector_ia_horario(
    connector_id: int,
    body: ConnectorIaHorarioIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Horário em que a IA responde por este número (10/11/2026, M7).

    «dentro» = só no horário; «fora» = só fora dele (a equipe atende no expediente);
    «sempre» = o de sempre. Fora do horário o número age como IA desligada: grava, abre o
    card no CRM e não responde. Follow-up vencido fora do horário espera o horário abrir."""
    from services.agent_runtime import validar_ia_horario
    from services.visao_conversas import exigir_gestor

    exigir_gestor(user, "mudar o horário da IA do número")
    c = await db.get(TaConnector, connector_id)
    if not c:
        raise HTTPException(404, "Conector não encontrado")
    await _ensure_agent_owned(db, c.agent_id, user)
    if (getattr(c, "modo", None) or "agente") == "registro":
        raise HTTPException(422, "Número em modo registro não tem IA")
    try:
        h = validar_ia_horario(body.model_dump())
    except ValueError as e:
        raise HTTPException(422, str(e)) from e
    c.ia_horario = json.dumps(h) if h else None
    await db.commit()
    await db.refresh(c)
    logger.info("horário da IA do número %s = %s por user=%s", c.id, h, getattr(user, "id", None))
    return _serialize(c)


class WhatsAppCloudOnboardIn(BaseModel):
    """Payload do Embedded Signup: o FB SDK devolve `code` + waba_id + phone_number_id."""

    agent_id: int
    code: str
    waba_id: str
    phone_number_id: str


async def ativar_numero_cloud(cli, graph: str, phone_number_id: str, token: str, pin_existente: str | None = None) -> dict:
    """Passo 4 do Embedded Signup: registrar o número na Cloud API (11/11/2026).

    Sem o `register`, a Meta deixa o número PENDING / NOT_APPLICABLE: ele aparece na conta
    mas não envia nem recebe. O cadastro do CCDA (9591) ficou assim até o register manual.

    🚨 Só registra número que NÃO está ativo em outra plataforma (`platform_type` =
    NOT_APPLICABLE) e com o código de verificação confirmado. Registrar um número que roda
    em outro provedor (ex.: o 8393 no Chatwoot) o puxaria para cá e derrubaria o outro.
    O PIN de 2 etapas fica no conector (cifrado): a Meta o pede para registrar de novo.
    """


    h = {"Authorization": f"Bearer {token}"}
    campos = "display_phone_number,verified_name,status,platform_type,code_verification_status"
    info = (await cli.get(f"{graph}/{phone_number_id}", params={"fields": campos}, headers=h)).json()
    out: dict = {}
    if info.get("display_phone_number"):
        out["phone"] = info["display_phone_number"]
    if info.get("verified_name"):
        out["verified_name"] = info["verified_name"]
    plataforma = info.get("platform_type")
    if plataforma == "CLOUD_API":
        out["status"] = "connected"
        if pin_existente:
            out["pin"] = pin_existente
        return out
    if plataforma != "NOT_APPLICABLE" or info.get("code_verification_status") != "VERIFIED":
        out["status"] = "pending"
        out["erro_ativacao"] = (
            f"número não ativado: plataforma {plataforma or '?'}, verificação "
            f"{info.get('code_verification_status') or '?'} — pode estar ativo em outro provedor"
        )
        return out
    pin = pin_existente or f"{_secrets.randbelow(10**6):06d}"
    r = await cli.post(
        f"{graph}/{phone_number_id}/register",
        json={"messaging_product": "whatsapp", "pin": pin},
        headers=h,
    )
    if r.status_code < 300:
        out.update(status="connected", pin=pin)
    else:
        out.update(status="pending", erro_ativacao=f"Meta recusou a ativação: {r.text[:250]}")
    return out


@router.post("/whatsapp-cloud/onboard")
async def onboard_whatsapp_cloud(
    payload: WhatsAppCloudOnboardIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Núcleo do Embedded Signup (API oficial Meta).

    1. Troca o `code` do Facebook Login for Business por um **token permanente**
       (Business Integration System User token) — não expira como o temporário.
    2. Assina o app na WABA do cliente (webhook passa a chegar pro Tier).
    3. Cria/atualiza o conector `whatsapp_cloud` ligado ao agente.

    O cliente paga as próprias mensagens (WABA dele) → Tier sem responsabilidade
    financeira. Requer App Review aprovado (Advanced Access) pra clientes reais.
    """
    visao.exigir_gestor(user, "conectar números novos")
    import os

    import httpx

    agent = await _ensure_agent_owned(db, payload.agent_id, user)

    app_id = os.environ.get("WHATSAPP_CLOUD_APP_ID")
    app_secret = os.environ.get("WHATSAPP_CLOUD_APP_SECRET")
    if not app_id or not app_secret:
        raise HTTPException(500, "WHATSAPP_CLOUD_APP_ID/APP_SECRET não configurados")

    graph = "https://graph.facebook.com/v21.0"

    # 1. code -> token permanente (Business Integration System User token)
    async with httpx.AsyncClient(timeout=30) as cli:
        r = await cli.get(
            f"{graph}/oauth/access_token",
            params={"client_id": app_id, "client_secret": app_secret, "code": payload.code},
        )
    if r.status_code >= 400:
        raise HTTPException(502, f"Falha trocando code por token: {r.text[:300]}")
    token = r.json().get("access_token")
    if not token:
        raise HTTPException(502, f"Token não retornado: {r.text[:200]}")

    # 2. assina o app na WABA do cliente (pra receber os webhooks de mensagem)
    try:
        async with httpx.AsyncClient(timeout=30) as cli:
            await cli.post(
                f"{graph}/{payload.waba_id}/subscribed_apps",
                headers={"Authorization": f"Bearer {token}"},
            )
    except Exception as e:
        logger.warning("subscribe WABA falhou (segue): %s", e)

    # 3. upsert conector whatsapp_cloud
    cfg = {
        "phone_number_id": payload.phone_number_id,
        "token": token,
        "waba_id": payload.waba_id,
    }
    existing_cfg: dict = {}
    _anterior = (
        await db.execute(
            select(TaConnector).where(TaConnector.agent_id == agent.id, TaConnector.kind == "whatsapp_cloud")
        )
    ).scalar_one_or_none()
    if _anterior is not None:
        try:
            existing_cfg = json.loads(decrypt(_anterior.config_json_enc)) or {}
        except Exception:
            existing_cfg = {}
    # 4. ativa o número na Cloud API e grava o número que a pessoa vê. Falha aqui não
    #    derruba o cadastro: o conector nasce «pending» com o motivo à vista.
    try:
        async with httpx.AsyncClient(timeout=30) as cli:
            cfg.update(
                await ativar_numero_cloud(
                    cli, graph, payload.phone_number_id, token,
                    pin_existente=existing_cfg.get("pin") if existing_cfg.get("phone_number_id") == payload.phone_number_id else None,
                )
            )
    except Exception as e:
        logger.warning("ativação do número falhou (segue pending): %s", e)
        cfg["status"] = "pending"
        cfg["erro_ativacao"] = str(e)[:300]
    existing = (
        await db.execute(
            select(TaConnector).where(
                TaConnector.agent_id == agent.id, TaConnector.kind == "whatsapp_cloud"
            )
        )
    ).scalar_one_or_none()
    if existing:
        existing.config_json_enc = encrypt(json.dumps(cfg))
        existing.enabled = True
        conn = existing
    else:
        conn = TaConnector(
            agent_id=agent.id,
            kind="whatsapp_cloud",
            config_json_enc=encrypt(json.dumps(cfg)),
            enabled=True,
        )
        db.add(conn)
    await db.commit()
    await db.refresh(conn)
    logger.info("whatsapp-cloud onboard ok agent=%s waba=%s", agent.id, payload.waba_id)
    # 14/11/2026 — decisão do dono: número cadastrado já nasce recebendo ligação (a chave «Receber
    # ligações» na tela do número desliga). Só com o número ATIVO; falha nunca derruba o cadastro.
    if cfg.get("status") != "pending":
        from services import ligacoes

        await ligacoes.ligar_no_cadastro(db, conn.id, agent.tenant_id)
    return _serialize(conn)


class GenericSetupIn(BaseModel):
    agent_id: int
    kind: str  # 'telegram' | 'email' | 'instagram'
    config: dict  # campos específicos por kind (bot_token / smtp_* / page_access_token+ig_user_id)
    enabled: bool = True


@router.post("/generic", status_code=201)
async def setup_generic_connector(
    payload: GenericSetupIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria/atualiza conector genérico (Telegram/Email/Instagram).

    Valida config via adapter.validate_config() antes de persistir.
    Se já existe um conector do mesmo kind+agent, atualiza config.
    """
    visao.exigir_gestor(user, "conectar canais")
    kind = (payload.kind or "").strip().lower()
    allowed = {"telegram", "email", "instagram"}
    if kind not in allowed:
        raise HTTPException(400, f"kind deve ser um de: {sorted(allowed)}")

    await _ensure_agent_owned(db, payload.agent_id, user)

    from services.connectors import registry as conn_registry
    from services.connectors.base import ConnectorConfig

    try:
        adapter = conn_registry.get(kind)
    except Exception:
        raise HTTPException(400, f"Adapter '{kind}' não registrado")

    # Valida config (cada adapter implementa validate_config)
    try:
        ok = await adapter.validate_config(ConnectorConfig(data=payload.config))
    except Exception as e:
        raise HTTPException(400, f"Validação falhou: {e}")
    if not ok:
        raise HTTPException(400, f"Config '{kind}' inválida (credenciais ou campos faltando)")

    # Upsert por (agent_id, kind)
    from sqlalchemy import select as _sel

    existing = (
        await db.execute(
            _sel(TaConnector).where(
                TaConnector.agent_id == payload.agent_id,
                TaConnector.kind == kind,
            )
        )
    ).scalar_one_or_none()

    cfg = dict(payload.config or {})

    # Segredo do webhook: gerado uma vez e PRESERVADO no update — se mudasse a
    # cada save, a URL que o cliente configurou no provedor parava de funcionar.
    campo_segredo = {"email": "webhook_secret"}.get(kind)
    if campo_segredo:
        anterior = ""
        if existing:
            try:
                anterior = str(
                    (json.loads(decrypt(existing.config_json_enc)) or {}).get(campo_segredo) or ""
                ).strip()
            except Exception:  # noqa: BLE001
                anterior = ""
        if not str(cfg.get(campo_segredo) or "").strip():
            cfg[campo_segredo] = anterior or _secrets.token_urlsafe(24)

    cfg_enc = encrypt(json.dumps(cfg))
    if existing:
        existing.config_json_enc = cfg_enc
        existing.enabled = payload.enabled
        conn_out = existing
    else:
        conn_out = TaConnector(
            agent_id=payload.agent_id,
            kind=kind,
            config_json_enc=cfg_enc,
            enabled=payload.enabled,
        )
        db.add(conn_out)
    await db.commit()
    await db.refresh(conn_out)

    out = _serialize(conn_out)
    base = "https://api-agent.tier.finance/api/v1/webhooks"
    if kind == "email":
        # A URL só serve com o token: é ele que autentica o POST do provedor.
        out["webhook_url"] = f"{base}/email/{conn_out.id}?token={cfg['webhook_secret']}"
    elif kind == "instagram":
        out["webhook_url"] = f"{base}/instagram"
        out["webhook_gerenciado"] = True
    elif kind == "telegram":
        token = str(cfg.get("bot_token") or "")
        bot_id = token.split(":")[0] if ":" in token else ""
        out["webhook_url"] = f"{base}/telegram/{bot_id}" if bot_id else None
    return out


# ============================================================
# Webchat — canal de DEMONSTRAÇÃO (link público, sem canal externo)
# ============================================================
_SLUG_RE = _re.compile(r"^[a-z0-9][a-z0-9-]{1,60}$")


class WebchatSetupIn(BaseModel):
    agent_id: int
    slug: str
    titulo: str | None = None
    subtitulo: str | None = None
    saudacao: str | None = None
    cor: str | None = None
    logo_url: str | None = None
    rodape: str | None = None
    sugestoes: list[str] = []
    pede_contato: bool = False
    limite_dia: int = 500
    enabled: bool = True


def _url_publica(slug: str) -> str:
    base = (getattr(settings, "public_app_url", None) or "https://agent.tier.finance").rstrip("/")
    return f"{base}/c/{slug}"


@router.post("/webchat", status_code=201)
async def setup_webchat(
    payload: WebchatSetupIn,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Cria/atualiza o link público de demonstração de um agente.

    O slug é global (é o caminho da URL), então a checagem de duplicidade olha
    TODOS os conectores webchat, não só os do tenant.
    """
    visao.exigir_gestor(user, "mudar o link de demonstração")
    slug = (payload.slug or "").strip().lower()
    if not _SLUG_RE.match(slug):
        raise HTTPException(
            400,
            "Slug inválido. Use letras minúsculas, números e hífen (ex: escola-ccda).",
        )

    await _ensure_agent_owned(db, payload.agent_id, user)

    from sqlalchemy import select as _sel

    todos = (await db.execute(_sel(TaConnector).where(TaConnector.kind == "webchat"))).scalars().all()

    meu = None
    for conn in todos:
        try:
            cfg_existente = json.loads(decrypt(conn.config_json_enc))
        except Exception:
            continue
        if conn.agent_id == payload.agent_id:
            meu = conn
        elif str(cfg_existente.get("slug") or "") == slug:
            raise HTTPException(409, f"O endereço '{slug}' já está em uso por outro agente.")

    cfg = {
        "slug": slug,
        "titulo": (payload.titulo or "").strip() or None,
        "subtitulo": (payload.subtitulo or "").strip() or None,
        "saudacao": (payload.saudacao or "").strip() or None,
        "cor": (payload.cor or "").strip() or None,
        "logo_url": (payload.logo_url or "").strip() or None,
        "rodape": (payload.rodape or "").strip() or None,
        "sugestoes": [s.strip() for s in (payload.sugestoes or []) if s and s.strip()][:6],
        "pede_contato": bool(payload.pede_contato),
        "limite_dia": max(1, int(payload.limite_dia or 500)),
    }

    cfg_enc = encrypt(json.dumps(cfg))
    if meu:
        meu.config_json_enc = cfg_enc
        meu.enabled = payload.enabled
        conn_out = meu
    else:
        conn_out = TaConnector(
            agent_id=payload.agent_id,
            kind="webchat",
            config_json_enc=cfg_enc,
            enabled=payload.enabled,
        )
        db.add(conn_out)
    await db.commit()
    await db.refresh(conn_out)

    return {
        "id": conn_out.id,
        "agent_id": conn_out.agent_id,
        "enabled": conn_out.enabled,
        "config": cfg,
        "url": _url_publica(slug),
    }


@router.get("/webchat/{agent_id}")
async def get_webchat(
    agent_id: int,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Config atual do link de demonstração do agente (ou `configurado: false`)."""
    await _ensure_agent_owned(db, agent_id, user)

    from sqlalchemy import select as _sel

    conn = (
        await db.execute(_sel(TaConnector).where(TaConnector.agent_id == agent_id, TaConnector.kind == "webchat"))
    ).scalar_one_or_none()

    if not conn:
        return {"configurado": False}

    try:
        cfg = json.loads(decrypt(conn.config_json_enc))
    except Exception:
        cfg = {}

    return {
        "configurado": True,
        "id": conn.id,
        "enabled": conn.enabled,
        "config": cfg,
        "url": _url_publica(str(cfg.get("slug") or "")),
    }


@router.delete("/{connector_id}", status_code=204)
async def delete_connector(
    connector_id: int,
    request: Request,
    user: CurrentUser = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    visao.exigir_gestor(user, "remover números")
    conn = await db.get(TaConnector, connector_id)
    if not conn:
        raise HTTPException(404, "Conector não encontrado")
    agent = await _ensure_agent_owned(db, conn.agent_id, user)

    try:
        cfg = json.loads(decrypt(conn.config_json_enc))
    except Exception:
        cfg = {}
    kind = conn.kind
    phone = cfg.get("phone") or cfg.get("phone_number_id") or "—"
    inst = cfg.get("instance_id")
    # Registro de atividades: depois do delete o número não existe mais para ser lido.
    request.state.atividade = {"alvo": f"número {phone} · agente {agent.nome}"[:255], "kind": kind}

    # Só deleta a instância no Engine se NENHUM outro conector a usa — evita
    # derrubar um número COMPARTILHADO (ex: DevSecOps reusa a instância dos alertas).
    if inst:
        shared = False
        others = (await db.execute(select(TaConnector).where(TaConnector.id != conn.id))).scalars().all()
        for o in others:
            try:
                if json.loads(decrypt(o.config_json_enc)).get("instance_id") == inst:
                    shared = True
                    break
            except Exception:
                continue
        if shared:
            logger.info("instância %s compartilhada — NÃO deletada do Engine (preserva o número)", inst)
        else:
            try:
                await engine_client.delete_instance(inst)
            except Exception as e:
                logger.warning("delete engine instance falhou: %s", e)

    await db.delete(conn)

    # 🔔 Alerta de deleção — canal nunca some calado (lição: conector Cloud apagado
    # levou o token junto e ninguém soube). Defensivo: nunca bloqueia o delete.
    try:
        db.add(
            TaNotification(
                tenant_id=agent.tenant_id,
                agent_id=agent.id,
                category="connector_deleted",
                queue="config",
                title=f"Canal removido: {kind} ({phone})",
                body=f"O conector {kind} do agente '{agent.nome}' (tel {phone}) foi removido. Se foi sem querer, reconecte em Canais.",
                payload_json={"connector_id": connector_id, "kind": kind, "phone": phone, "agent_id": agent.id},
            )
        )
    except Exception:
        logger.exception("falha ao criar notificação de deleção de conector")

    await db.commit()
    logger.warning("CONNECTOR DELETADO id=%s kind=%s agent=%s phone=%s", connector_id, kind, agent.id, phone)
