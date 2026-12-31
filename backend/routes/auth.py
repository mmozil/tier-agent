"""Auth — signup + login + Google OAuth. MVP: 1 user por tenant (email = login)."""

import logging

import httpx
from fastapi import APIRouter, Cookie, Depends, File, HTTPException, Request, Response, UploadFile
from google.auth.transport import requests as google_requests
from jose import JWTError, jwt
from google.oauth2 import id_token as google_id_token
from passlib.context import CryptContext
from pydantic import BaseModel, EmailStr
from sqlalchemy import select, text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import create_token
from core.config import get_settings
from core.db import get_db
from models import TaMember, TaTenant
from services.storage_service import storage

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/auth", tags=["auth"])

pwd_ctx = CryptContext(schemes=["bcrypt"], deprecated="auto")
settings = get_settings()


class SignupIn(BaseModel):
    nome_pessoa: str  # nome do user
    nome: str  # nome da empresa
    email: EmailStr
    password: str
    cnpj: str | None = None


class LoginIn(BaseModel):
    email: EmailStr
    password: str


class AuthOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    tenant_id: int
    email: str
    is_admin: bool
    role: str = "owner"
    member_id: int | None = None
    member_name: str | None = None


async def _find_tenant(db: AsyncSession, email: str) -> TaTenant | None:
    result = await db.execute(select(TaTenant).where(TaTenant.email == email))
    return result.scalar_one_or_none()


async def _find_member(db: AsyncSession, email: str) -> TaMember | None:
    result = await db.execute(select(TaMember).where(TaMember.email == email))
    return result.scalar_one_or_none()


async def _conta_do_login(db: AsyncSession, email: str) -> TaTenant | TaMember | None:
    """A conta que entra com este e-mail na tela de login — a mesma ordem de `/auth/login`: dono
    primeiro, depois membro ATIVO. É a senha DELA que se troca (18/11/2026)."""
    tenant = await _find_tenant(db, email)
    if tenant:
        return tenant
    member = await _find_member(db, email)
    return member if member is not None and member.status == "active" else None


def _set_cookie(response: Response, token: str) -> None:
    """Cookie de sessão do Agent — host-only (ta_session), NUNCA o tier_session do ERP."""
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.jwt_ttl_hours * 3600,
        httponly=True,
        secure=settings.is_production,
        samesite="lax",
        domain=settings.session_cookie_domain or None,
        path="/",
    )


def _expulsar_cookie_legado(response: Response, tier_session: str | None) -> None:
    """Migração do incidente 17/08: se o tier_session (cookie do ERP em
    .tier.finance) contém um token NOSSO (assinado pelo Agent), é o squat antigo
    que quebrava a sessão do ERP — expira. Token do ERP (assinatura alheia) fica."""
    if not tier_session:
        return
    try:
        jwt.decode(tier_session, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
    except JWTError:
        return  # não é nosso — provavelmente sessão legítima do ERP
    response.delete_cookie(key="tier_session", domain=".tier.finance", path="/")


@router.post("/signup", response_model=AuthOut, status_code=201)
async def signup(
    payload: SignupIn,
    response: Response,
    db: AsyncSession = Depends(get_db),
    tier_session: str | None = Cookie(default=None),
):
    existing = await _find_tenant(db, payload.email)
    if existing:
        raise HTTPException(400, "E-mail já cadastrado")

    if len(payload.password) < 8:
        raise HTTPException(400, "Senha precisa de pelo menos 8 caracteres")

    tenant = TaTenant(
        nome=payload.nome,
        nome_pessoa=payload.nome_pessoa,
        email=payload.email,
        cnpj=payload.cnpj,
        password_hash=pwd_ctx.hash(payload.password),
        sku="trial",
        status="active",
    )
    db.add(tenant)
    await db.commit()
    await db.refresh(tenant)

    token = create_token(
        subject=str(tenant.id),
        extra_claims={"email": tenant.email, "tenant_id": tenant.id, "is_admin": tenant.is_admin},
    )
    _set_cookie(response, token)
    _expulsar_cookie_legado(response, tier_session)
    return AuthOut(
        access_token=token, tenant_id=tenant.id, email=tenant.email, is_admin=tenant.is_admin
    )


def _em_espera(trava: tuple[str, int]) -> HTTPException:
    from services import login_tentativas

    motivo, segundos = trava
    return HTTPException(429, login_tentativas.mensagem(motivo, segundos), headers={"Retry-After": str(segundos)})


async def _senha_errada(ip: str, email: str) -> HTTPException:
    """Conta o erro e devolve o que responder: 401, ou 429 se este erro travou."""
    from services import login_tentativas

    trava = await login_tentativas.registrar_erro(ip, email)
    return _em_espera(trava) if trava else HTTPException(401, "Credenciais inválidas")


@router.post("/login", response_model=AuthOut)
async def login(
    payload: LoginIn,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_db),
    tier_session: str | None = Cookie(default=None),
):
    # Trava de senha errada (31/12/2026), antes de conferir a senha: services/login_tentativas.py
    from services import login_tentativas

    ip = login_tentativas.ip_do_pedido(request)
    trava = await login_tentativas.espera(ip, payload.email)
    if trava:
        raise _em_espera(trava)

    # 1) dono (TaTenant)
    tenant = await _find_tenant(db, payload.email)
    if tenant:
        if not tenant.password_hash or not pwd_ctx.verify(payload.password, tenant.password_hash):
            raise await _senha_errada(ip, payload.email)
        await login_tentativas.registrar_acerto(ip, payload.email)
        token = create_token(
            subject=str(tenant.id),
            extra_claims={
                "email": tenant.email, "tenant_id": tenant.id,
                "is_admin": tenant.is_admin, "role": "owner",
            },
        )
        _set_cookie(response, token)
        _expulsar_cookie_legado(response, tier_session)
        return AuthOut(
            access_token=token, tenant_id=tenant.id, email=tenant.email,
            is_admin=tenant.is_admin, role="owner",
        )

    # 2) atendente (TaMember) — login multi-usuário
    member = await _find_member(db, payload.email)
    if (
        not member
        or member.status != "active"
        or not member.password_hash
        or not pwd_ctx.verify(payload.password, member.password_hash)
    ):
        raise await _senha_errada(ip, payload.email)
    await login_tentativas.registrar_acerto(ip, payload.email)
    return _entrar_como_membro(response, member, tier_session)


def _entrar_como_membro(response: Response, member: TaMember, tier_session: str | None) -> AuthOut:
    """Sessão de membro (atendente/admin) — a mesma para senha e para Google."""
    token = create_token(
        subject=str(member.tenant_id),
        extra_claims={
            "email": member.email, "tenant_id": member.tenant_id, "is_admin": False,
            "member_id": member.id, "member_name": member.nome, "role": member.role,
        },
    )
    _set_cookie(response, token)
    _expulsar_cookie_legado(response, tier_session)
    return AuthOut(
        access_token=token, tenant_id=member.tenant_id, email=member.email,
        is_admin=False, role=member.role, member_id=member.id, member_name=member.nome,
    )


class GoogleLoginIn(BaseModel):
    credential: str | None = None  # ID token (GIS widget legacy)
    access_token: str | None = None  # OAuth2 access token (useGoogleLogin popup)


@router.post("/google", response_model=AuthOut)
async def google_login(
    payload: GoogleLoginIn,
    response: Response,
    db: AsyncSession = Depends(get_db),
    tier_session: str | None = Cookie(default=None),
):
    """Login via Google OAuth — aceita credential (ID token GIS) OU access_token (popup)."""
    if not settings.google_client_id:
        raise HTTPException(500, "Google OAuth não configurado")

    email: str | None = None
    nome_pessoa: str | None = None

    if payload.access_token:
        async with httpx.AsyncClient(timeout=10) as client:
            r = await client.get(
                "https://www.googleapis.com/oauth2/v3/userinfo",
                headers={"Authorization": f"Bearer {payload.access_token}"},
            )
            if r.status_code != 200:
                logger.warning("Google userinfo falhou: %s %s", r.status_code, r.text[:200])
                raise HTTPException(401, "Token Google inválido")
            info = r.json()
            if not info.get("email_verified"):
                raise HTTPException(401, "Email não verificado pelo Google")
            email = info.get("email")
            nome_pessoa = info.get("name") or (email.split("@")[0] if email else None)
    elif payload.credential:
        try:
            idinfo = google_id_token.verify_oauth2_token(
                payload.credential,
                google_requests.Request(),
                settings.google_client_id,
                clock_skew_in_seconds=10,
            )
        except ValueError as e:
            logger.warning("Google ID token inválido: %s", e)
            raise HTTPException(401, "Token Google inválido")
        if not idinfo.get("email_verified"):
            raise HTTPException(401, "Email não verificado pelo Google")
        email = idinfo.get("email")
        nome_pessoa = idinfo.get("name") or (email.split("@")[0] if email else None)
    else:
        raise HTTPException(400, "Informe access_token ou credential")

    if not email:
        raise HTTPException(401, "Email não retornado pelo Google")

    tenant = await _find_tenant(db, email)
    if not tenant:
        # 09/12/2026 — o e-mail pode ser de um MEMBRO (ex.: o dono entrando pelo Google com
        # marcelo@tier.finance, que é membro da Out Group e troca de conta pelo seletor).
        # Antes o Google criava uma conta trial nova com esse e-mail, e dali em diante o
        # login por senha também caía nela (dono vem antes de membro): a pessoa sumia da
        # própria equipe sem erro nenhum. O Google já provou o e-mail, então membro ativo
        # entra como membro; membro desligado ou só convidado NÃO ganha conta nova.
        member = await _find_member(db, email.strip().lower())
        if member is not None:
            if member.status != "active":
                raise HTTPException(
                    403,
                    "Seu acesso a esta conta está desligado ou ainda não foi ativado. "
                    "O que fazer: peça ao administrador da conta para reativar você.",
                )
            return _entrar_como_membro(response, member, tier_session)
        # Auto-cria tenant no primeiro login Google
        tenant = TaTenant(
            nome=nome_pessoa,  # usa nome pessoa como label de tenant por padrão
            nome_pessoa=nome_pessoa,
            email=email,
            sku="trial",
            status="active",
        )
        db.add(tenant)
        await db.commit()
        await db.refresh(tenant)
        logger.info("Tenant criado via Google login: %s id=%s", email, tenant.id)

    token = create_token(
        subject=str(tenant.id),
        extra_claims={"email": tenant.email, "tenant_id": tenant.id, "is_admin": tenant.is_admin},
    )
    _set_cookie(response, token)
    _expulsar_cookie_legado(response, tier_session)
    return AuthOut(
        access_token=token, tenant_id=tenant.id, email=tenant.email, is_admin=tenant.is_admin
    )


@router.post("/logout")
async def logout(response: Response, tier_session: str | None = Cookie(default=None)):
    response.delete_cookie(
        key=settings.session_cookie_name,
        domain=settings.session_cookie_domain or None,
        path="/",
    )
    _expulsar_cookie_legado(response, tier_session)
    return {"status": "logged_out"}


@router.get("/me")
async def me(db: AsyncSession = Depends(get_db), user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user)):
    tenant = await db.get(TaTenant, user.tenant_id) if user.tenant_id else None
    # 12/11/2026: sessão de MEMBRO (entrou pelo CRM ou trocou de conta) — o menu mostrava o nome
    # e a foto do DONO da conta («entrou no e-mail do Augusto»). A pessoa vem do membro.
    membro = None
    if user.member_id:
        m = await db.get(TaMember, int(user.member_id))
        if m is not None and m.tenant_id == user.tenant_id:
            membro = {"id": m.id, "nome": m.nome, "email": m.email, "cargo": m.cargo, "role": m.role}
    # 18/11/2026 — a conta do LOGIN deste e-mail tem senha? A tela de troca pede a atual só se tiver.
    conta = await _conta_do_login(db, user.email) if user.email else None
    return {
        "user_id": user.user_id,
        "email": user.email,
        "tenant_id": user.tenant_id,
        "is_admin": user.is_admin,
        "tem_senha": bool(conta is not None and conta.password_hash),
        # Quem é a pessoa nesta sessão (21/10/2026): a tela de números esconde de
        # quem não é dono/admin o que o servidor já recusa (criar, desconectar, apagar).
        "role": user.role,
        "member_id": user.member_id,
        "member": membro,
        "tenant": {
            "id": tenant.id,
            "nome": tenant.nome,
            "nome_pessoa": tenant.nome_pessoa,
            "avatar_url": tenant.avatar_url,
            "sku": tenant.sku,
            "status": tenant.status,
        } if tenant else None,
    }


class UpdateMeIn(BaseModel):
    nome_pessoa: str | None = None
    nome: str | None = None


@router.patch("/me")
async def update_me(
    payload: UpdateMeIn,
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    if not user.tenant_id:
        raise HTTPException(404, "Tenant não encontrado")
    tenant = await db.get(TaTenant, user.tenant_id)
    if not tenant:
        raise HTTPException(404, "Tenant não encontrado")
    if user.member_id:
        # 12/11/2026: antes o «Meu perfil» de um membro reescrevia o nome do DONO da conta.
        m = await db.get(TaMember, int(user.member_id))
        if payload.nome_pessoa is not None and m is not None and m.tenant_id == user.tenant_id:
            novo = payload.nome_pessoa.strip()
            if novo:
                m.nome = novo[:120]
        if payload.nome is not None and (user.role or "") not in ("owner", "admin"):
            raise HTTPException(403, "Só o dono ou um administrador muda o nome da empresa.")
    elif payload.nome_pessoa is not None:
        tenant.nome_pessoa = payload.nome_pessoa.strip() or None
    if payload.nome is not None:
        nome_limpo = payload.nome.strip()
        if not nome_limpo:
            raise HTTPException(400, "Nome da empresa é obrigatório")
        tenant.nome = nome_limpo
    await db.commit()
    await db.refresh(tenant)
    return {
        "id": tenant.id,
        "nome": tenant.nome,
        "nome_pessoa": tenant.nome_pessoa,
        "avatar_url": tenant.avatar_url,
        "email": tenant.email,
        "sku": tenant.sku,
        "status": tenant.status,
    }


@router.post("/me/avatar")
async def upload_avatar(
    file: UploadFile = File(...),
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    """Upload da foto de perfil → R2 → salva avatar_url no tenant."""
    if user.member_id:
        raise HTTPException(403, "A foto do perfil é a do dono da conta.")
    if not user.tenant_id:
        raise HTTPException(404, "Tenant não encontrado")
    tenant = await db.get(TaTenant, user.tenant_id)
    if not tenant:
        raise HTTPException(404, "Tenant não encontrado")
    content = await file.read()
    if not content:
        raise HTTPException(400, "Arquivo vazio")
    if len(content) > 5 * 1024 * 1024:
        raise HTTPException(413, "Imagem maior que 5MB")
    ctype = (file.content_type or "").lower()
    if not ctype.startswith("image/"):
        raise HTTPException(400, "Envie uma imagem (PNG, JPG, WEBP)")
    up = storage.upload(content, folder="avatars", filename=file.filename, content_type=ctype)
    tenant.avatar_url = up["url"]
    await db.commit()
    return {"avatar_url": tenant.avatar_url}


@router.delete("/me/avatar")
async def delete_avatar(
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    if user.member_id:
        raise HTTPException(403, "A foto do perfil é a do dono da conta.")
    if not user.tenant_id:
        raise HTTPException(404, "Tenant não encontrado")
    tenant = await db.get(TaTenant, user.tenant_id)
    if not tenant:
        raise HTTPException(404, "Tenant não encontrado")
    tenant.avatar_url = None
    await db.commit()
    return {"avatar_url": None}


@router.get("/me/setup-status")
async def setup_status(
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    """Checklist de onboarding — o que o tenant já configurou pro agente funcionar.

    `ready` = mínimo pra o agente operar (persona + LLM própria). Embedding/RAG é
    automático (default global), então não entra como passo obrigatório."""
    tid = user.tenant_id
    empty = {
        "has_agent": False, "has_persona": False, "has_llm": False, "has_embedding": False,
        "has_knowledge": False, "has_channel": False, "ready": False,
    }
    if not tid:
        return empty

    async def ex(q: str) -> bool:
        try:
            return bool((await db.execute(sql_text(q), {"t": tid})).scalar())
        except Exception:
            return False

    has_agent = await ex("SELECT EXISTS(SELECT 1 FROM ta_agent WHERE tenant_id = :t)")
    has_persona = await ex(
        "SELECT EXISTS(SELECT 1 FROM ta_agent WHERE tenant_id = :t AND persona IS NOT NULL AND btrim(persona) <> '')"
    )
    has_llm = await ex(
        "SELECT EXISTS(SELECT 1 FROM ta_llm_provider WHERE tenant_id = :t AND active = true)"
    )
    has_embedding = await ex(
        "SELECT EXISTS(SELECT 1 FROM ta_embedding_provider WHERE tenant_id = :t AND active = true)"
    )
    has_knowledge = await ex(
        "SELECT EXISTS(SELECT 1 FROM ta_knowledge k JOIN ta_agent a ON a.id = k.agent_id WHERE a.tenant_id = :t)"
    )
    has_channel = await ex(
        "SELECT EXISTS(SELECT 1 FROM ta_connector c JOIN ta_agent a ON a.id = c.agent_id "
        "WHERE a.tenant_id = :t AND c.enabled = true)"
    )
    return {
        "has_agent": has_agent,
        "has_persona": has_persona,
        "has_llm": has_llm,
        "has_embedding": has_embedding,
        "has_knowledge": has_knowledge,
        "has_channel": has_channel,
        "ready": has_llm and has_persona,
    }


# ── Troca de conta (12/11/2026, pedido do dono) ────────────────────────────────────
# «No Agent também tem que ter o multicontas»: o Rodrigo entra no agent.tier.finance com a conta dele
# e não tinha como ir ao CCDA nem à M7, em que ele também está. Quem decide as contas e o papel em
# cada uma é o CRM (`erp_crm_client.contas_da_pessoa` / `trocar_conta`); aqui só se diz QUEM é a
# pessoa (o `erp_owner_id` do membro, ou o e-mail do dono da conta) e se grava o cookie da conta
# escolhida. Dentro do CRM (inbox embutido) a troca é a do próprio CRM: a tela não mostra o seletor.


async def _quem_e_no_crm(db: AsyncSession, user) -> tuple[str | None, str | None]:
    """(owner_id, email) para o CRM reconhecer a pessoa. Membro sem vínculo com o CRM → (None, None)."""
    if user.member_id:
        m = await db.get(TaMember, int(user.member_id))
        return ((m.erp_owner_id or None), None) if m else (None, None)
    t = await db.get(TaTenant, int(user.tenant_id)) if user.tenant_id else None
    return (None, (t.email if t else None))


@router.get("/contas")
async def minhas_contas(
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    """As contas em que a pessoa entra no Agent (vazia se não houver mais de uma ou sem CRM)."""
    from services import erp_crm_client

    if not user.tenant_id or not erp_crm_client.integracao_ativa():
        return {"contas": []}
    owner_id, email = await _quem_e_no_crm(db, user)
    if not owner_id and not email:
        return {"contas": []}
    try:
        contas = await erp_crm_client.contas_da_pessoa(agent_tenant_id=int(user.tenant_id), owner_id=owner_id, email=email)
    except erp_crm_client.ErpCrmError:
        logger.warning("contas da pessoa: CRM não respondeu (tenant %s)", user.tenant_id, exc_info=True)
        return {"contas": []}
    return {"contas": contas}


class TrocarContaIn(BaseModel):
    agent_tenant_id: int


@router.post("/trocar-conta")
async def trocar_conta(
    body: TrocarContaIn,
    response: Response,
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    from core.auth import decode_token
    from services import erp_crm_client

    if not user.tenant_id or not erp_crm_client.integracao_ativa():
        raise HTTPException(400, "Troca de conta indisponível.")
    owner_id, email = await _quem_e_no_crm(db, user)
    if not owner_id and not email:
        raise HTTPException(403, "Sua sessão não está ligada ao CRM. O que fazer: entre pelo CRM.")
    try:
        r = await erp_crm_client.trocar_conta(
            agent_tenant_id=int(user.tenant_id), owner_id=owner_id, email=email, destino=int(body.agent_tenant_id)
        )
    except erp_crm_client.ErpCrmError as e:
        raise HTTPException(403, str(e)) from e
    token = r.get("token") or ""
    # 🚨 Confere o que veio: o token tem de ser DESTE Agent e da conta pedida.
    try:
        claims = decode_token(token)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(502, "O CRM devolveu uma entrada inválida.") from e
    if int(claims.get("tenant_id") or 0) != int(body.agent_tenant_id):
        raise HTTPException(502, "O CRM devolveu a entrada de outra conta.")
    _set_cookie(response, token)
    return {"ok": True, "tenant_id": int(body.agent_tenant_id)}


# ───────────────────────── senha com código no e-mail (18/11/2026) ─────────────────────────
# Ver services/senha.py. Dentro (Meu perfil): senha atual + nova → código → confirma.
# Fora (login, «Esqueceu a senha?»): e-mail → código → nova senha. A senha é a da conta do LOGIN.


class SenhaCodigoIn(BaseModel):
    senha_atual: str | None = None
    nova_senha: str


class SenhaConfirmarIn(BaseModel):
    codigo: str


class EsqueciIn(BaseModel):
    email: EmailStr


class RedefinirIn(BaseModel):
    email: EmailStr
    codigo: str
    nova_senha: str


def _erro_senha(e) -> HTTPException:
    return HTTPException(e.http, str(e))


async def _mandar_codigo(email: str, motivo: str, nova_hash: str | None = None) -> None:
    """Gera o código e manda por e-mail. Se o e-mail não sai, o código é apagado (e a espera de
    60 s também — a pessoa pode tentar de novo na hora) e a rota responde 502."""
    from services import email_transacional, senha

    if not email_transacional.configurado():
        raise HTTPException(503, "Envio de e-mail desligado no servidor — fale com o suporte da Tier.")
    try:
        codigo = await senha.pedir(email, motivo, nova_hash)
    except senha.ErroDeSenha as e:
        raise _erro_senha(e) from e
    assunto, html, texto = senha.email_codigo(codigo, motivo)
    try:
        await email_transacional.enviar(email, assunto, html, texto)
    except email_transacional.ErroDeEmail as e:
        await senha.esquecer(email)
        logger.warning("senha: código não saiu motivo=%s erro=%s", motivo, e)
        raise HTTPException(502, "Não consegui enviar o e-mail agora. Tente de novo em instantes.") from e


async def _avisar_trocada(email: str) -> None:
    """Aviso de que a senha mudou — melhor esforço: a troca já valeu."""
    from services import email_transacional, senha

    assunto, html, texto = senha.email_trocada()
    try:
        await email_transacional.enviar(email, assunto, html, texto)
    except email_transacional.ErroDeEmail:
        logger.warning("senha: aviso de troca não saiu")


@router.post("/me/senha/codigo")
async def senha_pedir_codigo(
    body: SenhaCodigoIn,
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    """Meu perfil › Senha: confere a atual (se a conta tem senha) e manda o código para o e-mail."""
    from services import senha

    conta = await _conta_do_login(db, user.email) if user.email else None
    if conta is None:
        raise HTTPException(404, "Esta sessão não tem uma conta com login por e-mail e senha.")
    try:
        nova = senha.validar_nova(body.nova_senha)
    except senha.ErroDeSenha as e:
        raise _erro_senha(e) from e
    if conta.password_hash:
        if not body.senha_atual or not pwd_ctx.verify(body.senha_atual, conta.password_hash):
            # 422, não 401: o front manda para o login em qualquer 401 numa tela logada (lib/api.ts)
            raise HTTPException(422, "A senha atual não confere.")
        if pwd_ctx.verify(nova, conta.password_hash):
            raise HTTPException(422, "A nova senha é igual à atual.")
    await _mandar_codigo(conta.email, senha.TROCAR, pwd_ctx.hash(nova))
    return {"ok": True, "enviado_para": senha.mascarar(conta.email), "validade_min": senha.VALIDADE_S // 60}


@router.post("/me/senha/confirmar")
async def senha_confirmar(
    body: SenhaConfirmarIn,
    db: AsyncSession = Depends(get_db),
    user=Depends(__import__("core.auth", fromlist=["get_current_user"]).get_current_user),
):
    """Confere o código e grava a senha nova que foi pedida junto com ele."""
    from services import senha

    conta = await _conta_do_login(db, user.email) if user.email else None
    if conta is None:
        raise HTTPException(404, "Esta sessão não tem uma conta com login por e-mail e senha.")
    try:
        dado = await senha.conferir(conta.email, body.codigo, senha.TROCAR)
    except senha.ErroDeSenha as e:
        raise _erro_senha(e) from e
    if not dado.get("nova"):
        raise HTTPException(410, "Pedido sem a senha nova — comece de novo.")
    conta.password_hash = dado["nova"]
    await db.commit()
    logger.info("senha trocada (perfil) conta=%s:%s", type(conta).__name__, conta.id)
    await _avisar_trocada(conta.email)
    return {"ok": True}


@router.post("/senha/esqueci")
async def senha_esqueci(body: EsqueciIn, db: AsyncSession = Depends(get_db)):
    """«Esqueceu a senha?»: manda o código se o e-mail tem conta. A resposta é a MESMA com ou sem
    conta — a tela não pode servir para descobrir quem tem cadastro."""
    from services import email_transacional, senha

    if not email_transacional.configurado():
        raise HTTPException(503, "Envio de e-mail desligado no servidor — fale com o suporte da Tier.")
    conta = await _conta_do_login(db, str(body.email))
    if conta is not None:
        await _mandar_codigo(conta.email, senha.ESQUECI)
    return {"ok": True, "mensagem": "Se este e-mail tiver conta no Tier Agent, o código chega em instantes."}


@router.post("/senha/redefinir")
async def senha_redefinir(body: RedefinirIn, db: AsyncSession = Depends(get_db)):
    """Código do «Esqueceu a senha?» + a senha nova."""
    from services import senha

    try:
        nova = senha.validar_nova(body.nova_senha)
    except senha.ErroDeSenha as e:
        raise _erro_senha(e) from e
    conta = await _conta_do_login(db, str(body.email))
    if conta is None:
        # mesma resposta de código inexistente: não confirma se o e-mail tem conta
        raise HTTPException(410, "Código vencido ou inexistente — peça um novo")
    try:
        await senha.conferir(conta.email, body.codigo, senha.ESQUECI)
    except senha.ErroDeSenha as e:
        raise _erro_senha(e) from e
    conta.password_hash = pwd_ctx.hash(nova)
    await db.commit()
    logger.info("senha redefinida (esqueci) conta=%s:%s", type(conta).__name__, conta.id)
    await _avisar_trocada(conta.email)
    return {"ok": True}
