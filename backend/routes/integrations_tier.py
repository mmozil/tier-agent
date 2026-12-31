"""Integração Tier Empresas (ERP) ↔ Tier Agent — provisiona/linka tenant + SSO.

O ERP chama estes endpoints backend-to-backend, autenticado por shared secret
(`TIER_ERP_INTEGRATION_SECRET`, env nos 2 lados). Fase 3 do inbox federado:
  1. /provision → cria-ou-linka 1 TaTenant por empresa (idempotente por CNPJ/email).
  2. /sso       → emite um JWT de sessão (Bearer) pro tenant linkado, sem 2º login.

🔒 Bearer (NÃO cookie) de propósito: o cookie `tier_session` colide entre ERP e Agent
(mesmo nome, `.tier.finance`, secrets diferentes) — usar Bearer evita sobrescrever a
sessão do ERP. O secret vive só no backend dos 2 lados, nunca no browser.
"""
from __future__ import annotations

import hmac
import json
import logging

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import create_token
from core.config import get_settings
from core.db import get_db
from core.encryption import decrypt
from models import TaAgent, TaConnector, TaMember, TaTenant
from services.connectors import registry
from services.connectors.base import ConnectorConfig

router = APIRouter(prefix="/integrations/tier", tags=["integrations-tier"])
settings = get_settings()
logger = logging.getLogger(__name__)


def _check_secret(secret: str | None) -> None:
    expected = settings.tier_erp_integration_secret or ""
    if not expected:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "Integração ERP não configurada")
    if not secret or not hmac.compare_digest(secret, expected):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Secret inválido")


def _digits(s: str | None) -> str | None:
    if not s:
        return None
    d = "".join(c for c in s if c.isdigit())
    return d or None


# ─── Disparo ativo via WhatsApp Cloud API (oficial) — chamado pelo worker de disparos do ERP ───
async def _resolve_cloud_connector(db: AsyncSession, tenant_id: int, agent_id: int | None = None) -> TaConnector:
    """Acha o conector whatsapp_cloud ATIVO do tenant (via agente). Base do disparo Cloud."""
    q = (
        select(TaConnector)
        .join(TaAgent, TaConnector.agent_id == TaAgent.id)
        .where(
            TaAgent.tenant_id == tenant_id,
            TaConnector.kind == "whatsapp_cloud",
            TaConnector.enabled.is_(True),
        )
    )
    if agent_id:
        q = q.where(TaConnector.agent_id == agent_id)
    conn = (await db.execute(q)).scalars().first()
    if not conn:
        raise HTTPException(status.HTTP_409_CONFLICT, "tenant sem canal WhatsApp Oficial (Cloud) ativo")
    return conn


@router.get("/whatsapp-cloud/templates")
async def cloud_templates(
    tenant_id: int,
    agent_id: int | None = None,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Lista os templates APROVADOS da WABA do tenant (pro disparo ativo via Cloud API)."""
    _check_secret(x_tier_integration_secret)
    conn = await _resolve_cloud_connector(db, tenant_id, agent_id)
    impl = registry.get("whatsapp_cloud")
    cfg = ConnectorConfig(data=json.loads(decrypt(conn.config_json_enc)))
    try:
        templates = await impl.list_templates(cfg)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"falha ao listar templates: {e}")
    return {"templates": templates, "connector_id": conn.id}


class CloudSendTemplateIn(BaseModel):
    tenant_id: int
    to: str
    template_name: str
    lang: str = "pt_BR"
    components: list | None = None
    agent_id: int | None = None


def _detalhe_erro_envio(e: Exception) -> dict:
    """Corpo do 502 do send-template (11/11/2026). A regra mora em `disparo_oficial` — o disparo
    em lote da tela do Agent usa a mesma."""
    from services.disparo_oficial import detalhe_erro_envio

    return detalhe_erro_envio(e)


@router.post("/whatsapp-cloud/send-template")
async def cloud_send_template(
    body: CloudSendTemplateIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Envia 1 template aprovado pra um número (disparo ATIVO via Cloud API oficial).
    O worker de disparos do ERP chama isto por contato.

    11/11/2026 — contrato com o ERP:
    - contato que pediu para parar (descadastro do tenant) → **409**
      `{"detail": {"codigo": "opt_out", "mensagem": …}}`, nada é enviado;
    - Meta recusou → **502** `{"detail": {"codigo": "meta_error", "meta_code", "conta", "mensagem"}}`;
    - sucesso → `{ok, message_id, wa_id, conversation_id, raw}`: o modelo entra na conversa do
      contato (o atendente e a IA veem o que foi enviado) e o wamid nasce `accepted` na tabela de
      status. Falha nessas duas gravações NÃO desfaz o envio: loga e segue.
    """
    from services import disparo_oficial

    _check_secret(x_tier_integration_secret)
    to = (body.to or "").strip()
    if not to or not body.template_name:
        raise HTTPException(422, "to e template_name são obrigatórios")
    if await disparo_oficial.esta_descadastrado(db, body.tenant_id, to):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            {"codigo": "opt_out", "mensagem": "O contato pediu para não receber mensagens"},
        )
    conn = await _resolve_cloud_connector(db, body.tenant_id, body.agent_id)
    impl = registry.get("whatsapp_cloud")
    cfg_dict = json.loads(decrypt(conn.config_json_enc))
    # Envio + 131050 + conversa + status: `disparo_oficial.enviar_modelo`, o mesmo caminho do
    # disparo em lote da tela do Agent (11/11/2026). O contrato desta rota não mudou.
    try:
        return await disparo_oficial.enviar_modelo(
            db,
            tenant_id=body.tenant_id,
            conn=conn,
            cfg=cfg_dict,
            impl=impl,
            to=to,
            template_name=body.template_name,
            lang=body.lang,
            components=body.components,
        )
    except disparo_oficial.ErroDeEnvio as e:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, e.detalhe) from e


class CloudBloqueioIn(BaseModel):
    tenant_id: int
    to: str
    # ponteiro do card (ta_conversation.id): o número sai dele quando é telefone — o mesmo da aba Conversas
    conversa_id: int | None = None
    desbloquear: bool = False
    agent_id: int | None = None
    motivo: str | None = None
    quem: str | None = None


@router.post("/whatsapp-cloud/block")
async def cloud_block(
    body: CloudBloqueioIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Bloqueia (ou desbloqueia) um número no WhatsApp oficial do tenant (22/12/2026, CCDA).

    Contrato com o ERP:
    - sucesso → `{ok, bloqueado, conversation_id}`;
    - não deu → **422** `{"detail": {"codigo", "mensagem", "o_que_fazer", "meta_code"?}}`. O caso comum é
      `fora_da_janela` (a Meta só bloqueia quem escreveu nas últimas 24 h).
    """
    from services import bloqueio_whatsapp as B

    _check_secret(x_tier_integration_secret)
    numero = await B.numero_do_contato(db, body.tenant_id, body.conversa_id, body.to)
    conn = None
    if body.desbloquear:
        # desbloqueio pelo mesmo número oficial que bloqueou (com mais de um oficial no tenant, o `.first()` do
        # `_resolve_cloud_connector` poderia cair em outro)
        reg = await B.bloqueio_do_numero(db, body.tenant_id, numero)
        if reg is not None:
            conn = await B.conector_do_registro(db, body.tenant_id, reg.connector_id)
    if conn is None:
        conn = await _resolve_cloud_connector(db, body.tenant_id, body.agent_id)
    try:
        return await B.bloquear(
            db,
            tenant_id=body.tenant_id,
            conn=conn,
            cfg=json.loads(decrypt(conn.config_json_enc)),
            numero=numero,
            desbloquear=body.desbloquear,
            motivo=body.motivo,
            quem=body.quem,
        )
    except B.Recusa as e:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, e.detalhe()) from e


class CloudBloqueioStatusIn(BaseModel):
    tenant_id: int
    to: str
    conversa_id: int | None = None


@router.post("/whatsapp-cloud/block-status")
async def cloud_block_status(
    body: CloudBloqueioStatusIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Este número está bloqueado no WhatsApp oficial do tenant? `{bloqueado, quem, em, motivo}`.

    Tenant sem oficial ativo → **409** (o mesmo do bloqueio), e o ERP esconde o botão: sem isso a conta só com
    Baileys via «Bloquear» e todo clique falhava (revisão 22/12)."""
    from services import bloqueio_whatsapp as B

    _check_secret(x_tier_integration_secret)
    await _resolve_cloud_connector(db, body.tenant_id)
    numero = await B.numero_do_contato(db, body.tenant_id, body.conversa_id, body.to)
    b = await B.bloqueio_do_numero(db, body.tenant_id, numero)
    if b is None:
        return {"bloqueado": False}
    return {
        "bloqueado": True,
        "quem": b.quem,
        "motivo": b.motivo,
        "em": b.criado_em.isoformat() if b.criado_em else None,
    }


class CloudStatusIn(BaseModel):
    tenant_id: int
    message_ids: list[str]


@router.post("/whatsapp-cloud/status")
async def cloud_status(
    body: CloudStatusIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Entrega das mensagens do disparo (11/11/2026), pelo wamid devolvido no send-template.
    Até 500 ids por chamada. Resposta: `{"status": {wamid: {status, erro_codigo, erro, em}}}`;
    id desconhecido (ou de número de outro tenant) não aparece."""
    from services import disparo_oficial

    _check_secret(x_tier_integration_secret)
    if len(body.message_ids) > 500:
        raise HTTPException(422, "no máximo 500 message_ids por chamada")
    return {"status": await disparo_oficial.status_dos_envios(db, body.tenant_id, body.message_ids)}


# ─── Conversões do anúncio de WhatsApp (Meta CAPI for Business Messaging) — chamado pelo ERP (APP-731) ───
# Fonte (lida em 31/12/2026): developers.facebook.com/documentation/ads-commerce/conversions-api/business-messaging
# O ERP monta os eventos (etapa do funil + ctwa_clid); aqui só entram o que mora no Agent: o token do número e a
# WABA. O conjunto de dados (dataset) é do CLIENTE: só é criado quando o ERP pede (`criar_dataset`, que ele só
# manda com o envio da conta LIGADO). Nenhum dado pessoal: o evento leva só o ctwa_clid.
_GRAPH_CONVERSOES = "https://graph.facebook.com/v23.0"
_TEMPO_META = 25  # s por ida — o ERP espera 90 (até 3 idas)
_DATASET_POR_WABA: dict[str, str] = {}  # o conjunto de dados de uma WABA não muda: 1 consulta por processo


class CloudConversaoIn(BaseModel):
    tenant_id: int
    agent_id: int | None = None
    events: list[dict]
    criar_dataset: bool = False


def _json_ou_vazio(r) -> dict:
    try:
        corpo = r.json()
    except ValueError:
        return {}
    return corpo if isinstance(corpo, dict) else {}


async def _dataset_da_waba(h, token: str, waba: str, criar: bool) -> tuple[str | None, int | None, dict | None]:
    """(dataset_id, status_http do erro, corpo do erro). GET primeiro; POST (cria ou devolve o que existe) só com
    `criar`."""
    if waba in _DATASET_POR_WABA:
        return _DATASET_POR_WABA[waba], None, None
    r = await h.get(f"{_GRAPH_CONVERSOES}/{waba}/dataset", params={"access_token": token})
    corpo = _json_ou_vazio(r)
    if r.status_code != 200:
        return None, r.status_code, corpo
    ids = [str(d.get("id")) for d in (corpo.get("data") or []) if isinstance(d, dict) and d.get("id")]
    if ids:
        _DATASET_POR_WABA[waba] = ids[0]
        return ids[0], None, None
    if not criar:
        return None, None, None
    r = await h.post(f"{_GRAPH_CONVERSOES}/{waba}/dataset", params={"access_token": token})
    corpo = _json_ou_vazio(r)
    if r.status_code != 200 or not corpo.get("id"):
        return None, r.status_code, corpo
    _DATASET_POR_WABA[waba] = str(corpo["id"])
    return str(corpo["id"]), None, None


async def _cfg_conversao(db: AsyncSession, tenant_id: int, agent_id: int | None) -> tuple[str, str]:
    if not agent_id:
        # com 2+ números oficiais, `first()` sem ordem escolheria um diferente a cada chamada → eventos no
        # conjunto de dados errado. Sem agente informado, só segue se houver exatamente um.
        n = (
            await db.execute(
                select(func.count(TaConnector.id))
                .join(TaAgent, TaConnector.agent_id == TaAgent.id)
                .where(TaAgent.tenant_id == tenant_id, TaConnector.kind == "whatsapp_cloud",
                       TaConnector.enabled.is_(True))
            )
        ).scalar_one()  # fmt: skip
        if n > 1:
            raise HTTPException(status.HTTP_409_CONFLICT, "o tenant tem mais de um número oficial: informe o agente")
    conn = await _resolve_cloud_connector(db, tenant_id, agent_id)
    cfg = json.loads(decrypt(conn.config_json_enc))
    token, waba = cfg.get("token"), str(cfg.get("waba_id") or "")
    if not token or not waba.isdigit():
        raise HTTPException(status.HTTP_409_CONFLICT, "canal WhatsApp Oficial sem token ou sem waba_id")
    return token, waba


@router.get("/whatsapp-cloud/conversion-dataset")
async def cloud_conversion_dataset(
    tenant_id: int,
    agent_id: int | None = None,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Só consulta: a WABA do tenant já tem conjunto de dados para conversões? (não cria nada)."""
    import httpx

    _check_secret(x_tier_integration_secret)
    token, waba = await _cfg_conversao(db, tenant_id, agent_id)
    async with httpx.AsyncClient(timeout=_TEMPO_META) as h:
        dataset, st, corpo = await _dataset_da_waba(h, token, waba, criar=False)
    erro = (corpo or {}).get("error") if isinstance(corpo, dict) else None
    return {"waba_id": waba, "dataset_id": dataset, "erro": (erro or {}).get("message") if st else None}


@router.post("/whatsapp-cloud/conversion-events")
async def cloud_conversion_events(
    body: CloudConversaoIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Repassa os eventos à Meta pelo conjunto de dados da WABA do tenant. Devolve SEMPRE o envelope
    `{status_http, corpo, dataset_id}` com a resposta crua da Meta: quem decide repetir/recusar é o ERP."""
    import httpx

    _check_secret(x_tier_integration_secret)
    if not body.events or len(body.events) > 1000:
        raise HTTPException(422, "entre 1 e 1000 eventos por chamada")
    token, waba = await _cfg_conversao(db, body.tenant_id, body.agent_id)
    eventos = []
    for ev in body.events:
        if not isinstance(ev, dict):
            raise HTTPException(422, "evento inválido")
        ud = dict(ev.get("user_data") or {})
        ud["whatsapp_business_account_id"] = waba  # a WABA é a do número do tenant, nunca a que veio de fora
        eventos.append({**ev, "user_data": ud, "action_source": "business_messaging", "messaging_channel": "whatsapp"})
    async with httpx.AsyncClient(timeout=_TEMPO_META) as h:
        try:
            dataset, st, corpo = await _dataset_da_waba(h, token, waba, criar=body.criar_dataset)
        except httpx.HTTPError:
            return {"status_http": None, "corpo": None, "dataset_id": None}  # nenhum evento saiu
        if not dataset:
            if st:
                return {"status_http": st, "corpo": corpo, "dataset_id": None, "etapa": "dataset"}
            raise HTTPException(status.HTTP_409_CONFLICT, "a WABA ainda não tem conjunto de dados de conversões")
        try:
            r = await h.post(
                f"{_GRAPH_CONVERSOES}/{dataset}/events",
                data={"data": json.dumps(eventos), "access_token": token},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            return {"status_http": None, "corpo": None, "dataset_id": dataset}  # não saiu: o ERP repete
        except httpx.HTTPError:
            # saiu e não voltou: a Meta pode ter gravado e NÃO deduplica neste canal → o ERP não repete
            return {"status_http": None, "corpo": None, "dataset_id": dataset, "incerto": True}
    resposta = _json_ou_vazio(r) or None
    logger.info("[conversoes-wa] tenant=%s eventos=%s http=%s", body.tenant_id, len(eventos), r.status_code)
    return {"status_http": r.status_code, "corpo": resposta, "dataset_id": dataset}


class ProvisionIn(BaseModel):
    nome: str
    email: str
    cnpj: str | None = None


class ProvisionOut(BaseModel):
    tenant_id: int
    created: bool


@router.post("/provision", response_model=ProvisionOut)
async def provision_tenant(
    payload: ProvisionIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Cria-ou-linka 1 tenant do Agent pra uma empresa do ERP. Idempotente por CNPJ → email."""
    _check_secret(x_tier_integration_secret)
    cnpj = _digits(payload.cnpj)

    tenant: TaTenant | None = None
    if cnpj:
        tenant = (await db.execute(select(TaTenant).where(TaTenant.cnpj == cnpj))).scalar_one_or_none()
    if not tenant:
        tenant = (await db.execute(select(TaTenant).where(TaTenant.email == payload.email))).scalar_one_or_none()
    if tenant:
        return ProvisionOut(tenant_id=tenant.id, created=False)

    tenant = TaTenant(nome=payload.nome, email=payload.email, cnpj=cnpj, sku="trial", status="active")
    db.add(tenant)
    await db.commit()
    await db.refresh(tenant)
    return ProvisionOut(tenant_id=tenant.id, created=True)


class SsoIn(BaseModel):
    tenant_id: int
    email: str | None = None
    # Etapa 3 do caminho A (09/09/2026): a PESSOA por trás da sessão do ERP.
    # Sem `owner_id` o comportamento é o antigo (token de dono) — caller legado.
    owner_id: str | None = None
    nome: str | None = None
    role: str | None = None  # admin | atendente (o ERP deriva do cargo)
    # 14/10/2026 — o NOME do cargo no ERP («Consultor», «Secretaria»), para a tela
    # falar a língua da equipe, e se esse cargo atribui conversas. Só mexe no
    # membro quando o ERP manda o campo (ERP antigo não apaga o que já existe).
    cargo: str | None = None
    pode_atribuir: bool | None = None


class SsoOut(BaseModel):
    access_token: str
    tenant_id: int
    expires_in_hours: int
    member_id: int | None = None
    role: str = "owner"


async def _membro_do_erp(db: AsyncSession, tenant: TaTenant, payload: SsoIn) -> TaMember:
    """Acha (ou cria) o membro que É esta pessoa do ERP. O ERP é a fonte de nome e
    papel: a cada entrada os dois são reaplicados. O e-mail precisa ser único na
    tabela inteira — a mesma pessoa pode estar em dois tenants (Marcos está na
    conta de teste e na escola), então quando o e-mail real já pertence a outro
    membro, este ganha um e-mail sintético; ele nunca faz login por senha mesmo."""
    role = "admin" if (payload.role or "").strip() == "admin" else "atendente"
    nome = (payload.nome or payload.email or "Membro do ERP").strip()[:120]
    row = await db.execute(
        select(TaMember).where(TaMember.tenant_id == tenant.id, TaMember.erp_owner_id == payload.owner_id)
    )
    member = row.scalars().first()
    reatado = False
    email_erp = (payload.email or "").strip().lower()
    if member is None and email_erp:
        # A mesma pessoa, apagada e criada de novo no ERP (owner_id novo, e-mail igual):
        # é o MESMO membro aqui — reatado ao owner novo e reativado, com o histórico
        # dela. Só vale para membro que já veio do ERP; membro nativo (senha) não é tocado.
        row = await db.execute(
            select(TaMember).where(
                TaMember.tenant_id == tenant.id, TaMember.email == email_erp, TaMember.erp_owner_id.isnot(None)
            )
        )
        member = row.scalars().first()
        if member is not None:
            member.erp_owner_id, reatado = payload.owner_id, True
    if member:
        mudou = reatado
        if member.nome != nome:
            member.nome, mudou = nome, True
        if member.role != role:
            member.role, mudou = role, True
        if member.status != "active":
            member.status, mudou = "active", True
        enviados = payload.model_fields_set
        cargo = (payload.cargo or "").strip()[:80] or None
        if "cargo" in enviados and member.cargo != cargo:
            member.cargo, mudou = cargo, True
        if "pode_atribuir" in enviados and member.pode_atribuir != payload.pode_atribuir:
            member.pode_atribuir, mudou = payload.pode_atribuir, True
        if mudou:
            await db.commit()
        return member
    email = (payload.email or "").strip().lower()
    if email:
        dono_do_email = (await db.execute(select(TaMember).where(TaMember.email == email))).scalars().first()
        if dono_do_email is not None:
            email = ""
    if not email:
        email = f"sso-{tenant.id}-{str(payload.owner_id)[:8]}@erp.tier.finance"
    member = TaMember(
        tenant_id=tenant.id, nome=nome, email=email, password_hash=None, role=role, status="active",
        erp_owner_id=payload.owner_id,
        cargo=(payload.cargo or "").strip()[:80] or None,
        pode_atribuir=payload.pode_atribuir,
    )
    db.add(member)
    await db.commit()
    await db.refresh(member)
    return member


@router.post("/sso", response_model=SsoOut)
async def sso_mint(
    payload: SsoIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Emite um JWT de sessão pro tenant linkado. O ERP embute o inbox com este Bearer.

    Com `owner_id` (Etapa 3): a sessão é da PESSOA — token de membro, com o papel
    que o ERP mandou. Sem: token de dono, como sempre foi.
    """
    _check_secret(x_tier_integration_secret)
    tenant = await db.get(TaTenant, payload.tenant_id)
    if not tenant or tenant.status != "active":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant não encontrado ou inativo")
    from services.registro_atividade import registrar_acao

    if payload.owner_id:
        member = await _membro_do_erp(db, tenant, payload)
        # Registro de atividades: a entrada pelo ERP é servidor-a-servidor (o middleware não
        # vê pessoa nenhuma); é aqui que se sabe QUEM abriu o Atendimento.
        registrar_acao(
            ident={"tenant_id": tenant.id, "member_id": member.id, "nome": member.nome, "email": member.email, "papel": member.role},
            acao="Entrou pelo ERP (Atendimento)",
        )
        token = create_token(
            str(tenant.id),
            {
                "tenant_id": tenant.id, "email": member.email, "role": member.role,
                "member_id": member.id, "member_name": member.nome,
            },
        )
        return SsoOut(
            access_token=token, tenant_id=tenant.id, expires_in_hours=settings.jwt_ttl_hours,
            member_id=member.id, role=member.role,
        )
    registrar_acao(
        ident={"tenant_id": tenant.id, "member_id": None, "nome": None, "email": payload.email or tenant.email, "papel": "owner"},
        acao="Entrou pelo ERP (Atendimento)",
    )
    token = create_token(
        str(tenant.id),
        {"tenant_id": tenant.id, "email": payload.email or tenant.email, "role": "owner"},
    )
    return SsoOut(access_token=token, tenant_id=tenant.id, expires_in_hours=settings.jwt_ttl_hours)


# ─── QA de Ligações (CRM do ERP) — reusa o motor do Agent ─────────────────────
# O tier-finance chama estes 2 endpoints (mesmo shared secret) pra:
#   /transcribe   → faster-whisper self-host (grátis, sem tenant — motor global)
#   /llm-complete → LLM DO TENANT (provider por cliente) rodando 1 prompt → texto
# Assim o QA de Ligações não sobe worker de STT novo nem paga API: reusa o que já roda.


class DesligarMembroIn(BaseModel):
    tenant_id: int
    owner_id: str


@router.post("/members/desligar")
async def desligar_membro(
    payload: DesligarMembroIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """O ERP removeu a pessoa da equipe: aqui ela é desativada e os números dela
    ficam sem dona (o próximo a atender por eles é outra pessoa). A sessão dela
    morre na próxima requisição (checagem de status no auth). O histórico fica."""
    _check_secret(x_tier_integration_secret)
    row = await db.execute(
        select(TaMember).where(TaMember.tenant_id == payload.tenant_id, TaMember.erp_owner_id == payload.owner_id)
    )
    member = row.scalars().first()
    if member is None:
        return {"ok": True, "member_id": None, "numeros_desvinculados": 0}
    member.status = "disabled"
    member.online = False
    conns = (await db.execute(select(TaConnector).where(TaConnector.member_id == member.id))).scalars().all()
    for c in conns:
        c.member_id = None
    await db.commit()
    return {"ok": True, "member_id": member.id, "numeros_desvinculados": len(conns)}


@router.get("/numeros-whatsapp")
async def numeros_whatsapp(
    agent_tenant_id: int,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Os números de WhatsApp (QR) do tenant, para o ERP escolher por qual sai a
    mensagem da automação «enviar WhatsApp» (07/10/2026). Só os conectados por QR:
    a API oficial só fala fora da janela de 24 h por modelo aprovado pela Meta."""
    _check_secret(x_tier_integration_secret)
    from services import numeros as numeros_svc

    nomes = {
        m.id: m.nome
        for m in (await db.execute(select(TaMember).where(TaMember.tenant_id == agent_tenant_id))).scalars().all()
    }
    return [
        {
            "id": n["id"],
            "rotulo": n["rotulo"],
            "modo": n["modo"],
            "dona": nomes.get(n["member_id"]),
            "status": n["status"],
        }
        for n in await numeros_svc.numeros_do_tenant(db, agent_tenant_id)
        if n["kind"] == "whatsapp"
    ]


@router.get("/metricas-atendimento")
async def metricas_atendimento(
    agent_tenant_id: int,
    days: int = 30,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Etapa 4 do caminho A (09/09/2026): as métricas de atendimento (por pessoa e por
    número) para o Dashboard do ERP — definidas UMA vez, aqui, e lidas de lá.

    🔒 O secret prova que é o ERP; `agent_tenant_id` diz de quem, e escopa tudo."""
    _check_secret(x_tier_integration_secret)
    from services import metricas_atendimento as svc

    return await svc.calcular(db, agent_tenant_id, max(1, min(days, 365)))


class TranscribeIn(BaseModel):
    audio_url: str
    language: str = "pt"


class TranscribeOut(BaseModel):
    ok: bool
    text: str
    duration_seconds: float | None = None
    language: str | None = None
    error: str | None = None
    # Trechos com tempo ({inicio, fim, texto}) quando o motor souber informar —
    # hoje o whisper local sabe. Campo opcional de propósito: quem não usa
    # (QA de Ligações) ignora, e nenhum caller antigo quebra.
    segments: list[dict] | None = None


@router.post("/transcribe", response_model=TranscribeOut)
async def transcribe_audio(
    payload: TranscribeIn,
    x_tier_integration_secret: str | None = Header(default=None),
):
    """STT self-host (faster-whisper) pro ERP. Sem tenant — motor global grátis."""
    _check_secret(x_tier_integration_secret)
    from services.voice import whisper_local

    res = await whisper_local.transcribe_url(payload.audio_url, language=payload.language)
    return TranscribeOut(
        ok=bool(res.ok),
        text=res.text or "",
        duration_seconds=getattr(res, "duration_seconds", None),
        language=getattr(res, "language", None),
        error=getattr(res, "error", None),
        segments=getattr(res, "segments", None),
    )


class LlmCompleteIn(BaseModel):
    tenant_id: int
    prompt: str
    system: str | None = None


class LlmCompleteOut(BaseModel):
    text: str
    model_used: str | None = None


@router.post("/llm-complete", response_model=LlmCompleteOut)
async def llm_complete(
    payload: LlmCompleteIn,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Roda 1 prompt no LLM DO TENANT (provider por cliente) → devolve texto.

    Usado pelo QA de Ligações do ERP pra pontuar a transcrição contra o roteiro.
    Sem cache (cada ligação é única). Se o tenant não tem LLM ativa → 502 (o ERP
    faz fallback pro AgentOptimus).
    """
    _check_secret(x_tier_integration_secret)
    tenant = await db.get(TaTenant, payload.tenant_id)
    if not tenant or tenant.status != "active":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Tenant não encontrado ou inativo")
    from services import tier_engine

    try:
        reply = await tier_engine.send_message(
            payload.tenant_id,
            payload.prompt,
            db,
            system_override=payload.system,
            use_cache=False,
        )
    except Exception as e:  # noqa: BLE001 — inclui ProvidersAllDisabled (tenant sem LLM)
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"LLM do tenant falhou: {e}") from e
    return LlmCompleteOut(text=reply.text or "", model_used=getattr(reply, "model_used", None))


# ─── Histórico de conversa para a aba Conversas do card do CRM (ERP lê daqui) ───
@router.get("/conversas/por-telefone")
async def conversa_por_telefone(
    agent_tenant_id: int,
    telefone: str,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """A conversa mais recente com este telefone no tenant (21/10/2026).

    A aba Conversas do card só achava o WhatsApp do card que nasceu pelo «Enviar
    para CRM» (que grava o ponteiro): no CCDA eram 6 de 1.878 cards — o lead do
    Bookly, do site ou do Chatwoot que depois conversa no WhatsApp ficava sem
    histórico. O ERP pergunta pelo telefone do contato e lê o histórico pela rota
    de baixo. Contato que o WhatsApp entrega como `@lid` não tem telefone: não casa.
    """
    _check_secret(x_tier_integration_secret)

    import re

    from sqlalchemy import or_

    from models import TaConversation
    from services import historico_contato as hc

    digitos = re.sub(r"\D", "", telefone or "")
    if len(digitos) < 10:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Telefone inválido")
    agent_ids = (await db.execute(select(TaAgent.id).where(TaAgent.tenant_id == agent_tenant_id))).scalars().all()
    if not agent_ids:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sem conversa com este telefone")
    variantes = hc.variantes_do_numero(digitos)
    casa = or_(
        *[TaConversation.external_id == v for v in variantes],
        *[TaConversation.external_id.like(f"{v}@%") for v in variantes],
    )
    cid = (
        await db.execute(
            select(TaConversation.id)
            .where(
                TaConversation.agent_id.in_(list(agent_ids)),
                TaConversation.connector_kind.in_(hc.KINDS_TELEFONE),
                casa,
            )
            .order_by(TaConversation.last_message_at.desc().nulls_last(), TaConversation.id.desc())
            .limit(1)
        )
    ).scalar()
    if not cid:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sem conversa com este telefone")
    return {"id": int(cid)}


@router.get("/conversas/{conversa_id}/mensagens")
async def conversa_mensagens(
    conversa_id: int,
    agent_tenant_id: int,
    limite: int = 200,
    pessoa_owner_id: str | None = None,
    pessoa_role: str | None = None,
    x_tier_integration_secret: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Histórico do CONTATO desta conversa, para o card do CRM.

    O ERP guarda só o ponteiro de uma conversa; as mensagens vivem aqui e continuam
    chegando depois que o card nasce — por isso ele lê ao vivo em vez de receber
    uma cópia no momento do envio.

    07/10/2026 — o ponteiro é a PORTA, não o limite: a mesma família fala com o
    número da IA e com o celular de cada consultora (modo registro), e cada número
    é uma conversa. Devolve as mensagens de TODAS as conversas do mesmo contato no
    tenant, em ordem, com o número por onde cada uma andou e quem falou do nosso
    lado. As `limite` mais RECENTES — num card, o que importa é onde a conversa está.
    Os campos de antes continuam iguais; os novos só se somam.

    🔒 `agent_tenant_id` não é enfeite: sem conferir que a conversa pertence ao
    tenant que pediu, o shared secret viraria chave-mestra para ler a conversa de
    qualquer cliente pelo id. O secret prova que é o ERP; o tenant prova de quem.
    E a busca pelo contato fica DENTRO do tenant.

    🔒 21/10/2026 — `pessoa_owner_id` + `pessoa_role` (a pessoa do CRM que abriu o
    card, com o papel do SSO): o card passa pela MESMA régua da lista do Atendimento
    (`visao_conversas`). Sem isso o card furava a regra «só admin vê as conversas dos
    outros» — o CCDA pediu que a Nathalia não visse o número da Débora, e o card
    mostrava. ERP antigo (sem os dois) segue vendo tudo, como antes.
    """
    _check_secret(x_tier_integration_secret)

    from datetime import datetime

    from sqlalchemy import or_

    from models import TaConversation, TaMessageLog
    from services import historico_contato as hc
    from services import numeros as numeros_svc
    from services import visao_conversas as visao

    conv = await db.get(TaConversation, conversa_id)
    if not conv:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Conversa não encontrada")

    agentes = {
        a.id: a.nome
        for a in (await db.execute(select(TaAgent).where(TaAgent.tenant_id == agent_tenant_id))).scalars().all()
    }
    if conv.agent_id not in agentes:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Conversa de outro tenant")

    # Todas as conversas do mesmo contato, por qualquer número do tenant.
    chave = hc.chave_do_contato(conv.external_id, conv.connector_kind)
    cond = TaConversation.id == conv.id
    if chave:
        cond = or_(cond, TaConversation.external_id == conv.external_id, TaConversation.external_id.like(f"{chave}%"))
    candidatas = (
        await db.execute(select(TaConversation).where(TaConversation.agent_id.in_(list(agentes)), cond))
    ).scalars().all()
    conversas = [
        c for c in candidatas
        if c.id == conv.id or hc.mesmo_contato(conv.external_id, conv.connector_kind, c.external_id, c.connector_kind)
    ]
    # A pessoa vira membro pelo `erp_owner_id` (o SSO grava assim). Serve à visão e a
    # dizer qual balão ela pode editar (só os que ela mesma mandou).
    membro_id = None
    if pessoa_owner_id:
        membro_id = (
            await db.execute(
                select(TaMember.id).where(
                    TaMember.tenant_id == agent_tenant_id, TaMember.erp_owner_id == str(pessoa_owner_id)
                )
            )
        ).scalars().first()
    # Atendimento fechado (modo incidente, 31/10/2026): só o dono — quem abre o card sem
    # pessoa resolvida — continua vendo; qualquer pessoa da equipe fica sem acesso.
    _tenant = await db.get(TaTenant, agent_tenant_id)
    if _tenant is not None and getattr(_tenant, "atendimento_fechado_em", None) and pessoa_role is not None:
        return {"sem_acesso": True, "conversa": None, "conversas": [], "mensagens": []}
    if pessoa_role is not None and not visao.ve_tudo(pessoa_role):
        # Sem membro, o lado seguro: atendente sem identidade não vê nada.
        meus = await visao.conectores_do_membro(db, agent_tenant_id, membro_id)
        conversas = [
            c for c in conversas
            if visao.pode_ver(
                pessoa_role, membro_id,
                assigned_member_id=c.assigned_member_id, connector_id=c.connector_id, meus_conectores=meus,
            )
        ]
        if not conversas:
            return {"sem_acesso": True, "conversa": None, "conversas": [], "mensagens": []}
    ids = [c.id for c in conversas]
    # Quem abriu (31/10/2026): o card do CRM também lê a conversa inteira.
    from services import acesso_conversa

    await acesso_conversa.registrar(
        db, tenant_id=agent_tenant_id, conversation_ids=ids, member_id=membro_id,
        papel=pessoa_role if pessoa_role is not None else "owner", via="card_crm",
    )

    n = max(1, min(limite, 500))
    msgs = list(
        reversed(
            (
                await db.execute(
                    select(TaMessageLog)
                    .where(TaMessageLog.conversation_id.in_(ids))
                    .order_by(TaMessageLog.created_at.desc(), TaMessageLog.id.desc())
                    .limit(n)
                )
            ).scalars().all()
        )
    )

    # Rótulo do número e nome das pessoas — um decrypt por conector, uma busca de membros.
    numeros = {x["id"]: x for x in await numeros_svc.numeros_do_tenant(db, agent_tenant_id)}
    membro_ids = {m.member_id for m in msgs if m.member_id} | {
        numeros[c.connector_id]["member_id"] for c in conversas
        if c.connector_id in numeros and numeros[c.connector_id].get("member_id")
    }
    nomes = (
        {
            r[0]: r[1]
            for r in (
                await db.execute(select(TaMember.id, TaMember.nome).where(TaMember.id.in_(membro_ids)))
            ).all()
        }
        if membro_ids
        else {}
    )
    por_id = {c.id: c for c in conversas}

    def _numero(c) -> dict:
        return (numeros.get(c.connector_id) or {}) if c.connector_id else {}

    from routes.conversations import motivo_para_nao_editar  # mesma régua da rota de editar

    ultima = max((c.last_message_at for c in conversas if c.last_message_at), default=None)
    return {
        "conversa": {
            "id": conv.id,
            "canal": conv.connector_kind,
            "contato_nome": conv.contact_name or next((c.contact_name for c in conversas if c.contact_name), None),
            "contato_externo": conv.external_id,
            "status": conv.status,
            "total_mensagens": sum(c.msg_count or 0 for c in conversas),
            "ultima_mensagem_em": ultima.isoformat() if ultima else None,
        },
        "conversas": [
            {
                "id": c.id,
                "numero": _numero(c).get("rotulo"),
                "modo": _numero(c).get("modo"),
                "dona": nomes.get(_numero(c).get("member_id")),
                "status": c.status,
                "total_mensagens": c.msg_count,
                "ultima_mensagem_em": c.last_message_at.isoformat() if c.last_message_at else None,
            }
            for c in sorted(conversas, key=lambda c: (c.started_at or datetime.min, c.id))
        ],
        "mensagens": [
            {
                "id": m.id,
                "papel": m.role,
                "texto": m.content,
                "em": m.created_at.isoformat() if m.created_at else None,
                "anexos": m.attachments_json or [],
                "conversa_id": m.conversation_id,
                "numero": _numero(por_id[m.conversation_id]).get("rotulo"),
                "quem": hc.quem_falou(m.role, nomes.get(m.member_id), agentes.get(por_id[m.conversation_id].agent_id)),
                # 21/10/2026 — reação: o card mostra e deixa reagir (só mensagem com chave do WhatsApp)
                "reacoes": m.reacoes_json or None,
                # 09/12/2026 — o oficial também guarda a chave agora (para citar), mas reagir
                # pelo painel ainda é só no QR: sem isto o botão aparecia e dava 422.
                "pode_reagir": bool(m.wa_message_id) and por_id[m.conversation_id].connector_kind == "whatsapp",
                # 21/10/2026 — edição: a régua é a mesma da rota de editar (prazo de
                # 15 min contado agora; a tela esconde o botão quando ele passa).
                "pode_editar": membro_id is not None and motivo_para_nao_editar(m, membro_id) is None,
                "editada": bool(m.editada_em),
            }
            for m in msgs
        ],
    }
