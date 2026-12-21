import type { ComponentType } from "react";
import { useEffect, useState } from "react";
import toast from "react-hot-toast";
import { Plus, QrCode, Trash2, X, Unplug, Check, Loader2, Smartphone, Copy, ChevronRight, PenLine, Clock, FileText } from "lucide-react";
import { Link } from "react-router-dom";

import { api } from "@/lib/api";
import { useAuth } from "@/contexts/AuthContext";
import { formatPhone } from "@/lib/phone";
import { WhatsAppIcon, ChannelLogo, CHANNEL_META } from "@/components/icons/channelIcons";
import ConnectWhatsAppCloud from "@/components/ConnectWhatsAppCloud";
import LigacoesDoNumero from "@/components/whatsapp/LigacoesDoNumero";
import { FC, PageFrame, PageHero, Row, Select, Button, EmptyHint, SkeletonBar, iconBtn, Interruptor, useConfirmar, SegToggle } from "@/components/ds/fc";

const STATUS_META: Record<string, { color: string; label: string; tip: string }> = {
  connected: { color: "bg-[#0a8f5a]", label: "Conectado", tip: "Pareado e recebendo mensagens" },
  qr: { color: "bg-[#F5A300]", label: "Aguardando pareamento", tip: "Escaneie o QR Code com seu WhatsApp" },
  pending: { color: "bg-[#F5A300]", label: "Pendente", tip: "Instância criada, aguardando QR Code" },
  connecting: { color: "bg-[#F5A300]", label: "Conectando", tip: "Estabelecendo conexão" },
  disconnected: { color: "bg-[#262626]/25", label: "Desconectado", tip: "Conexão encerrada" },
  // O WhatsApp derrubou o aparelho (o motor diz logged_out): antes caía em «Desconhecido».
  logged_out: { color: "bg-[#E5484D]", label: "Caiu — leia o QR", tip: "O WhatsApp desconectou este número. Clique em «Escanear QR» e leia com o celular do número." },
  unknown: { color: "bg-[#262626]/25", label: "Desconhecido", tip: "Sem resposta da plataforma" },
};

/** Valor-sentinela da opção «Criar agente…» dentro da lista. Id de agente é
 *  sempre positivo, então -1 nunca colide com um de verdade. */
const CRIAR_AGENTE = -1;

/** «Vincular ao agente» — o campo, COM saída para quem ainda não tem nenhum.
 *
 *  🚨 Mandar a pessoa para outra tela e esperar que ela volte é onde o cadastro
 *  morre. O nome é a única coisa obrigatória para criar um agente (persona e
 *  modelo se ajustam depois), então cabe aqui numa linha.
 */
function CampoAgente({
  agents,
  value,
  onChange,
  onCriado,
}: {
  agents: Agent[];
  value: number | null;
  onChange: (v: number | null) => void;
  onCriado: (a: Agent) => void;
}) {
  const [criando, setCriando] = useState(false);
  const [nome, setNome] = useState("");
  const [salvando, setSalvando] = useState(false);
  const semAgente = agents.length === 0;

  async function criar() {
    const n = nome.trim();
    if (!n || salvando) return;
    setSalvando(true);
    try {
      const { data } = await api.post<Agent>("/agents", { nome: n, persona: "", template_kind: "" });
      onCriado(data);
      setNome("");
      setCriando(false);
      toast.success(`Agente "${data.nome}" criado`);
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Não consegui criar o agente");
    } finally {
      setSalvando(false);
    }
  }

  return (
    <>
      <span className={`text-[12px] block mb-1 ${FC.sub}`}>Vincular ao agente</span>
      {/* 🚨 VINCULAR É ESCOLHER, NUNCA DIGITAR. O campo é sempre a lista do que
          existe — nome digitado à mão não vincula nada e ainda convida ao erro
          de grafia. Criar é uma opção DENTRO da lista: quem quer um agente novo
          pede, e só então aparece a caixa de texto. */}
      <Select
        value={criando ? CRIAR_AGENTE : value}
        onChange={(v) => {
          if (v === CRIAR_AGENTE) { setCriando(true); return; }
          setCriando(false);
          onChange(v);
        }}
        options={[
          ...agents.map((a) => ({ value: a.id, label: a.nome })),
          { value: CRIAR_AGENTE, label: <span className="text-[#003083] dark:text-[#5b9bff]">+ Criar agente…</span> },
        ]}
        placeholder={semAgente ? "Nenhum agente ainda" : "Escolha um agente"}
      />
      {criando && (
        <div className="mt-2 flex items-center gap-2">
          <input
            value={nome}
            onChange={(e) => setNome(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter") { e.preventDefault(); void criar(); } }}
            placeholder="Nome do agente — ex.: SDR / Pré-vendas"
            maxLength={60}
            autoFocus
            className={`flex-1 min-w-0 h-9 px-3 text-[13px] rounded-[10px] bg-white dark:bg-[#14171c] border ${FC.hair} outline-none focus:shadow-[0_0_0_2px_#003083]`}
          />
          <Button variant="primary" onClick={criar} disabled={!nome.trim() || salvando}>
            {salvando ? "Criando..." : "Criar"}
          </Button>
          <Button variant="ghost" onClick={() => { setCriando(false); setNome(""); }}>Cancelar</Button>
        </div>
      )}
      {semAgente && !criando && (
        <p className={`mt-1.5 text-[12px] leading-relaxed ${FC.sub}`}>
          Esta conta ainda não tem agente. Escolha «Criar agente» na lista — ou use
          «Somente registro», que liga o número sem agente nenhum.
        </p>
      )}
    </>
  );
}

interface Agent {
  id: number;
  nome: string;
  persona?: string | null;
  template_kind?: string | null;
}

interface Connector {
  id: number;
  agent_id: number;
  kind: string;
  enabled: boolean;
  /** agente = a IA responde · registro = só grava a conversa (número da consultora) */
  modo?: "agente" | "registro";
  /** Etapa 2 do caminho A: de quem é o número (ta_member.id). */
  member_id?: number | null;
  /** Resposta do painel sai com «*Nome:*» na frente — número usado por várias pessoas. */
  assinar_nome?: boolean;
  /** 10/11/2026 — botão «IA ligada»: desligado, o número segue conectado e o lead entra no
   *  CRM, só a IA não responde. Não é Desconectar (que pede QR novo). */
  ia_ligada?: boolean;
  /** 10/11/2026 — horário em que a IA responde. null = sempre. */
  ia_horario?: HorarioIa | null;
  /** 31/10/2026 — perfil do WhatsApp visto nas mensagens que saem pelo número, e se ele bate
   *  com a pessoa dona do número (false = o perfil tem o nome de OUTRA pessoa da equipe). */
  perfil_whatsapp?: string | null;
  perfil_confere?: boolean | null;
  perfil_aviso?: string | null;
  config_summary: {
    instance_id?: string;
    phone?: string;
    status?: string;
    tipo?: string;
    phone_number_id?: string;
    waba_id?: string;
    oficial?: boolean;
    transporte?: string;
    host?: string;
    webhook?: string;
    pareamento?: string;
    janela?: string;
    tem_token?: boolean;
  };
  last_event_at: string | null;
  /** 21/12/2026 — quando o número foi conectado ao Agent (UTC com fuso). */
  ativo_desde?: string | null;
}

// CodeField — valor técnico no estilo Firecrawl: rótulo + caixa de código (mono,
// fundo sutil) com botão de copiar. Pra IDs, hosts, webhooks, tokens.
function CodeField({ label, value, full }: { label: string; value: string; full?: boolean }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className={full ? "col-span-2" : ""}>
      <div className={`text-[11px] uppercase tracking-[0.06em] mb-1 ${FC.sub}`}>{label}</div>
      <div className={`group/code flex items-center gap-2 h-8 px-3 rounded-[10px] border ${FC.hair} bg-[#F9F9F9] dark:bg-[#16191f]`}>
        <code className={`font-mono text-[12px] truncate flex-1 ${FC.ink}`}>{value}</code>
        <button
          type="button"
          onClick={() => {
            navigator.clipboard?.writeText(value);
            setCopied(true);
            setTimeout(() => setCopied(false), 1200);
          }}
          title="Copiar"
          className={`shrink-0 w-8 h-8 inline-flex items-center justify-center rounded-[10px] ${FC.mut} hover:text-[#262626] dark:hover:text-white transition-all active:scale-[0.98]`}
        >
          {copied ? <Check className="w-3.5 h-3.5 text-[#0a8f5a]" /> : <Copy className="w-3.5 h-3.5" />}
        </button>
      </div>
    </div>
  );
}

// Rótulo amigável do tipo de canal (fallback se o backend não mandar `tipo`)
function channelType(kind: string): string {
  if (kind === "webchat") return "Demonstração (link público)";
  if (kind === "whatsapp") return "WhatsApp (Baileys)";
  if (kind === "whatsapp_cloud") return "WhatsApp Cloud API (oficial)";
  if (kind === "telegram") return "Telegram";
  if (kind === "email") return "E-mail";
  if (kind === "instagram") return "Instagram Direct";
  if (kind === "slack") return "Slack";
  if (kind === "discord") return "Discord";
  return kind;
}

// ── Chat por link (canal de demonstração) ───────────────────────────────
interface WebchatForm {
  slug: string;
  titulo: string;
  subtitulo: string;
  saudacao: string;
  cor: string;
  logo_url: string;
  sugestoes: string[];
  pede_contato: boolean;
  limite_dia: number;
}

const WEBCHAT_VAZIO: WebchatForm = {
  slug: "",
  titulo: "",
  subtitulo: "",
  saudacao: "",
  cor: "#003083",
  logo_url: "",
  sugestoes: [""],
  pede_contato: false,
  limite_dia: 500,
};

const WEBCHAT_MAX_SUGESTOES = 6;

// O slug é o caminho da URL: minúsculas, sem acento, hífen no lugar de espaço.
// Mesmo formato que o backend valida (`^[a-z0-9][a-z0-9-]{1,60}$`).
function slugificar(texto: string): string {
  return (texto || "")
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 61);
}

// ChannelCard — cartão de canal no seletor "Conectar canal" (logo + nome + descrição).
function ChannelCard({
  icon: Icon,
  name,
  desc,
  onClick,
  disabled = false,
  badge,
  loading = false,
}: {
  icon: ComponentType<{ className?: string }>;
  name: string;
  desc: string;
  onClick?: () => void;
  disabled?: boolean;
  badge?: string;
  loading?: boolean;
}) {
  return (
    <button
      type="button"
      disabled={disabled || loading}
      onClick={onClick}
      className={`group relative flex items-center gap-3 rounded-xl border ${FC.hair} p-3.5 text-left transition-all ${
        disabled
          ? "opacity-50 cursor-not-allowed"
          : "hover:border-[#d8d8d8] dark:hover:border-[#33373e] hover:bg-black/[0.02] dark:hover:bg-white/[0.03] active:scale-[0.99]"
      }`}
    >
      <span className="flex h-10 w-10 shrink-0 items-center justify-center">
        {loading ? <Loader2 className="w-5 h-5 animate-spin text-[#1877F2]" /> : <Icon className="w-8 h-8" />}
      </span>
      <span className="min-w-0 flex-1">
        <span className="flex items-center gap-1.5">
          <span className={`text-[13.5px] font-medium truncate ${FC.ink}`}>{name}</span>
          {badge && (
            <span className="shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-[#003083]/[0.08] text-[#003083] dark:text-[#5b9bff] uppercase tracking-wide">
              {badge}
            </span>
          )}
          {disabled && (
            <span className={`shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-[#262626]/[0.06] dark:bg-white/[0.08] uppercase tracking-wide ${FC.mut}`}>
              em breve
            </span>
          )}
        </span>
        <span className={`block text-[12px] mt-0.5 truncate ${FC.sub}`}>{desc}</span>
      </span>
      {!disabled && (
        <ChevronRight className={`w-4 h-4 shrink-0 ${FC.mut} opacity-0 -translate-x-1 transition-all group-hover:opacity-100 group-hover:translate-x-0`} />
      )}
    </button>
  );
}

/** Horário da IA do número (10/11/2026). «dentro» = só no horário; «fora» = só fora dele. */
type HorarioIa = { modo: "dentro" | "fora"; dias: "seg-sex" | "seg-sab" | "seg-dom"; inicio: string; fim: string };

const DIAS_IA: { value: HorarioIa["dias"]; label: string }[] = [
  { value: "seg-sex", label: "Segunda a sexta" },
  { value: "seg-sab", label: "Segunda a sábado" },
  { value: "seg-dom", label: "Todos os dias" },
];

// De 30 em 30 minutos — seletor do sistema no lugar do relógio do navegador.
const HORAS_IA = Array.from({ length: 48 }, (_, i) => {
  const v = `${String(Math.floor(i / 2)).padStart(2, "0")}:${i % 2 ? "30" : "00"}`;
  return { value: v, label: v };
});

const hh = (t: string) => (t.endsWith(":00") ? `${Number(t.slice(0, 2))}h` : t.replace(":", "h"));

function rotuloHorarioIa(h?: HorarioIa | null): string {
  if (!h) return "Sempre";
  const faixa = `${hh(h.inicio)}–${hh(h.fim)}`;
  const dias = h.dias === "seg-sex" ? "" : h.dias === "seg-sab" ? " seg–sáb" : " todo dia";
  return h.modo === "dentro" ? `Só ${faixa}${dias}` : `Fora de ${faixa}${dias}`;
}

/** Janela do «Horário da IA» — quando a IA responde por este número. */
function HorarioIaJanela({ conn, onFechar, onSalvo }: { conn: Connector; onFechar: () => void; onSalvo: () => void }) {
  const atual = conn.ia_horario;
  const [modo, setModo] = useState<"sempre" | "dentro" | "fora">(atual?.modo ?? "sempre");
  const [dias, setDias] = useState<HorarioIa["dias"]>(atual?.dias ?? "seg-sex");
  const [inicio, setInicio] = useState(atual?.inicio ?? "08:00");
  const [fim, setFim] = useState(atual?.fim ?? "17:00");
  const [salvando, setSalvando] = useState(false);
  const faixa = `${hh(inicio)} às ${hh(fim)}`;
  const resumo =
    modo === "sempre"
      ? "A IA responde a qualquer hora."
      : modo === "dentro"
        ? `A IA responde só ${DIAS_IA.find((d) => d.value === dias)?.label.toLowerCase()}, das ${faixa}. Fora disso a mensagem chega no Atendimento e o lead entra no CRM, sem resposta automática.`
        : `A IA responde fora do expediente (${DIAS_IA.find((d) => d.value === dias)?.label.toLowerCase()}, das ${faixa}). No expediente a equipe atende: a mensagem chega no Atendimento e o lead entra no CRM, sem resposta automática.`;

  async function salvar() {
    setSalvando(true);
    try {
      await api.put(`/connectors/${conn.id}/ia-horario`, modo === "sempre" ? { modo } : { modo, dias, inicio, fim });
      toast.success(modo === "sempre" ? "A IA responde a qualquer hora" : "Horário da IA salvo");
      onSalvo();
    } catch (e) {
      const det = (e as { response?: { data?: { detail?: string } } })?.response?.data?.detail;
      toast.error(typeof det === "string" ? det : "Não foi possível salvar o horário");
    } finally {
      setSalvando(false);
    }
  }

  return (
    <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm px-4" onClick={onFechar}>
      <div className={`w-full max-w-[520px] rounded-2xl border bg-white p-6 shadow-2xl dark:bg-[#0c0e12] ${FC.hair}`} onClick={(e) => e.stopPropagation()}>
        <div className="flex items-start justify-between gap-3">
          <div>
            <h2 className={`text-[16px] font-medium leading-6 ${FC.ink}`}>Horário da IA</h2>
            <p className={`text-[12px] ${FC.sub}`}>{formatPhone((conn.config_summary as { phone?: string } | undefined)?.phone)}</p>
          </div>
          <button onClick={onFechar} className={iconBtn} aria-label="Fechar"><X className="h-4 w-4" /></button>
        </div>
        <div className="mt-5 space-y-4">
          <SegToggle
            value={modo}
            onChange={setModo}
            options={[
              { value: "sempre", label: "Sempre" },
              { value: "dentro", label: "Só no horário" },
              { value: "fora", label: "Só fora do horário" },
            ]}
          />
          {modo !== "sempre" && (
            <div className="flex flex-wrap items-center gap-2">
              <Select value={dias} onChange={setDias} options={DIAS_IA} className="w-[172px]" />
              <span className={`text-[13px] ${FC.sub}`}>das</span>
              <Select value={inicio} onChange={setInicio} options={HORAS_IA} className="w-[96px]" />
              <span className={`text-[13px] ${FC.sub}`}>às</span>
              <Select value={fim} onChange={setFim} options={HORAS_IA} className="w-[96px]" />
            </div>
          )}
          <p className={`text-[13px] leading-relaxed ${FC.sub}`}>{resumo}</p>
          <p className={`text-[12px] ${FC.mut}`}>Horário de Brasília. Follow-up que vencer fora do horário espera o horário abrir.</p>
        </div>
        <div className="mt-6 flex justify-end gap-2">
          <Button variant="secondary" size="sm" onClick={onFechar}>Cancelar</Button>
          <Button variant="primary" size="sm" onClick={salvar} disabled={salvando || (modo !== "sempre" && inicio >= fim)}>
            {salvando ? <Loader2 className="w-3 h-3 animate-spin" /> : null} Salvar
          </Button>
        </div>
      </div>
    </div>
  );
}

export default function CanaisPage() {
  // 21/10/2026 — atendente vê só os números DELE (o servidor filtra) e só reconecta
  // (lê o QR). Criar, desconectar, apagar e assinar com o nome são do dono/admin:
  // o servidor recusa, e a tela não oferece o que vai ser recusado.
  const { user } = useAuth();
  const gestor = !!user?.is_admin || ["owner", "admin"].includes(user?.role ?? "owner");
  // 10/11/2026 — confirmação no padrão do sistema (era o `confirm()` cinza do navegador).
  const [confirmar, janelaConfirmar] = useConfirmar();
  const [horarioDe, setHorarioDe] = useState<Connector | null>(null);
  /** «Desconectar» apaga a sessão do WhatsApp — foi assim que o 9150 da M7 perdeu o QR em
   *  10/11 quando a intenção era só parar a IA. O aviso diz isso e aponta o interruptor. */
  async function pedirDesconectar(c: Connector): Promise<boolean> {
    return confirmar({
      titulo: "Desconectar este número?",
      texto: (
        <>
          A sessão do WhatsApp é encerrada: para voltar, alguém precisa <b>ler o QR de novo</b> no celular deste número.
          {c.modo !== "registro" && (
            <>
              {" "}
              Se a ideia é só parar as respostas automáticas, use o interruptor <b>IA</b> — o número continua conectado.
            </>
          )}
        </>
      ),
      confirmar: "Desconectar",
      perigo: true,
    });
  }
  const [conns, setConns] = useState<Connector[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [members, setMembers] = useState<{ id: number; nome: string }[]>([]);
  const [loading, setLoading] = useState(false);
  const [showProvision, setShowProvision] = useState(false);
  const [selectedAgent, setSelectedAgent] = useState<number | null>(null);
  const [provisioning, setProvisioning] = useState(false);
  const [qrModal, setQrModal] = useState<{ connId: number; qr: string; status: string } | null>(null);
  const [detail, setDetail] = useState<Connector | null>(null);
  const [showSlack, setShowSlack] = useState(false);
  const [slackForm, setSlackForm] = useState({ bot_token: "", signing_secret: "" });
  const [slackConnecting, setSlackConnecting] = useState(false);
  const [slackWebhook, setSlackWebhook] = useState<string | null>(null);
  const [showDiscord, setShowDiscord] = useState(false);
  const [discordToken, setDiscordToken] = useState("");
  const [discordConnecting, setDiscordConnecting] = useState(false);
  const [discordResult, setDiscordResult] = useState<{ invite_url?: string; bot_username?: string } | null>(null);
  const [showInstagram, setShowInstagram] = useState(false);
  const [instagramForm, setInstagramForm] = useState({ page_access_token: "", ig_user_id: "" });
  const [instagramConnecting, setInstagramConnecting] = useState(false);
  const [instagramResult, setInstagramResult] = useState<{ webhook_url?: string } | null>(null);
  const [showPicker, setShowPicker] = useState(false);
  // Etapa curta só para o WhatsApp Oficial, que precisa do agente na abertura.
  const [pedeAgenteCloud, setPedeAgenteCloud] = useState(false);
  const [showWebchat, setShowWebchat] = useState(false);
  const [webchatForm, setWebchatForm] = useState<WebchatForm>({ ...WEBCHAT_VAZIO });
  const [webchatSaving, setWebchatSaving] = useState(false);
  const [webchatUrl, setWebchatUrl] = useState<string | null>(null);
  const [webchatJaExiste, setWebchatJaExiste] = useState(false);

  async function load() {
    setLoading(true);
    try {
      const [c, a, m] = await Promise.all([
        // ao_vivo: o estado vem do motor, não do gravado — senão número caído
        // aparece «Conectado» e o «Escanear QR» não surge (medido 28/10/2026).
        api.get<Connector[]>("/connectors", { params: { ao_vivo: 1 } }),
        api.get<Agent[]>("/agents"),
        api.get<{ id: number; nome: string }[]>("/team/members").catch(() => ({ data: [] })),
      ]);
      setConns(c.data);
      setAgents(a.data);
      setMembers(m.data || []);
      if (!selectedAgent && a.data.length > 0) setSelectedAgent(a.data[0].id);
    } catch (e) {
      console.error(e);
      toast.error("Falha ao carregar");
    } finally {
      setLoading(false);
    }
  }

  useEffect(() => {
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Etapa 1 do caminho A (09/09/2026): um número pode existir SEM IA — só registra.
  const [provisionModo, setProvisionModo] = useState<"agente" | "registro">("agente");
  /** Abre o formulário do WhatsApp já no modo que faz sentido para esta conta.
   *
   *  🚨 Era um `useEffect` de montagem, e ele decidia ANTES de `load()` trazer os
   *  agentes: no primeiro render a lista está vazia para todo mundo, então a
   *  conta COM agente também caía em «registro» — e a trava de uma-vez-só
   *  impedia a correção depois. Decidir na abertura é determinístico. */
  function abrirProvisionWhatsApp() {
    setProvisionModo(agents.length > 0 ? "agente" : "registro");
    setShowProvision(true);
  }

  /** Agente recém-criado entra na lista e já fica escolhido — quem acabou de
   *  criar quer usar agora, não procurar o próprio nome num select. */
  function aoCriarAgente(a: Agent) {
    setAgents((lista) => [...lista, a]);
    setSelectedAgent(a.id);
  }

  async function provisionWhatsApp() {
    if (provisionModo === "agente" && !selectedAgent) {
      toast.error("Escolha um agente");
      return;
    }
    setProvisioning(true);
    try {
      const { data } = await api.post<Connector>("/connectors/whatsapp/provision", {
        agent_id: provisionModo === "agente" ? selectedAgent : null,
        modo: provisionModo,
      });
      toast.success("Instância criada — escaneie o QR");
      setShowProvision(false);
      await openQR(data.id);
      load();
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Erro ao provisionar");
    } finally {
      setProvisioning(false);
    }
  }

  async function openQR(connId: number) {
    try {
      const { data } = await api.post(`/connectors/${connId}/connect`);
      setQrModal({ connId, qr: data.qr_code || "", status: data.status });
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Erro ao conectar");
    }
  }

  async function refreshStatus(connId: number) {
    try {
      const { data } = await api.get(`/connectors/${connId}/status`);
      if (qrModal?.connId === connId) {
        if (data.status === "connected" && qrModal.status !== "connected") {
          setQrModal({ ...qrModal, status: "connected" });
          toast.success("WhatsApp conectado!");
          setTimeout(() => {
            setQrModal(null);
            load();
          }, 1400);
        } else if (data.status !== "connected") {
          setQrModal({ ...qrModal, qr: data.qr_code || qrModal.qr, status: data.status });
        }
      }
    } catch {
      // silent
    }
  }

  useEffect(() => {
    if (!qrModal) return;
    const id = setInterval(() => refreshStatus(qrModal.connId), 4000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [qrModal?.connId]);

  async function onDelete(id: number) {
    if (
      !(await confirmar({
        titulo: "Remover este canal?",
        texto: "O número sai da lista e a sessão do WhatsApp é encerrada. Para usar de novo, é preciso conectar e ler o QR outra vez.",
        confirmar: "Remover",
        perigo: true,
      }))
    )
      return;
    try {
      await api.delete(`/connectors/${id}`);
      toast.success("Canal removido");
      load();
    } catch {
      toast.error("Erro ao remover");
    }
  }

  async function connectSlack() {
    if (!selectedAgent) { toast.error("Escolha um agente"); return; }
    if (!slackForm.bot_token.trim()) { toast.error("Cole o Bot Token (xoxb-...)"); return; }
    if (!slackForm.signing_secret.trim()) { toast.error("Cole o Signing Secret (autentica os eventos do Slack)"); return; }
    setSlackConnecting(true);
    try {
      const { data } = await api.post<{ id: number; webhook_url?: string }>("/connectors", {
        agent_id: selectedAgent,
        kind: "slack",
        config: { bot_token: slackForm.bot_token.trim(), signing_secret: slackForm.signing_secret.trim() },
      });
      setSlackWebhook(data.webhook_url || null);
      toast.success("Slack conectado — configure o webhook abaixo.");
      setSlackForm({ bot_token: "", signing_secret: "" });
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Erro ao conectar o Slack");
    } finally {
      setSlackConnecting(false);
    }
  }

  async function connectInstagram() {
    if (!selectedAgent) { toast.error("Escolha um agente"); return; }
    if (!instagramForm.page_access_token.trim()) { toast.error("Cole o token de acesso da página"); return; }
    if (!instagramForm.ig_user_id.trim()) { toast.error("Cole o ID da conta profissional do Instagram"); return; }
    setInstagramConnecting(true);
    try {
      const { data } = await api.post<{ id: number; webhook_url?: string }>("/connectors", {
        agent_id: selectedAgent,
        kind: "instagram",
        config: {
          page_access_token: instagramForm.page_access_token.trim(),
          ig_user_id: instagramForm.ig_user_id.trim(),
        },
      });
      setInstagramResult({ webhook_url: data.webhook_url });
      toast.success("Instagram conectado.");
      setInstagramForm({ page_access_token: "", ig_user_id: "" });
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Erro ao conectar o Instagram");
    } finally {
      setInstagramConnecting(false);
    }
  }

  async function connectDiscord() {
    if (!selectedAgent) { toast.error("Escolha um agente"); return; }
    if (!discordToken.trim()) { toast.error("Cole o Bot Token do Discord"); return; }
    setDiscordConnecting(true);
    try {
      const { data } = await api.post<{ id: number; invite_url?: string; bot_username?: string }>("/connectors", {
        agent_id: selectedAgent,
        kind: "discord",
        config: { bot_token: discordToken.trim() },
      });
      setDiscordResult({ invite_url: data.invite_url, bot_username: data.bot_username });
      toast.success("Discord conectado — adicione o bot ao servidor abaixo.");
      setDiscordToken("");
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Erro ao conectar o Discord");
    } finally {
      setDiscordConnecting(false);
    }
  }

  // Abre o formulário do link de demonstração. Se o agente já tem um link,
  // carrega a config pra editar; senão sugere um endereço a partir do nome.
  async function abrirWebchat() {
    setShowPicker(false);
    setWebchatUrl(null);
    // Sem agente ainda: abre o formulário vazio. O campo de agente está lá
    // dentro, com a criação na própria linha, e `salvarWebchat` é quem cobra.
    if (!selectedAgent) {
      setWebchatForm({ ...WEBCHAT_VAZIO });
      setWebchatJaExiste(false);
      setShowWebchat(true);
      return;
    }
    const nome = agents.find((a) => a.id === selectedAgent)?.nome || "";
    try {
      const { data } = await api.get<{ configurado: boolean; config?: Partial<WebchatForm> }>(
        `/connectors/webchat/${selectedAgent}`,
      );
      if (data.configurado && data.config) {
        const c = data.config;
        setWebchatForm({
          slug: c.slug || "",
          titulo: c.titulo || "",
          subtitulo: c.subtitulo || "",
          saudacao: c.saudacao || "",
          cor: c.cor || "#003083",
          logo_url: c.logo_url || "",
          sugestoes: c.sugestoes?.length ? c.sugestoes : [""],
          pede_contato: !!c.pede_contato,
          limite_dia: Number(c.limite_dia) || 500,
        });
        setWebchatJaExiste(true);
      } else {
        setWebchatForm({ ...WEBCHAT_VAZIO, slug: slugificar(nome) });
        setWebchatJaExiste(false);
      }
    } catch {
      // Sem config legível: começa do zero, o formulário resolve.
      setWebchatForm({ ...WEBCHAT_VAZIO, slug: slugificar(nome) });
      setWebchatJaExiste(false);
    }
    setShowWebchat(true);
  }

  async function salvarWebchat() {
    if (!selectedAgent) {
      toast.error("Escolha um agente");
      return;
    }
    const slug = slugificar(webchatForm.slug);
    if (slug.length < 2) {
      toast.error("O endereço precisa de pelo menos 2 caracteres (ex: escola-ccda)");
      return;
    }
    setWebchatSaving(true);
    try {
      const { data } = await api.post<{ url: string }>("/connectors/webchat", {
        agent_id: selectedAgent,
        slug,
        titulo: webchatForm.titulo.trim() || null,
        subtitulo: webchatForm.subtitulo.trim() || null,
        saudacao: webchatForm.saudacao.trim() || null,
        cor: webchatForm.cor,
        logo_url: webchatForm.logo_url.trim() || null,
        sugestoes: webchatForm.sugestoes.map((s) => s.trim()).filter(Boolean),
        pede_contato: webchatForm.pede_contato,
        limite_dia: webchatForm.limite_dia,
      });
      setWebchatUrl(data.url);
      setWebchatJaExiste(true);
      toast.success(webchatJaExiste ? "Link atualizado" : "Link criado");
      load();
    } catch (err: any) {
      toast.error(err?.response?.data?.detail || "Erro ao salvar o link");
    } finally {
      setWebchatSaving(false);
    }
  }

  /** Abre o fluxo de um canal a partir do seletor.
   *
   *  🚨 NÃO valida agente. Todo formulário de canal já traz o campo (com a
   *  criação na própria linha), e o WhatsApp por QR em «Registro (sem IA)»
   *  dispensa agente. Recusar aqui devolvia a pessoa ao começo sem dizer o que
   *  fazer — e ainda sugeria que o agente fosse obrigatório, o que é falso. */
  function pickChannel(open: () => void) {
    setShowPicker(false);
    open();
  }

  const agentName = (id: number) => agents.find((a) => a.id === id)?.nome || `Agente #${id}`;
  const memberName = (id: number) =>
    id === user?.member_id ? "você" : members.find((m) => m.id === id)?.nome || `#${id}`;
  const inputCls = `w-full h-9 px-3 text-[14px] rounded-[10px] bg-white dark:bg-[#14171c] border ${FC.hair} outline-none focus:shadow-[0_0_0_2px_#003083]`;

  return (
    <div className="-mx-8 pb-10">
      <PageFrame>
        <PageHero
          title={gestor ? "Canais" : "Seus números"}
          subtitle={
            gestor
              ? "Conecte WhatsApp (oficial ou Baileys) e outros canais aos seus agentes. Cada canal fica vinculado a um agente que responde automaticamente."
              : "Os números de que você é responsável ou faz parte. Se um cair, clique em «Escanear QR» e leia o código com o celular do número."
          }
          right={
            gestor && <Button
              variant="primary"
              onClick={() => {
                // 🚨 NÃO recusar por falta de agente. Número em «Registro (sem
                // IA)» não precisa de nenhum — e era justamente esse caminho que
                // a trava bloqueava. Medido em 14/09: 10 dos 18 tenants estão
                // sem agente, ou seja, a maioria batia aqui e parava.
                setShowPicker(true);
              }}
            >
              <Plus className="w-4 h-4" /> Conectar canal
            </Button>
          }
        />

        {showProvision && (
          <Row>
            <div className="p-6 space-y-4 max-w-[560px]">
              <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>Conectar WhatsApp (Baileys)</h3>
              {/* O modo decide o que o número faz: a IA responde, ou só registra. */}
              <div className="grid grid-cols-2 gap-2">
                {([
                  ["agente", "Com agente", "A IA responde por este número."],
                  ["registro", "Somente registro", "Ninguém responde. As mensagens dos dois lados ficam no inbox e viram métrica — é o número da consultora."],
                ] as const).map(([v, titulo, desc]) => (
                  <button
                    key={v}
                    type="button"
                    onClick={() => setProvisionModo(v)}
                    className={`text-left rounded-lg border p-3 transition-colors ${provisionModo === v ? "border-[#003083] dark:border-[#5b9bff]" : `${FC.hair} hover:border-[#003083]/50`}`}
                  >
                    <div className={`text-[13px] font-medium ${FC.ink}`}>{titulo}</div>
                    <div className={`text-[11px] mt-0.5 leading-snug ${FC.sub}`}>{desc}</div>
                  </button>
                ))}
              </div>
              {provisionModo === "agente" ? (
                <label className="block">
                  <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
                </label>
              ) : (
                <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                  Sem agente. O número fica sob «Registro (sem IA)», que nunca responde. Cada número em registro é uma instância própria.
                </p>
              )}
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                Cria uma instância isolada do WhatsApp. Você vai escanear um QR code com o celular do número pra parear.
              </p>
              <div className="flex justify-end gap-2">
                <Button variant="ghost" onClick={() => setShowProvision(false)}>Cancelar</Button>
                <Button variant="primary" onClick={provisionWhatsApp} disabled={provisioning}>{provisioning ? "Criando..." : "Criar e conectar"}</Button>
              </div>
            </div>
          </Row>
        )}

        {showInstagram && (
          <Row>
            <div className="p-6 space-y-4 max-w-[620px]">
              <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>Conectar Instagram</h3>
              <label className="block">
                <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
              </label>
              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Token de acesso da página</span>
                <input type="password" value={instagramForm.page_access_token} onChange={(e) => setInstagramForm({ ...instagramForm, page_access_token: e.target.value })} placeholder="EAA..." className={`${inputCls} font-mono`} />
              </label>
              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>ID da conta profissional</span>
                <input value={instagramForm.ig_user_id} onChange={(e) => setInstagramForm({ ...instagramForm, ig_user_id: e.target.value })} placeholder="17841400000000000" className={`${inputCls} font-mono`} />
              </label>
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                A conta precisa ser <b>profissional</b> e estar ligada a uma página do Facebook, e a página precisa estar conectada ao app da Tier no Instagram. O <b>webhook já está configurado do nosso lado</b> — você não configura nada na Meta. As respostas automáticas só valem dentro da janela de 24 horas desde a última mensagem da pessoa.
              </p>
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                <b>Antes da primeira conta de cliente:</b> as permissões de Instagram do app da Tier (<span className="font-mono text-[11px]">instagram_basic</span>, <span className="font-mono text-[11px]">instagram_manage_messages</span>, <span className="font-mono text-[11px]">pages_manage_metadata</span> + <span className="font-mono text-[11px]">pages_show_list</span> ou <span className="font-mono text-[11px]">pages_read_engagement</span>) precisam estar em <b>Advanced Access</b>, aprovadas em App Review próprio — o App Review do WhatsApp não vale, a Meta aprova permissão por permissão. Em <b>Standard Access</b> a Meta não entrega o webhook e recusa o envio para quem não tem papel no app: conecta e conversa no teste interno, e falha na primeira conta real.
              </p>
              {instagramResult ? (
                <div className={`rounded-[10px] border ${FC.hair} p-3.5 bg-[#0a8f5a]/[0.04]`}>
                  <p className={`text-[13px] font-medium ${FC.ink}`}>Conectado</p>
                  <p className={`text-[12px] mt-1 ${FC.sub}`}>As mensagens desta conta já chegam no agente. O endereço abaixo é o mesmo para todos os clientes e fica no app da Tier — está aqui só para conferência.</p>
                  <div className="mt-2.5">
                    <span className={`text-[11px] ${FC.mut}`}>URL de callback (gerenciada pela Tier)</span>
                    <div className="mt-1 flex items-center gap-2">
                      <code className={`flex-1 text-[11.5px] font-mono break-all px-2 py-1.5 rounded-md bg-black/[0.04] dark:bg-white/[0.06] ${FC.ink}`}>{instagramResult.webhook_url}</code>
                      <Button variant="ghost" size="sm" onClick={() => { navigator.clipboard?.writeText(instagramResult.webhook_url || ""); toast.success("Copiado"); }}>Copiar</Button>
                    </div>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button variant="primary" onClick={() => { setShowInstagram(false); setInstagramResult(null); }}>Concluir</Button>
                  </div>
                </div>
              ) : (
                <div className="flex justify-end gap-2">
                  <Button variant="ghost" onClick={() => setShowInstagram(false)}>Cancelar</Button>
                  <Button variant="primary" onClick={connectInstagram} disabled={instagramConnecting}>{instagramConnecting ? "Validando..." : "Conectar"}</Button>
                </div>
              )}
            </div>
          </Row>
        )}

        {showSlack && (
          <Row>
            <div className="p-6 space-y-4 max-w-[620px]">
              <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>Conectar Slack</h3>
              <label className="block">
                <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
              </label>
              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Bot Token</span>
                <input type="password" value={slackForm.bot_token} onChange={(e) => setSlackForm({ ...slackForm, bot_token: e.target.value })} placeholder="xoxb-..." className={`${inputCls} font-mono`} />
              </label>
              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Signing Secret <span className="text-red-500">*</span></span>
                <input type="password" value={slackForm.signing_secret} onChange={(e) => setSlackForm({ ...slackForm, signing_secret: e.target.value })} placeholder="signing secret do Slack App" className={`${inputCls} font-mono`} />
              </label>
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                Em <b>api.slack.com/apps</b> crie um app, adicione os <b>Bot Token Scopes</b> (chat:write, im:history, channels:history), instale no workspace e copie o <b>Bot User OAuth Token</b> (xoxb-) + o <b>Signing Secret</b>.
              </p>
              {slackWebhook ? (
                <div className={`rounded-[10px] border ${FC.hair} p-3.5 bg-[#0a8f5a]/[0.04]`}>
                  <p className={`text-[13px] font-medium ${FC.ink}`}>Conectado ✓ — último passo</p>
                  <p className={`text-[12px] mt-1 ${FC.sub}`}>No Slack App → <b>Event Subscriptions</b> → ative, cole este <b>Request URL</b> e assine <b>message.channels</b> + <b>message.im</b>:</p>
                  <div className="mt-2 flex items-center gap-2">
                    <code className={`flex-1 text-[11.5px] font-mono break-all px-2 py-1.5 rounded-md bg-black/[0.04] dark:bg-white/[0.06] ${FC.ink}`}>{slackWebhook}</code>
                    <Button variant="ghost" size="sm" onClick={() => { navigator.clipboard?.writeText(slackWebhook); toast.success("Copiado"); }}>Copiar</Button>
                  </div>
                  <div className="mt-3 flex justify-end">
                    <Button variant="primary" onClick={() => { setShowSlack(false); setSlackWebhook(null); }}>Concluir</Button>
                  </div>
                </div>
              ) : (
                <div className="flex justify-end gap-2">
                  <Button variant="ghost" onClick={() => setShowSlack(false)}>Cancelar</Button>
                  <Button variant="primary" onClick={connectSlack} disabled={slackConnecting}>{slackConnecting ? "Validando..." : "Conectar"}</Button>
                </div>
              )}
            </div>
          </Row>
        )}

        {showDiscord && (
          <Row>
            <div className="p-6 space-y-4 max-w-[620px]">
              <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>Conectar Discord</h3>
              <label className="block">
                <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
              </label>
              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Bot Token</span>
                <input type="password" value={discordToken} onChange={(e) => setDiscordToken(e.target.value)} placeholder="token do bot" className={`${inputCls} font-mono`} />
              </label>
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                Em <b>discord.com/developers/applications</b> crie um app → <b>Bot</b> → ative o <b>Message Content Intent</b> (obrigatório) e copie o <b>Bot Token</b>. O agente responde a DMs e, em canais de servidor, quando for <b>@mencionado</b>.
              </p>
              {discordResult ? (
                <div className={`rounded-[10px] border ${FC.hair} p-3.5 bg-[#5865F2]/[0.05]`}>
                  <p className={`text-[13px] font-medium ${FC.ink}`}>Conectado ✓{discordResult.bot_username ? ` — ${discordResult.bot_username}` : ""}</p>
                  <p className={`text-[12px] mt-1 ${FC.sub}`}>Último passo: adicione o bot ao seu servidor. Ele fica online em ~20s. Confirme que o <b>Message Content Intent</b> está ativado no portal.</p>
                  <div className="mt-3 flex justify-end gap-2">
                    {discordResult.invite_url && (
                      <a href={discordResult.invite_url} target="_blank" rel="noreferrer">
                        <Button variant="secondary">Adicionar bot ao servidor</Button>
                      </a>
                    )}
                    <Button variant="primary" onClick={() => { setShowDiscord(false); setDiscordResult(null); }}>Concluir</Button>
                  </div>
                </div>
              ) : (
                <div className="flex justify-end gap-2">
                  <Button variant="ghost" onClick={() => setShowDiscord(false)}>Cancelar</Button>
                  <Button variant="primary" onClick={connectDiscord} disabled={discordConnecting}>{discordConnecting ? "Validando..." : "Conectar"}</Button>
                </div>
              )}
            </div>
          </Row>
        )}

        {showWebchat && (
          <Row>
            <div className="p-6 space-y-4 max-w-[620px]">
              <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>
                {webchatJaExiste ? "Editar link de demonstração" : "Criar link de demonstração"}
              </h3>
              <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
                Um endereço público onde qualquer pessoa conversa com o agente — <b>sem login, sem app e sem número</b>.
                É o jeito mais rápido de mostrar o agente pra um cliente. As conversas caem no inbox como qualquer outro canal.
              </p>

              <label className="block">
                <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
              </label>

              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Endereço do link</span>
                <div className={`flex items-center h-9 rounded-[10px] bg-white dark:bg-[#14171c] border ${FC.hair} overflow-hidden focus-within:shadow-[0_0_0_2px_#003083]`}>
                  <span className={`pl-3 text-[13px] font-mono shrink-0 select-none ${FC.mut}`}>agent.tier.finance/c/</span>
                  <input
                    value={webchatForm.slug}
                    onChange={(e) => setWebchatForm({ ...webchatForm, slug: e.target.value })}
                    onBlur={(e) => setWebchatForm({ ...webchatForm, slug: slugificar(e.target.value) })}
                    placeholder="escola-ccda"
                    className={`flex-1 min-w-0 h-full bg-transparent border-0 outline-none pr-3 text-[14px] font-mono ${FC.ink}`}
                  />
                </div>
              </label>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label className="block">
                  <span className={`text-[12px] block mb-1 ${FC.sub}`}>Título</span>
                  <input value={webchatForm.titulo} onChange={(e) => setWebchatForm({ ...webchatForm, titulo: e.target.value })} placeholder="Nome do agente" className={inputCls} />
                </label>
                <label className="block">
                  <span className={`text-[12px] block mb-1 ${FC.sub}`}>Subtítulo</span>
                  <input value={webchatForm.subtitulo} onChange={(e) => setWebchatForm({ ...webchatForm, subtitulo: e.target.value })} placeholder="Atendimento · responde na hora" className={inputCls} />
                </label>
              </div>

              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Saudação</span>
                <textarea
                  value={webchatForm.saudacao}
                  onChange={(e) => setWebchatForm({ ...webchatForm, saudacao: e.target.value })}
                  rows={2}
                  placeholder="Olá! Como posso ajudar?"
                  className={`w-full px-3 py-2 text-[14px] rounded-[10px] bg-white dark:bg-[#14171c] border ${FC.hair} outline-none resize-none focus:shadow-[0_0_0_2px_#003083] ${FC.ink}`}
                />
              </label>

              <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <label className="block">
                  <span className={`text-[12px] block mb-1 ${FC.sub}`}>Cor de destaque</span>
                  <div className={`flex items-center gap-2 h-9 px-2 rounded-[10px] bg-white dark:bg-[#14171c] border ${FC.hair}`}>
                    <input type="color" value={webchatForm.cor} onChange={(e) => setWebchatForm({ ...webchatForm, cor: e.target.value })} className="w-7 h-7 shrink-0 p-0 bg-transparent border-0 rounded-md cursor-pointer" />
                    <input value={webchatForm.cor} onChange={(e) => setWebchatForm({ ...webchatForm, cor: e.target.value })} className={`flex-1 min-w-0 bg-transparent border-0 outline-none text-[13px] font-mono ${FC.ink}`} />
                  </div>
                </label>
                <label className="block">
                  <span className={`text-[12px] block mb-1 ${FC.sub}`}>Limite de mensagens por dia</span>
                  <input
                    type="number"
                    min={1}
                    value={webchatForm.limite_dia}
                    onChange={(e) => setWebchatForm({ ...webchatForm, limite_dia: Math.max(1, Number(e.target.value) || 1) })}
                    className={inputCls}
                  />
                </label>
              </div>

              <label className="block">
                <span className={`text-[12px] block mb-1 ${FC.sub}`}>Logo <span className={FC.mut}>(URL da imagem, opcional)</span></span>
                <input value={webchatForm.logo_url} onChange={(e) => setWebchatForm({ ...webchatForm, logo_url: e.target.value })} placeholder="https://..." className={inputCls} />
              </label>

              <div>
                <span className={`text-[12px] block mb-1.5 ${FC.sub}`}>
                  Sugestões de pergunta <span className={FC.mut}>(até {WEBCHAT_MAX_SUGESTOES}, aparecem como atalhos)</span>
                </span>
                <div className="space-y-2">
                  {webchatForm.sugestoes.map((sugestao, i) => (
                    <div key={i} className="flex items-center gap-2">
                      <input
                        value={sugestao}
                        onChange={(e) => {
                          const lista = [...webchatForm.sugestoes];
                          lista[i] = e.target.value;
                          setWebchatForm({ ...webchatForm, sugestoes: lista });
                        }}
                        placeholder={i === 0 ? "Quanto custa a mensalidade?" : "Outra pergunta comum"}
                        className={inputCls}
                      />
                      {webchatForm.sugestoes.length > 1 && (
                        <button
                          type="button"
                          title="Remover"
                          onClick={() => setWebchatForm({ ...webchatForm, sugestoes: webchatForm.sugestoes.filter((_, j) => j !== i) })}
                          className={iconBtn}
                        >
                          <X className="w-3.5 h-3.5" />
                        </button>
                      )}
                    </div>
                  ))}
                </div>
                {webchatForm.sugestoes.length < WEBCHAT_MAX_SUGESTOES && (
                  <button
                    type="button"
                    onClick={() => setWebchatForm({ ...webchatForm, sugestoes: [...webchatForm.sugestoes, ""] })}
                    className={`mt-2 text-[12px] transition-colors ${FC.sub} hover:text-[#003083] dark:hover:text-[#5b9bff]`}
                  >
                    + Adicionar sugestão
                  </button>
                )}
              </div>

              <label className="flex items-start gap-2.5 cursor-pointer">
                <input
                  type="checkbox"
                  checked={webchatForm.pede_contato}
                  onChange={(e) => setWebchatForm({ ...webchatForm, pede_contato: e.target.checked })}
                  className="mt-0.5 w-4 h-4 shrink-0 accent-[#003083] cursor-pointer"
                />
                <span>
                  <span className={`block text-[13px] ${FC.ink}`}>Pedir nome e telefone antes de conversar</span>
                  <span className={`block text-[12px] ${FC.sub}`}>O visitante vira lead identificado no inbox. Sem isso, ele conversa anônimo.</span>
                </span>
              </label>

              {webchatUrl ? (
                <div className={`rounded-[10px] border ${FC.hair} p-3.5 bg-[#003083]/[0.04]`}>
                  <p className={`text-[13px] font-medium ${FC.ink}`}>Link no ar ✓</p>
                  <p className={`text-[12px] mt-1 ${FC.sub}`}>
                    Qualquer pessoa com este endereço conversa com o agente, sem login. As conversas aparecem em <b>Conversas</b>.
                  </p>
                  <div className="mt-2 flex items-center gap-2">
                    <code className={`flex-1 text-[11.5px] font-mono break-all px-2 py-1.5 rounded-md bg-black/[0.04] dark:bg-white/[0.06] ${FC.ink}`}>{webchatUrl}</code>
                    <Button variant="ghost" size="sm" onClick={() => { navigator.clipboard?.writeText(webchatUrl); toast.success("Copiado"); }}>Copiar</Button>
                  </div>
                  <div className="mt-3 flex justify-end gap-2">
                    <a href={webchatUrl} target="_blank" rel="noreferrer">
                      <Button variant="secondary">Abrir link</Button>
                    </a>
                    <Button variant="primary" onClick={() => { setShowWebchat(false); setWebchatUrl(null); }}>Concluir</Button>
                  </div>
                </div>
              ) : (
                <div className="flex justify-end gap-2">
                  <Button variant="ghost" onClick={() => setShowWebchat(false)}>Cancelar</Button>
                  <Button variant="primary" onClick={salvarWebchat} disabled={webchatSaving}>
                    {webchatSaving ? "Salvando..." : webchatJaExiste ? "Salvar alterações" : "Criar link"}
                  </Button>
                </div>
              )}
            </div>
          </Row>
        )}

        <Row last>
          {loading ? (
            <div className={`divide-y ${FC.hair}`}>
              {[0, 1, 2].map((i) => (
                <div key={i} className="flex items-center gap-3.5 px-6 py-3.5">
                  <SkeletonBar className="h-9 w-9 rounded-full shrink-0" />
                  <div className="flex-1 space-y-2">
                    <SkeletonBar className="h-3.5 w-32" />
                    <SkeletonBar className="h-3 w-44" />
                  </div>
                  <SkeletonBar className="h-3 w-20" />
                  <SkeletonBar className="h-7 w-24 rounded-md" />
                </div>
              ))}
            </div>
          ) : conns.length === 0 ? (
            // 🚨 UMA TELA SÓ, para todo mundo. Havia um ramo por `agents.length`
            // e ele fazia duas contas verem textos diferentes no mesmo lugar —
            // quem não tinha agente lia um aviso de «crie um agente primeiro»
            // que nem verdade era (o modo «Registro (sem IA)» dispensa agente).
            // Estado vazio não se divide por configuração da conta.
            <EmptyHint
              icon={Smartphone}
              text={
                gestor
                  ? 'Nenhum canal conectado. Clique em "Conectar canal" — o link de demonstração fica pronto na hora, sem cadastro nenhum.'
                  : "Nenhum número é seu ainda. Peça ao administrador para colocar você como responsável do número (em Equipe)."
              }
              className="py-16"
            />
          ) : (
            <div className={`divide-y ${FC.hair}`}>
              {conns.map((c) => {
                const status = c.config_summary?.status || "unknown";
                const meta = STATUS_META[status] || STATUS_META.unknown;
                const isCloud = c.kind === "whatsapp_cloud";
                const isWa = c.kind === "whatsapp" || c.kind === "whatsapp_cloud";
                const cm = CHANNEL_META[c.kind];
                const cs = (c.config_summary || {}) as unknown as Record<string, string | undefined>;
                // Linha secundária: WhatsApp → telefone; link de demonstração → a
                // própria URL; demais → bot/workspace ou descrição.
                const secondary = isWa
                  ? formatPhone(cs.phone)
                  : cs.url || cs.bot || cs.team || cm?.short || channelType(c.kind);
                return (
                  <div
                    key={c.id}
                    onClick={() => setDetail(c)}
                    className={`flex items-center gap-3.5 px-6 py-3.5 cursor-pointer ${FC.hover}`}
                    title="Ver detalhes do canal"
                  >
                    {/* Logo da marca do canal */}
                    <span className="flex h-9 w-9 shrink-0 items-center justify-center">
                      <ChannelLogo kind={c.kind} className="w-8 h-8" />
                    </span>

                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className={`text-[14px] font-medium truncate ${FC.ink}`}>{c.modo === "registro" ? "Somente registro" : agentName(c.agent_id)}</span>
                        {c.modo === "registro" && (
                          <span className="shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-violet-500/10 text-violet-600 dark:text-violet-400 uppercase tracking-wide">Sem IA</span>
                        )}
                        {c.modo !== "registro" && c.ia_ligada === false && (
                          <span
                            className="shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-amber-500/10 text-amber-700 dark:text-amber-400 uppercase tracking-wide"
                            title="A IA não responde por este número. As mensagens continuam chegando no Atendimento e os leads no CRM."
                          >
                            IA desligada
                          </span>
                        )}
                        {isCloud ? (
                          <span className="shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-[#003083]/[0.08] text-[#003083] dark:text-[#5b9bff] uppercase tracking-wide">Oficial</span>
                        ) : (
                          <span className={`shrink-0 text-[9px] font-semibold px-1 py-px rounded bg-[#262626]/[0.06] dark:bg-white/[0.08] uppercase tracking-wide ${FC.mut}`}>
                            {c.kind === "whatsapp" ? "Baileys" : cm?.name || c.kind}
                          </span>
                        )}
                      </div>
                      <div className={`flex items-center gap-2 mt-0.5 text-[13px] ${FC.sub}`}>
                        <span className="tabular-nums truncate">{secondary}</span>
                        {c.member_id && (
                          <span className="truncate" title="Dona do número — as conversas dele nascem atribuídas a ela (vincule em Equipe)">· de {memberName(c.member_id)}</span>
                        )}
                        {c.ativo_desde && (
                          <span className="shrink-0 tabular-nums" title={`Conectado ao Agent em ${new Date(c.ativo_desde).toLocaleString("pt-BR")}`}>
                            · desde {new Date(c.ativo_desde).toLocaleDateString("pt-BR")}
                          </span>
                        )}
                      </div>
                      {/* De quem é o chip (31/10/2026): o número do Paulo era o WhatsApp da Rebecca e
                          a regra entregava as conversas dela a ele. */}
                      {c.perfil_confere === false ? (
                        <div className="mt-0.5 text-[12px] font-medium text-red-600 dark:text-red-400 truncate" title={c.perfil_aviso || undefined}>
                          ⚠ WhatsApp no perfil «{c.perfil_whatsapp}» — confira se o número é mesmo de {c.member_id ? memberName(c.member_id) : "quem está cadastrado"}
                        </div>
                      ) : c.perfil_whatsapp ? (
                        <div className={`mt-0.5 text-[12px] truncate ${FC.mut}`} title="Nome do perfil do WhatsApp visto nas mensagens que saem por este número">
                          WhatsApp: «{c.perfil_whatsapp}»
                        </div>
                      ) : null}
                    </div>

                    {/* Status */}
                    <span className="hidden sm:inline-flex items-center gap-1.5 shrink-0 w-[180px]" title={meta.tip}>
                      <span className={`w-2 h-2 rounded-full ${meta.color}`} />
                      <span className={`text-[13px] ${FC.sub}`}>{meta.label}</span>
                    </span>

                    {/* Ações */}
                    <div className="flex items-center justify-end gap-1.5 shrink-0" onClick={(e) => e.stopPropagation()}>
                      {/* Botão «IA ligada» (10/11/2026): desligar sem perder a conexão do QR. */}
                      {gestor && c.modo !== "registro" && (
                        <span className={`mr-1 inline-flex items-center gap-2 text-[12px] font-medium whitespace-nowrap ${FC.sub}`}>
                          IA
                          <Interruptor
                            label="IA responde por este número"
                            ligado={c.ia_ligada !== false}
                            title={
                              c.ia_ligada !== false
                                ? "Ligada: a IA responde sozinha por este número. Clique para desligar sem desconectar."
                                : "Desligada: as mensagens chegam no Atendimento e os leads no CRM, mas a IA não responde. Clique para ligar."
                            }
                            onChange={async (ligar) => {
                              if (
                                !ligar &&
                                !(await confirmar({
                                  titulo: "Desligar a IA deste número?",
                                  texto: "O número continua conectado: as mensagens chegam no Atendimento e os leads continuam entrando no CRM. Só a IA para de responder.",
                                  confirmar: "Desligar a IA",
                                }))
                              )
                                return;
                              try {
                                await api.put(`/connectors/${c.id}/ia`, { ligada: ligar });
                                toast.success(ligar ? "IA ligada neste número" : "IA desligada · o número segue conectado");
                                load();
                              } catch {
                                toast.error("Não foi possível mudar a IA do número");
                              }
                            }}
                          />
                        </span>
                      )}
                      {/* Horário da IA (10/11/2026): quando a IA responde por este número. */}
                      {isCloud && (
                        <Link
                          to={`/admin/canais/modelos?numero=${c.id}`}
                          title="Modelos de mensagem: para falar primeiro com quem não escreveu nas últimas 24 h"
                          className={`inline-flex h-8 shrink-0 items-center justify-center gap-1.5 whitespace-nowrap rounded-[10px] px-2.5 text-[12px] font-medium transition-all active:scale-[0.98] border ${FC.ink} ${FC.hair} ${FC.hover}`}
                        >
                          <FileText className="w-3 h-3 shrink-0" /> Modelos
                        </Link>
                      )}
                      {gestor && c.modo !== "registro" && c.ia_ligada !== false && (
                        <Button
                          variant="secondary"
                          size="sm"
                          className="whitespace-nowrap"
                          title="Horário em que a IA responde por este número"
                          onClick={() => setHorarioDe(c)}
                        >
                          <Clock className="w-3 h-3 shrink-0" /> {rotuloHorarioIa(c.ia_horario)}
                        </Button>
                      )}
                      {gestor && (c.kind === "whatsapp" || c.kind === "whatsapp_cloud") && (
                        <Button
                          variant="secondary"
                          size="sm"
                          className="whitespace-nowrap"
                          title={
                            c.assinar_nome
                              ? "Ligado: a resposta dada pelo painel chega ao cliente com o nome de quem respondeu na frente («*Ellaine:*»). Clique para desligar."
                              : "Para número usado por várias pessoas: a resposta dada pelo painel chega ao cliente com o nome de quem respondeu na frente («*Ellaine:*»)."
                          }
                          onClick={async () => {
                            try {
                              await api.put(`/connectors/${c.id}/assinatura`, { ativo: !c.assinar_nome });
                              toast.success(c.assinar_nome ? "Respostas sem o nome" : "Respostas com o nome de quem respondeu");
                              load();
                            } catch {
                              toast.error("Não foi possível mudar a assinatura");
                            }
                          }}
                        >
                          <PenLine className="w-3 h-3 shrink-0" /> {c.assinar_nome ? "Assina com o nome ✓" : "Assinar com o nome"}
                        </Button>
                      )}
                      {c.kind === "whatsapp" && status !== "connected" && (
                        <Button variant="primary" size="sm" onClick={() => openQR(c.id)} className="whitespace-nowrap">
                          <QrCode className="w-3 h-3 shrink-0" /> Escanear QR
                        </Button>
                      )}
                      {gestor && status === "connected" && (
                        <Button
                          variant="secondary"
                          size="sm"
                          title="Desconectar"
                          className="whitespace-nowrap"
                          onClick={async () => {
                            if (!(await pedirDesconectar(c))) return;
                            try {
                              await api.post(`/connectors/${c.id}/disconnect`);
                              toast.success("Desconectado");
                              load();
                            } catch {
                              toast.error("Erro ao desconectar");
                            }
                          }}
                        >
                          <Unplug className="w-3 h-3 shrink-0" /> Desconectar
                        </Button>
                      )}
                      {gestor && (
                        <button onClick={() => onDelete(c.id)} className={`${iconBtn} hover:!text-[#E5484D] hover:!bg-[#E5484D]/[0.08]`} title="Remover canal permanentemente">
                          <Trash2 className="w-4 h-4" />
                        </button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </Row>
      </PageFrame>

      {/* Seletor de canais */}
      {pedeAgenteCloud && (
        <Row>
          <div className="p-6 space-y-4 max-w-[560px]">
            <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>WhatsApp Oficial</h3>
            <p className={`text-[12px] leading-relaxed ${FC.sub}`}>
              Este é o canal da API oficial da Meta: o número nasce ligado a um agente,
              que responde sozinho. Escolha qual — ou crie agora.
            </p>
            <label className="block">
              <CampoAgente agents={agents} value={selectedAgent} onChange={setSelectedAgent} onCriado={aoCriarAgente} />
            </label>
            <div className="flex justify-end gap-2">
              <Button variant="ghost" onClick={() => setPedeAgenteCloud(false)}>Cancelar</Button>
              <ConnectWhatsAppCloud
                agentId={selectedAgent ?? 0}
                onConnected={() => { setPedeAgenteCloud(false); load(); }}
                render={({ connect, loading }) => (
                  <Button
                    variant="primary"
                    disabled={!selectedAgent || loading}
                    onClick={() => { setPedeAgenteCloud(false); connect(); }}
                  >
                    {loading ? "Abrindo..." : "Continuar"}
                  </Button>
                )}
              />
            </div>
          </div>
        </Row>
      )}

      {showPicker && (
        <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm px-4" onClick={() => setShowPicker(false)}>
          <div className={`w-full max-w-[640px] max-h-[88vh] overflow-y-auto rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair}`} onClick={(e) => e.stopPropagation()}>
            <div className={`flex items-center gap-3 border-b ${FC.hair} px-7 py-5`}>
              <div className="flex-1 min-w-0">
                <h2 className={`text-[16px] font-medium leading-tight ${FC.ink}`}>Conectar um canal</h2>
                <p className={`text-[12px] mt-0.5 ${FC.sub}`}>Escolha por onde as conversas vão entrar</p>
              </div>
              <button onClick={() => setShowPicker(false)} className={iconBtn}><X className="h-4 w-4" /></button>
            </div>
            {/* 🚨 O AGENTE NÃO PERGUNTA AQUI. Este campo abria o seletor, antes
                de escolher canal — e quem só queria parear um número por QR lia
                aquilo como pré-requisito («tenho que criar um agente?»). O canal
                vem primeiro; cada formulário pede o agente quando precisa dele,
                e o de WhatsApp em «Registro (sem IA)» não precisa de nenhum. */}
            <div className="px-7 py-6 space-y-6">
              <div>
                <div className={`text-[11px] uppercase tracking-[0.06em] font-semibold mb-2.5 ${FC.mut}`}>Disponíveis</div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <ChannelCard
                    icon={CHANNEL_META.webchat.Icon}
                    name={CHANNEL_META.webchat.name}
                    desc={CHANNEL_META.webchat.short}
                    badge="Demo"
                    onClick={abrirWebchat}
                  />
                  <ConnectWhatsAppCloud
                    agentId={selectedAgent ?? 0}
                    onConnected={() => { setShowPicker(false); load(); }}
                    render={({ connect, loading }) => (
                      <ChannelCard
                        icon={CHANNEL_META.whatsapp_cloud.Icon}
                        name={CHANNEL_META.whatsapp_cloud.name}
                        desc={CHANNEL_META.whatsapp_cloud.short}
                        badge="Meta"
                        loading={loading}
                        onClick={() => {
                          // A API oficial da Meta amarra o número a um agente na
                          // própria abertura, então aqui ele é mesmo necessário —
                          // mas isso vira uma ETAPA, não um «não».
                          if (!selectedAgent) { setShowPicker(false); setPedeAgenteCloud(true); return; }
                          setShowPicker(false);
                          connect();
                        }}
                      />
                    )}
                  />
                  <ChannelCard
                    icon={CHANNEL_META.whatsapp.Icon}
                    name={CHANNEL_META.whatsapp.name}
                    desc={CHANNEL_META.whatsapp.short}
                    badge="QR"
                    onClick={() => pickChannel(abrirProvisionWhatsApp)}
                  />
                  <ChannelCard
                    icon={CHANNEL_META.slack.Icon}
                    name={CHANNEL_META.slack.name}
                    desc={CHANNEL_META.slack.short}
                    onClick={() => pickChannel(() => { setSlackWebhook(null); setShowSlack(true); })}
                  />
                  <ChannelCard
                    icon={CHANNEL_META.discord.Icon}
                    name={CHANNEL_META.discord.name}
                    desc={CHANNEL_META.discord.short}
                    onClick={() => pickChannel(() => { setDiscordResult(null); setShowDiscord(true); })}
                  />
                  <ChannelCard
                    icon={CHANNEL_META.instagram.Icon}
                    name={CHANNEL_META.instagram.name}
                    desc={CHANNEL_META.instagram.short}
                    badge="Meta"
                    onClick={() => pickChannel(() => { setInstagramResult(null); setShowInstagram(true); })}
                  />
                </div>
              </div>

              <div>
                <div className={`text-[11px] uppercase tracking-[0.06em] font-semibold mb-2.5 ${FC.mut}`}>Em breve</div>
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <ChannelCard icon={CHANNEL_META.telegram.Icon} name={CHANNEL_META.telegram.name} desc={CHANNEL_META.telegram.short} disabled />
                  <ChannelCard icon={CHANNEL_META.email.Icon} name={CHANNEL_META.email.name} desc={CHANNEL_META.email.short} disabled />
                </div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* QR Modal */}
      {qrModal &&
        (() => {
          const isConnected = qrModal.status === "connected";
          const isConnecting = qrModal.status === "connecting";
          const qrSrc = qrModal.qr ? (qrModal.qr.startsWith("data:") ? qrModal.qr : `data:image/png;base64,${qrModal.qr}`) : "";
          const steps = [
            "Abra o WhatsApp no seu celular",
            "Toque em Configurações → Aparelhos conectados",
            "Toque em Conectar um aparelho",
            "Aponte a câmera para o código ao lado",
          ];
          return (
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm px-4">
              <div className={`w-full max-w-[760px] overflow-hidden rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair}`}>
                <div className={`flex items-center gap-3 border-b ${FC.hair} px-6 py-4`}>
                  <div className="flex h-9 w-9 items-center justify-center"><WhatsAppIcon className="h-7 w-7" /></div>
                  <div className="flex-1 min-w-0">
                    <h2 className={`text-[15px] font-medium leading-tight ${FC.ink}`}>Conectar WhatsApp</h2>
                    <p className={`text-[12px] ${FC.sub}`}>Pareie escaneando o código — leva segundos</p>
                  </div>
                  <button onClick={() => setQrModal(null)} className={iconBtn}><X className="h-4 w-4" /></button>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-[1fr_280px]">
                  <div className="order-2 px-6 py-6 sm:order-1">
                    <div className={`mb-4 inline-flex items-center gap-1.5 rounded-full bg-[#262626]/[0.06] px-2.5 py-1 text-[11px] font-medium ${FC.sub}`}>
                      <Smartphone className="h-3 w-3" /> No seu celular
                    </div>
                    <ol className="space-y-3">
                      {steps.map((s, i) => (
                        <li key={i} className="flex items-start gap-3">
                          <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-[#003083]/10 text-[11px] font-semibold text-[#003083] dark:text-[#5b9bff]">{i + 1}</span>
                          <span className={`text-[13px] leading-snug ${FC.ink}`}>{s}</span>
                        </li>
                      ))}
                    </ol>
                    <div className={`mt-6 flex items-center gap-2 border-t ${FC.hair} pt-4`}>
                      {isConnected ? (
                        <>
                          <span className="flex h-5 w-5 items-center justify-center rounded-full bg-[#0a8f5a]"><Check className="h-3 w-3 text-white" strokeWidth={3} /></span>
                          <span className="text-[13px] font-medium text-[#0a8f5a]">Conectado com sucesso!</span>
                        </>
                      ) : isConnecting ? (
                        <>
                          <Loader2 className="h-4 w-4 animate-spin text-[#003083] dark:text-[#5b9bff]" />
                          <span className={`text-[13px] font-medium ${FC.ink}`}>Conectando…</span>
                        </>
                      ) : (
                        <>
                          <span className="relative flex h-2.5 w-2.5">
                            <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-[#F5A300] opacity-60" />
                            <span className="relative inline-flex h-2.5 w-2.5 rounded-full bg-[#F5A300]" />
                          </span>
                          <span className={`text-[13px] font-medium ${FC.ink}`}>Aguardando leitura</span>
                          <span className={`ml-auto text-[11px] ${FC.sub}`}>atualiza sozinho</span>
                        </>
                      )}
                    </div>
                  </div>

                  <div className={`order-1 flex items-center justify-center border-b ${FC.hair} bg-[#F9F9F9] dark:bg-[#16191f] p-6 sm:order-2 sm:border-b-0 sm:border-l`}>
                    <div className="relative">
                      <div className={`relative rounded-2xl bg-white p-3 shadow-sm ring-1 ring-[#EDEDED]`}>
                        <span className="pointer-events-none absolute left-1 top-1 h-4 w-4 rounded-tl-lg border-l-2 border-t-2 border-[#262626]/20 dark:border-white/20" />
                        <span className="pointer-events-none absolute right-1 top-1 h-4 w-4 rounded-tr-lg border-r-2 border-t-2 border-[#262626]/20 dark:border-white/20" />
                        <span className="pointer-events-none absolute bottom-1 left-1 h-4 w-4 rounded-bl-lg border-b-2 border-l-2 border-[#262626]/20 dark:border-white/20" />
                        <span className="pointer-events-none absolute bottom-1 right-1 h-4 w-4 rounded-br-lg border-b-2 border-r-2 border-[#262626]/20 dark:border-white/20" />
                        <div className="relative h-[208px] w-[208px] overflow-hidden rounded-lg">
                          {qrSrc ? (
                            <img src={qrSrc} alt="QR Code WhatsApp" className={`h-[208px] w-[208px] transition-all duration-300 ${isConnected || isConnecting ? "scale-95 opacity-20 blur-sm" : ""}`} />
                          ) : (
                            <div className={`flex h-[208px] w-[208px] flex-col items-center justify-center gap-2 ${FC.mut}`}>
                              <Loader2 className="h-5 w-5 animate-spin" />
                              <span className="text-[12px]">Gerando código…</span>
                            </div>
                          )}
                          {isConnected && (
                            <div className="absolute inset-0 flex items-center justify-center">
                              <span className="flex h-14 w-14 items-center justify-center rounded-full bg-[#0a8f5a] shadow-lg"><Check className="h-7 w-7 text-white" strokeWidth={3} /></span>
                            </div>
                          )}
                          {isConnecting && (
                            <div className="absolute inset-0 flex items-center justify-center"><Loader2 className="h-8 w-8 animate-spin text-[#003083] dark:text-[#5b9bff]" /></div>
                          )}
                        </div>
                      </div>
                      <p className={`mt-3 text-center text-[11px] ${FC.sub}`}>O código se renova automaticamente</p>
                    </div>
                  </div>
                </div>
              </div>
            </div>
          );
        })()}

      {/* Modal de detalhes do canal */}
      {detail &&
        (() => {
          const ag = agents.find((a) => a.id === detail.agent_id);
          const cs = detail.config_summary || {};
          const st = cs.status || "unknown";
          const m = STATUS_META[st] || STATUS_META.unknown;
          const isCloud = detail.kind === "whatsapp_cloud";
          const isWa = detail.kind === "whatsapp" || detail.kind === "whatsapp_cloud";
          const cmD = CHANNEL_META[detail.kind];
          const csx = cs as unknown as Record<string, string | undefined>;
          const comoFunciona = isCloud
            ? "Canal oficial via Meta Cloud API. Mensagens chegam pelo webhook da Meta e o agente responde com o token (System User). Não usa QR — conecta via Login Facebook (Embedded Signup)."
            : detail.kind === "whatsapp"
            ? "Canal via Baileys (WhatsApp Web). Pareado por QR Code; o número fica vinculado como um aparelho. Passa pelo Tier Engine (whats.tier.finance)."
            : detail.kind === "slack"
            ? "Canal Slack via Events API. As mensagens chegam por webhook autenticado (HMAC) e o agente responde com o Bot Token no seu workspace."
            : detail.kind === "discord"
            ? "Canal Discord via Gateway (websocket). O bot responde a DMs e, em canais de servidor, quando é @mencionado. Requer o Message Content Intent ativo no portal."
            : "Canal conectado ao agente.";
          return (
            <div className="fixed inset-0 z-50 flex items-center justify-center bg-black/40 backdrop-blur-sm px-4" onClick={() => setDetail(null)}>
              <div className={`w-full max-w-[560px] overflow-hidden rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair}`} onClick={(e) => e.stopPropagation()}>
                <div className={`flex items-center gap-3 border-b ${FC.hair} px-6 py-4`}>
                  <div className="flex h-9 w-9 items-center justify-center"><ChannelLogo kind={detail.kind} className="h-7 w-7" /></div>
                  <div className="flex-1 min-w-0">
                    <h2 className={`text-[15px] font-medium leading-tight truncate ${FC.ink}`}>{ag?.nome || `Agente #${detail.agent_id}`}</h2>
                    <p className={`text-[12px] ${FC.sub}`}>{cs.tipo || channelType(detail.kind)}</p>
                  </div>
                  <span className="inline-flex items-center gap-1.5 mr-1" title={m.tip}>
                    <span className={`w-2 h-2 rounded-full ${m.color}`} /><span className={`text-[12px] ${FC.sub}`}>{m.label}</span>
                  </span>
                  <button onClick={() => setDetail(null)} className={iconBtn}><X className="h-4 w-4" /></button>
                </div>
                <div className="px-6 py-5 space-y-5">
                  {/* Conexão */}
                  <div>
                    <div className={`text-[11px] uppercase tracking-[0.06em] font-semibold mb-2 ${FC.ink}`}>Conexão</div>
                    <div className="grid grid-cols-2 gap-x-4 gap-y-3 text-[13px]">
                      <div>
                        <div className={`text-[11px] ${FC.sub}`}>{isWa ? "Telefone" : "Conta"}</div>
                        <div className={`tabular-nums ${FC.ink}`}>{isWa ? formatPhone(cs.phone) : csx.bot || csx.team || "—"}</div>
                      </div>
                      <div>
                        <div className={`text-[11px] ${FC.sub}`}>Tipo</div>
                        <div className="flex items-center gap-1.5">
                          <span className={FC.ink}>{isWa ? (isCloud ? "Oficial" : "Não-oficial") : cmD?.name || detail.kind}</span>
                          <span className={`text-[10px] font-medium px-1.5 py-0.5 rounded ${isCloud ? "bg-[#003083]/[0.08] text-[#003083]" : "bg-[#262626]/[0.06] " + FC.mut}`}>{isWa ? (isCloud ? "Meta Cloud API" : "Baileys") : cs.transporte || "Bot"}</span>
                        </div>
                      </div>
                      <div>
                        <div className={`text-[11px] ${FC.sub}`}>Status</div>
                        <div className="inline-flex items-center gap-1.5" title={m.tip}><span className={`w-2 h-2 rounded-full ${m.color}`} /><span className={FC.ink}>{m.label}</span></div>
                      </div>
                      <div><div className={`text-[11px] ${FC.sub}`}>Ativo desde</div><div className={`tabular-nums ${FC.ink}`} title="Quando o número foi conectado ao Agent">{detail.ativo_desde ? new Date(detail.ativo_desde).toLocaleString("pt-BR") : "—"}</div></div>
                      <div><div className={`text-[11px] ${FC.sub}`}>Último evento</div><div className={`tabular-nums ${FC.ink}`}>{detail.last_event_at ? new Date(detail.last_event_at).toLocaleString("pt-BR") : "—"}</div></div>
                    </div>
                  </div>

                  {/* 14/11/2026 — ligações pelo WhatsApp oficial (nasce ligado; aqui desliga). */}
                  {isCloud && <LigacoesDoNumero connectorId={detail.id} gestor={gestor} />}

                  {/* Técnico */}
                  <div>
                    <div className={`text-[11px] uppercase tracking-[0.06em] font-semibold mb-2 ${FC.ink}`}>Detalhes técnicos</div>
                    <div className="grid grid-cols-2 gap-x-4 gap-y-3 text-[13px]">
                      <div className="col-span-2"><div className={`text-[11px] ${FC.sub}`}>Transporte</div><div className={FC.sub}>{cs.transporte || channelType(detail.kind)}</div></div>
                      {cs.host && <CodeField label="Host" value={cs.host} />}
                      {cs.pareamento && <div><div className={`text-[11px] ${FC.sub}`}>Pareamento</div><div className={`text-[12px] ${FC.sub}`}>{cs.pareamento}</div></div>}
                      {isCloud ? (
                        <>
                          <CodeField label="Phone Number ID" value={cs.phone_number_id || "—"} />
                          <CodeField label="WABA ID" value={cs.waba_id || "—"} />
                          <div><div className={`text-[11px] ${FC.sub}`}>Token</div><div className={FC.sub}>{cs.tem_token ? "✓ configurado" : "—"}</div></div>
                          {cs.janela && <div className="col-span-2"><div className={`text-[11px] ${FC.sub}`}>Janela de mensagem</div><div className={`text-[12px] ${FC.sub}`}>{cs.janela}</div></div>}
                        </>
                      ) : detail.kind === "whatsapp" ? (
                        <CodeField label="Instância (Engine)" value={cs.instance_id || "—"} full />
                      ) : null}
                      {cs.webhook && <CodeField label="Webhook de entrada" value={cs.webhook} full />}
                    </div>
                  </div>

                  {/* Vínculo + como funciona */}
                  <div>
                    <div className={`text-[11px] uppercase tracking-[0.06em] font-semibold mb-2 ${FC.ink}`}>Agente vinculado</div>
                    <div className="flex items-center justify-between gap-2 text-[13px]">
                      <span className={FC.ink}>{ag?.nome || `Agente #${detail.agent_id}`}</span>
                      <a href="/admin/agentes" className="text-[12px] text-[#003083] hover:underline">Ver / editar instruções →</a>
                    </div>
                    <p className={`text-[12px] leading-snug mt-2 ${FC.sub}`}>{comoFunciona}</p>
                  </div>
                </div>
                <div className={`flex items-center justify-end gap-2 border-t ${FC.hair} px-6 py-4`}>
                  {detail.kind === "whatsapp" && st !== "connected" && (
                    <Button variant="primary" size="sm" onClick={() => { setDetail(null); openQR(detail.id); }}><QrCode className="w-3 h-3" /> Escanear QR</Button>
                  )}
                  {gestor && st === "connected" && (
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={async () => {
                        if (!(await pedirDesconectar(detail))) return;
                        try {
                          await api.post(`/connectors/${detail.id}/disconnect`);
                          toast.success("Desconectado");
                          setDetail(null);
                          load();
                        } catch {
                          toast.error("Erro ao desconectar");
                        }
                      }}
                    >
                      <Unplug className="w-3 h-3" /> Desconectar
                    </Button>
                  )}
                </div>
              </div>
            </div>
          );
        })()}
      {horarioDe && (
        <HorarioIaJanela
          conn={horarioDe}
          onFechar={() => setHorarioDe(null)}
          onSalvo={() => {
            setHorarioDe(null);
            load();
          }}
        />
      )}
      {janelaConfirmar}
    </div>
  );
}
