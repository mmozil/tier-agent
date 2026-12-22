"""Models do Tier Agent control plane.

Multi-tenant via tenant_id em toda query. Detalhe de runtime do agente
(memória, skills, FTS5, sessions) fica isolado no SQLite do container Engine
do tenant. Aqui guardamos só: configuração, billing, audit, agregação leve.
"""

from datetime import datetime
from enum import Enum

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    event,
    func,
    or_,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from core.db import Base


# ============================================================
# 1. Tenant — empresa cliente
# ============================================================
class TaTenant(Base):
    __tablename__ = "ta_tenant"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_user_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    nome: Mapped[str] = mapped_column(String(255), nullable=False)  # nome da empresa
    nome_pessoa: Mapped[str | None] = mapped_column(String(255), nullable=True)  # nome do usuário responsável
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)  # foto do perfil (R2)
    cnpj: Mapped[str | None] = mapped_column(String(14), unique=True, nullable=True, index=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    sku: Mapped[str] = mapped_column(String(32), default="trial", nullable=False)
    # sku: trial | ta-starter | ta-pro | ta-business
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    # status: active | suspended | cancelled
    # Login (MVP: tenant_email + password vira JWT). V2 split em ta_user.
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # 31/10/2026 — «fechar o Atendimento» (modo incidente): preenchido = só o dono entra;
    # todo membro, inclusive admin, leva 403 em qualquer rota. Runtime DDL em main.py.
    atendimento_fechado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    agents: Mapped[list["TaAgent"]] = relationship(back_populates="tenant", cascade="all, delete-orphan")


# ============================================================
# 2. Agent — instância de agente do tenant
# ============================================================
class TaAgent(Base):
    __tablename__ = "ta_agent"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("ta_tenant.id", ondelete="CASCADE"), index=True)
    nome: Mapped[str] = mapped_column(String(255), nullable=False)
    persona: Mapped[str | None] = mapped_column(Text, nullable=True)
    system_prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    template_kind: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # URL de foto/avatar do agente (mostrada nas conversas espelhadas no Pet, etc)
    avatar_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # template_kind: atendente_loja | sdr | suporte | cobranca | custom

    # Modelo DESTE agente. NULL = herda o default do tenant (ta_llm_provider.default_model).
    # Credencial continua no provider (por tenant); aqui fica só a escolha — mesmo desenho
    # do Dify: chave no workspace, modelo no app.
    llm_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    llm_provider_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_llm_provider.id", ondelete="SET NULL"), nullable=True
    )

    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    tenant: Mapped["TaTenant"] = relationship(back_populates="agents")
    connectors: Mapped[list["TaConnector"]] = relationship(back_populates="agent", cascade="all, delete-orphan")
    knowledge: Mapped[list["TaKnowledge"]] = relationship(back_populates="agent", cascade="all, delete-orphan")
    tool_providers: Mapped[list["TaToolProvider"]] = relationship(
        back_populates="agent", cascade="all, delete-orphan"
    )


# ============================================================
# 3. LLM Provider — config de provider/modelo (zero hardcode)
# ============================================================
class TaLlmProvider(Base):
    __tablename__ = "ta_llm_provider"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # tenant_id NULL = config global default Tier

    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    # provider: minimax | gemini | anthropic | openrouter | openai | nous | local

    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    # Fernet-encrypted

    default_model: Mapped[str] = mapped_column(String(128), nullable=False)
    fallback_chain_json: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # ex: [{"provider":"anthropic","model":"claude-sonnet-4-6"}, {"provider":"openai","model":"gpt-4o-mini"}]

    temperature: Mapped[float] = mapped_column(Float, default=0.7, nullable=False)
    max_tokens: Mapped[int] = mapped_column(Integer, default=4096, nullable=False)
    timeout_s: Mapped[int] = mapped_column(Integer, default=30, nullable=False)

    cost_input_per_1m: Mapped[float | None] = mapped_column(Float, nullable=True)
    cost_output_per_1m: Mapped[float | None] = mapped_column(Float, nullable=True)

    base_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # pra providers OpenAI-compatible customizados

    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    # Ordem de uso: MENOR = usado primeiro. O motor pega o ativo de menor priority
    # no escopo (tenant antes de global). Empate → maior id.
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 3b. Embedding Provider — provider de EMBEDDING (RAG + memória), separado do LLM
# ============================================================
class TaEmbeddingProvider(Base):
    """Provider de EMBEDDING (RAG + memória) — independente do LLM.

    Mesma lógica do TaLlmProvider: por tenant (ou global), com CHAVE PRÓPRIA Fernet
    (a chave do RAG != a chave do LLM), modelo + dimensões. O motor de embeddings
    (services/embeddings.py) pega o ativo de menor priority (tenant sobre global).
    """

    __tablename__ = "ta_embedding_provider"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), index=True, nullable=True
    )
    # tenant_id NULL = config global default Tier

    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    # provider: gemini | openai | voyage | cohere | jina | mistral | local

    api_key_enc: Mapped[str] = mapped_column(Text, nullable=False)  # Fernet-encrypted
    default_model: Mapped[str] = mapped_column(String(128), nullable=False)

    dimensions: Mapped[int] = mapped_column(Integer, default=768, nullable=False)
    # DEVE casar com pgvector vector(768) de ta_knowledge_chunk/ta_contact_memory

    base_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # provider local (Ollama/LM Studio/vLLM OpenAI-compatible)

    cost_per_1m: Mapped[float | None] = mapped_column(Float, nullable=True)

    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)
    # menor = usado primeiro (tenant antes de global)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 4. Feature Flag — toggle on/off (zero hardcode)
# ============================================================
class TaFeatureFlag(Base):
    __tablename__ = "ta_feature_flag"
    __table_args__ = (UniqueConstraint("escopo", "escopo_id", "key", name="uq_feature_scope_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    escopo: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    # escopo: global | tenant | agent

    escopo_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # escopo_id: NULL pra global, tenant_id pra tenant, agent_id pra agent

    key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    value: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 5. Runtime Param — key-value config (zero hardcode)
# ============================================================
class TaRuntimeParam(Base):
    __tablename__ = "ta_runtime_param"
    __table_args__ = (UniqueConstraint("escopo", "escopo_id", "key", name="uq_param_scope_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    escopo: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    escopo_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 6. Connector — canal habilitado por agente
# ============================================================
class TaConnector(Base):
    __tablename__ = "ta_connector"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    # kind: whatsapp | telegram | email | web_form | signal | discord

    config_json_enc: Mapped[str] = mapped_column(Text, nullable=False)
    # Fernet-encrypted JSON com tokens/keys/etc

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Etapa 1 do caminho A (09/09/2026): `agente` = a IA responde (o de sempre);
    # `registro` = o número só REGISTRA a conversa (os dois lados), sem LLM. É o
    # número da consultora: entra no inbox, vira métrica, ninguém responde por ela.
    modo: Mapped[str] = mapped_column(String(16), default="agente", server_default="agente", nullable=False)
    # Etapa 2 do caminho A (09/09/2026): de QUEM é este número (ta_member.id, FK lógica).
    # Conversa que entra por ele nasce atribuída à pessoa; atendente só vê os seus. Runtime DDL.
    member_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 07/10/2026: resposta do painel sai com «*Nome:*» na frente (número dividido por
    # várias pessoas — a família vê quem fala). Runtime DDL. Ver services/assinatura.py.
    assinar_nome: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false", nullable=False)
    # 10/11/2026 (M7) — botão «IA ligada» do número. Desligado: a sessão do WhatsApp continua
    # (o QR não se perde), a mensagem entra no Atendimento e o card nasce no CRM; só a IA não
    # responde nem manda follow-up. Não confundir com `enabled` (desconectar) nem `modo`.
    ia_ligada: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true", nullable=False)
    # 10/11/2026 — horário da IA do número, JSON `{modo: dentro|fora, dias, inicio, fim}`.
    # NULL = sempre. Fora do horário age como IA desligada. Ver agent_runtime.ia_no_horario.
    ia_horario: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 31/10/2026 — o nome do perfil do WhatsApp deste número, lido do `pushName` das mensagens
    # que SAEM por ele. Incidente da M7: o número no nome do Paulo era o WhatsApp da Rebecca
    # (948 mensagens com o perfil dela) e a regra entregava as conversas dela a ele.
    # `perfil_vezes` = quantas mensagens seguidas com o mesmo perfil (evita alarme por eco
    # isolado); `perfil_alertado` = perfil que já gerou aviso (avisa uma vez). Runtime DDL.
    perfil_whatsapp: Mapped[str | None] = mapped_column(String(200), nullable=True)
    perfil_vezes: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    perfil_visto_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    perfil_alertado: Mapped[str | None] = mapped_column(String(200), nullable=True)
    last_event_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    agent: Mapped["TaAgent"] = relationship(back_populates="connectors")


# ============================================================
# 7. Knowledge — fonte de RAG por agente
# ============================================================
class TaKnowledge(Base):
    __tablename__ = "ta_knowledge"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # kind: pdf | sheet | url | text | manual

    source_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    r2_key: Mapped[str | None] = mapped_column(Text, nullable=True)
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    skill_md_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    # path dentro do container Engine do tenant

    status: Mapped[str] = mapped_column(String(32), default="indexing", nullable=False)
    # status: indexing | ready | failed

    chunks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    indexed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    agent: Mapped["TaAgent"] = relationship(back_populates="knowledge")


# ============================================================
# 8. Conversation log — agregação leve (detalhe fica no SQLite Engine)
# ============================================================
class TaConversation(Base):
    __tablename__ = "ta_conversation"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), index=True)
    connector_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # ex: número WhatsApp, chat_id Telegram, email From, etc

    contact_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)
    last_message_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    msg_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="active", nullable=False)
    # status: active | closed | handed_off
    # Follow-up por inatividade (Fase 4 gap): quando o último nudge foi enviado.
    # NULL ou < last_message_at = pode enviar (reseta a cada msg nova). Runtime DDL.
    last_followup_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    followup_step: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # etapa da cadência de follow-up já enviada (0 = nenhuma; reseta quando a família responde)
    tags: Mapped[list | None] = mapped_column(JSON, nullable=True, default=list)
    # lista de etiquetas (ex: ["orçamento", "vip"]) — adicionada via ensure runtime DDL
    assigned_to: Mapped[str | None] = mapped_column(String(120), nullable=True)
    # nome do atendente responsável (display)
    assigned_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # FK lógica pra ta_member.id (fila/round-robin + filtro "minhas conversas")
    csat_state: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    # csat: none | pending | done
    csat_score: Mapped[int | None] = mapped_column(Integer, nullable=True)  # 0-5
    csat_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sla_alerted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # quando o último alerta de SLA foi disparado (anti-spam do job)
    snoozed_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # conversa adiada (snooze) — escondida da inbox ativa até esse horário
    priority: Mapped[str] = mapped_column(String(16), default="none", nullable=False)
    # prioridade: none | low | medium | high | urgent (runtime DDL)
    team_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # FK lógica pra ta_team.id (Time atribuído)
    crm_opportunity_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # "Enviar para CRM": id da oportunidade criada no ERP (Tier Empresas) a partir
    # desta conversa. Marcador "já enviado" (idempotente). Runtime DDL em main.py.
    connector_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # 13/11/2026 (CCDA, o Marcos) — quando alguém da EQUIPE viu a conversa pela última vez (abriu ou
    # estava com ela aberta). «Não lidas» = mensagens do contato depois disso. Resposta da IA não
    # conta como vista: o disparo responde sozinho e a equipe precisa saber quem interagiu.
    visto_equipe_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # FK lógica pra ta_connector.id — por QUAL número a conversa entrou. Antes só
    # havia `connector_kind` ("whatsapp" para todas as instâncias). Runtime DDL.


class TaConversaFixada(Base):
    """Conversa fixada no topo da lista, POR PESSOA (02/12/2026, como no WhatsApp): cada um fixa as suas e a
    lista dos colegas não muda. Sem FK de propósito — criar a tabela não trava `ta_conversation` no boot; pino
    de conversa apagada ou que a pessoa deixou de ver não casa com a lista e é limpo no próximo «fixar».
    Runtime DDL (`main._ensure_conversa_fixada_table`)."""

    __tablename__ = "ta_conversa_fixada"

    # "m<member_id>" (pessoa da equipe) ou "u<user_id>" (o dono, que entra sem member_id)
    quem: Mapped[str] = mapped_column(String(40), primary_key=True)
    conversation_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    fixada_em: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class TaMensagemMarcada(Base):
    """Mensagem FIXADA no topo da conversa ou FAVORITADA (09/12/2026, menu do clique direito, «como no WhatsApp»).

    - `fixada`: da conversa, para a equipe toda (`quem = "equipe"`), até 3 por conversa; guarda quem fixou.
    - `favorita`: da PESSOA (`quem` = "m<member_id>" ou "u<user_id>", o mesmo de `conversa_fixada.quem`).
    Só no painel — o contato não vê. Sem FK de propósito (criar não trava `ta_message_log` no boot); marca de
    mensagem apagada do banco some na leitura. Runtime DDL (`main._ensure_mensagem_marcada_table`)."""

    __tablename__ = "ta_mensagem_marcada"

    tipo: Mapped[str] = mapped_column(String(10), primary_key=True)  # "fixada" | "favorita"
    quem: Mapped[str] = mapped_column(String(40), primary_key=True)
    message_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    por: Mapped[str | None] = mapped_column(String(40), nullable=True)
    por_nome: Mapped[str | None] = mapped_column(String(120), nullable=True)
    marcada_em: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)


class TaMessageLog(Base):
    __tablename__ = "ta_message_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(ForeignKey("ta_conversation.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # role: user | assistant | system | tool

    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    latency_ms: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    model_used: Mapped[str | None] = mapped_column(String(128), nullable=True)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    # texto da mensagem (user/assistant) — pra inbox/histórico. Coluna adicionada
    # via ensure_message_content_column() (runtime DDL, nullable, retrocompatível).
    tool_calls_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # observabilidade/eval: ferramentas chamadas no turno [{name, args(truncado)}]
    brakes_fired: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # observabilidade/eval: nomes dos freios determinísticos que dispararam no turno
    # (ambas via ensure_message_content_column() — runtime DDL, nullable, retrocompatível).
    attachments_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # anexos da mensagem [{kind, url, mime}] — mídia WhatsApp (R2) persistida (runtime DDL)
    # Etapa 2 do caminho A: qual PESSOA (ta_member.id) mandou esta mensagem humana — resposta
    # pelo painel ou pelo celular da consultora (fromMe do número dela). Base das métricas. Runtime DDL.
    member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Observabilidade do prompt (debug "ver o que foi enviado ao LLM") — gravado só na msg
    # assistant, atrás do flag TA_LOG_PROMPTS. Colunas via runtime DDL, nullable.
    system_prompt_sent: Mapped[str | None] = mapped_column(Text, nullable=True)
    memory_block: Mapped[str | None] = mapped_column(Text, nullable=True)
    rag_block: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 21/10/2026 — reação com emoji: a CHAVE da mensagem no WhatsApp (key.id + chat +
    # quem mandou), sem a qual não se reage, e as reações {"nosso": {...}, "contato": "👍"}.
    # Só mensagem nova tem chave — a antiga não guardou. Runtime DDL, nullable.
    wa_message_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    wa_remote_jid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    wa_from_me: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reacoes_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 21/10/2026 — edição: quando foi editada (o balão mostra «Editada») e as versões
    # anteriores [{texto, em, por, member_id?, enviado?}] — o texto antigo não some,
    # quem gere a conversa ainda vê o que foi dito antes. Runtime DDL, nullable.
    editada_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    edicoes_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 09/12/2026 — responder citando: o balão que esta mensagem cita
    # {"wa_id", "texto", "message_id"?, "quem"?} (services/citacao.py). Runtime DDL, nullable.
    citacao_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 09/12/2026 — «Apagar para todos» pelo painel: quando e quem (member_id; None = dono da conta).
    # O texto NÃO some daqui: o contato vê «apagada», a equipe ainda vê o que foi dito. Runtime DDL.
    apagada_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    apagada_por: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # 09/12/2026 — saiu pelo «Encaminhar» do painel (o balão mostra «Encaminhada»). Runtime DDL.
    encaminhada: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # 18/12/2026 (CCDA, Augusto) — a resposta da IA como SAIU no canal: um texto por mensagem enviada, já
    # limpo e formatado. `content` guarda o texto cru do modelo (é o que vai no histórico da IA); a tela
    # de Conversas desenha um balão por item daqui, para ficar igual ao WhatsApp. Runtime DDL, nullable.
    baloes_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 21/12/2026 (CCDA) — custo EXATO do turno da IA em US$, somado de todas as chamadas ao modelo
    # (o OpenRouter devolve `usage.cost` em cada resposta). `gasto_json` = {chamadas, tokens_in,
    # tokens_out, com_custo}. 🚨 NÃO é o `cost_cents`: aquele alimenta o budget_guard (lido como R$,
    # suspende a conta em 120% da cota) — encher ele com o custo real suspenderia cliente. Runtime DDL.
    custo_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    gasto_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


# ============================================================
# 9. Usage daily — billing / quota
# ============================================================
class TaUsageDaily(Base):
    __tablename__ = "ta_usage_daily"
    __table_args__ = (UniqueConstraint("tenant_id", "day", name="uq_usage_tenant_day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("ta_tenant.id", ondelete="CASCADE"), index=True)
    day: Mapped[str] = mapped_column(String(10), nullable=False, index=True)  # YYYY-MM-DD
    messages: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_in: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tokens_out: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    cost_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tts_chars: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


# ============================================================
# 10. Subscription — vínculo com Tier Pay
# ============================================================
class TaSubscription(Base):
    __tablename__ = "ta_subscription"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), unique=True, index=True
    )
    sku: Mapped[str] = mapped_column(String(32), nullable=False)
    tierpay_subscription_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="trial", nullable=False)
    # status: trial | active | paused | cancelled | past_due
    next_billing_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 11. Audit log
# ============================================================
class TaAuditLog(Base):
    __tablename__ = "ta_audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    actor: Mapped[str] = mapped_column(String(255), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    target: Mapped[str | None] = mapped_column(String(255), nullable=True)
    payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), index=True)


# ============================================================
# 12. Webhook event — idempotency
# ============================================================
class TaWebhookEvent(Base):
    __tablename__ = "ta_webhook_event"
    __table_args__ = (UniqueConstraint("source", "event_id", name="uq_webhook_source_event"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    event_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ============================================================
# 13. Container health — orquestração Engine
# ============================================================
class TaContainer(Base):
    __tablename__ = "ta_container"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("ta_tenant.id", ondelete="CASCADE"), unique=True, index=True)
    docker_container_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(32), default="not_created", nullable=False)
    # status: not_created | starting | running | unhealthy | stopped | failed

    host: Mapped[str] = mapped_column(String(255), default="localhost", nullable=False)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    image_version: Mapped[str | None] = mapped_column(String(64), nullable=True)

    last_health_check_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    restart_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 14. Playbook — canvas visual estilo N8N + ManyChat híbrido
# ============================================================
class TaPlaybook(Base):
    """Fluxo de atendimento desenhado em canvas drag-and-drop.

    Quando publicado, popula ta_playbook_trigger_index e passa a
    interceptar mensagens antes do Engine via agent_runtime.
    """
    __tablename__ = "ta_playbook"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), nullable=False, index=True)
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    descricao: Mapped[str | None] = mapped_column(Text, nullable=True)
    canvas_json: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    # {version, nodes:[{id,type,position,data}], edges:[{id,source,target,sourceHandle?}]}
    status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    # status: draft | published | archived
    published_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Q3.5: marketplace
    is_public: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    public_label: Mapped[str | None] = mapped_column(String(120), nullable=True)
    public_description: Mapped[str | None] = mapped_column(Text, nullable=True)
    marketplace_downloads: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    marketplace_rating: Mapped[float | None] = mapped_column(Float, nullable=True)
    source_playbook_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_playbook.id", ondelete="SET NULL"), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


# ============================================================
# 15. Trigger index — denormalização pra match rápido na mensagem
# ============================================================
class TaPlaybookTriggerIndex(Base):
    """Snapshot dos nós trigger de cada playbook publicado.

    Atualizada em POST /playbooks/{id}/publish. Permite query única
    por agent_id+trigger_type sem ter que parsear canvas_json em runtime.
    """
    __tablename__ = "ta_playbook_trigger_index"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playbook_id: Mapped[int] = mapped_column(ForeignKey("ta_playbook.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), nullable=False)
    node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    trigger_type: Mapped[str] = mapped_column(String(32), nullable=False)
    # trigger_keyword | trigger_intent | trigger_manual | trigger_cron | trigger_event
    trigger_data: Mapped[dict] = mapped_column(JSON, nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        # índice composto pra lookup rápido por agent+trigger ativo
        # criado via Index() em migration (Alembic gera melhor que aqui)
    )


# ============================================================
# 16. Playbook execution — 1 row por run
# ============================================================
class TaPlaybookExecution(Base):
    __tablename__ = "ta_playbook_execution"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    playbook_id: Mapped[int] = mapped_column(ForeignKey("ta_playbook.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("ta_agent.id", ondelete="CASCADE"), nullable=False)
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_conversation.id", ondelete="SET NULL"), nullable=True, index=True
    )
    trigger_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    trigger_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    # status: running | completed | failed | waiting | handed_off
    vars_json: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)

    started_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resume_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    # pra nó wait — scheduler.resume_waiting_playbooks job
    next_node_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # quando pause=True, guarda o próximo node_id que executor deve rodar no resume

    error: Mapped[str | None] = mapped_column(Text, nullable=True)


# ============================================================
# 17. Playbook step log — log de cada nó executado
# ============================================================
class TaPlaybookStepLog(Base):
    __tablename__ = "ta_playbook_step_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    execution_id: Mapped[int] = mapped_column(
        ForeignKey("ta_playbook_execution.id", ondelete="CASCADE"), nullable=False, index=True
    )
    node_id: Mapped[str] = mapped_column(String(64), nullable=False)
    node_type: Mapped[str] = mapped_column(String(32), nullable=False)
    input_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    output_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    # status: ok | error | skipped
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    cost_cents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ============================================================
# 18.5 Tier Pay config por tenant (Q3.7 multi-tenant)
# ============================================================
class TaTierPayConfig(Base):
    __tablename__ = "ta_tier_pay_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    secret_key_enc: Mapped[str] = mapped_column(Text, nullable=False)
    recipient_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    statement_descriptor: Mapped[str | None] = mapped_column(String(22), nullable=True)
    fee_percent: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    webhook_secret_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


# ============================================================
# 18. Notification — inbox de eventos pra equipe do tenant
# ============================================================
class TaNotification(Base):
    """Notificações criadas por nós de playbook (especialmente handoff_human)
    ou eventos do sistema (erros críticos, alertas billing).
    """
    __tablename__ = "ta_notification"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("ta_tenant.id", ondelete="CASCADE"), nullable=False, index=True)
    agent_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_agent.id", ondelete="CASCADE"), nullable=True, index=True
    )
    conversation_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_conversation.id", ondelete="SET NULL"), nullable=True
    )
    playbook_execution_id: Mapped[int | None] = mapped_column(
        ForeignKey("ta_playbook_execution.id", ondelete="SET NULL"), nullable=True
    )
    category: Mapped[str] = mapped_column(String(32), default="info", nullable=False)
    # category: handoff | lead | sla | mention | error | info
    target_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True, index=True)
    # se setado, notificação é direcionada a este atendente (ex: @menção). null = broadcast do tenant
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    body: Mapped[str | None] = mapped_column(Text, nullable=True)
    queue: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # queue: fila de atendimento (vendas, suporte) — só usado em handoff
    payload_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="unread", nullable=False)
    # status: unread | read | archived
    read_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ============================================================
# Membros do time (atendentes) — multi-usuário por tenant
# ============================================================
class TaMember(Base):
    """Atendente/membro do tenant. O 'owner' (dono) continua autenticando via
    TaTenant; estes são contas adicionais com login próprio, usadas em
    atribuição de conversas (fila/round-robin) e @menção em notas."""
    __tablename__ = "ta_member"
    __table_args__ = (UniqueConstraint("email", name="uq_member_email"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), nullable=False, index=True
    )
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    role: Mapped[str] = mapped_column(String(16), default="atendente", nullable=False)
    # role: admin | atendente  (owner é o TaTenant, fora desta tabela)
    # Etapa 3 do caminho A (09/09/2026): a pessoa do ERP (te_account_owner.id) que
    # este membro É. Membro criado pelo SSO do ERP não tem senha aqui — a identidade
    # e o papel vêm do ERP a cada entrada. Runtime DDL em main.py.
    erp_owner_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Cargo da pessoa no ERP (ex.: «Consultor», «Secretaria») — o nome que a
    # equipe usa. O `role` continua sendo o que decide visão (admin|atendente).
    cargo: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # False = o cargo dela no ERP não atribui conversas (sem «Ações da conversa»).
    # None = sem regra vinda do ERP: vale o comportamento de sempre.
    pode_atribuir: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active", nullable=False)
    # status: active | disabled
    online: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # ↑ é o botão manual do RODÍZIO, não presença. Quem está online agora sai de
    # services/presenca.py (27/11/2026): a coluna `visto_painel_em` (runtime DDL) + a última
    # resposta. A coluna fica FORA deste modelo de propósito — só SQL cru a lê, então se o DDL
    # falhar cai a presença, não o login (todo SELECT de TaMember passaria a pedir a coluna).
    max_conversas: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # 0 = ilimitado
    invite_token: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # token de convite (status='invited'); o atendente define a senha via link público
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


# ============================================================
# Respostas prontas (canned responses) — atalhos do atendente
# ============================================================
class TaCannedResponse(Base):
    """Respostas prontas por tenant — o atendente insere com 1 clique na hora de
    responder pelo painel. `shortcut` é um atalho curto (ex: 'horario')."""
    __tablename__ = "ta_canned_response"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), nullable=False, index=True
    )
    shortcut: Mapped[str] = mapped_column(String(64), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now()
    )


class TaTeam(Base):
    """Time — grupo pra organizar/atribuir conversas (ex: Vendas, Suporte, Financeiro).
    Paridade Chatwoot. Criado via runtime DDL (ensure_message_content_column)."""

    __tablename__ = "ta_team"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(ForeignKey("ta_tenant.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TaMacro(Base):
    """Macro — sequência de ações que o atendente aplica numa conversa com 1 clique
    (ex: etiqueta + atribui + resposta pronta + resolve). Paridade Chatwoot.

    actions (JSON): lista ordenada de {type, ...}:
      {"type":"tag","value":"reembolso"} · {"type":"assign","member_id":3}
      {"type":"reply","content":"..."} · {"type":"status","value":"resolve"|"handoff"}
    """
    __tablename__ = "ta_macro"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(
        ForeignKey("ta_tenant.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    actions: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


# ============================================================
# 19. Tool Provider — fonte de ferramentas MCP externa (federação)
# ============================================================
class TaToolProvider(Base):
    """Servidor MCP externo plugado a um agente — federação de ferramentas.

    Cada linha = uma fonte de dados/ações (ex: ERP Tier Empresas, Hovio Pet) que o
    agente passa a poder consultar via tool-use. O motor (`tier_engine`) descobre as
    tools remotas em runtime (`mcp_client.list_tools`) e injeta no LLM. Plug =
    inserir/ativar; unplug = desativar/remover. Auth POR-PROVIDER via `bearer_enc`
    (token OAuth Tier escopado p/ ERP, token HMAC próprio p/ Pet).
    """
    __tablename__ = "ta_tool_provider"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    agent_id: Mapped[int] = mapped_column(
        ForeignKey("ta_agent.id", ondelete="CASCADE"), nullable=False, index=True
    )
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    # denorm (FK lógica ta_tenant) — query rápida por tenant + isolamento

    nome: Mapped[str] = mapped_column(String(120), nullable=False)  # display: "Tier Empresas ERP"
    mcp_server_url: Mapped[str] = mapped_column(Text, nullable=False)
    bearer_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Fernet-encrypted bearer (OAuth Tier p/ ERP, HMAC p/ Pet). NULL = sem auth.

    # Conexão OAuth (fluxo Conectar→Autorizar, sem token manual): refresh + expiry
    # permitem renovação automática. NULL = token estático (caso custom/HMAC).
    refresh_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    token_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    # endpoint OAuth /token da fonte (pra refresh). NULL = sem refresh.

    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    priority: Mapped[int] = mapped_column(Integer, default=100, nullable=False)  # MENOR = primeiro
    # Quem pode acionar as ferramentas desta fonte (09/10/2026): "todos" = qualquer canal,
    # inclusive cliente no WhatsApp; "equipe" = só o teste do painel (dado interno, ex.: Emissor).
    publico: Mapped[str] = mapped_column(String(16), default="todos", server_default="todos", nullable=False)

    last_test_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_test_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    last_tools_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    agent: Mapped["TaAgent"] = relationship(back_populates="tool_providers")


# ============================================================
# 19b. Disparo em lote pela tela do Agent — WhatsApp oficial (11/11/2026)
# ============================================================
class TaDisparoOficial(Base):
    """Um disparo da página «Disparos»: um modelo APROVADO, por um número oficial, para uma lista.

    Ciclo: `rascunho` → `em_andamento` → `pausado` / `concluido` / `cancelado`. O worker
    (`services/disparo_lote.py`) manda um contato por vez no ritmo `intervalo_ms ± variacao_ms`.
    `proximo_envio_em` é a VEZ do disparo: um UPDATE condicional nele decide qual processo envia
    (o backend roda 2 workers e, no deploy, dois contêineres por alguns segundos).
    Os números (enviado, entregue, lido, falhou…) NÃO ficam aqui: saem das linhas de
    `ta_disparo_oficial_envio` + `ta_wa_envio_status` na hora — não há contador para perder soma.
    Runtime DDL (`main._ensure_disparo_lote_tables`), nasce vazia.
    """

    __tablename__ = "ta_disparo_oficial"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    connector_id: Mapped[int] = mapped_column(Integer, nullable=False)
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    modelo: Mapped[str] = mapped_column(String(512), nullable=False)  # nome do modelo na Meta
    idioma: Mapped[str] = mapped_column(String(16), nullable=False)
    categoria: Mapped[str | None] = mapped_column(String(32), nullable=True)  # MARKETING / UTILITY
    # `resumo_do_modelo` no momento da criação: o texto que entra na conversa e o balão da tela.
    modelo_json: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Uma entrada por {{n}}: {"fonte": "nome"} (primeiro nome da lista) ou {"fonte": "fixo", "valor": "…"}.
    variaveis_json: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # 18/11/2026 — `modelo` (número oficial, modelo da Meta) ou `texto` (número NÃO oficial, por QR:
    # a mensagem é o `texto`, com {{nome}}; `modelo` fica vazio). Ver services/disparo_qr.py. Runtime DDL.
    tipo: Mapped[str] = mapped_column(String(16), nullable=False, default="modelo", server_default="modelo")
    texto: Mapped[str | None] = mapped_column(Text, nullable=True)
    intervalo_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=8000)
    variacao_ms: Mapped[int] = mapped_column(Integer, nullable=False, default=2000)
    agendado_para: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # UTC
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="rascunho")
    motivo_pausa: Mapped[str | None] = mapped_column(String(500), nullable=True)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    proximo_envio_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Régua da pausa por falhas: só conta o que aconteceu desde o último iniciar/retomar.
    taxa_base_enviados: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    taxa_base_falhas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    criado_por_member_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    criado_por: Mapped[str | None] = mapped_column(String(120), nullable=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    iniciado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    pausado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    concluido_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class TaDisparoOficialEnvio(Base):
    """Um contato de um disparo. Estados gravados: `pendente`, `enviando` (reservado por um
    processo, chamada à Meta em curso), `enviado`, `falhou`, `descadastrado`, `sem_nome`,
    `cancelado`. Entregue/lido/falha tardia vêm de `ta_wa_envio_status` pelo `wamid`."""

    __tablename__ = "ta_disparo_oficial_envio"
    __table_args__ = (UniqueConstraint("disparo_id", "chave", name="uq_ta_disparo_oficial_envio_chave"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    disparo_id: Mapped[int] = mapped_column(Integer, nullable=False)
    numero: Mapped[str] = mapped_column(String(20), nullable=False)  # só dígitos, com DDI
    chave: Mapped[str] = mapped_column(String(32), nullable=False)  # tolerante ao 9º dígito (sem duplicado)
    nome: Mapped[str | None] = mapped_column(String(120), nullable=True)  # como veio na lista
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pendente")
    tentativas: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    reservado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    wamid: Mapped[str | None] = mapped_column(String(128), nullable=True)
    wa_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    conversation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    erro_codigo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    erro: Mapped[str | None] = mapped_column(String(500), nullable=True)
    enviado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


# ============================================================
# 20. WhatsApp oficial (Cloud API) — disparo em lote (11/11/2026)
# ============================================================
class TaWaDescadastro(Base):
    """Contato que pediu para não receber disparo — vale para o TENANT inteiro.

    O colégio inteiro para de mandar modelo para aquele contato (botão «Parar Mensagem» do modelo,
    ou «parar»/«sair»/«stop» escrito sozinho). Bloqueia só o DISPARO do ERP; o atendimento segue:
    se o contato escrever depois, a conversa anda normal. `chave` = DDD + 8 últimos dígitos (o
    mesmo casamento do ERP), para `5511987654321` e `551187654321` serem a mesma pessoa.
    Tabela criada em runtime (`main._ensure_disparo_oficial_tables`) — o deploy não roda Alembic.
    """

    __tablename__ = "ta_wa_descadastro"
    __table_args__ = (UniqueConstraint("tenant_id", "chave", name="uq_ta_wa_descadastro_tenant_chave"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    numero: Mapped[str] = mapped_column(String(32), nullable=False)  # só dígitos, como chegou
    chave: Mapped[str] = mapped_column(String(32), nullable=False)  # tolerante ao 9º dígito
    connector_id: Mapped[int | None] = mapped_column(Integer, nullable=True)  # por qual número pediu
    texto: Mapped[str | None] = mapped_column(String(255), nullable=True)  # o que disparou o descadastro
    criado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TaWaBloqueio(Base):
    """Número bloqueado no WhatsApp oficial pela equipe (22/12/2026, CCDA — pedido do Augusto).

    O bloqueio é da META (`POST /{phone_number_id}/block_users`): a pessoa não consegue mais escrever para
    aquele número e a empresa não consegue mandar nada para ela. Esta tabela é só o registro de quem bloqueou,
    quando e por quê — e o que faz os lembretes (callbacks) pararem sem perguntar à Meta. Desbloquear apaga a
    linha. `chave` = DDD + 8 últimos dígitos (`disparo_oficial.chave_tolerante`), por conector.
    Tabela criada em runtime (`main._ensure_disparo_oficial_tables`).
    """

    __tablename__ = "ta_wa_bloqueio"
    __table_args__ = (UniqueConstraint("connector_id", "chave", name="uq_ta_wa_bloqueio_conector_chave"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tenant_id: Mapped[int] = mapped_column(Integer, nullable=False)
    connector_id: Mapped[int] = mapped_column(Integer, nullable=False)
    numero: Mapped[str] = mapped_column(String(32), nullable=False)  # só dígitos, como foi à Meta
    chave: Mapped[str] = mapped_column(String(32), nullable=False)
    motivo: Mapped[str | None] = mapped_column(String(255), nullable=True)
    quem: Mapped[str | None] = mapped_column(String(120), nullable=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TaCallbackEnvio(Base):
    """Passo de callback já decidido numa conversa (11/11/2026) — uma linha por (conversa, passo).

    Gravada ANTES do envio (`enviando`), por isso o único garante «uma vez por conversa por passo» até
    com dois containers no ar durante o deploy. `enviado` | `falhou` são finais: falha não se repete
    (o link nunca sai sem o texto que o apresenta). FK lógica para a conversa, como as vizinhas.
    Runtime DDL em `main._ensure_callback_tables`. Ver services/callbacks.py.
    """

    __tablename__ = "ta_callback_envio"
    __table_args__ = (UniqueConstraint("conversation_id", "passo", name="uq_ta_callback_envio_conv_passo"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conversation_id: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_id: Mapped[int] = mapped_column(Integer, nullable=False)
    passo: Mapped[str] = mapped_column(String(64), nullable=False)
    ancora_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # de quando o relógio contou
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # enviando | enviado | falhou
    motivo: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enviado_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    criado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class TaWaEnvioStatus(Base):
    """Situação de entrega de cada mensagem que saiu pela Cloud API, pelo id da Meta (wamid).

    Nasce `accepted` no envio do disparo e avança pelo webhook (`statuses`): sent → delivered →
    read; `failed` é final e guarda o código/título do erro. Nunca regride: `ordem` só cresce
    (o webhook pode chegar fora de ordem e repetir). Lida pelo ERP em
    `POST /integrations/tier/whatsapp-cloud/status`. Runtime DDL, como a de cima.
    """

    __tablename__ = "ta_wa_envio_status"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    wamid: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    tenant_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    connector_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    conversation_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    destino: Mapped[str | None] = mapped_column(String(32), nullable=True)  # wa_id do contato
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    ordem: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    erro_codigo: Mapped[int | None] = mapped_column(Integer, nullable=True)
    erro: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status_em: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)  # hora do evento (Meta)
    criado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    atualizado_em: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    # Cobrança da Meta (objeto `pricing` do webhook de status — vem no `sent` OU no `delivered`/`read`,
    # nunca no `failed`). NULL = a Meta ainda não mandou (ou a linha é de antes de gravarmos).
    # Relatório «WhatsApp oficial» (12/11/2026). Runtime DDL: `_ensure_wa_preco_columns` em main.py.
    cobravel: Mapped[bool | None] = mapped_column(Boolean, nullable=True)  # pricing.billable (a Meta vai aposentar)
    tipo_preco: Mapped[str | None] = mapped_column(String(32), nullable=True)  # regular · free_customer_service · free_entry_point…
    categoria_preco: Mapped[str | None] = mapped_column(String(32), nullable=True)  # marketing · utility · service…
    modelo_preco: Mapped[str | None] = mapped_column(String(8), nullable=True)  # PMP (CBP só antes de 01/07/2025)
    # Até onde este status já foi levado ao histórico do card no CRM (12/11/2026): -1 nada · 0 enviada ·
    # 2 entregue · 3 lida · 9 não entregue. Ver services/crm_historico_whatsapp.py.
    crm_hist_ordem: Mapped[int] = mapped_column(Integer, nullable=False, default=-1, server_default="-1")
    subtipo_preco: Mapped[str | None] = mapped_column(String(32), nullable=True)  # paid_exempt (governo/ONG)
    origem_conversa: Mapped[str | None] = mapped_column(String(32), nullable=True)  # conversation.origin.type


# ── Respondeu = leu (02/12/2026) ──────────────────────────────────────────────────────────────────────────────
# O dono: «a bolinha diz que tem não lidas, mas nas conversas elas não estão lá». Medido: na M7, 90 das 197
# conversas «não lidas» já tinham resposta de uma pessoa da equipe PELO CELULAR depois da família — no WhatsApp,
# responder marca como lida; aqui só abrir a conversa no Agent marcava. A régua de 13/11 continua: resposta da IA
# não conta como vista (a equipe precisa saber quem interagiu), e disparo também não (ninguém leu nada).
# Um gatilho só, no momento da gravação, cobre todos os caminhos que gravam mensagem (painel, celular, card do CRM,
# modelo, número oficial) sem mexer em cada um. Só AVANÇA o «visto» — nunca volta.
# Quem é PESSOA: a mesma régua de `services/crm_primeira_resposta.e_resposta_humana` (decisão do dono, 30/11) —
# `agent` sem exigir membro: o dono responde sem `member_id`, o número sem dono grava o eco do celular sem ele, e o
# eco que chega antes da resposta do painel só ganha o membro depois, por UPDATE (que não passa por aqui).
MARCA_DISPARO_NO_LOG = "Disparo"


def resposta_humana(role: str | None, model_used: str | None) -> bool:
    """Mensagem que uma PESSOA da equipe mandou para o contato (não a IA, não disparo em massa). Puro."""
    return role == "agent" and not (model_used or "").startswith(MARCA_DISPARO_NO_LOG)


@event.listens_for(TaMessageLog, "after_insert")
def _respondeu_e_leu(_mapper, connection, target) -> None:
    if not resposta_humana(target.role, target.model_used) or not target.conversation_id:
        return
    t = TaConversation.__table__
    quando = target.created_at or func.now()
    try:
        # SAVEPOINT: se isto falhar, a mensagem continua gravada (o «lida» é enfeite, a mensagem não)
        with connection.begin_nested():
            connection.execute(
                t.update()
                .where(t.c.id == target.conversation_id)
                .where(or_(t.c.visto_equipe_em.is_(None), t.c.visto_equipe_em < quando))
                .values(visto_equipe_em=quando)
            )
    except Exception:  # noqa: BLE001
        import logging

        logging.getLogger(__name__).warning("respondeu-e-leu falhou conv=%s", target.conversation_id, exc_info=True)
