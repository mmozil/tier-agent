"""Cliente Agent → ERP (Tier Empresas) — cria oportunidade no CRM a partir de uma conversa.

Reusa o shared secret ``TIER_ERP_INTEGRATION_SECRET`` (a MESMA federação que
provisiona o tenant + embute o inbox no ERP). É uma chamada server-to-server: o
token SSO que o inbox embutido carrega é um JWT do PRÓPRIO Agent e não vale no
ERP, então quem fala com o ERP é o backend do Agent, não o browser.

Usado por:
  - Fase 1: botão "Enviar para CRM" (``routes/conversations.py``)
  - Fase 2: auto-qualificação de lead (``services/lead_capture.py``, dormente por flag)

A idempotência mora no ERP (dedup por ``conversa_externa_id``). Aqui só propagamos
erros como ``ErpCrmError`` pro caller decidir (toast/log) — nunca derruba o fluxo
do agente.
"""

from __future__ import annotations

import logging

import httpx

from core.config import get_settings

logger = logging.getLogger(__name__)


class ErpCrmError(Exception):
    """Falha ao falar com o CRM do ERP (config ausente, 4xx/5xx, timeout)."""


def integracao_ativa() -> bool:
    """True se o shared secret da federação ERP está setado."""
    return bool((get_settings().tier_erp_integration_secret or "").strip())


async def extrair_campos_da_conversa(
    *,
    agent_tenant_id: int,
    conversa_externa_id: str | int,
    texto: str,
    pergunta_anterior: str | None = None,
) -> dict:
    """Manda a mensagem do cliente pro ERP preencher os campos que ela responde.

    Quem sabe QUAIS campos existem é o ERP, não o agente: eles são criados por
    cada cliente na tela de Campos do CRM. Se o agente precisasse conhecê-los,
    toda conta nova exigiria editar o prompt do agente — setup manual por
    usuário, que não escala. Aqui vai só o texto cru.

    `pergunta_anterior` é o que o agente acabou de dizer, e é o que dá CONTEXTO:
    sabendo qual campo foi perguntado, "meu filho tem 8 anos" deixa de ser um
    número solto e vira a resposta de qual ano ele vai cursar. Sem ela o ERP
    ainda funciona, só fica mais conservador.

    Não há custo de modelo: o ERP casa o texto contra a lista de opções do campo
    (literal, sem LLM). Por isso pode rodar em toda mensagem recebida.

    Devolve ``{ok, oportunidade_id, gravados, estagio_id, moveu_para}``. ``ok``
    False é o caso comum e esperado (mensagem não respondeu campo nenhum, ou a
    conversa ainda não virou card) — não é erro.
    """
    settings = get_settings()
    secret = (settings.tier_erp_integration_secret or "").strip()
    if not secret:
        raise ErpCrmError("Integração ERP não configurada (TIER_ERP_INTEGRATION_SECRET).")

    base = (settings.tier_erp_api_url or "https://api.tier.finance").rstrip("/")
    url = f"{base}/api/tier-empresas/vendas/crm/oportunidades/from-conversa/extrair"
    try:
        async with httpx.AsyncClient(timeout=15.0) as cli:
            r = await cli.post(
                url,
                json={
                    "agent_tenant_id": agent_tenant_id,
                    "conversa_externa_id": str(conversa_externa_id),
                    "texto": (texto or "")[:2000],
                    "pergunta_anterior": (pergunta_anterior or "")[:1000] or None,
                },
                headers={
                    "X-Tier-Integration-Secret": secret,
                    "X-Sync-Source": "tier-agent",
                    "Content-Type": "application/json",
                },
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao extrair campos no CRM: {e}") from e

    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except Exception:  # noqa: BLE001
            detail = (r.text or "")[:200]
        raise ErpCrmError(str(detail or f"ERP retornou {r.status_code}"))

    return r.json()


async def enviar_conversa_para_crm(
    *,
    agent_tenant_id: int,
    conversa_externa_id: str | int,
    contato_nome: str | None = None,
    contato_avatar: str | None = None,
    telefone: str | None = None,
    canal: str | None = None,
    titulo: str | None = None,
    resumo: str | None = None,
    ultima_mensagem: str | None = None,
    estagio_id: int | None = None,
    origem_canal: dict | None = None,
    agente_respondeu: bool | None = None,
) -> dict:
    """POST no ERP → {ok, oportunidade_id, cliente_id, titulo, estagio_id, ja_existia}.

    ``conversa_externa_id`` deve ser estável por conversa (usamos o id da conversa
    do Agent) — é a chave de idempotência: botão + auto-qualificação convergem numa
    única oportunidade.
    """
    settings = get_settings()
    secret = (settings.tier_erp_integration_secret or "").strip()
    if not secret:
        raise ErpCrmError("Integração ERP não configurada (TIER_ERP_INTEGRATION_SECRET).")

    base = (settings.tier_erp_api_url or "https://api.tier.finance").rstrip("/")
    url = f"{base}/api/tier-empresas/vendas/crm/oportunidades/from-conversa"
    payload = {
        "agent_tenant_id": agent_tenant_id,
        "conversa_externa_id": str(conversa_externa_id),
        "contato_nome": contato_nome,
        "contato_avatar": contato_avatar,
        "telefone": telefone,
        "canal": canal,
        "titulo": titulo,
        "resumo": resumo,
        "ultima_mensagem": ultima_mensagem,
        # Etapa escolhida pelo atendente. None = o ERP joga no funil padrão,
        # que é exatamente o comportamento que existia antes do seletor.
        "estagio_id": estagio_id,
        "origem_sistema": "tier-agent",
        # Como a conversa foi aberta (anúncio, link, busca). Ver services/origem_whatsapp.py.
        "origem_canal": origem_canal,
        # True só com a resposta já enviada: é o que tira o card da entrada do funil.
        "agente_respondeu": agente_respondeu,
    }
    headers = {
        "X-Tier-Integration-Secret": secret,
        "X-Sync-Source": "tier-agent",
        "Content-Type": "application/json",
    }

    try:
        async with httpx.AsyncClient(timeout=20.0) as cli:
            r = await cli.post(url, json=payload, headers=headers)
    except httpx.HTTPError as e:  # rede/timeout
        raise ErpCrmError(f"Falha de rede ao chamar o CRM do ERP: {e}") from e

    if r.status_code >= 400:
        detail: str | None = None
        try:
            detail = r.json().get("detail")
        except Exception:  # noqa: BLE001 — corpo não-JSON
            detail = (r.text or "")[:200]
        raise ErpCrmError(str(detail or f"ERP retornou {r.status_code}"))

    return r.json()


async def listar_funis(*, agent_tenant_id: int) -> list[dict]:
    """Funis do CRM do ERP para este tenant, com a primeira etapa de cada um.

    Devolve `[{pipeline_id, nome, padrao, estagio_id, etapa_nome}]`. É o `estagio_id`
    que viaja no envio — o funil sozinho não diz onde o card pousa.
    """
    settings = get_settings()
    secret = (settings.tier_erp_integration_secret or "").strip()
    if not secret:
        raise ErpCrmError("Integração ERP não configurada (TIER_ERP_INTEGRATION_SECRET).")

    base = (settings.tier_erp_api_url or "https://api.tier.finance").rstrip("/")
    url = f"{base}/api/tier-empresas/vendas/crm/funis-para-agent"
    headers = {"X-Tier-Integration-Secret": secret, "X-Sync-Source": "tier-agent"}

    try:
        async with httpx.AsyncClient(timeout=15.0) as cli:
            r = await cli.get(url, params={"agent_tenant_id": agent_tenant_id}, headers=headers)
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao listar funis do CRM: {e}") from e

    if r.status_code >= 400:
        try:
            detail = r.json().get("detail")
        except Exception:  # noqa: BLE001 — corpo não-JSON
            detail = (r.text or "")[:200]
        raise ErpCrmError(str(detail or f"ERP retornou {r.status_code}"))

    return r.json().get("funis") or []


# ── Tarefa do card dentro da conversa (15/10/2026, M7-258) ────────────────────
# Pedido do dono: criar tarefa de dentro do Atendimento, ligada ao card do contato.
# O ERP acha os cards pelo NÚMERO (DDD + 8 últimos) e pelo ponteiro da conversa, e
# recusa card que não seja do contato.


def _base_e_headers() -> tuple[str, dict]:
    settings = get_settings()
    secret = (settings.tier_erp_integration_secret or "").strip()
    if not secret:
        raise ErpCrmError("Integração ERP não configurada (TIER_ERP_INTEGRATION_SECRET).")
    base = (settings.tier_erp_api_url or "https://api.tier.finance").rstrip("/")
    return base, {"X-Tier-Integration-Secret": secret, "X-Sync-Source": "tier-agent"}


async def enviar_ligacao_whatsapp(
    *,
    agent_tenant_id: int,
    external_id: str,
    audio_url: str | None,
    direcao: str,
    numero: str | None,
    atendente_nome: str | None,
    duracao_seg: int | None,
    estado: str = "encerrada",
    em: str | None = None,
) -> dict:
    """Ligação do WhatsApp oficial gravada no painel → página «Ligações QA» do CRM (14/11/2026).
    O ERP é idempotente pelo `external_id`: reenviar não duplica."""
    base, headers = _base_e_headers()
    async with httpx.AsyncClient(timeout=20) as cli:
        r = await cli.post(
            f"{base}/api/tier-empresas/crm/ligacoes/agent-whatsapp",
            json={
                "agent_tenant_id": agent_tenant_id,
                "external_id": external_id,
                "audio_url": audio_url,
                "direcao": direcao,
                "numero": numero,
                "atendente_nome": atendente_nome,
                "duracao_seg": duracao_seg,
                "estado": estado,
                "em": em,
            },
            headers=headers,
        )
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()


def _erro_do_erp(r: httpx.Response) -> ErpCrmError:
    try:
        detail = r.json().get("detail")
    except Exception:  # noqa: BLE001 — corpo não-JSON
        detail = (r.text or "")[:200]
    return ErpCrmError(str(detail or f"ERP retornou {r.status_code}"))


async def tarefas_do_contato(*, agent_tenant_id: int, conversa_externa_id: str, telefone: str | None) -> list[dict]:
    """Cards do contato (abertos primeiro) com as tarefas pendentes de cada um."""
    base, headers = _base_e_headers()
    params = {"agent_tenant_id": agent_tenant_id, "conversa_externa_id": conversa_externa_id}
    if telefone:
        params["telefone"] = telefone
    try:
        async with httpx.AsyncClient(timeout=15.0) as cli:
            r = await cli.get(
                f"{base}/api/tier-empresas/vendas/crm/agent/tarefas-do-contato", params=params, headers=headers
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler os cards do CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json().get("cards") or []


async def criar_tarefa(*, agent_tenant_id: int, corpo: dict) -> dict:
    """Cria a tarefa no card. `corpo` = campos da TarefaDoAgentIn do ERP."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=15.0) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/tarefas",
                json={**corpo, "agent_tenant_id": agent_tenant_id},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao criar a tarefa no CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()


# ── Nome do contato pelo CRM (09/11/2026, M7) ─────────────────────────────────
# A conversa só tinha o apelido do WhatsApp, vazio em quem nunca escreveu primeiro: o link do
# número no card abria o Atendimento mostrando só o número.


async def nomes_dos_contatos(*, agent_tenant_id: int, telefones: list[str], timeout: float = 4.0) -> dict[str, str]:
    """{telefone: nome no CRM} dos números que o CRM conhece. Erro sobe como ErpCrmError."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/nomes-dos-contatos",
                json={"agent_tenant_id": agent_tenant_id, "telefones": telefones[:300]},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler os nomes do CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return {str(k): str(v) for k, v in (r.json().get("nomes") or {}).items() if v}


async def cards_dos_contatos(
    *, agent_tenant_id: int, telefones: list[str], timeout: float = 6.0
) -> tuple[dict[str, int], str | None]:
    """({telefone: id do card no CRM}, modelo do endereço do card com «{id}») — 12/11/2026."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/cards-dos-contatos",
                json={"agent_tenant_id": agent_tenant_id, "telefones": telefones[:200]},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler os cards do CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    dados = r.json() or {}
    cards = {str(k): int(v) for k, v in (dados.get("cards") or {}).items() if v}
    return cards, dados.get("url_do_card")


async def cards_da_busca(
    *, agent_tenant_id: int, termo: str, oportunidade_ids: list[int], timeout: float = 3.0
) -> list[int]:
    """Dos cards das conversas, os que casam com a busca: número, título, contato ou telefone (11/12/2026)."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/cards-da-busca",
                json={
                    "agent_tenant_id": agent_tenant_id,
                    "termo": termo[:120],
                    "oportunidade_ids": oportunidade_ids[:6000],
                },
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao procurar os cards no CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return [int(i) for i in (r.json().get("ids") or [])]


async def fotos_da_equipe(*, agent_tenant_id: int, nomes: list[str], timeout: float = 4.0) -> dict[str, str]:
    """{nome: url da foto} das pessoas da equipe que têm foto no CRM (09/11/2026, M7)."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/fotos-da-equipe",
                json={"agent_tenant_id": agent_tenant_id, "nomes": nomes[:300]},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler as fotos do CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return {str(k): str(v) for k, v in (r.json().get("fotos") or {}).items() if v}


# ── Mensagens automáticas no histórico do card (12/11/2026, CCDA) ──────────────
# Disparo, modelo e callback pelo WhatsApp oficial: o envio e o que a Meta disse depois (entregue,
# lida, não entregue) viram linhas na trilha do card da família. Ver services/crm_historico_whatsapp.py.


async def enviar_historico_whatsapp(*, agent_tenant_id: int, eventos: list[dict], timeout: float = 20.0) -> dict:
    """Leva os eventos ao ERP. `{"nao_vinculado": True}` quando o tenant não tem conta no ERP (404):
    não há card para escrever, e quem chama marca como levado para não tentar para sempre."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/whatsapp-historico",
                json={"agent_tenant_id": agent_tenant_id, "eventos": eventos},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao gravar o histórico no CRM: {e}") from e
    if r.status_code == 404:
        # 🚨 Dois 404 diferentes: o ERP sem esta rota (deploy fora de ordem — «Not Found») tem de
        # tentar de novo; só o «tenant não vinculado» é definitivo.
        try:
            detalhe = str(r.json().get("detail") or "")
        except Exception:  # noqa: BLE001
            detalhe = ""
        if "vinculado" in detalhe.lower():
            return {"nao_vinculado": True}
        raise ErpCrmError(f"ERP sem a rota do histórico (404 {detalhe or 'Not Found'})")
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()


# ── 1ª resposta humana ao lead (30/11/2026, M7, regra 18.3) ─────────────────────────
# Por conversa com card: a hora da 1ª mensagem do contato e a da 1ª mensagem de uma pessoa da equipe.
# Só ids e horas — nunca texto nem telefone. Ver services/crm_primeira_resposta.py.


async def criacao_dos_cards(*, agent_tenant_id: int, oportunidade_ids: list[int], timeout: float = 20.0) -> dict:
    """`{"criados": {"<id do card>": "<criação, UTC ISO>"}}` — a janela do card na 1ª resposta (30/11/2026). Card
    apagado ou de outra conta fica de fora. `{"nao_vinculado": True}` no 404 de tenant sem conta; o 404 de rota
    ausente (CRM ainda sem ela) sobe como erro para a rodada tentar de novo."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/cards-criados",
                json={"agent_tenant_id": agent_tenant_id, "oportunidade_ids": oportunidade_ids},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler a criação dos cards no CRM: {e}") from e
    if r.status_code == 404:
        try:
            detalhe = str(r.json().get("detail") or "")
        except Exception:  # noqa: BLE001
            detalhe = ""
        if "vinculado" in detalhe.lower():
            return {"nao_vinculado": True}
        raise ErpCrmError(f"CRM sem a rota da criação dos cards (404 {detalhe or 'Not Found'})")
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()


async def enviar_primeira_resposta(*, agent_tenant_id: int, itens: list[dict], timeout: float = 20.0) -> dict:
    """Leva os pares ao CRM (upsert do lado de lá: nunca apaga, a resposta só troca por uma mais cedo).
    `{"nao_vinculado": True}` quando o tenant não tem conta no CRM — mesmo tratamento do histórico."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=timeout) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/vendas/crm/agent/primeira-resposta",
                json={"agent_tenant_id": agent_tenant_id, "itens": itens},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao gravar a 1ª resposta no CRM: {e}") from e
    if r.status_code == 404:
        # «Not Found» = o CRM ainda sem a rota (deploy fora de ordem): tenta de novo. Só o «não vinculado» é final.
        try:
            detalhe = str(r.json().get("detail") or "")
        except Exception:  # noqa: BLE001
            detalhe = ""
        if "vinculado" in detalhe.lower():
            return {"nao_vinculado": True}
        raise ErpCrmError(f"CRM sem a rota da 1ª resposta (404 {detalhe or 'Not Found'})")
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()


# ── Troca de conta (12/11/2026) ────────────────────────────────────────────────────
# A pessoa que entra no Agent pode estar em várias contas (o Rodrigo: a dele, o CCDA e a M7). Quem
# sabe quais e com que papel é o CRM; o Agent pergunta e o CRM gera a entrada da conta escolhida com
# as travas do «abrir o Atendimento» (rotas `/tier-empresas/atendimento/agent/*`).


async def contas_da_pessoa(*, agent_tenant_id: int, owner_id: str | None, email: str | None) -> list[dict]:
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=15.0) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/atendimento/agent/contas-da-pessoa",
                json={"agent_tenant_id": agent_tenant_id, "owner_id": owner_id, "email": email},
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao ler as contas no CRM: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json().get("contas") or []


async def trocar_conta(*, agent_tenant_id: int, owner_id: str | None, email: str | None, destino: int) -> dict:
    """{tenant_id, token, member_id, role} da conta de destino, emitido pelo SSO de sempre."""
    base, headers = _base_e_headers()
    try:
        async with httpx.AsyncClient(timeout=40.0) as cli:
            r = await cli.post(
                f"{base}/api/tier-empresas/atendimento/agent/trocar-conta",
                json={
                    "agent_tenant_id": agent_tenant_id,
                    "owner_id": owner_id,
                    "email": email,
                    "destino_agent_tenant_id": destino,
                },
                headers=headers,
            )
    except httpx.HTTPError as e:
        raise ErpCrmError(f"Falha de rede ao trocar de conta: {e}") from e
    if r.status_code >= 400:
        raise _erro_do_erp(r)
    return r.json()
