import { useCallback, useEffect, useMemo, useRef, useState, type ReactNode, type ComponentType } from "react";
import { createPortal } from "react-dom";
import { AnimatePresence, motion } from "framer-motion";
import toast from "react-hot-toast";
import {
  Check, CheckCheck, CircleAlert, MessageSquare, MessageSquareDot, MessageSquarePlus, RefreshCw, X, User, Hand, Bot, CheckCircle2, Trash2, Inbox, ArrowUp,
  AtSign, Users, Clock, Hourglass, Tag, ChevronDown, PanelRightClose, PanelRightOpen, PanelLeftClose, PanelLeftOpen, Search, Zap,
  Paperclip, ExternalLink, ArrowUpRight, Copy, GraduationCap, UserPlus, Smartphone, Mic, FileText,
  CalendarDays, Columns2, Layers, Phone, Pin, PinOff, EllipsisVertical, ListChecks, Square, SquareCheck, Reply, Pencil, Download,
  Forward, Ban, Star, StarOff, CalendarPlus, IdCard,
} from "lucide-react";
import { pedirLigacao } from "@/components/inbox/LigacoesWhatsApp";

import { api } from "@/lib/api";
import CannedPicker from "@/components/CannedPicker";
import MidiaDaMensagem, { linkificar, type Anexo } from "@/components/inbox/MidiaDaMensagem";
import TarefasCrm from "@/components/inbox/TarefasCrm";
import { BarraDeReacao, ChipsDeReacao, EmojisDoMenu, type Reacoes } from "@/components/inbox/Reacoes";
import { BotaoEditar, EditorDoBalao, podeEditarMensagem } from "@/components/inbox/Edicao";
import { BotaoResponder, CitacaoNoBalao, FaixaRespondendo, autorDaCitacao, podeCitar, trechoDoBalao, type Citacao } from "@/components/inbox/Citacao";
import NovaConversa from "@/components/inbox/NovaConversa";
import { EtiquetasDeMencao, ListaDeMencoes, MiniAvatar, useMencoes } from "@/components/inbox/Mencoes";
import { COR_FORA_DA_LISTA, SeletorDeEtiquetas, type Etiqueta } from "@/components/inbox/Etiquetas";
import NumeroNaLateral, { tituloComNumero, type InfoNumero } from "@/components/inbox/NumeroNaLateral";
import { MenuDaConversa, type AcaoDaConversa } from "@/components/inbox/MenuDaConversa";
import EncaminharMensagem, { type DestinoDeEncaminhar, type ResultadoDeEncaminhar } from "@/components/inbox/EncaminharMensagem";
import { usePresenca } from "@/lib/presenca";
import { atalhosLigados, pedirAoCrm, telefoneParaOCrm, type CardDoContato } from "@/lib/atalhosDoCrm";
import { BordaArrastavel, useLarguraArrastavel } from "@/components/inbox/BordaArrastavel";
import { BOTAO_COMPOSITOR, EmojiBotao, tempo, useGravadorVoz } from "@/components/inbox/Compositor";
import { Button, btnPrimary, iconBtn, EmptyHint, SkeletonBar, FC, Select, campoCls, rotuloCls, useConfirmar } from "@/components/ds/fc";

/** Onde fica guardado «contato ao lado/por cima» escolhido pela pessoa (v2 desde 16/11/2026). */
const CHAVE_CONTATO = "ta-conversas-contato-v2";

const STATUS_META: Record<string, { label: string; cls: string; dot: string }> = {
  active: { label: "IA ativa", cls: "bg-[#0a8f5a]/[0.12] text-[#0a8f5a]", dot: "bg-[#0a8f5a]" },
  handed_off: { label: "Humano no controle", cls: "bg-[#003083]/[0.10] text-[#003083] dark:bg-[#5b9bff]/[0.16] dark:text-[#8ab4ff]", dot: "bg-[#003083] dark:bg-[#5b9bff]" },
  closed: { label: "Resolvida", cls: "bg-[#262626]/[0.06] text-[#262626]/[0.56] dark:bg-white/[0.06] dark:text-[#8b93a0]", dot: "bg-[#262626]/30 dark:bg-white/30" },
};

function StatusBadge({ status }: { status: string }) {
  const m = STATUS_META[status] || STATUS_META.active;
  return <span className={`text-[10px] font-medium px-1.5 py-0.5 rounded-full ${m.cls}`}>{m.label}</span>;
}

const PRIORITY_META: Record<string, { label: string; tint: string }> = {
  none: { label: "Nenhuma", tint: "#697386" },
  low: { label: "Baixa", tint: "#0a8f5a" },
  medium: { label: "Média", tint: "#003083" },
  high: { label: "Alta", tint: "#9a6700" },
  urgent: { label: "Urgente", tint: "#E5484D" },
};
// 09/11/2026 (M7): ponto na cor do nível em cada opção (as mesmas cores do selo do topo da
// conversa); «Nenhuma» é um anel vazio.
const PRIORITY_OPTS = (["none", "low", "medium", "high", "urgent"] as const).map((v) => ({
  value: v,
  label: PRIORITY_META[v].label,
  icon:
    v === "none" ? (
      <span className="h-2.5 w-2.5 shrink-0 rounded-full border-[1.5px] border-[#697386]/60" />
    ) : (
      <span className="h-2.5 w-2.5 shrink-0 rounded-full" style={{ background: PRIORITY_META[v].tint }} />
    ),
}));

function PriorityBadge({ priority }: { priority: string }) {
  if (!priority || priority === "none") return null;
  const m = PRIORITY_META[priority] || PRIORITY_META.none;
  return (
    <span className="text-[10px] font-medium px-1.5 py-0.5 rounded-full" style={{ backgroundColor: m.tint + "1F", color: m.tint }}>
      {m.label}
    </span>
  );
}

// ActionMenu — dropdown de AÇÃO no padrão DS (h-8, igual aos botões da barra).
// Substitui o <select> nativo do SO (que abre o popup feio do browser) por um
// trigger "secondary" + painel flutuante no mesmo estilo do <Select> do fc.tsx.
function ActionMenu({
  label,
  icon,
  items,
  title,
}: {
  label: string;
  icon?: ReactNode;
  title?: string;
  items: { label: ReactNode; onSelect: () => void }[];
}) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const onDoc = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", onDoc);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDoc);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);
  return (
    <div ref={ref} className="relative">
      <button
        type="button"
        title={title}
        onClick={() => setOpen((o) => !o)}
        className={`h-8 px-3 rounded-[10px] text-[12px] font-medium inline-flex items-center justify-center gap-1.5 ${FC.ink} border ${FC.hair} ${FC.hover} transition-all active:scale-[0.98] ${
          open ? "shadow-[0_0_0_2px_#003083]" : ""
        }`}
      >
        {icon}
        {label}
        <ChevronDown className={`w-3.5 h-3.5 ${FC.mut} transition-transform ${open ? "rotate-180" : ""}`} />
      </button>
      <AnimatePresence>
        {open && (
          <motion.div
            initial={{ opacity: 0, y: -4, scale: 0.98 }}
            animate={{ opacity: 1, y: 0, scale: 1 }}
            exit={{ opacity: 0, y: -4, scale: 0.98 }}
            transition={{ duration: 0.16, ease: [0.4, 0, 0.2, 1] }}
            className={`absolute z-50 left-0 mt-1 min-w-[220px] w-max max-w-[360px] origin-top rounded-[10px] border ${FC.hair} bg-white dark:bg-[#14171c] p-1 shadow-[0_8px_28px_rgba(0,0,0,0.12)]`}
          >
            {items.length === 0 ? (
              <div className={`px-3 py-2 text-[13px] ${FC.mut}`}>Nenhuma opção</div>
            ) : (
              items.map((it, i) => (
                <button
                  key={i}
                  type="button"
                  onClick={() => {
                    it.onSelect();
                    setOpen(false);
                  }}
                  className={`w-full h-8 px-3 rounded-[10px] inline-flex items-center gap-1.5 text-[12px] text-left whitespace-nowrap ${FC.ink} hover:bg-black/[0.04] dark:hover:bg-white/[0.05] transition-colors`}
                >
                  {it.label}
                </button>
              ))
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

interface Conversation {
  id: number;
  agent_id: number;
  agent_nome?: string | null;
  connector_kind: string | null;
  external_id: string;
  contact_name: string | null;
  status: string;
  msg_count: number;
  last_message_at: string | null;
  last_preview: string | null;
  // 13/11/2026 (CCDA): mensagens do contato que ninguém da equipe viu ainda
  nao_lidas?: number;
  // 16/11/2026 (CCDA): desde quando a família espera resposta (falou por último, ninguém respondeu)
  aguardando_desde?: string | null;
  // 02/12/2026: fixada no topo por quem está vendo (cada pessoa fixa as suas, como no WhatsApp)
  fixada?: boolean;
  tags: string[];
  assigned_to: string | null;
  assigned_member_id: number | null;
  csat_state: string;
  csat_score: number | null;
  snoozed_until: string | null;
  priority: string;
  team_id: number | null;
  crm_opportunity_id?: number | null;
  /** Etapa 1 do caminho A: por qual número a conversa entrou. */
  connector_id?: number | null;
  canal_rotulo?: string | null;
  canal_modo?: "agente" | "registro" | null;
  /** 09/11/2026 (M7): quando a conversa foi criada e quem responde por ela. */
  started_at?: string | null;
  responsavel_member_id?: number | null;
  responsavel_origem?: "atribuida" | "numero" | null;
  /** 09/11/2026 (M7): nome do contato no CRM, pelo número. `contact_name` é o apelido do WhatsApp. */
  crm_nome?: string | null;
  /** Nome salvo na agenda do celular do número (o mesmo do WhatsApp Web). */
  agenda_nome?: string | null;
  /** Telefone por trás de um código oculto (`@lid`), quando o WhatsApp já o revelou. */
  telefone_oculto?: string | null;
}

interface Team {
  id: number;
  name: string;
}

interface Member {
  id: number;
  nome: string;
  role: string;
  online: boolean;
  status: string;
  /** 09/11/2026 (M7): para o cartão do número na lateral. */
  cargo?: string | null;
  avatar_url?: string | null;
  numeros?: { id: number; rotulo: string; modo: string; status: string; compartilhado?: boolean }[];
}

/** Cadastro de número do tenant (`GET /connectors`): de quem é, uso e conexão. */
interface ConectorDaLateral {
  id: number;
  agent_id: number;
  kind: string;
  enabled: boolean;
  modo?: string | null;
  member_id?: number | null;
  config_summary?: { phone?: string; status?: string } | null;
}

type Attachment = Anexo;

const EXT_POR_MIME: Record<string, string> = {
  "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp", "image/gif": "gif",
  "audio/ogg": "ogg", "audio/mpeg": "mp3", "audio/mp4": "m4a", "audio/aac": "aac", "audio/amr": "amr",
  "video/mp4": "mp4", "video/3gpp": "3gp", "application/pdf": "pdf",
};
const EXT_POR_TIPO: Record<string, string> = { image: "jpg", audio: "ogg", video: "mp4", sticker: "webp", document: "bin" };
const NOME_POR_TIPO: Record<string, string> = { image: "foto", audio: "audio", video: "video", sticker: "figurinha", document: "documento" };

/** Nome do arquivo baixado — o mesmo critério do servidor (`nome_para_baixar`): o do documento quando
 *  existe; senão «foto-123.jpg». O cabeçalho do servidor não chega aqui (outro domínio, sem expose). */
function nomeParaBaixar(a: Attachment, messageId: number, indice: number): string {
  const nome = (a.name || "").trim().replace(/[/\\]/g, "_");
  if (nome) return nome.slice(0, 180);
  const mime = (a.mime || "").split(";")[0].trim().toLowerCase();
  const daUrl = (a.url || "").split("?")[0].split("/").pop() || "";
  const ext = EXT_POR_MIME[mime] || (daUrl.includes(".") ? daUrl.split(".").pop() : "") || EXT_POR_TIPO[a.kind] || "bin";
  return `${NOME_POR_TIPO[a.kind] || "arquivo"}-${messageId}${indice ? `-${indice + 1}` : ""}.${ext}`;
}

interface Message {
  id: number;
  role: string;
  content: string | null;
  model_used: string | null;
  created_at: string;
  attachments_json?: Attachment[] | null;
  /** Etapa 2 do caminho A: qual pessoa mandou a mensagem humana (painel ou celular). */
  member_id?: number | null;
  /** 21/10/2026 — com chave do WhatsApp dá para reagir; reações já feitas. */
  wa_message_id?: string | null;
  reacoes_json?: Reacoes;
  /** 21/10/2026 — edição: só a resposta própria, enviada pelo painel (`wa_from_me`). */
  wa_from_me?: boolean | null;
  editada_em?: string | null;
  /** 13/11/2026 — número oficial: o que a Meta disse desta mensagem nossa (+ o motivo da falha). */
  entrega?: "enviada" | "entregue" | "lida" | "falhou" | null;
  entrega_erro?: string | null;
  /** 09/12/2026 — responder citando: o balão que esta mensagem cita. */
  citacao_json?: Citacao;
  /** 09/12/2026 — «Apagar para todos»: o contato vê «mensagem apagada»; a equipe ainda vê o texto. */
  apagada_em?: string | null;
  apagada_por?: { member_id?: number | null; nome?: string | null; em?: string } | null;
  /** 09/12/2026 — chegou aqui pelo «Encaminhar» do painel. */
  encaminhada?: boolean | null;
  /** 18/12/2026 — a resposta da IA como saiu no WhatsApp: um texto por mensagem enviada, já formatado. */
  baloes_json?: string[] | null;
}

/** 18/12/2026 (CCDA, Augusto: «tem que ficar fiel ao WhatsApp») — o que a resposta da IA mostra: as mensagens
 *  que de fato saíram (`baloes_json`), uma por balão. Sem elas (resposta antiga, editada ou apagada), o texto
 *  gravado, inteiro, como antes. */
function baloesDaResposta(m: Message): string[] | null {
  if (m.role !== "assistant" || m.editada_em || m.apagada_em || !Array.isArray(m.baloes_json)) return null;
  const textos = m.baloes_json.filter((t): t is string => typeof t === "string" && t.trim() !== "");
  return textos.length ? textos : null;
}

/** O WhatsApp aceita apagar para todos até ~2 dias e 12 h; o corte do servidor é 48 h (`JANELA_APAGAR`). */
const JANELA_APAGAR_MS = 48 * 3600 * 1000;

/** 09/12/2026 — fixadas no topo da conversa (da equipe) e favoritas (de quem está vendo). Só no painel. */
type Fixada = { message_id: number; trecho: string; role: string; por_nome?: string | null; marcada_em?: string | null };
type Marcadas = { favoritas: number[]; fixadas: Fixada[] };
const SEM_MARCAS: Marcadas = { favoritas: [], fixadas: [] };

function msDesde(iso: string | null | undefined): number {
  if (!iso) return Number.POSITIVE_INFINITY;
  const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`;
  const t = new Date(norm).getTime();
  return Number.isFinite(t) ? Date.now() - t : Number.POSITIVE_INFINITY;
}

/** Tiques como no WhatsApp: ✓ enviada · ✓✓ entregue · ✓✓ azul lida · «Não entregue» com o motivo. */
function TiqueDeEntrega({ estado, erro }: { estado?: Message["entrega"]; erro?: string | null }) {
  if (!estado) return null;
  if (estado === "falhou") {
    return (
      <span className="inline-flex items-center gap-0.5 text-red-600 dark:text-red-400" title={erro || "A Meta não entregou"}>
        <CircleAlert className="w-3 h-3" /> Não entregue
      </span>
    );
  }
  if (estado === "enviada") return <span title="Enviada"><Check className="w-3 h-3" /></span>;
  return (
    <span title={estado === "lida" ? "Lida" : "Entregue"} className={estado === "lida" ? "text-[#53bdeb]" : undefined}>
      <CheckCheck className="w-3 h-3" />
    </span>
  );
}

/** 16/11/2026 (CCDA): a família falou por último e ninguém respondeu — e a conversa não está resolvida. */
function aguardando(c: { aguardando_desde?: string | null; status: string }): boolean {
  return !!c.aguardando_desde && c.status !== "closed";
}

/** Quantas conversas vêm por vez; o resto vem em «Carregar mais». */
const POR_PAGINA = 200;

/** Os números da lateral, contados no servidor sobre TODAS as conversas que a pessoa enxerga
 *  (25/11/2026, CCDA). A tela contava só as 200 carregadas: num dia de disparo o número oficial
 *  ocupava 182 delas, o da Karolaine mostrava 3 de 69 e os outros números sumiam da lateral. */
interface Resumo {
  total: number;
  nao_lidas: number;
  aguardando: number;
  nao_atendidas: number;
  canais: { canal: string; total: number; nao_lidas: number }[];
  numeros: { rotulo: string; connector_ids: number[]; modo: string; total: number; nao_lidas: number }[];
  agentes: { id: number; nome: string | null; total: number; nao_lidas: number }[];
  etiquetas: { nome: string; total: number; nao_lidas: number }[];
  times: { id: number; total: number; nao_lidas: number }[];
  /** Relógio do servidor (UTC) quando o resumo foi calculado — o corte do «marcar como lidas». */
  agora?: string;
}

/** Sem repetir: o primeiro vale (a página recarregada é mais nova que a antiga). */
function semRepetir(lista: Conversation[]): Conversation[] {
  const vistos = new Set<number>();
  return lista.filter((c) => (vistos.has(c.id) ? false : (vistos.add(c.id), true)));
}

/** Fixadas primeiro, depois a última mensagem mais nova — a ordem do servidor (02/12/2026: fixadas). */
function porData(lista: Conversation[]): Conversation[] {
  return [...lista].sort((a, b) => {
    if (!!a.fixada !== !!b.fixada) return a.fixada ? -1 : 1;
    const x = a.last_message_at || "", y = b.last_message_at || "";
    return x === y ? b.id - a.id : x < y ? 1 : -1;
  });
}

/** A escolha da lateral como filtro do servidor. */
function paramsDaLateral(nav: NavFilter): Record<string, string | number> {
  switch (nav.type) {
    case "numero": return { numero: nav.value };
    case "channel": return { canal: nav.value };
    case "agent": return { agente: nav.value };
    case "team": return { time: nav.value };
    case "unread": return { fila: "nao_lidas" };
    case "waiting": return { fila: "aguardando" };
    case "unattended": return { fila: "nao_atendidas" };
    default: return {};
  }
}

/** Os botões de cima da lista, como no WhatsApp (02/12/2026). Somam com a lateral. */
type Leitura = "tudo" | "nao_lidas" | "lidas" | "aguardando";
const LEITURAS: { k: Leitura; label: string }[] = [
  { k: "tudo", label: "Tudo" },
  { k: "nao_lidas", label: "Não lidas" },
  { k: "lidas", label: "Lidas" },
  { k: "aguardando", label: "Aguardando" },
];

type NavFilter =
  | { type: "all" }
  | { type: "unattended" }
  | { type: "unread" }
  | { type: "waiting" }
  | { type: "mentions" }
  | { type: "participants" }
  | { type: "channel"; value: string }
  | { type: "numero"; value: string }
  | { type: "agent"; value: string }
  | { type: "tag"; value: string }
  | { type: "team"; value: number };

// ─── Período da lista (09/11/2026, M7) ───
// O filtro é sobre o dia em que a conversa foi CRIADA, no fuso do Brasil. A tela manda só os dias
// (AAAA-MM-DD); o servidor converte para a hora guardada no banco.
type ModoPeriodo = "todas" | "hoje" | "ontem" | "7d" | "mes" | "mes_passado" | "datas";
interface Periodo { modo: ModoPeriodo; de: string; ate: string }
const PERIODO_LIVRE: Periodo = { modo: "todas", de: "", ate: "" };
const TODOS_RESPONSAVEIS = -1; // 0 = sem responsável (como no servidor)

const PERIODOS: { value: ModoPeriodo; label: string }[] = [
  { value: "todas", label: "Qualquer data" },
  { value: "hoje", label: "Hoje" },
  { value: "ontem", label: "Ontem" },
  { value: "7d", label: "Últimos 7 dias" },
  { value: "mes", label: "Este mês" },
  { value: "mes_passado", label: "Mês passado" },
  { value: "datas", label: "Escolher datas" },
];

/* 01/12/2026 — os formatadores de data nascem UMA vez. `toLocaleString(…, { timeZone })` cria um
 * formatador novo a cada chamada, e a tela inteira se redesenha a cada tecla na caixa de resposta:
 * com 200 conversas e as mensagens abertas eram ~2 mil formatadores por tecla, ~80% do tempo dela
 * (perfil de CPU). O Augusto (CCDA) via a letra aparecer bem depois de digitar. Mesmo texto de saída. */
const TZ_SP = "America/Sao_Paulo";
const F_AAAA_MM_DD = new Intl.DateTimeFormat("en-CA", { timeZone: TZ_SP }); // 2026-11-27
const F_HOJE_SV = new Intl.DateTimeFormat("sv-SE", { timeZone: TZ_SP }); // 2026-11-27
const F_ANO = new Intl.DateTimeFormat("pt-BR", { timeZone: TZ_SP, year: "numeric" });
const F_DD_MM = new Intl.DateTimeFormat("pt-BR", { timeZone: TZ_SP, day: "2-digit", month: "2-digit" });
const F_DD_MM_AA = new Intl.DateTimeFormat("pt-BR", { timeZone: TZ_SP, day: "2-digit", month: "2-digit", year: "2-digit" });
const F_DATA = new Intl.DateTimeFormat("pt-BR", { timeZone: TZ_SP, day: "2-digit", month: "2-digit", year: "numeric" });
const F_DATA_HORA = new Intl.DateTimeFormat("pt-BR", {
  timeZone: TZ_SP, day: "2-digit", month: "2-digit", year: "numeric", hour: "2-digit", minute: "2-digit",
});
const F_HORA = new Intl.DateTimeFormat("pt-BR", { timeZone: TZ_SP, hour: "2-digit", minute: "2-digit" });
const F_SEMANA_UTC = new Intl.DateTimeFormat("pt-BR", { weekday: "long", timeZone: "UTC" });

/** «Hoje» e «este ano» em Brasília, recalculados a cada MINUTO do relógio (não por linha da lista).
 *  Pela troca de minuto, e não por «60 s depois»: a meia-noite de Brasília cai na virada de um
 *  minuto, então o «Ontem» troca na hora certa — e relógio que volta (acerto de hora) também renova. */
let _hojeSP = { minuto: -1, dia: "", ano: "" };
function hojeSP(): { dia: string; ano: string } {
  const agora = Date.now();
  const minuto = Math.floor(agora / 60_000);
  if (minuto !== _hojeSP.minuto) {
    const d = new Date(agora);
    _hojeSP = { minuto, dia: F_AAAA_MM_DD.format(d), ano: F_ANO.format(d) };
  }
  return _hojeSP;
}

/** Hoje no Brasil, como AAAA-MM-DD — não o dia do relógio de quem abre a tela. */
function hojeNoBrasil(): string {
  return F_HOJE_SV.format(new Date());
}

function somaDias(dia: string, n: number): string {
  const [a, m, d] = dia.split("-").map(Number);
  return new Date(Date.UTC(a, m - 1, d + n)).toISOString().slice(0, 10);
}

function janelaDoPeriodo(p: Periodo): { de?: string; ate?: string } {
  const hoje = hojeNoBrasil();
  const inicioDoMes = `${hoje.slice(0, 8)}01`;
  switch (p.modo) {
    case "hoje": return { de: hoje, ate: hoje };
    case "ontem": { const o = somaDias(hoje, -1); return { de: o, ate: o }; }
    case "7d": return { de: somaDias(hoje, -6), ate: hoje };
    case "mes": return { de: inicioDoMes, ate: hoje };
    case "mes_passado": { const fim = somaDias(inicioDoMes, -1); return { de: `${fim.slice(0, 8)}01`, ate: fim }; }
    case "datas": return { de: p.de || undefined, ate: p.ate || undefined };
    default: return {};
  }
}

const diaCurto = (dia: string) => `${dia.slice(8, 10)}/${dia.slice(5, 7)}`;

/** O que o período quer dizer, por extenso, para a linha de resumo. */
function rotuloDoPeriodo(p: Periodo): string {
  const j = janelaDoPeriodo(p);
  if (p.modo === "hoje") return "hoje";
  if (p.modo === "ontem") return "ontem";
  if (p.modo === "7d") return "nos últimos 7 dias";
  if (p.modo === "mes") return "neste mês";
  if (p.modo === "mes_passado") return "no mês passado";
  if (j.de && j.ate) return j.de === j.ate ? `em ${diaCurto(j.de)}` : `de ${diaCurto(j.de)} a ${diaCurto(j.ate)}`;
  if (j.de) return `a partir de ${diaCurto(j.de)}`;
  if (j.ate) return `até ${diaCurto(j.ate)}`;
  return "";
}

/** Dia em que a conversa foi criada: «06/11», com o ano só quando não é o atual. */
function fmtCriada(iso: string): { curta: string; longa: string } {
  const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`;
  const dt = new Date(norm);
  // o formatador guardado dá erro com data inválida (o toLocaleString devolvia «Invalid Date»)
  if (!Number.isFinite(dt.getTime())) return { curta: "—", longa: "—" };
  const doAno = F_ANO.format(dt) === hojeSP().ano;
  return {
    curta: (doAno ? F_DD_MM : F_DD_MM_AA).format(dt),
    longa: F_DATA_HORA.format(dt),
  };
}

/** Data e hora inteiras, «26/11/2026 às 14:32» — o horário exato (painel lateral e dica ao passar o mouse). */
function fmtCompleta(iso: string | null): string {
  if (!iso) return "—";
  const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(norm);
  if (!Number.isFinite(d.getTime())) return iso;
  return `${F_DATA.format(d)} às ${F_HORA.format(d)}`;
}

/** 16/11/2026 — a Meta só aceita texto livre até 24 h depois da última mensagem DO CONTATO. */
function janelaFechada(msgs: { role: string; created_at: string }[]): boolean {
  const ultima = [...msgs].reverse().find((m) => m.role === "user")?.created_at;
  if (!ultima) return msgs.length > 0;
  const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(ultima) ? ultima : `${ultima}Z`;
  const t = new Date(norm).getTime();
  return Number.isFinite(t) && Date.now() - t > 24 * 3600 * 1000;
}

/** Dia da mensagem no fuso de São Paulo, «2026-11-15» — chave para o separador de dia. */
function diaDaMensagem(iso: string | null): string {
  if (!iso) return "";
  const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`;
  const d = new Date(norm);
  if (!Number.isFinite(d.getTime())) return "";
  return F_AAAA_MM_DD.format(d);
}

/** Quantos dias de CALENDÁRIO, em Brasília, separam «2026-11-15» de hoje: 0 = hoje, 1 = ontem.
 *  Dia de calendário, não «24 h atrás»: 23:50 de ontem é «Ontem» às 00:05 de hoje. */
function diasAtras(dia: string): number {
  const [a1, m1, d1] = dia.split("-").map(Number);
  const [a2, m2, d2] = hojeSP().dia.split("-").map(Number);
  return Math.round((Date.UTC(a2, m2 - 1, d2) - Date.UTC(a1, m1 - 1, d1)) / 86400000);
}

/** «2026-11-25» → «Quarta-feira». */
function diaDaSemana(dia: string): string {
  const [a, mm, dd] = dia.split("-").map(Number);
  const quando = new Date(Date.UTC(a, mm - 1, dd, 12));
  if (!Number.isFinite(quando.getTime())) return ""; // o formatador guardado dá erro com data inválida
  const semana = F_SEMANA_UTC.format(quando);
  return `${semana.charAt(0).toUpperCase()}${semana.slice(1)}`;
}

/** 27/11/2026 — como o WhatsApp. Hoje: a hora na lista, «Hoje» no separador · ontem: «Ontem» ·
 *  de 2 a 6 dias: o dia da semana · 7 dias ou mais: «20/11/2026», sempre com o ano (a lista
 *  mostrava «23/10, 11:33» para uma conversa do ano passado, sem o ano). */
function quandoComoWhats(iso: string | null, onde: "lista" | "separador"): string {
  const dia = diaDaMensagem(iso);
  if (!dia) return onde === "lista" ? "—" : "";
  const n = diasAtras(dia);
  if (n <= 0) return onde === "lista" ? fmtTime(iso) : "Hoje";
  if (n === 1) return "Ontem";
  if (n <= 6) return diaDaSemana(dia);
  const [a, mm, dd] = dia.split("-");
  return `${dd}/${mm}/${a}`;
}

/** 27/11/2026 — cada dia num bloco próprio, com o separador «grudento» (sticky) no topo do bloco.
 *  O bloco é o que faz o «Hoje» EMPURRAR o «Ontem» para fora ao rolar, como no WhatsApp: sem ele,
 *  todos os separadores grudariam no mesmo ponto, um por cima do outro, e o mais largo vazaria
 *  pelas bordas do mais estreito. */
function gruposPorDia(itens: { id: string | number; separador: ReactNode; balao: ReactNode }[]): ReactNode[] {
  const grupos: { id: string | number; separador: ReactNode; baloes: ReactNode[] }[] = [];
  for (const it of itens) {
    if (it.separador || grupos.length === 0) grupos.push({ id: it.id, separador: it.separador, baloes: [] });
    grupos[grupos.length - 1].baloes.push(it.balao);
  }
  return grupos.map((g) => (
    <div key={`dia-grupo-${g.id}`} className="space-y-3">
      {g.separador}
      {g.baloes}
    </div>
  ));
}

/** 27/11/2026 — como no WhatsApp, o rótulo do dia PRESO no topo só aparece enquanto a pessoa rola;
 *  parou, ele some. O separador no lugar dele (onde o dia começa) continua sempre visível.
 *  «Preso» = o bloco do dia já passou da linha de cima da área (o começo dele está fora da vista).
 *  Mexe no DOM direto, sem estado do React: a rolagem dispara dezenas de vezes por segundo. */
function rotulosDoDiaPresos(area: HTMLElement, rolando: boolean): void {
  const linha = area.getBoundingClientRect().top + (parseFloat(getComputedStyle(area).paddingTop) || 0);
  area.querySelectorAll<HTMLElement>("[data-separador-dia]").forEach((sep) => {
    const bloco = sep.parentElement;
    if (!bloco) return;
    const preso = bloco.getBoundingClientRect().top < linha - 1;
    const esconde = preso && !rolando;
    sep.style.opacity = esconde ? "0" : "";
    const pilula = sep.firstElementChild as HTMLElement | null;
    if (pilula) pilula.style.pointerEvents = esconde ? "none" : "";
  });
}

/** Dica do separador, «Domingo, 08/11/2026»: com 7 dias ou mais o rótulo vira só a data, e o dia
 *  da semana não pode sumir — o separador nasceu dele (16/11, M7: «segunda a partir das 8h» dito
 *  num domingo pareceu dito na segunda). */
function diaCompleto(iso: string | null): string {
  const dia = diaDaMensagem(iso);
  if (!dia) return "";
  const [a, mm, dd] = dia.split("-");
  return `${diaDaSemana(dia)}, ${dd}/${mm}/${a}`;
}

function fmtTime(iso: string | null): string {
  if (!iso) return "";
  try {
    const norm = /[zZ]|[+-]\d\d:?\d\d$/.test(iso) ? iso : `${iso}Z`;
    return F_HORA.format(new Date(norm));
  } catch {
    return "";
  }
}

function fmtPhone(ext: string): string {
  const d = (ext || "").replace(/\D/g, "");
  if (d.length >= 12) return `+${d.slice(0, 2)} (${d.slice(2, 4)}) ${d.slice(4)}`;
  return ext;
}

/** O telefone da conversa para mostrar. Código oculto (`…@lid`) NÃO é telefone: com o telefone
 *  revelado mostra o telefone; sem ele, «Número oculto» (antes saía «+24 (86) 5768…», um número falso). */
function telefoneDaConversa(c: Pick<Conversation, "external_id" | "telefone_oculto">): string {
  const ext = c.external_id || "";
  if (ext.endsWith("@lid")) return c.telefone_oculto ? fmtPhone(c.telefone_oculto) : "Número oculto";
  return fmtPhone(ext);
}

/** O nome que a tela mostra: CRM → agenda do celular → perfil do WhatsApp → número
 *  (09/11/2026, M7 — «só aparece o número, confundindo os usuários»; «se ela salvou o contato,
 *  no celular e no WhatsApp Web aparece o nome — aqui também»). */
function nomeDaConversa(
  c: Pick<Conversation, "crm_nome" | "agenda_nome" | "contact_name" | "external_id" | "telefone_oculto">,
): string {
  return (
    (c.crm_nome || "").trim() ||
    (c.agenda_nome || "").trim() ||
    (c.contact_name || "").trim() ||
    telefoneDaConversa(c)
  );
}

// Ajusta a altura do textarea ao conteúdo (cresce conforme digita, até 180px).
function autoGrowTextarea(el: HTMLTextAreaElement) {
  el.style.height = "auto";
  el.style.height = `${Math.min(Math.max(el.scrollHeight, 44), 180)}px`;
}

// Renderiza o markdown do WhatsApp (*negrito* _itálico_ ~tachado~ `mono`).
function renderRich(text: string): ReactNode[] {
  const nodes: ReactNode[] = [];
  const re = /(\*[^*\n]+\*|_[^_\n]+_|~[^~\n]+~|`[^`\n]+`)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  let k = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) nodes.push(...linkificar(text.slice(last, m.index), `t${k++}`));
    const tok = m[0];
    const inner = tok.slice(1, -1);
    if (tok[0] === "*") nodes.push(<strong key={k++} className="font-semibold">{inner}</strong>);
    else if (tok[0] === "_") nodes.push(<em key={k++}>{inner}</em>);
    else if (tok[0] === "~") nodes.push(<del key={k++} className="opacity-70">{inner}</del>);
    else nodes.push(<code key={k++} className="font-mono text-[12px] px-1 py-0.5 rounded bg-black/[0.06] dark:bg-white/[0.10]">{inner}</code>);
    last = m.index + tok.length;
  }
  if (last < text.length) nodes.push(...linkificar(text.slice(last), `t${k++}`));
  return nodes;
}

// Cor determinística pra cada etiqueta (igual em todas as sessões, sem backend de cor).
const TAG_DOTS = ["#3b82f6", "#ef4444", "#a855f7", "#ec4899", "#f59e0b", "#10b981", "#06b6d4", "#6366f1"];
function tagColor(tag: string): string {
  let h = 0;
  for (let i = 0; i < tag.length; i++) h = (h * 31 + tag.charCodeAt(i)) >>> 0;
  return TAG_DOTS[h % TAG_DOTS.length];
}

const CHANNEL_LABELS: Record<string, string> = {
  whatsapp: "WhatsApp", instagram: "Instagram", telegram: "Telegram",
  webchat: "Chat online", chat: "Chat online", widget: "Chat online", messenger: "Messenger",
};
function channelLabel(k: string | null): string {
  if (!k) return "Outro";
  return CHANNEL_LABELS[k] || k.charAt(0).toUpperCase() + k.slice(1);
}

// ─── Componentes presentacionais (módulo) ───

// Seção colapsável da sub-nav do inbox (Canais / Etiquetas / Times) — estilo Chatwoot:
// header com ícone + chevron, itens aninhados com linha de árvore (border-l 1px).
function SubNavGroup({
  title, icon: Icon, children, defaultOpen = true,
}: { title: string; icon?: ComponentType<{ className?: string }>; children: ReactNode; defaultOpen?: boolean }) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className="pt-1.5">
      <button
        onClick={() => setOpen((o) => !o)}
        className="group w-full flex items-center gap-2 h-8 px-2.5 rounded-[8px] text-[11px] font-semibold uppercase tracking-[0.06em] text-[#262626]/45 dark:text-[#565d68] hover:text-[#262626]/70 dark:hover:text-[#9aa1ab] transition-colors"
      >
        {Icon && <Icon className="w-3.5 h-3.5 shrink-0 opacity-80" />}
        <span className="flex-1 text-left tracking-[0.06em]">{title}</span>
        <ChevronDown className={`w-3.5 h-3.5 shrink-0 transition-transform duration-150 ${open ? "" : "-rotate-90"}`} />
      </button>
      {/* Efeito EXATO do Collapsible do Animate UI: fade + height + slide de baixo
          (y:20→0), tween 0.35s easeInOut (primitives/radix/collapsible). */}
      <motion.div
        initial={false}
        animate={open ? { opacity: 1, height: "auto", y: 0 } : { opacity: 0, height: 0, y: 20 }}
        transition={{ duration: 0.35, ease: "easeInOut" }}
        style={{ overflow: "hidden" }}
      >
        <div className="mt-0.5 ml-[15px] pl-1.5 border-l border-[#EDEDED] dark:border-[#23272e] space-y-0.5">
          {children}
        </div>
      </motion.div>
    </div>
  );
}

/** Item do menu recolhido (09/11/2026, M7): só o ícone; o nome e a contagem no hover.
 *  `destaque` põe a contagem num selo (Não atendidas — é o que pede ação). */
function RailItem({
  icon: Icon, label, count, active, onClick, destaque,
}: {
  icon: ComponentType<{ className?: string }>;
  label: string;
  count?: number;
  active?: boolean;
  onClick?: () => void;
  destaque?: boolean;
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      title={count != null && count > 0 ? `${label} · ${count}` : label}
      aria-label={label}
      className={`group relative flex h-9 w-9 items-center justify-center rounded-[8px] transition-colors ${
        active
          ? "text-[#003083] dark:text-[#8ab4ff]"
          : "text-[#262626]/[0.62] dark:text-[#9aa1ab] hover:bg-black/[0.04] dark:hover:bg-white/[0.05] hover:text-[#262626] dark:hover:text-white"
      }`}
    >
      {active && (
        <motion.span
          layoutId="ta-subnav-active"
          className="absolute inset-0 z-0 rounded-[8px] bg-[#003083]/[0.07] dark:bg-[#5b9bff]/[0.12]"
          transition={{ type: "spring", stiffness: 350, damping: 35 }}
        />
      )}
      <Icon className="relative z-10 h-[18px] w-[18px]" />
      {destaque && count != null && count > 0 && (
        <span className="absolute -right-0.5 -top-0.5 z-10 min-w-[16px] rounded-full bg-[#003083] px-1 text-center text-[9.5px] font-semibold leading-[16px] tabular-nums text-white dark:bg-[#5b9bff] dark:text-[#0c0e12]">
          {count > 99 ? "99+" : count}
        </span>
      )}
    </button>
  );
}

function SubNavItem({
  icon: Icon, label, count, active, onClick, dotColor, soon, naoLidas,
}: {
  icon?: ComponentType<{ className?: string }>;
  label: string;
  count?: number;
  active?: boolean;
  onClick?: () => void;
  dotColor?: string;
  soon?: boolean;
  /** 16/11/2026 (CCDA): a contagem é de conversas NÃO LIDAS — sai em azul, como na lista. */
  naoLidas?: boolean;
}) {
  return (
    <button
      onClick={onClick}
      title={naoLidas && count ? `${label} · ${count} ${count === 1 ? "conversa não lida" : "conversas não lidas"}` : undefined}
      // 09/11/2026 (M7): sem reticências — o texto quebra em até duas linhas («Todas as conversas»,
      // «Registro (sem IA)»), em vez de «Todas as conve…».
      className={`group relative w-full flex items-center gap-2.5 min-h-8 py-1.5 px-2.5 rounded-[8px] text-[13px] leading-[1.25] transition-colors ${
        active
          ? "text-[#003083] dark:text-[#8ab4ff] font-medium"
          : "text-[#262626]/[0.72] dark:text-[#9aa1ab] hover:bg-black/[0.04] dark:hover:bg-white/[0.05] hover:text-[#262626] dark:hover:text-white font-[450]"
      }`}
    >
      {/* Bolha deslizante (layoutId compartilhado) — viaja entre os itens da sub-nav. */}
      {active && (
        <motion.span
          layoutId="ta-subnav-active"
          className="absolute inset-0 z-0 rounded-[8px] bg-[#003083]/[0.07] dark:bg-[#5b9bff]/[0.12]"
          transition={{ type: "spring", stiffness: 350, damping: 35 }}
        />
      )}
      {dotColor ? (
        <span className="relative z-10 w-2 h-2 rounded-full shrink-0" style={{ background: dotColor }} />
      ) : Icon ? (
        <Icon className="relative z-10 w-4 h-4 shrink-0 opacity-70 group-hover:opacity-100" />
      ) : null}
      <span className="relative z-10 flex-1 text-left break-words">{label}</span>
      {soon ? (
        <span className="relative z-10 text-[9.5px] uppercase tracking-wide text-[#262626]/35 dark:text-[#6b7280] shrink-0">em breve</span>
      ) : count != null && count > 0 ? (
        <span
          className={`relative z-10 text-[11px] tabular-nums shrink-0 ${
            naoLidas ? "font-semibold text-[#003083] dark:text-[#8ab4ff]" : "text-[#262626]/[0.5] dark:text-[#8b93a0]"
          }`}
        >
          {count}
        </span>
      ) : null}
    </button>
  );
}

// Seção do painel do contato. 12/11/2026 (revisão no padrão Firecrawl × Tier): cabeçalho de
// 40 px (era 32, apertado), título 13,5/500, contador em cinza ao lado em vez de «(3)» no
// texto, e o fundo de 4% ao passar o mouse — o mesmo «hover de célula» do resto do sistema.
function AccordionSection({
  title,
  count,
  children,
  defaultOpen = true,
}: {
  title: string;
  count?: number;
  children: ReactNode;
  defaultOpen?: boolean;
}) {
  const [open, setOpen] = useState(defaultOpen);
  return (
    <div className={`border-b ${FC.hair}`}>
      <button
        onClick={() => setOpen((o) => !o)}
        aria-expanded={open}
        className={`w-full flex items-center justify-between gap-2 px-4 h-10 text-left transition-colors ${FC.hover}`}
      >
        <span className="flex items-center gap-1.5 min-w-0">
          <span className="text-[13.5px] font-medium text-[#262626] dark:text-[#e6e8eb] truncate">{title}</span>
          {!!count && <span className={`text-[12px] tabular-nums ${FC.mut}`}>{count}</span>}
        </span>
        <ChevronDown className={`w-4 h-4 shrink-0 text-[#262626]/40 dark:text-[#6b7280] transition-transform duration-300 ease-[cubic-bezier(0.4,0,0.2,1)] ${open ? "" : "-rotate-90"}`} />
      </button>
      <AnimatePresence initial={false}>
        {open && (
          <motion.div
            key="content"
            initial={{ height: 0, opacity: 0 }}
            animate={{ height: "auto", opacity: 1 }}
            exit={{ height: 0, opacity: 0 }}
            transition={{ height: { duration: 0.3, ease: [0.4, 0, 0.2, 1] }, opacity: { duration: 0.22, ease: "easeInOut" } }}
            style={{ overflow: "hidden" }}
          >
            <motion.div
              initial={{ y: -6 }}
              animate={{ y: 0 }}
              exit={{ y: -6 }}
              transition={{ duration: 0.3, ease: [0.4, 0, 0.2, 1] }}
              className="px-4 pb-4 pt-0.5"
            >
              {children}
            </motion.div>
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}

function SoonHint({ text = "Disponível em breve." }: { text?: string }) {
  return <p className={`text-[13px] leading-relaxed ${FC.mut}`}>{text}</p>;
}

/** Linha «rótulo · valor» das seções de informação, separadas por linha fina (padrão FC). */
function Linha({ rotulo, children, titulo }: { rotulo: string; children: ReactNode; titulo?: string }) {
  return (
    <div className="flex items-center justify-between gap-3 py-2 first:pt-0 last:pb-0" title={titulo}>
      <dt className={`shrink-0 ${FC.sub}`}>{rotulo}</dt>
      <dd className={`min-w-0 truncate text-right ${FC.ink}`}>{children}</dd>
    </div>
  );
}

export default function ConversasPage() {
  const [convs, setConvs] = useState<Conversation[]>([]);
  // 25/11/2026 (CCDA) — páginas seguintes, resultado da busca no servidor e os números da lateral.
  const [maisAntigas, setMaisAntigas] = useState<Conversation[]>([]);
  const [temMais, setTemMais] = useState(false);
  const [carregandoMais, setCarregandoMais] = useState(false);
  const [achadas, setAchadas] = useState<{ termo: string; lista: Conversation[] } | null>(null);
  const [buscando, setBuscando] = useState(false);
  const [resumo, setResumo] = useState<Resumo | null>(null);
  const [doContato, setDoContato] = useState<Conversation[]>([]);
  // Resposta atrasada de um filtro que já não vale não pode pintar por cima da atual.
  const pedidoRef = useRef(0);
  const trocandoRef = useRef(false);
  const maisRef = useRef(0);
  maisRef.current = maisAntigas.length;
  const navRef = useRef<NavFilter>({ type: "all" });
  const abertaRef = useRef<number | null>(null);
  // As fixadas da última página que o servidor mandou (02/12/2026). Fixada antiga não é da página por data:
  // ao desafixar, ela NÃO desce para as antigas — senão vira o cursor de «Carregar mais» e pula conversas.
  const fixadasRef = useRef<Set<number>>(new Set());
  /** Mudança numa conversa vale onde ela estiver: na lista, nas páginas antigas e na busca. */
  function mudarConvs(f: (lista: Conversation[]) => Conversation[]) {
    setConvs(f);
    setMaisAntigas(f);
    setAchadas((a) => (a ? { ...a, lista: f(a.lista) } : a));
  }
  const [loading, setLoading] = useState(false);
  const [openId, setOpenId] = useState<number | null>(null);
  const [macros, setMacros] = useState<{ id: number; name: string }[]>([]);
  const [msgs, setMsgs] = useState<Message[]>([]);
  // uma vez por lista (não por balão): decide se o oficial ainda aceita texto livre e reação
  const janelaOficialFechada = useMemo(() => janelaFechada(msgs), [msgs]);
  // Balão sendo editado agora (21/10/2026). Um só por vez, como no WhatsApp.
  const [editandoId, setEditandoId] = useState<number | null>(null);
  useEffect(() => setEditandoId(null), [openId]);
  const [loadingMsgs, setLoadingMsgs] = useState(false);
  const [openConv, setOpenConv] = useState<Conversation | null>(null);
  // Número aberto pelo CRM que ainda não tem conversa: mostra a «Nova conversa».
  const [novaConversaTel, setNovaConversaTel] = useState<string | null>(null);
  // 16/11/2026 (CCDA) — retomar a conversa ABERTA com modelo aprovado (número oficial, janela de 24 h fechada).
  const [modeloNaConversa, setModeloNaConversa] = useState<number | null>(null);
  // 11/11/2026 — «Nova conversa» pelo botão da lista (antes só abria vindo do CRM pelo link).
  const [pedeTelefone, setPedeTelefone] = useState(false);
  const [telefoneNovo, setTelefoneNovo] = useState("");
  const [debugMsg, setDebugMsg] = useState<Record<string, any> | null>(null);
  const [replyText, setReplyText] = useState("");
  const [sending, setSending] = useState(false);
  // 09/12/2026 — responder citando: o balão escolhido e o que pisca quando se clica na citação.
  const [citando, setCitando] = useState<Message | null>(null);
  const [destacada, setDestacada] = useState<number | null>(null);
  // Lista de etiquetas da conta (12/11/2026, padrão Chatwoot). Vazia = conta sem lista (texto livre).
  const [etiquetas, setEtiquetas] = useState<Etiqueta[]>([]);
  const etiquetaPorNome = new Map(etiquetas.map((e) => [e.nome, e]));
  const corEtiqueta = (t: string) => etiquetaPorNome.get(t)?.cor || (etiquetas.length ? COR_FORA_DA_LISTA : tagColor(t));
  const [noteMode, setNoteMode] = useState(false);
  // Clipe e microfone da caixa de resposta (07/10/2026) — o mesmo que a atendente tem no WhatsApp.
  const [anexo, setAnexo] = useState<File | null>(null);
  const [anexoPrevia, setAnexoPrevia] = useState<string | null>(null);
  const anexoInputRef = useRef<HTMLInputElement | null>(null);
  const gravador = useGravadorVoz();
  const [members, setMembers] = useState<Member[]>([]);
  // 27/11/2026: quem está online agora e o estado REAL de cada número (lê a cada minuto).
  // `members[].online` é o botão do rodízio — não serve para mostrar presença.
  const presenca = usePresenca();
  const presencaDe = useMemo(() => new Map((presenca?.pessoas || []).map((p) => [p.member_id, p])), [presenca]);
  const numeroAoVivo = useMemo(() => new Map((presenca?.numeros || []).map((n) => [n.connector_id, n])), [presenca]);
  const [conectores, setConectores] = useState<ConectorDaLateral[]>([]);
  const [teams, setTeams] = useState<Team[]>([]);
  const [me, setMe] = useState<{ role: string; member_id: number | null; ve_tudo?: boolean; pode_atribuir?: boolean } | null>(null);
  const [scope, setScope] = useState<"todas" | "mine" | "unassigned" | "snoozed">("todas");
  // 09/11/2026 (M7): período de criação para todos; responsável só para quem vê a conta inteira.
  const [periodo, setPeriodo] = useState<Periodo>(PERIODO_LIVRE);
  const [responsavel, setResponsavel] = useState<number>(TODOS_RESPONSAVEIS);
  // O `load` também roda no intervalo de atualização: lê o filtro daqui para nunca usar um antigo.
  const filtroRef = useRef({ periodo, responsavel });
  filtroRef.current = { periodo, responsavel };
  const [mentions, setMentions] = useState<number[]>([]);
  const [cleanMenu, setCleanMenu] = useState(false);
  const [navFilter, setNavFilter] = useState<NavFilter>({ type: "all" });
  const [leitura, setLeitura] = useState<Leitura>("tudo");
  const leituraRef = useRef<Leitura>("tudo");
  // Menu de uma conversa da lista (setinha ou botão direito), na posição do clique.
  const [menuConversa, setMenuConversa] = useState<{ conv: Conversation; x: number; y: number } | null>(null);
  // estável: o menu reinstala os ouvintes e o foco a cada troca desta função
  const fecharMenuConversa = useCallback(() => setMenuConversa(null), []);
  // 09/12/2026 — botão direito no BALÃO abre o menu da mensagem, como no WhatsApp (antes vinha o do navegador).
  // `emojis`: aberto pelo «+» da barra de reação — já mostra a grade inteira de emojis.
  const [menuMsg, setMenuMsg] = useState<{ m: Message; x: number; y: number; selecao: string; emojis?: boolean } | null>(null);
  const fecharMenuMsg = useCallback(() => setMenuMsg(null), []);
  // 09/12/2026 — «Encaminhar» (o modal) e a confirmação do «Apagar para todos».
  // guarda a conversa de ORIGEM: trocar de conversa com a janela aberta não pode encaminhar «da outra»
  const [encaminhando, setEncaminhando] = useState<{ m: Message; convId: number } | null>(null);
  const fecharEncaminhar = useCallback(() => setEncaminhando(null), []);
  const [confirmar, janelaConfirmar] = useConfirmar();
  // 02/12/2026 (o Augusto, «igual ao WhatsApp»): marcar várias como lidas — todas da lista, ou as escolhidas.
  const [menuLista, setMenuLista] = useState(false);
  const [selecionando, setSelecionando] = useState(false);
  const [escolhidas, setEscolhidas] = useState<Set<number>>(() => new Set());
  const [marcandoLidas, setMarcandoLidas] = useState(false);
  // Até quando a tela mostrou (relógio do SERVIDOR, do /resumo da última carga que deu certo): o que o contato
  // mandar depois disso continua não lido, mesmo com o «confirm» aberto (revisão 02/12/2026).
  const vistasAteRef = useRef<string | null>(null);
  useEffect(() => {
    if (!selecionando) return;
    const sair = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      // Esc de um menu, de um seletor ou de um campo é dele: só sai da seleção com o foco na lista (ou em nada)
      const foco = document.activeElement;
      if (foco && foco !== document.body && !foco.closest("[data-selecao]")) return;
      setSelecionando(false);
      setEscolhidas(new Set());
    };
    window.addEventListener("keydown", sair);
    return () => window.removeEventListener("keydown", sair);
  }, [selecionando]);
  useEffect(() => {
    if (!menuLista) return;
    const fechar = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMenuLista(false);
    };
    document.addEventListener("keydown", fechar);
    return () => document.removeEventListener("keydown", fechar);
  }, [menuLista]);
  const [search, setSearch] = useState("");
  // 09/11/2026 (M7): tela estreita. No notebook com o Windows em 125–150% (gente que precisa de
  // letra maior), o Atendimento dentro do CRM tem ~1.000 px: menu 208 + lista 340 + contato 384
  // deixavam ~90 px para o chat, e a Marisa achou que as conversas não apareciam. Abaixo de
  // 1.280 px o menu recolhe para ícones e o contato abre POR CIMA do chat, sem espremê-lo.
  const [largura, setLargura] = useState(() => window.innerWidth);
  useEffect(() => {
    const medir = () => setLargura(window.innerWidth);
    window.addEventListener("resize", medir);
    return () => window.removeEventListener("resize", medir);
  }, []);
  const estreito = largura < 1280;
  const [menuEscolha, setMenuEscolha] = useState<"aberto" | "recolhido" | null>(() => {
    try {
      const v = localStorage.getItem("ta-conversas-menu");
      return v === "aberto" || v === "recolhido" ? v : null;
    } catch {
      return null;
    }
  });
  // 12/11/2026 (vídeo do Augusto): o contato abria POR CIMA do chat em toda tela abaixo de 1.280 px e
  // cobria a conversa no notebook dele, que tinha espaço para os dois. Agora a conta é o que SOBRA
  // para o chat (abaixo); e a pessoa pode fixar «ao lado» ou «por cima» no cabeçalho do contato.
  const [contatoEscolha, setContatoEscolha] = useState<"lado" | "cima" | null>(() => {
    try {
      // 16/11/2026 (dono): chave nova — o padrão passou a ser AO LADO, e quem tinha fixado «por cima»
      // antes (o navegador da M7 do print do dono) continuava por cima. A escolha antiga é ignorada
      // uma vez; quem quiser por cima de novo clica no ícone do cabeçalho do contato.
      const v = localStorage.getItem(CHAVE_CONTATO);
      return v === "lado" || v === "cima" ? v : null;
    } catch {
      return null;
    }
  });
  // A escolha da pessoa vale mais que a largura; sem escolha, a largura decide.
  const menuRecolhido = menuEscolha ? menuEscolha === "recolhido" : estreito;
  function alternarMenu() {
    const v = menuRecolhido ? "aberto" : "recolhido";
    setMenuEscolha(v);
    try {
      localStorage.setItem("ta-conversas-menu", v);
    } catch {
      /* navegador sem armazenamento: vale só nesta visita */
    }
  }
  // 16/11/2026 (CCDA): o menu (no CRM) e a lista se alargam e estreitam arrastando a borda, como o
  // menu lateral do Agent. Padrão = as larguras de antes (208 e 340).
  const colMenu = useLarguraArrastavel("ta-conversas-menu-w", 208, 180, 360);
  const colLista = useLarguraArrastavel("ta-conversas-lista-w", 340, 280, 560);
  const [showContact, setShowContact] = useState(() => window.innerWidth >= 1280);
  // 09/11/2026 (M7): a lista também recolhe — com a conversa aberta, o chat fica com a largura toda.
  // Sem conversa aberta a lista aparece sempre (senão não há onde escolher uma).
  const [listaRecolhida, setListaRecolhida] = useState<boolean>(() => {
    try {
      return localStorage.getItem("ta-conversas-lista") === "recolhida";
    } catch {
      return false;
    }
  });
  function alternarLista(recolher: boolean) {
    setListaRecolhida(recolher);
    try {
      localStorage.setItem("ta-conversas-lista", recolher ? "recolhida" : "aberta");
    } catch {
      /* sem armazenamento: vale só nesta visita */
    }
  }
  const [teach, setTeach] = useState<{ question: string; answer: string; messageId: number } | null>(null);
  const [teaching, setTeaching] = useState(false);
  // 02/12/2026 (pedido do dono): «Ensinar» pede confirmação antes de gravar — vira conhecimento que a IA usa com as
  // famílias. O 1º clique mostra o aviso; o 2º grava.
  const [confirmandoTeach, setConfirmandoTeach] = useState(false);

  async function deleteConv(id: number) {
    if (!confirm("Excluir esta conversa e todo o histórico? Não dá pra desfazer.")) return;
    try {
      await api.delete(`/conversations/${id}`);
      mudarConvs((prev) => prev.filter((c) => c.id !== id));
      setOpenId(null);
      setOpenConv(null);
      toast.success("Conversa excluída");
    } catch {
      toast.error("Erro ao excluir");
    }
  }

  async function bulkDelete(kind: "closed" | "all") {
    setCleanMenu(false);
    const msg = kind === "all"
      ? "Excluir TODAS as conversas e seus históricos? Não dá pra desfazer."
      : "Excluir todas as conversas RESOLVIDAS? Não dá pra desfazer.";
    if (!confirm(msg)) return;
    try {
      const body = kind === "all" ? { all: true } : { status: "closed" };
      const { data } = await api.post<{ count: number }>("/conversations/bulk-delete", body);
      toast.success(`${data.count} conversa(s) excluída(s)`);
      setOpenId(null);
      setOpenConv(null);
      load();
    } catch {
      toast.error("Não foi possível limpar");
    }
  }

  async function snoozeConv(id: number, minutes: number) {
    try {
      await api.post(`/conversations/${id}/snooze`, { minutes });
      toast.success(minutes >= 1440 ? "Adiada pra amanhã" : `Adiada por ${minutes >= 60 ? minutes / 60 + "h" : minutes + "min"}`);
      mudarConvs((prev) => prev.filter((c) => c.id !== id));
      setOpenId(null);
    } catch {
      toast.error("Erro ao adiar");
    }
  }

  async function unsnoozeConv(id: number) {
    try {
      await api.post(`/conversations/${id}/unsnooze`);
      setOpenConv((prev) => (prev && prev.id === id ? { ...prev, snoozed_until: null } : prev));
      mudarConvs((prev) => prev.map((c) => (c.id === id ? { ...c, snoozed_until: null } : c)));
      toast.success("Reativada");
    } catch {
      toast.error("Erro ao reativar");
    }
  }

  /** Aba, período e pessoa: valem para a lista e para os números da lateral. null = datas trocadas. */
  function paramsDeBase(sc: string): Record<string, string | number> | null {
    const params: Record<string, string | number> = {};
    if (sc !== "todas") params.scope = sc;
    const f = filtroRef.current;
    const j = janelaDoPeriodo(f.periodo);
    // datas trocadas: a tela já avisa embaixo dos campos; não adianta perguntar ao servidor
    if (j.de && j.ate && j.de > j.ate) return null;
    if (j.de) params.de = j.de;
    if (j.ate) params.ate = j.ate;
    if (f.responsavel !== TODOS_RESPONSAVEIS) params.responsavel = f.responsavel;
    return params;
  }

  /** Tudo que escolhe QUAIS conversas: a base, a lateral, a etiqueta e as pastas. O servidor filtra. */
  function paramsDaLista(sc: string, view: "mentions" | "participating" | null): Record<string, string | number> | null {
    const params = paramsDeBase(sc);
    if (!params) return null;
    if (view) params.view = view;
    if (etiquetaRef.current) params.tag = etiquetaRef.current;
    const l = leituraRef.current;
    return { ...params, ...paramsDaLateral(navRef.current), ...(l !== "tudo" ? { leitura: l } : {}), limit: POR_PAGINA };
  }

  async function load(sc = scope, silent = false, view: "mentions" | "participating" | null = viewRef.current) {
    const params = paramsDaLista(sc, view);
    // a atualização de 10 em 10 s não atropela uma troca de filtro que ainda está carregando
    if (!params || (silent && trocandoRef.current)) return;
    const pedido = ++pedidoRef.current;
    if (!silent) {
      trocandoRef.current = true;
      setLoading(true);
    }
    // Os números da lateral vêm à parte: se falharem, a lista sai assim mesmo.
    const base = paramsDeBase(sc) || {};
    const doResumo = api.get<Resumo>("/conversations/resumo", { params: base })
      .then(({ data }) => {
        if (pedido === pedidoRef.current) setResumo(data);
        return data.agora || null;
      })
      .catch(() => null);
    try {
      const { data } = await api.get<Conversation[]>("/conversations", { params });
      if (pedido !== pedidoRef.current) return;
      // o corte do «marcar como lidas» só anda quando a lista desta carga chegou; sem resumo, fica o anterior
      // (mais antigo = mais seguro: o que veio depois continua não lido)
      doResumo.then((a) => { if (a && pedido === pedidoRef.current) vistasAteRef.current = a; });
      const eramFixadas = fixadasRef.current;
      fixadasRef.current = new Set(data.filter((c) => c.fixada).map((c) => c.id));
      if (!silent) {
        setMaisAntigas([]);
        setTemMais(data.length >= POR_PAGINA);
        setConvs(data);
        return;
      }
      setConvs((antes) => {
        const ids = new Set(data.map((c) => c.id));
        const fim = data.length >= POR_PAGINA ? data[data.length - 1].last_message_at || "" : null;
        // Chegou conversa nova no topo: a última da página desce para as antigas, em vez de sumir.
        const desceram = fim === null ? [] : antes.filter(
          (c) => !ids.has(c.id) && !c.fixada && !eramFixadas.has(c.id) && (c.last_message_at || "") <= fim,
        );
        if (desceram.length) setMaisAntigas((m) => semRepetir([...desceram, ...m]));
        // Em «Não lidas» e «Aguardando», a conversa aberta fica na lista mesmo depois de vista,
        // para não sumir debaixo de quem está lendo.
        const fila = navRef.current.type === "unread" || navRef.current.type === "waiting" || leituraRef.current !== "tudo";
        const aberta = fila ? antes.find((c) => c.id === abertaRef.current && !ids.has(c.id)) : undefined;
        return aberta ? porData([...data, aberta]) : data;
      });
      if (data.length >= POR_PAGINA) setTemMais((x) => x || maisRef.current === 0);
    } catch (e) {
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      if (!silent && pedido === pedidoRef.current) toast.error(typeof detail === "string" ? detail : "Falha ao carregar conversas");
    } finally {
      if (!silent && pedido === pedidoRef.current) {
        trocandoRef.current = false;
        setLoading(false);
      }
    }
  }

  async function carregarMais() {
    const porDataSemFixadas = todas.filter((c) => !c.fixada);
    const ultima = porDataSemFixadas[porDataSemFixadas.length - 1];
    const params = paramsDaLista(scope, viewRef.current);
    if (!ultima || !params || carregandoMais) return;
    const nav = navRef.current;
    const leituraAntes = leituraRef.current;
    setCarregandoMais(true);
    try {
      const { data } = await api.get<Conversation[]>("/conversations", {
        params: { ...params, antes_id: ultima.id, ...(ultima.last_message_at ? { antes_de: ultima.last_message_at } : {}) },
      });
      if (nav !== navRef.current || leituraAntes !== leituraRef.current) return; // trocou de filtro no meio
      setMaisAntigas((m) => semRepetir([...m, ...data]));
      setTemMais(data.length >= POR_PAGINA);
    } catch {
      toast.error("Não consegui carregar mais conversas. Tente de novo.");
    } finally {
      setCarregandoMais(false);
    }
  }

  // Busca no servidor (25/11/2026): a tela procurava só nas conversas carregadas.
  useEffect(() => {
    const termo = search.trim();
    if (termo.length < 2) {
      setAchadas(null);
      setBuscando(false);
      return;
    }
    let vale = true;
    setBuscando(true);
    const id = setTimeout(async () => {
      try {
        const params = paramsDaLista(scope, viewRef.current);
        if (!params) return;
        const { data } = await api.get<Conversation[]>("/conversations", { params: { ...params, busca: termo } });
        if (vale) setAchadas({ termo, lista: data });
      } catch {
        /* fica com o que já está carregado */
      } finally {
        if (vale) setBuscando(false);
      }
    }, 400);
    return () => {
      vale = false;
      clearTimeout(id);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [search, navFilter, scope, periodo, responsavel, leitura]); // leitura: «Não lidas» → «Tudo» procura de novo

  const msgsEndRef = useRef<HTMLDivElement | null>(null);
  const taRef = useRef<HTMLTextAreaElement | null>(null);
  // 09/11/2026 (M7): «@» na nota interna abre a lista de pessoas (foto + cargo).
  const mencao = useMencoes({
    ativo: noteMode,
    texto: replyText,
    setTexto: setReplyText,
    taRef,
    pessoas: members
      .filter((m) => m.status === "active")
      .map((m) => ({ id: m.id, nome: m.nome, cargo: m.cargo, avatar_url: m.avatar_url, online: !!presencaDe.get(m.id)?.online })),
    setMarcadas: setMentions,
  });
  const viewRef = useRef<"mentions" | "participating" | null>(null);
  const etiquetaRef = useRef<string | null>(null);

  // 16/11/2026 — a conversa descia sozinha até o fim enquanto a pessoa lia lá em cima: a leitura de
  // 10 s (tiques de entregue/lida, capinha do link) troca a lista inteira, e TODA troca rolava para o
  // fim — reação e edição também. Agora só rola: ao abrir a conversa; e quando chega mensagem NOVA e a
  // pessoa já estava no fim (ou foi ela quem mandou). Lendo lá em cima, a tela fica onde está.
  const rolarAoFim = useRef(true);
  const noFim = useRef(true);
  // 27/11/2026 — o rótulo do dia preso no topo só aparece ENQUANTO rola (como no WhatsApp).
  const areaMsgsRef = useRef<HTMLDivElement | null>(null);
  const paradaDaRolagem = useRef<number | undefined>(undefined);
  useEffect(() => {
    // mensagem nova / conversa trocada: separador recém-montado já nasce escondido se estiver preso
    if (areaMsgsRef.current) rotulosDoDiaPresos(areaMsgsRef.current, false);
  }, [msgs]);
  useEffect(() => () => window.clearTimeout(paradaDaRolagem.current), []);
  const tamanhoAnterior = useRef(0);
  useEffect(() => {
    const fim = msgsEndRef.current;
    const cresceu = msgs.length > tamanhoAnterior.current;
    tamanhoAnterior.current = msgs.length;
    if (rolarAoFim.current) {
      if (msgs.length) {
        rolarAoFim.current = false;
        fim?.scrollIntoView({ block: "end" });
        noFim.current = true;
      }
      return;
    }
    if (!cresceu || !fim) return;
    const minha = msgs[msgs.length - 1]?.role === "agent";
    if (noFim.current || minha) {
      fim.scrollIntoView({ block: "end" });
      noFim.current = true;
    }
  }, [msgs]);

  useEffect(() => {
    if (taRef.current) autoGrowTextarea(taRef.current);
  }, [replyText, openId, noteMode]);

  // Trocou de conversa: arquivo escolhido e gravação em curso não vão junto.
  useEffect(() => {
    setAnexo(null);
    gravador.cancelar();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [openId]);

  useEffect(() => {
    if (!anexo || !anexo.type.startsWith("image/")) {
      setAnexoPrevia(null);
      return;
    }
    const u = URL.createObjectURL(anexo);
    setAnexoPrevia(u);
    return () => URL.revokeObjectURL(u);
  }, [anexo]);

  useEffect(() => {
    load();
    api.get<Member[]>("/team/members").then(({ data }) => setMembers(data)).catch(() => {});
    api.get<ConectorDaLateral[]>("/connectors").then(({ data }) => setConectores(data || [])).catch(() => {});
    api.get<Team[]>("/team/teams").then(({ data }) => setTeams(data)).catch(() => {});
    api.get<{ role: string; member_id: number | null; ve_tudo?: boolean; pode_atribuir?: boolean }>("/team/me").then(({ data }) => setMe(data)).catch(() => {});
    api.get<{ id: number; name: string }[]>("/macros").then(({ data }) => setMacros(data)).catch(() => {});
    api.get<Etiqueta[]>("/etiquetas").then(({ data }) => setEtiquetas(data || [])).catch(() => {});
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  // Trocou o período ou a pessoa: recarrega com o filtro novo (a montagem já carregou uma vez).
  const filtroMontou = useRef(false);
  useEffect(() => {
    if (!filtroMontou.current) {
      filtroMontou.current = true;
      return;
    }
    load();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [periodo, responsavel]);

  useEffect(() => {
    const id = setInterval(() => {
      // conversa aberta e a aba à vista: o que chegou nela já foi visto
      if (openId && document.visibilityState === "visible") marcarVisto(openId);
      load(scope, true);
      if (openId) {
        api.get<{ messages: Message[] }>(`/conversations/${openId}`)
          .then(({ data }) => {
            const next = data.messages || [];
            // `>=`: a capinha do link chega segundos DEPOIS, na mesma mensagem (sem mudar a contagem)
            setMsgs((prev) => (next.length >= prev.length ? next : prev));
          })
          .catch(() => {});
      }
    }, 10000);
    return () => clearInterval(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scope, openId]);

  // M7-257 (15/10/2026) — `?telefone=55…`: o WhatsApp do contato no CRM abre aqui a
  // conversa desse número. Busca no servidor (a lista só tem as 200 mais recentes) e
  // respeita quem pode ver: sem conversa visível, avisa em vez de abrir outra coisa.
  const abriuPeloLink = useRef(false);
  const telefoneAlvo = useRef(new URLSearchParams(window.location.search).get("telefone"));
  useEffect(() => {
    const tel = telefoneAlvo.current;
    if (!tel) return;
    telefoneAlvo.current = null;
    (async () => {
      try {
        const { data } = await api.get<{ id: number }>("/conversations/por-telefone", { params: { telefone: tel } });
        const det = await api.get<{ conversation?: Conversation }>(`/conversations/${data.id}`);
        if (det.data.conversation) await openConversation(det.data.conversation);
      } catch (e: any) {
        if (e?.response?.status === 404) {
          // 21/10/2026 — sem conversa: abre o campo para escrever, como o WhatsApp pelo link.
          setNovaConversaTel(tel);
        } else {
          toast.error("Não consegui abrir a conversa deste número");
        }
      }
    })();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    const openParam = Number(new URLSearchParams(window.location.search).get("open") || 0);
    if (!openParam || convs.length === 0 || openId || abriuPeloLink.current) return;
    abriuPeloLink.current = true;
    const target = convs.find((c) => c.id === openParam);
    if (target) {
      openConversation(target);
      return;
    }
    // conversa antiga: não está na página carregada, busca pelo id
    api.get<{ conversation?: Conversation }>(`/conversations/${openParam}`)
      .then(({ data }) => { if (data.conversation) openConversation(data.conversation); })
      .catch(() => toast.error("Não encontrei essa conversa, ou você não tem acesso a ela."));
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [convs]);

  // 13/11/2026 (CCDA, o Marcos): «não lidas», igual ao WhatsApp. Abrir a conversa — ou estar com ela
  // aberta na tela quando chega mensagem — conta como visto para a equipe toda.
  function marcarVisto(id: number) {
    mudarConvs((prev) => prev.map((x) => (x.id === id && x.nao_lidas ? { ...x, nao_lidas: 0 } : x)));
    api.post(`/conversations/${id}/visto`).catch(() => {});
  }

  const erroDaApi = (e: unknown) => {
    const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
    return typeof d === "string" ? d : null;
  };

  // 02/12/2026 — como no WhatsApp: «Marcar como não lida» devolve a bolinha a partir da última mensagem do
  // contato, para a equipe toda (é o mesmo «visto» da equipe). Fecha a conversa ANTES do pedido: aberta na tela,
  // ela se marcaria lida de novo na próxima mensagem. Colega com ela aberta também a marca lida — é da equipe.
  async function marcarNaoLida(c: Conversation) {
    if (abertaRef.current === c.id) {
      abertaRef.current = null;
      setOpenId(null);
      setOpenConv(null);
    }
    try {
      const { data } = await api.post<{ nao_lidas: number }>(`/conversations/${c.id}/nao-lida`);
      mudarConvs((prev) => prev.map((x) => (x.id === c.id ? { ...x, nao_lidas: Math.max(1, data.nao_lidas || 0) } : x)));
      load(scope, true);
    } catch (e) {
      toast.error(erroDaApi(e) || "Não consegui marcar como não lida. Tente de novo.");
    }
  }

  // Fixar no topo (02/12/2026): o pino é de quem fixou, até 3, como no WhatsApp.
  async function alternarFixada(c: Conversation) {
    const fixar = !c.fixada;
    try {
      if (fixar) await api.post(`/conversations/${c.id}/fixar`);
      else await api.delete(`/conversations/${c.id}/fixar`);
      mudarConvs((prev) => prev.map((x) => (x.id === c.id ? { ...x, fixada: fixar } : x)));
      load(scope, true);
    } catch (e) {
      toast.error(erroDaApi(e) || (fixar ? "Não consegui fixar a conversa. Tente de novo." : "Não consegui desafixar. Tente de novo."));
    }
  }

  // 02/12/2026 (o Augusto: «igual ao WhatsApp») — várias como lidas de uma vez. É o mesmo «visto» da EQUIPE de
  // abrir a conversa: a bolinha some para todos que a enxergam. O servidor só toca o que a pessoa enxerga e o que
  // está de fato não lido, e devolve quais marcou.
  function sairDaSelecao() {
    setSelecionando(false);
    setEscolhidas(new Set());
  }

  function alternarEscolhida(id: number) {
    setEscolhidas((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });
  }

  /** `ids` = as escolhidas (em lotes de 500, o teto do servidor); null = todas as não lidas do `filtro`. */
  async function enviarLidas(ids: number[] | null, filtro: Record<string, string | number>): Promise<boolean> {
    setMarcandoLidas(true);
    const feitas = new Set<number>();
    try {
      const lotes: (number[] | null)[] = ids
        ? Array.from({ length: Math.ceil(ids.length / 500) }, (_, i) => ids.slice(i * 500, i * 500 + 500))
        : [null];
      const vistas_ate = vistasAteRef.current;
      for (const lote of lotes) {
        const { data } = await api.post<{ marcadas: number; ids: number[] }>(
          "/conversations/marcar-lidas",
          lote ? { ids: lote, vistas_ate } : { vistas_ate },
          { params: lote ? {} : filtro },
        );
        (data.ids || []).forEach((i) => feitas.add(i));
      }
      const n = feitas.size;
      if (n) toast.success(n === 1 ? "1 conversa marcada como lida" : `${n} conversas marcadas como lidas`);
      else toast(ids ? "Nenhuma das escolhidas estava não lida." : "Nenhuma conversa não lida nesta lista.");
      return true;
    } catch (e) {
      // um lote pode ter gravado antes do erro: o que voltou marcado aparece marcado
      toast.error(erroDaApi(e) || (feitas.size ? `Marquei ${feitas.size}, mas parei no meio. Tente de novo.` : "Não consegui marcar como lidas. Tente de novo."));
      return false;
    } finally {
      if (feitas.size) mudarConvs((prev) => prev.map((x) => (feitas.has(x.id) && x.nao_lidas ? { ...x, nao_lidas: 0 } : x)));
      load(scope, true);
      setMarcandoLidas(false);
    }
  }

  async function marcarTodasLidas() {
    setMenuLista(false);
    if (marcandoLidas) return;
    // Com pesquisa — ou etiqueta que a tela filtra sozinha, sem lista de etiquetas da conta —, vale exatamente o
    // que a tela mostra. Senão, o filtro inteiro no servidor, inclusive as páginas que ainda não desceram.
    const params = paramsDaLista(scope, viewRef.current);
    if (!params) {
      toast.error("A data de início é depois da data final. Acerte o período e tente de novo.");
      return;
    }
    const soNaTela = soOQueATelaMostra();
    const daTela = soNaTela ? filteredConvs.filter((c) => (c.nao_lidas || 0) > 0).map((c) => c.id) : null;
    if (daTela && !daTela.length) {
      toast("Nenhuma conversa não lida aqui.");
      return;
    }
    const filtro = { ...params };
    delete filtro.limit;
    const onde = termoDaBusca ? "desta pesquisa" : "desta lista";
    if (!confirm(`Marcar como lidas todas as conversas não lidas ${onde}? Vale para a equipe toda: a bolinha some para todos.`)) return;
    await enviarLidas(daTela, filtro);
  }

  /** A tela filtra algo que o servidor não sabe: a pesquisa, ou a etiqueta quando a conta não tem lista delas. */
  function soOQueATelaMostra() {
    return !!termoDaBusca || (navRef.current.type === "tag" && !etiquetaRef.current);
  }

  async function marcarEscolhidasLidas() {
    // só as que estão na tela: trocar de filtro no meio da seleção não leva junto o que sumiu da lista
    const ids = filteredConvs.filter((c) => escolhidas.has(c.id)).map((c) => c.id);
    if (!ids.length || marcandoLidas) return;
    if (await enviarLidas(ids, {})) sairDaSelecao();
  }

  function acoesDaConversa(c: Conversation): AcaoDaConversa[] {
    const lida = !(c.nao_lidas || 0) || c.id === openId;
    return [
      lida
        ? { chave: "nao-lida", icone: MessageSquareDot, rotulo: "Marcar como não lida", fazer: () => marcarNaoLida(c) }
        : { chave: "lida", icone: CheckCheck, rotulo: "Marcar como lida", fazer: () => marcarVisto(c.id) },
      c.fixada
        ? { chave: "desafixar", icone: PinOff, rotulo: "Desafixar", fazer: () => alternarFixada(c) }
        : { chave: "fixar", icone: Pin, rotulo: "Fixar no topo", fazer: () => alternarFixada(c) },
    ];
  }

  // Os botões de cima da lista. «Não lidas» e «Aguardando» da lateral já são uma leitura: escolher um botão
  // lá volta a lateral para «Todas», senão os dois filtros se anulariam.
  function escolherLeitura(l: Leitura) {
    setLeitura(l);
    leituraRef.current = l;
    if (navRef.current.type === "unread" || navRef.current.type === "waiting") {
      const todasNav: NavFilter = { type: "all" };
      setNavFilter(todasNav);
      navRef.current = todasNav;
    }
    load(scope, false, viewRef.current);
  }

  /** A busca não achou nada e havia filtro ligado (11/12/2026, M7): procura o mesmo termo sem filtro nenhum. */
  function procurarEmTudo() {
    const todasNav: NavFilter = { type: "all" };
    setNavFilter(todasNav);
    navRef.current = todasNav;
    setLeitura("tudo");
    leituraRef.current = "tudo";
    viewRef.current = null;
    etiquetaRef.current = null;
    setPeriodo(PERIODO_LIVRE);
    setResponsavel(TODOS_RESPONSAVEIS);
    setScope("todas");
    load("todas", false, null);
  }

  // As outras conversas do contato: em qualquer número e de qualquer data, e não só entre as carregadas.
  const contatoAberto = openConv?.external_id;
  useEffect(() => {
    setDoContato([]);
    if (!contatoAberto) return;
    let vale = true;
    api.get<Conversation[]>("/conversations", { params: { contato: contatoAberto, limit: 7 } })
      .then(({ data }) => { if (vale) setDoContato(data); })
      .catch(() => {});
    return () => { vale = false; };
  }, [contatoAberto]);

  async function openConversation(c: Conversation) {
    abertaRef.current = c.id;
    setOpenId(c.id);
    setOpenConv(c);
    marcarVisto(c.id);
    setNoteMode(false);
    setMentions([]);
    setCitando(null);
    setEncaminhando(null);
    setMenuMsg(null);
    setLoadingMsgs(true);
    setMsgs([]);
    try {
      const { data } = await api.get<{ conversation?: Conversation; messages: Message[] }>(
        `/conversations/${c.id}`,
      );
      rolarAoFim.current = true; // abriu a conversa: começa na mensagem mais recente
      setMsgs(data.messages || []);
      // Reflete o marcador persistido "já enviado ao CRM" ao reabrir a conversa.
      if (data.conversation) {
        const opId = data.conversation.crm_opportunity_id ?? null;
        setOpenConv((prev) => (prev && prev.id === c.id ? { ...prev, crm_opportunity_id: opId } : prev));
      }
    } catch {
      toast.error("Falha ao abrir conversa");
    } finally {
      setLoadingMsgs(false);
    }
  }

  const [crmSending, setCrmSending] = useState(false);

  // Funis do CRM do ERP. Carregados uma vez: a lista muda quando alguém cria um
  // funil lá, não durante o atendimento. Lista vazia = integração desligada ou
  // ERP fora do ar → o seletor some e o envio cai no funil padrão, como antes.
  type FunilCrm = { pipeline_id: number; nome: string; padrao: boolean; estagio_id: number; etapa_nome: string | null };
  const [funis, setFunis] = useState<FunilCrm[]>([]);
  const [funilEscolhido, setFunilEscolhido] = useState<number | null>(null);

  useEffect(() => {
    let vivo = true;
    api
      .get<{ funis: FunilCrm[] }>("/conversations/crm/funis")
      .then(({ data }) => {
        if (!vivo) return;
        const lista = data.funis ?? [];
        setFunis(lista);
        // Pré-seleciona o padrão da conta — assim o clique direto no botão faz
        // exatamente o que fazia antes de existir escolha.
        setFunilEscolhido((atual) => atual ?? (lista.find((f) => f.padrao) ?? lista[0])?.estagio_id ?? null);
      })
      .catch(() => { if (vivo) setFunis([]); });
    return () => { vivo = false; };
  }, []);

  async function enviarParaCrm(c: Conversation) {
    if (crmSending) return;
    setCrmSending(true);
    try {
      const { data } = await api.post<{ ok: boolean; oportunidade_id: number | null; ja_existia: boolean }>(
        `/conversations/${c.id}/enviar-crm`,
        { estagio_id: funilEscolhido },
      );
      const opId = data.oportunidade_id ?? null;
      setOpenConv((prev) => (prev && prev.id === c.id ? { ...prev, crm_opportunity_id: opId } : prev));
      mudarConvs((prev) => prev.map((x) => (x.id === c.id ? { ...x, crm_opportunity_id: opId } : x)));
      toast.success(data.ja_existia ? "Já estava no CRM ✓" : "Lead enviado ao CRM ✓");
    } catch (e: any) {
      const detail = e?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Não foi possível enviar ao CRM");
    } finally {
      setCrmSending(false);
    }
  }

  // 15/12/2026 (CCDA, Augusto): «ir direto para a agenda de dentro da conversa» e «abrir o card e voltar». Os cards são
  // lidos no clique: a conversa aberta há uma hora pode ter ganhado card agora há pouco.
  const [comAtalhos] = useState(atalhosLigados);
  const [pedindoAoCrm, setPedindoAoCrm] = useState<"abrir-card" | "agendar-visita" | null>(null);
  async function irAoCrm(acao: "abrir-card" | "agendar-visita", c: Conversation) {
    if (pedindoAoCrm) return;
    setPedindoAoCrm(acao);
    try {
      const { data } = await api.get<{ disponivel: boolean; cards: CardDoContato[] }>(`/conversations/${c.id}/crm/tarefas`);
      if (abertaRef.current !== c.id) return; // trocou de conversa enquanto o CRM respondia
      const cards = data.cards || [];
      const telefone = telefoneParaOCrm(c);
      // «Enviar para CRM» só aparece enquanto a conversa não aponta para um card: não mandar clicar no que não está na tela.
      const sumiu = Boolean(c.crm_opportunity_id);
      if (acao === "abrir-card" && cards.length === 0) {
        toast.error(
          sumiu
            ? "O card desta conversa não está mais no CRM. Em «Agendar visita» nasce um novo."
            : "Esta conversa ainda não tem card. Clique em «Enviar para CRM» para criar.",
        );
        return;
      }
      if (acao === "agendar-visita" && !telefone && !cards.some((x) => x.situacao === "ABERTA" && !x.campanha)) {
        toast.error(
          sumiu
            ? "Esta família não tem card aberto, e o número não aparece aqui. Marque pelo Calendário, em «Novo agendamento»."
            : "Esta conversa ainda não tem card aberto, e o número não aparece aqui. Clique em «Enviar para CRM» e depois agende.",
        );
        return;
      }
      pedirAoCrm(acao, { conversa: c.id, telefone, nome: nomeDaConversa(c), cards });
    } catch (e) {
      toast.error(erroDaApi(e) || "Não consegui falar com o CRM. Tente de novo.");
    } finally {
      setPedindoAoCrm(null);
    }
  }

  // 23/12/2026 (CCDA, Augusto): «Bloquear» também aqui, no topo da conversa — o mesmo bloqueio do card do CRM
  // (`ta_wa_bloqueio`, e os lembretes param). Só em conversa do WhatsApp oficial: quem bloqueia é a Meta.
  const [bloqueio, setBloqueio] = useState<{ conversa: number; disponivel: boolean; bloqueado: boolean; quem?: string | null } | null>(null);
  const [bloqueando, setBloqueando] = useState(false);
  const idOficialAberta = openConv?.connector_kind === "whatsapp_cloud" ? openConv.id : null;
  useEffect(() => {
    setBloqueio(null);
    if (!idOficialAberta) return;
    let vivo = true;
    api
      .get<{ disponivel: boolean; bloqueado: boolean; quem?: string | null }>(`/conversations/${idOficialAberta}/bloqueio`)
      .then(({ data }) => { if (vivo) setBloqueio({ conversa: idOficialAberta, ...data }); })
      .catch(() => { /* sem o estado, o botão não aparece: melhor que um botão que erra */ });
    return () => { vivo = false; };
  }, [idOficialAberta]);
  async function alternarBloqueio(c: Conversation) {
    if (bloqueando || !bloqueio || bloqueio.conversa !== c.id) return;
    const desbloquear = bloqueio.bloqueado;
    if (
      !desbloquear &&
      !(await confirmar({
        titulo: "Bloquear este número?",
        texto:
          "A pessoa deixa de conseguir escrever para o número oficial, e nada sai por ele para ela (os lembretes automáticos também param). A Meta só bloqueia quem escreveu nas últimas 24 horas. Dá para desbloquear depois, aqui ou no card.",
        confirmar: "Bloquear",
        perigo: true,
      }))
    )
      return;
    setBloqueando(true);
    try {
      await api.post(`/conversations/${c.id}/bloqueio`, { desbloquear });
      if (abertaRef.current === c.id) setBloqueio({ conversa: c.id, disponivel: true, bloqueado: !desbloquear, quem: null });
      toast.success(desbloquear ? "Número desbloqueado." : "Número bloqueado no WhatsApp oficial.");
    } catch (e) {
      const d = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      const r = d && typeof d === "object" ? (d as { mensagem?: string; o_que_fazer?: string }) : null;
      toast.error(
        r?.mensagem
          ? `${r.mensagem}${r.o_que_fazer ? ` O que fazer: ${r.o_que_fazer}` : ""}`
          : erroDaApi(e) || "Não consegui falar com a Meta. Tente de novo.",
      );
    } finally {
      setBloqueando(false);
    }
  }

  async function saveTags(convId: number, tags: string[]) {
    const norm: string[] = [];
    for (const t of tags) {
      const tt = t.trim().toLowerCase().slice(0, 24);
      if (tt && !norm.includes(tt)) norm.push(tt);
    }
    const next = norm.slice(0, 8);
    const antes = todas.find((c) => c.id === convId)?.tags ?? openConv?.tags ?? [];
    const aplicar = (lista: string[]) => {
      setOpenConv((prev) => (prev && prev.id === convId ? { ...prev, tags: lista } : prev));
      mudarConvs((prev) => prev.map((c) => (c.id === convId ? { ...c, tags: lista } : c)));
    };
    aplicar(next);
    try {
      const { data } = await api.put<{ tags: string[] }>(`/conversations/${convId}/tags`, { tags: next });
      if (data?.tags) aplicar(data.tags);
    } catch (e) {
      // Volta ao que era: a tela não pode mostrar uma etiqueta que o servidor não gravou.
      aplicar(antes);
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Erro ao salvar etiquetas");
    }
  }

  /** Emoji entra onde está o cursor, como no WhatsApp. */
  function inserirNoCursor(trecho: string) {
    const ta = taRef.current;
    if (!ta) {
      setReplyText((prev) => prev + trecho);
      return;
    }
    const ini = ta.selectionStart ?? replyText.length;
    const fim = ta.selectionEnd ?? replyText.length;
    const novo = replyText.slice(0, ini) + trecho + replyText.slice(fim);
    setReplyText(novo);
    requestAnimationFrame(() => {
      ta.focus();
      ta.setSelectionRange(ini + trecho.length, ini + trecho.length);
    });
  }

  function marcarRespondida(convId: number) {
    setOpenConv((prev) => (prev ? { ...prev, status: "handed_off" } : prev));
    mudarConvs((prev) => prev.map((c) => (c.id === convId ? { ...c, status: "handed_off" } : c)));
  }

  /** A capinha do link é montada no servidor depois do envio — busca de novo para ela aparecer. */
  function buscarCapinha(convId: number, texto: string) {
    if (!/(https?:\/\/|www\.)\S/i.test(texto)) return;
    window.setTimeout(() => {
      api.get<{ messages: Message[] }>(`/conversations/${convId}`)
        .then(({ data }) => setMsgs((prev) => ((data.messages || []).length >= prev.length ? data.messages : prev)))
        .catch(() => {});
    }, 6000);
  }

  async function enviarAnexo(arquivo: Blob, nome: string, legenda: string, voz: boolean) {
    if (!openConv || sending) return;
    const convId = openConv.id;
    setSending(true);
    try {
      const fd = new FormData();
      fd.append("arquivo", arquivo, nome);
      fd.append("content", legenda);
      fd.append("voz", voz ? "true" : "false");
      // Áudio pelo QR o WhatsApp não cita: sai sem citação, e a faixa fica para a próxima mensagem.
      const audioNoQr = (voz || (arquivo.type || "").startsWith("audio/")) && openConv.connector_kind === "whatsapp";
      const cita = citando && !audioNoQr ? citando : null;
      if (cita) fd.append("responder_a", String(cita.id));
      const { data } = await api.post<Message>(`/conversations/${convId}/reply-anexo`, fd, {
        headers: { "Content-Type": "multipart/form-data" },
        timeout: 120000,
      });
      setMsgs((prev) => [...prev, data]);
      if (cita && abertaRef.current === convId) setCitando(null);
      if (!voz) {
        setReplyText("");
        setAnexo(null);
      }
      marcarRespondida(convId);
      buscarCapinha(convId, legenda);
    } catch (e: unknown) {
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : voz ? "Não foi possível enviar o áudio" : "Não foi possível enviar o arquivo");
    } finally {
      setSending(false);
    }
  }

  async function iniciarGravacao() {
    const erro = await gravador.iniciar();
    if (erro) toast.error(erro);
  }

  async function enviarGravacao() {
    const g = await gravador.parar();
    if (!g) {
      toast.error("Nada foi gravado");
      return;
    }
    await enviarAnexo(g.blob, g.nome, "", true);
  }

  async function sendReply() {
    const text = replyText.trim();
    if (!openConv || sending) return;
    if (anexo && !noteMode) {
      await enviarAnexo(anexo, anexo.name, text, false);
      return;
    }
    if (!text) return;
    setSending(true);
    try {
      if (noteMode) {
        const { data } = await api.post<Message>(`/conversations/${openConv.id}/note`, { content: text, mentions });
        setMsgs((prev) => [...prev, data]);
        setReplyText("");
        setMentions([]);
      } else {
        const { data } = await api.post<Message>(`/conversations/${openConv.id}/reply`, {
          content: text,
          ...(citando ? { responder_a: citando.id } : {}),
        });
        setMsgs((prev) => [...prev, data]);
        setReplyText("");
        if (abertaRef.current === openConv.id) setCitando(null); // trocou de conversa no meio: não mexe na citação da outra
        marcarRespondida(openConv.id);
        buscarCapinha(openConv.id, text);
      }
    } catch (e: unknown) {
      // A recusa da citação explica o que fazer (mensagem antiga, da IA…) — mostra o motivo.
      const detail = (e as { response?: { data?: { detail?: unknown } } })?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Não foi possível enviar");
    } finally {
      setSending(false);
    }
  }

  /** Quem disse o balão citado — o mesmo rótulo do rodapé do balão. */
  function autorDe(c: { role?: string; member_id?: number | null } | null | undefined) {
    return autorDaCitacao(c, {
      contato: openConv ? nomeDaConversa(openConv) : null,
      meuId: me?.member_id,
      nomeDoMembro: (id) => members.find((x) => x.id === id)?.nome,
    });
  }

  function citar(m: Message) {
    setCitando(m);
    setNoteMode(false);
    requestAnimationFrame(() => taRef.current?.focus());
  }

  /** Reagir/tirar a reação — a barra do hover e o menu do botão direito usam o mesmo caminho. */
  async function reagir(m: Message, emoji: string) {
    if (!openConv) return;
    try {
      const { data } = await api.post<{ reacoes: Reacoes }>(
        `/conversations/${openConv.id}/mensagens/${m.id}/reacao`,
        { emoji },
      );
      setMsgs((prev) => prev.map((x) => (x.id === m.id ? { ...x, reacoes_json: data.reacoes } : x)));
    } catch (e: any) {
      const d = e?.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Não consegui reagir");
    }
  }

  async function abrirDebug(m: Message) {
    try {
      const { data } = await api.get(`/conversations/${openConv?.id}/debug/${m.id}`);
      setDebugMsg(data);
    } catch {
      toast.error("Falha ao carregar debug");
    }
  }

  // Fixadas e favoritas da conversa aberta: carregam ao abrir e a cada 30 s (o pino que um colega põe aparece sozinho).
  const [marcadas, setMarcadas] = useState<Marcadas>(SEM_MARCAS);
  // sobe a cada fixar/favoritar: a consulta de 30 s que saiu ANTES não sobrescreve o que acabou de mudar
  const versaoMarcas = useRef(0);
  const idAberta = openConv?.id;
  useEffect(() => {
    setMarcadas(SEM_MARCAS);
    if (!idAberta) return;
    let vale = true;
    const carregar = () => {
      const versao = versaoMarcas.current;
      api
        .get<Marcadas>(`/conversations/${idAberta}/marcadas`)
        .then(({ data }) => {
          if (vale && versao === versaoMarcas.current) setMarcadas(data || SEM_MARCAS);
        })
        .catch(() => {});
    };
    carregar();
    const t = window.setInterval(carregar, 30_000);
    return () => {
      vale = false;
      window.clearInterval(t);
    };
  }, [idAberta]);

  async function marcar(messageId: number, tipo: "fixar" | "favorita", sim: boolean) {
    const conv = openConv;
    if (!conv) return;
    versaoMarcas.current += 1;
    try {
      const { data } = await api.post<Marcadas>(`/conversations/${conv.id}/mensagens/${messageId}/${tipo}`, { sim });
      versaoMarcas.current += 1;
      if (abertaRef.current === conv.id) setMarcadas(data || SEM_MARCAS);
      toast.success(
        tipo === "fixar" ? (sim ? "Fixada no topo da conversa" : "Desafixada") : sim ? "Adicionada às favoritas" : "Tirada das favoritas",
      );
    } catch (e: any) {
      const d = e?.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Não consegui salvar");
    }
  }

  /** Clicar na fixada leva até ela; se é antiga e não está carregada na tela, avisa em vez de não fazer nada. */
  function irParaFixada(id: number) {
    if (document.getElementById(`msg-${id}`)) irParaMensagem(id);
    else toast("Essa mensagem é antiga e não está carregada aqui. Role a conversa para cima.");
  }

  /** Pode reagir pelo painel? Mensagem com chave do WhatsApp — no QR e, desde 09/12/2026, no oficial
   *  (a nossa mensagem lá não guarda a chave: o servidor acha pelo status de entrega, igual ao citar). */
  function podeReagir(m: Message) {
    if (editandoId === m.id || m.role === "note" || m.role === "ligacao" || m.apagada_em) return false;
    const canal = openConv?.connector_kind;
    if (canal === "whatsapp") return !!m.wa_message_id;
    if (canal !== "whatsapp_cloud") return false;
    // a Meta só entrega reação com a janela de 24 h aberta e em mensagem de até 30 dias (o servidor também barra)
    if (janelaOficialFechada || msDesde(m.created_at) > 30 * 24 * 3600 * 1000) return false;
    if (m.wa_message_id) return true;
    return (m.role === "agent" || m.role === "assistant") && ["enviada", "entregue", "lida"].includes(m.entrega || "");
  }

  /** Anexos com arquivo de verdade (link e mídia que não baixou ficam de fora), com o índice original. */
  function anexosParaBaixar(m: Message): { a: Attachment; i: number }[] {
    return (m.attachments_json || [])
      .map((a, i) => ({ a, i }))
      .filter(({ a }) => a && a.kind !== "link" && !!a.url && !a.erro);
  }

  /** «Baixar»: o armazenamento não deixa o navegador baixar direto (sem CORS), então passa pelo servidor. */
  async function baixarAnexos(m: Message) {
    if (!openConv) return;
    const lista = anexosParaBaixar(m);
    for (const { a, i } of lista) {
      try {
        const { data } = await api.get<Blob>(`/conversations/${openConv.id}/mensagens/${m.id}/anexos/${i}`, {
          responseType: "blob",
        });
        const href = URL.createObjectURL(data);
        const link = document.createElement("a");
        link.href = href;
        link.download = nomeParaBaixar(a, m.id, i);
        document.body.appendChild(link);
        link.click();
        link.remove();
        window.setTimeout(() => URL.revokeObjectURL(href), 10_000);
      } catch (e: any) {
        let detalhe: unknown = e?.response?.data?.detail;
        const corpo = e?.response?.data;
        if (!detalhe && corpo instanceof Blob) {
          try {
            detalhe = JSON.parse(await corpo.text())?.detail;
          } catch {
            /* corpo não é JSON */
          }
        }
        toast.error(typeof detalhe === "string" ? detalhe : "Não consegui baixar o arquivo");
        return;
      }
    }
  }

  /** Apagar para todos — espelho de `motivo_para_nao_apagar` (o servidor confere de novo): só no QR, só a
   *  mensagem que saiu deste número, até 48 h; a própria, ou a de qualquer um para dono e administrador. */
  function podeApagar(m: Message) {
    if (!openConv || openConv.connector_kind !== "whatsapp" || m.apagada_em || editandoId === m.id) return false;
    if (m.role !== "agent" || !m.wa_message_id || !m.wa_from_me) return false;
    if (!me?.ve_tudo && (!me?.member_id || m.member_id !== me.member_id)) return false;
    return msDesde(m.created_at) <= JANELA_APAGAR_MS;
  }

  /** Espelho de `saiu_em_varias_partes`: vídeo, documento ou áudio com texto, no QR, saem em duas mensagens, e
   *  vários arquivos em várias — só guardamos a chave de uma, então «apagar» apagaria só um pedaço. */
  function saiuEmVariasPartes(m: Message) {
    const anexos = (m.attachments_json || []).filter((a) => a && a.kind !== "link");
    if (anexos.length > 1) return true;
    const t = (m.content || "").trim();
    const temTexto = !!t && !/^\[(image|audio|video|document|sticker|file)\]$/i.test(t);
    return anexos.length === 1 && temTexto && anexos[0].kind !== "image"; // no QR só a foto leva legenda
  }

  async function apagarParaTodos(m: Message) {
    const conv = openConv;
    if (!conv) return;
    if (saiuEmVariasPartes(m)) {
      // explica antes de pedir confirmação: o servidor recusaria depois do «sim»
      toast.error(
        "Esta mensagem pode ter chegado ao contato em mais de uma parte (arquivo e texto separados), e daqui só dá para apagar uma delas. Apague pelo celular do número, tocando em cada parte.",
        { duration: 7000 },
      );
      return;
    }
    const sim = await confirmar({
      titulo: "Apagar para todos?",
      texto: "O contato passa a ver «Esta mensagem foi apagada». Aqui no painel a equipe continua vendo o que foi escrito, com quem apagou e quando.",
      confirmar: "Apagar para todos",
      perigo: true,
    });
    if (!sim) return;
    try {
      const { data } = await api.post<Message>(`/conversations/${conv.id}/mensagens/${m.id}/apagar`);
      if (abertaRef.current !== conv.id) return; // trocou de conversa no meio: não mexe na outra
      setMsgs((prev) => prev.map((x) => (x.id === m.id ? { ...x, ...data } : x)));
      // a resposta citando traria de volta o texto que acabou de ser apagado
      setCitando((c) => (c?.id === m.id ? null : c));
      toast.success("Apagada para todos");
    } catch (e: any) {
      const d = e?.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Não consegui apagar");
    }
  }

  /** Encaminhar — o mesmo critério de `o_que_encaminhar`: texto de verdade ou arquivo que baixou. */
  function podeEncaminhar(m: Message) {
    if (!openConv || m.role === "note" || m.role === "ligacao" || m.apagada_em || editandoId === m.id) return false;
    const t = (m.content || "").trim();
    // «[áudio não compreendido]» = transcrição do oficial que falhou: não é fala de ninguém
    const texto = t && !/^\[(image|audio|video|document|sticker|file)\]$/i.test(t) && t !== "[áudio não compreendido]" ? t : "";
    return !!texto || anexosParaBaixar(m).length > 0;
  }

  function destinoDe(c: Conversation): DestinoDeEncaminhar {
    const titulo = nomeDaConversa(c);
    const tel = telefoneDaConversa(c);
    // o rótulo do número às vezes é só dígitos («5511969882166»): formata igual ao telefone do contato
    const numero = /^\d{10,}$/.test(c.canal_rotulo || "") ? fmtPhone(c.canal_rotulo!) : c.canal_rotulo || "";
    return { id: c.id, titulo, subtitulo: [tel !== titulo ? tel : "", numero ? `pelo ${numero}` : ""].filter(Boolean).join(" · ") };
  }

  const ehWhatsApp = (c: Conversation) => c.connector_kind === "whatsapp" || c.connector_kind === "whatsapp_cloud";

  async function buscarDestinos(termo: string): Promise<DestinoDeEncaminhar[]> {
    const { data } = await api.get<Conversation[]>("/conversations", { params: { busca: termo, limit: 30 } });
    return (data || []).filter((c) => ehWhatsApp(c) && c.id !== openConv?.id).map(destinoDe);
  }

  async function encaminharPara(m: Message, convId: number, ids: number[]): Promise<ResultadoDeEncaminhar[]> {
    try {
      const { data } = await api.post<{ resultados: ResultadoDeEncaminhar[] }>(
        `/conversations/${convId}/mensagens/${m.id}/encaminhar`,
        { para: ids },
      );
      const ok = (data.resultados || []).filter((r) => r.ok);
      if (ok.length === 1) toast.success(`Encaminhada para ${ok[0].nome || "a conversa"}`);
      else if (ok.length > 1) toast.success(`Encaminhada para ${ok.length} conversas`);
      return data.resultados || [];
    } catch (e: any) {
      const d = e?.response?.data?.detail;
      toast.error(typeof d === "string" ? d : "Não consegui encaminhar");
      throw e;
    }
  }

  /** O que o menu do balão oferece — só o que o sistema já faz com aquela mensagem, naquele canal. */
  function acoesDaMensagem(m: Message, selecao: string): AcaoDaConversa[] {
    const acoes: AcaoDaConversa[] = [];
    const texto = m.content && !/^\[(image|audio|video|document|sticker|file)\]$/i.test(m.content.trim()) ? m.content : "";
    if (openConv && openConv.status !== "closed" && editandoId !== m.id && !m.apagada_em && podeCitar(m, openConv.connector_kind)) {
      acoes.push({ chave: "responder", icone: Reply, rotulo: "Responder", fazer: () => citar(m) });
    }
    if (podeEncaminhar(m)) {
      const origem = openConv?.id;
      if (origem) acoes.push({ chave: "encaminhar", icone: Forward, rotulo: "Encaminhar", fazer: () => setEncaminhando({ m, convId: origem }) });
    }
    if (selecao || texto) {
      acoes.push({
        chave: "copiar",
        icone: Copy,
        rotulo: selecao ? "Copiar seleção" : "Copiar",
        fazer: () => {
          navigator.clipboard
            .writeText(selecao || baloesDaResposta(m)?.join("\n\n") || texto)
            .then(() => toast.success("Copiado"))
            .catch(() => toast.error("Não consegui copiar"));
        },
      });
    }
    const arquivos = anexosParaBaixar(m).length;
    if (openConv && arquivos) {
      acoes.push({
        chave: "baixar",
        icone: Download,
        rotulo: arquivos > 1 ? `Baixar ${arquivos} arquivos` : "Baixar",
        fazer: () => void baixarAnexos(m),
      });
    }
    if (openConv && m.role !== "ligacao" && editandoId !== m.id) {
      const fixada = marcadas.fixadas.some((f) => f.message_id === m.id);
      const favorita = marcadas.favoritas.includes(m.id);
      acoes.push({ chave: "fixar", icone: fixada ? PinOff : Pin, rotulo: fixada ? "Desafixar" : "Fixar", fazer: () => void marcar(m.id, "fixar", !fixada) });
      acoes.push({
        chave: "favorita",
        icone: favorita ? StarOff : Star,
        rotulo: favorita ? "Tirar dos favoritos" : "Favoritar",
        fazer: () => void marcar(m.id, "favorita", !favorita),
      });
    }
    if (openConv && editandoId !== m.id && !m.apagada_em && podeEditarMensagem(m, me?.member_id)) {
      acoes.push({ chave: "editar", icone: Pencil, rotulo: "Editar", fazer: () => setEditandoId(m.id) });
    }
    if (m.role === "assistant") {
      acoes.push({ chave: "ensinar", icone: GraduationCap, rotulo: "Ensinar o agente", fazer: () => openTeach(m) });
      acoes.push({ chave: "debug", icone: Search, rotulo: "Ver o prompt enviado à IA", fazer: () => abrirDebug(m) });
    }
    if (podeApagar(m)) {
      acoes.push({ chave: "apagar", icone: Trash2, rotulo: "Apagar para todos", perigo: true, fazer: () => void apagarParaTodos(m) });
    }
    return acoes;
  }

  /** Clicar na citação leva até o balão original e o faz piscar. */
  function irParaMensagem(id: number) {
    const el = document.getElementById(`msg-${id}`);
    if (!el) return;
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    setDestacada(id);
    window.setTimeout(() => setDestacada((d) => (d === id ? null : d)), 1600);
  }

  async function saveAssign(convId: number, memberId: number | null) {
    const m = members.find((x) => x.id === memberId);
    const nome = m?.nome || null;
    setOpenConv((prev) => (prev && prev.id === convId ? { ...prev, assigned_member_id: memberId, assigned_to: nome } : prev));
    mudarConvs((prev) => prev.map((c) => (c.id === convId ? { ...c, assigned_member_id: memberId, assigned_to: nome } : c)));
    try {
      await api.put(`/conversations/${convId}/assign`, { member_id: memberId });
    } catch {
      toast.error("Não consegui trocar o responsável");
    }
  }

  async function savePriority(convId: number, priority: string) {
    setOpenConv((prev) => (prev && prev.id === convId ? { ...prev, priority } : prev));
    mudarConvs((prev) => prev.map((c) => (c.id === convId ? { ...c, priority } : c)));
    try {
      await api.put(`/conversations/${convId}/priority`, { priority });
    } catch {
      toast.error("Erro ao salvar prioridade");
    }
  }

  async function saveTeam(convId: number, teamId: number | null) {
    setOpenConv((prev) => (prev && prev.id === convId ? { ...prev, team_id: teamId } : prev));
    mudarConvs((prev) => prev.map((c) => (c.id === convId ? { ...c, team_id: teamId } : c)));
    try {
      await api.put(`/conversations/${convId}/team`, { team_id: teamId });
    } catch {
      toast.error("Erro ao atribuir time");
    }
  }

  async function changeStatus(id: number, action: "handoff" | "resume" | "resolve") {
    try {
      const { data } = await api.post<{ status: string }>(`/conversations/${id}/${action}`);
      const newStatus = data.status;
      setOpenConv((prev) => (prev && prev.id === id ? { ...prev, status: newStatus } : prev));
      mudarConvs((prev) => prev.map((c) => (c.id === id ? { ...c, status: newStatus } : c)));
      const labels: Record<string, string> = {
        handoff: "Você assumiu — a IA está pausada",
        resume: "Devolvido para a IA",
        resolve: "Conversa resolvida",
      };
      toast.success(labels[action]);
    } catch {
      toast.error("Não foi possível atualizar");
    }
  }

  async function applyMacro(macroId: number) {
    if (!openId) return;
    try {
      const { data } = await api.post<{ executed: string[] }>(`/macros/${macroId}/apply?conversation_id=${openId}`);
      toast.success(`Macro aplicada: ${(data.executed || []).join(", ") || "ok"}`);
      if (openConv) openConversation(openConv);
      load();
    } catch {
      toast.error("Erro ao aplicar macro");
    }
  }

  // Abre o modal "Ensinar" pré-preenchido: pergunta = última msg do cliente antes
  // desta resposta da IA; resposta = a própria resposta (editável antes de salvar).
  function openTeach(m: Message) {
    const idx = msgs.findIndex((x) => x.id === m.id);
    let question = "";
    for (let i = idx - 1; i >= 0; i--) {
      if (msgs[i].role === "user" && msgs[i].content) {
        question = msgs[i].content || "";
        break;
      }
    }
    setConfirmandoTeach(false);
    setTeach({ question, answer: m.content || "", messageId: m.id });
  }

  // Aprendizado supervisionado: a resposta revisada vira conhecimento indexado (RAG)
  // que o agente passa a consultar. Reusa POST /knowledge/from-feedback.
  async function saveTeach() {
    if (!teach || !openConv) return;
    const answer = teach.answer.trim();
    if (!answer) {
      toast.error("A resposta não pode ficar vazia");
      return;
    }
    setTeaching(true);
    try {
      await api.post("/knowledge/from-feedback", {
        agent_id: openConv.agent_id,
        question: teach.question.trim() || null,
        answer,
        conversation_id: openConv.id,
        source_message_id: teach.messageId,
      });
      toast.success("Aprendido — o agente passa a usar isso nas próximas respostas.");
      setTeach(null);
      setConfirmandoTeach(false);
    } catch (err: any) {
      const detail = err?.response?.data?.detail;
      toast.error(typeof detail === "string" ? detail : "Falha ao ensinar");
    } finally {
      setTeaching(false);
    }
  }

  // Troca de folder na sub-nav: define o filtro e recarrega. Todos são filtrados no SERVIDOR
  // (25/11/2026) — a etiqueta sem lista de etiquetas é a única que ainda filtra só as carregadas.
  function selectNav(nav: NavFilter) {
    setNavFilter(nav);
    navRef.current = nav;
    if (nav.type === "unread" || nav.type === "waiting") {
      setLeitura("tudo");
      leituraRef.current = "tudo";
    }
    const v = nav.type === "mentions" ? "mentions" : nav.type === "participants" ? "participating" : null;
    viewRef.current = v;
    etiquetaRef.current = nav.type === "tag" && etiquetas.length > 0 ? nav.value : null;
    load(scope, false, v);
  }

  // ─── Derivados ───
  // Os nomes da lateral vêm do resumo (todas as conversas); sem ele, das carregadas, como antes.
  const allTags = Array.from(new Set([...(resumo?.etiquetas.map((e) => e.nome) || []), ...convs.flatMap((c) => c.tags || [])])).sort();
  // Lateral: com lista, as etiquetas da lista (marcadas «na lateral») — sempre as mesmas, como no
  // Chatwoot — mais alguma antiga que apareça nas conversas. Sem lista, as que aparecem nas conversas.
  const tagsDaLateral = etiquetas.length
    ? [...etiquetas.filter((e) => e.na_lateral).map((e) => e.nome), ...allTags.filter((t) => !etiquetaPorNome.has(t))]
    : allTags;
  const channels = resumo ? resumo.canais.map((c) => c.canal) : Array.from(new Set(convs.map((c) => c.connector_kind || "outro")));
  const agentsList = Array.from(
    new Set((resumo ? resumo.agentes.map((a) => a.nome) : convs.map((c) => c.agent_nome)).filter(Boolean) as string[]),
  ).sort();
  // Números (um por conector): só vale a pena listar quando há mais de um.
  const numerosList = resumo
    ? resumo.numeros.map((n) => n.rotulo)
    : Array.from(new Set(convs.map((c) => c.canal_rotulo).filter(Boolean) as string[])).sort();
  const resumoDoNumero = new Map((resumo?.numeros || []).map((n) => [n.rotulo, n]));
  // 09/11/2026 (M7): de quem é cada número, para a linha e o cartão de hover. Um número pode ter
  // mais de um cadastro (o 9150 da M7 foi da Isabella e hoje é do agente).
  const agenteNome = new Map<number, string>();
  for (const c of convs) if (c.agent_nome) agenteNome.set(c.agent_id, c.agent_nome);
  for (const a of resumo?.agentes || []) if (a.nome) agenteNome.set(a.id, a.nome);
  const infoDoNumero = (rotulo: string): InfoNumero => {
    const digitos = rotulo.replace(/\D/g, "");
    const ids = new Set<number>(resumoDoNumero.get(rotulo)?.connector_ids || []);
    for (const c of convs) if (c.canal_rotulo === rotulo && c.connector_id) ids.add(c.connector_id);
    for (const k of conectores) {
      const fone = (k.config_summary?.phone || "").replace(/\D/g, "");
      if (digitos && fone === digitos) ids.add(k.id);
    }
    const cadastros = Array.from(ids).map((id) => {
      const k = conectores.find((x) => x.id === id);
      const viaConversa = convs.find((c) => c.connector_id === id);
      const dono = k?.member_id ? members.find((m) => m.id === k.member_id) || null : null;
      // 27/11/2026: o estado do número vem do motor (`/team/presenca`); o gravado só se ainda não leu.
      const vivo = numeroAoVivo.get(id);
      return {
        id,
        modo: k?.modo || viaConversa?.canal_modo || resumoDoNumero.get(rotulo)?.modo || "agente",
        ligado: vivo ? vivo.ligado : k ? k.enabled : true,
        status: vivo?.status ?? k?.config_summary?.status ?? null,
        ultima_msg_em: vivo?.ultima_msg_em ?? null,
        dono,
        presenca: dono ? presencaDe.get(dono.id) ?? null : null,
        agente: agenteNome.get(k?.agent_id ?? viaConversa?.agent_id ?? -1) ?? viaConversa?.agent_nome ?? null,
        tambem: members.filter((m) => (m.numeros || []).some((n) => n.id === id && n.compartilhado)),
      };
    });
    return { rotulo, cadastros };
  };

  const todas = useMemo(
    () => porData(maisAntigas.length ? semRepetir([...convs, ...maisAntigas]) : convs),
    [convs, maisAntigas],
  );
  const termoDaBusca = search.trim();
  // Achadas no servidor já casaram com o termo (inclusive sem acento e por telefone formatado).
  const doServidor = new Set(achadas && achadas.termo === termoDaBusca ? achadas.lista.map((c) => c.id) : []);
  const candidatas = doServidor.size && achadas ? porData(semRepetir([...todas, ...achadas.lista])) : todas;
  const filteredConvs = candidatas.filter((c) => {
    if (navFilter.type === "channel" && (c.connector_kind || "outro") !== navFilter.value) return false;
    if (navFilter.type === "numero" && c.canal_rotulo !== navFilter.value) return false;
    if (navFilter.type === "agent" && c.agent_nome !== navFilter.value) return false;
    if (navFilter.type === "tag" && !(c.tags || []).includes(navFilter.value)) return false;
    if (navFilter.type === "team" && c.team_id !== navFilter.value) return false;
    if (navFilter.type === "unattended" && (c.status === "closed" || c.assigned_member_id)) return false;
    // a conversa aberta fica na lista mesmo depois de vista, para não sumir debaixo de quem está lendo
    if (navFilter.type === "unread" && !(c.nao_lidas || 0) && c.id !== openId) return false;
    // 16/11/2026 (CCDA) — «Aguardando resposta»: a família falou por último e ninguém respondeu (nem a
    // IA, nem a equipe). É o que pede ação; a aberta fica na lista, como em «Não lidas».
    if (navFilter.type === "waiting" && !(aguardando(c) || c.id === openId)) return false;
    if (leitura === "nao_lidas" && !(c.nao_lidas || 0) && c.id !== openId) return false;
    if (leitura === "lidas" && (c.nao_lidas || 0) > 0 && c.id !== openId) return false;
    if (leitura === "aguardando" && !(aguardando(c) || c.id === openId)) return false;
    // menções/participantes já vêm filtradas do backend (view=…); aqui só a busca
    if (termoDaBusca && !doServidor.has(c.id)) {
      const q = termoDaBusca.toLowerCase();
      const name = `${c.crm_nome || ""} ${c.agenda_nome || ""} ${c.contact_name || ""} ${c.telefone_oculto || ""} ${c.external_id || ""}`.toLowerCase();
      const prev = (c.last_preview || "").toLowerCase();
      if (!name.includes(q) && !prev.includes(q)) return false;
    }
    return true;
  });

  const totalCount = resumo?.total ?? convs.length;
  const unattendedCount = resumo?.nao_atendidas ?? convs.filter((c) => c.status !== "closed" && !c.assigned_member_id).length;
  const naoLidasCount = resumo?.nao_lidas ?? convs.filter((c) => (c.nao_lidas || 0) > 0 && c.id !== openId).length;
  const aguardandoCount = resumo?.aguardando ?? convs.filter(aguardando).length;
  // 16/11/2026 (CCDA): na lateral, o número de cada grupo é de conversas NÃO LIDAS (padrão Gmail/Chatwoot).
  // Antes era o total do grupo, e «Débora 10» era lido como «10 não lidas».
  const naoLidasOnde = (f: (c: Conversation) => boolean) =>
    convs.filter((c) => f(c) && (c.nao_lidas || 0) > 0 && c.id !== openId).length;
  const naoLidasDoAgente = (nome: string) =>
    resumo
      ? resumo.agentes.filter((a) => a.nome === nome).reduce((n, a) => n + a.nao_lidas, 0)
      : naoLidasOnde((c) => c.agent_nome === nome);
  const naoLidasDaLateral: number | null =
    navFilter.type === "all" ? naoLidasCount
    : navFilter.type === "channel" ? (resumo ? resumo.canais.find((x) => x.canal === navFilter.value)?.nao_lidas ?? 0 : naoLidasOnde((c) => (c.connector_kind || "outro") === navFilter.value))
    : navFilter.type === "numero" ? (resumoDoNumero.get(navFilter.value)?.nao_lidas ?? naoLidasOnde((c) => c.canal_rotulo === navFilter.value))
    : navFilter.type === "agent" ? naoLidasDoAgente(navFilter.value)
    : navFilter.type === "tag" ? (resumo ? resumo.etiquetas.find((x) => x.nome === navFilter.value)?.nao_lidas ?? 0 : naoLidasOnde((c) => (c.tags || []).includes(navFilter.value)))
    : navFilter.type === "team" ? (resumo ? resumo.times.find((x) => x.id === navFilter.value)?.nao_lidas ?? 0 : naoLidasOnde((c) => c.team_id === navFilter.value))
    : null;
  const navTitle =
    navFilter.type === "all" ? "Todas as conversas"
    : navFilter.type === "unattended" ? "Não atendidas"
    : navFilter.type === "unread" ? "Não lidas"
    : navFilter.type === "waiting" ? "Aguardando resposta"
    : navFilter.type === "mentions" ? "Menções"
    : navFilter.type === "participants" ? "Participantes"
    : navFilter.type === "channel" ? channelLabel(navFilter.value === "outro" ? null : navFilter.value)
    : navFilter.type === "team" ? (teams.find((t) => t.id === navFilter.value)?.name || "Time")
    : navFilter.type === "numero" ? tituloComNumero(infoDoNumero(navFilter.value))
    : navFilter.type === "agent" ? navFilter.value
    : `#${navFilter.value}`;

  const priorConvs = openConv ? doContato.filter((c) => c.id !== openConv.id).slice(0, 6) : [];

  const activeMembers = members.filter((m) => m.status === "active");
  const assignedMember = openConv ? members.find((m) => m.id === openConv.assigned_member_id) : undefined;
  const assignedTeam = openConv?.team_id ? teams.find((t) => t.id === openConv.team_id) : undefined;
  // Anexos: mídia real das mensagens (foto/áudio/doc do WhatsApp, persistida em R2) +
  // links/arquivos compartilhados no corpo das mensagens.
  const label40 = (s: string) => (s.length > 38 ? s.slice(0, 38) + "…" : s);
  const attachments: { url: string; label: string; kind: string }[] = [];
  if (openConv) {
    const seen = new Set<string>();
    for (const m of msgs) {
      for (const a of m.attachments_json || []) {
        if (!a.url || seen.has(a.url)) continue;
        seen.add(a.url);
        const tail = a.url.split("?")[0].split("/").filter(Boolean).pop() || a.kind || "arquivo";
        attachments.push({ url: a.url, kind: a.kind || "file", label: label40(a.name || a.title || tail) });
      }
      for (const u of (m.content || "").match(/https?:\/\/[^\s)<>"']+/g) || []) {
        if (seen.has(u)) continue;
        seen.add(u);
        const tail = u.split("?")[0].split("/").filter(Boolean).pop() || u.replace(/^https?:\/\//, "");
        attachments.push({ url: u, kind: "link", label: label40(tail) });
      }
    }
  }

  // Filtro de período e responsável (09/11/2026, M7)
  const janela = janelaDoPeriodo(periodo);
  const datasTrocadas = !!(janela.de && janela.ate && janela.de > janela.ate);
  const filtroAtivo = periodo.modo !== "todas" || responsavel !== TODOS_RESPONSAVEIS;
  // 🚨 «Qualquer pessoa», não «Todos»: a aba de fila logo acima já se chama «Todos», e dois «Todos» lado a lado
  //    não dizem qual é o quê. Sem ícone no gatilho: a coluna tem 340 px e o ícone cortava «Mês passado».
  const opcoesResponsavel = [
    { value: TODOS_RESPONSAVEIS, label: "Qualquer pessoa" },
    { value: 0, label: "Sem responsável" },
    ...[...activeMembers]
      .sort((a, b) => a.nome.localeCompare(b.nome, "pt-BR"))
      .map((m) => ({ value: m.id, label: m.nome })),
  ];
  const nomeDoResponsavel = (id: number | null | undefined) => (id ? members.find((m) => m.id === id)?.nome : undefined);
  const resumoDoFiltro = (() => {
    const n = filteredConvs.length;
    const partes = [`${n} ${n === 1 ? "conversa" : "conversas"}`];
    if (periodo.modo !== "todas") partes.push(`${n === 1 ? "criada" : "criadas"} ${rotuloDoPeriodo(periodo)}`);
    if (responsavel === 0) partes.push("sem responsável");
    else if (responsavel !== TODOS_RESPONSAVEIS) partes.push(`de ${nomeDoResponsavel(responsavel) || "—"}`);
    if (temMais && !termoDaBusca) partes.push("há mais no fim da lista");
    return partes.join(" · ");
  })();
  const campoData = `flex-1 min-w-0 h-8 px-2 text-[13px] rounded-[8px] bg-[#F1F3F5] dark:bg-[#16191f] text-[#262626] dark:text-slate-200 outline-none focus:shadow-[0_0_0_2px_#003083] dark:focus:shadow-[0_0_0_2px_#5b9bff] transition-shadow tabular-nums`;

  const scopeTabs = [
    { k: "todas", label: "Todos" },
    { k: "unassigned", label: "Não atribuídas" },
    ...(me?.member_id ? [{ k: "mine", label: "Minhas" }] : []),
    { k: "snoozed", label: "Adiadas" },
  ] as { k: "todas" | "mine" | "unassigned" | "snoozed"; label: string }[];

  // O que está escondendo conversa da busca, com o nome que a tela dá a cada filtro.
  const filtrosDaBusca = [
    navFilter.type !== "all" ? navTitle : "",
    leitura !== "tudo" ? LEITURAS.find((l) => l.k === leitura)?.label || "" : "",
    scope !== "todas" ? scopeTabs.find((t) => t.k === scope)?.label || "" : "",
    periodo.modo !== "todas" ? rotuloDoPeriodo(periodo) : "",
    responsavel === 0 ? "sem responsável" : responsavel !== TODOS_RESPONSAVEIS ? `de ${nomeDoResponsavel(responsavel) || "—"}` : "",
  ].filter(Boolean);

  // Sub-nav (filas/canais/etiquetas/times). Em modo STANDALONE vai pro sidebar
  // principal (via portal pro slot #ta-conversas-subnav) — libera espaço no inbox.
  // Em modo EMBED (?embed=1, ex: inbox dentro do Tier Empresas), o sidebar do Agent
  // é escondido → renderizamos a sub-nav como COLUNA aqui dentro (senão ela some).
  const embed = new URLSearchParams(window.location.search).get("embed") === "1";
  // Contato ao lado × por cima (12/11/2026). Painel de 320 px abaixo de 1.280 (384 acima) e ao lado
  // sempre que o chat fica com pelo menos 380 px; menos que isso, por cima — a regra de 09/11 (M7,
  // notebook com zoom de 125–150%, chat com ~90 px) continua valendo onde ela era necessária.
  // 16/11/2026 (dono): «no Agent o contato fica junto da conversa e o botão esconde; no Atendimento
  // não». Tela dele: 1.920 a 150% = 1.280 px; no CRM sobram ~1.000 para o Atendimento e o chat ficava
  // com 280 px — abaixo dos 380, por cima. No Agent a mesma tela abre AO LADO (a conta não desconta a
  // barra do Agent; o chat real fica com ~300 px). Mesmo padrão nos dois: ao lado, e por cima só quando
  // o chat ficaria espremido de verdade (< 240 px — o caso da M7 de 09/11 tinha 90).
  const CHAT_MINIMO = 240;
  const painelLargura = largura >= 1280 ? 384 : 320;
  const sobraChat =
    largura - (embed ? (menuRecolhido ? 60 : colMenu.largura) : 0) - (listaRecolhida && openConv ? 0 : colLista.largura) - painelLargura;
  const contatoPorCima = contatoEscolha ? contatoEscolha === "cima" : sobraChat < CHAT_MINIMO;
  function alternarContatoModo() {
    const v = contatoPorCima ? "lado" : "cima";
    setContatoEscolha(v);
    try {
      localStorage.setItem(CHAVE_CONTATO, v);
    } catch {
      /* navegador sem armazenamento: vale só nesta sessão */
    }
  }
  const [subNavSlot, setSubNavSlot] = useState<HTMLElement | null>(null);
  useEffect(() => {
    if (!embed) setSubNavSlot(document.getElementById("ta-conversas-subnav"));
  }, [embed]);
  const subNav = (
    <div className="space-y-0.5">
      <SubNavItem icon={Inbox} label="Todas as conversas" count={totalCount} active={navFilter.type === "all"} onClick={() => selectNav({ type: "all" })} />
      <SubNavItem icon={MessageSquareDot} label="Não lidas" count={naoLidasCount} naoLidas active={navFilter.type === "unread"} onClick={() => selectNav({ type: "unread" })} />
      <SubNavItem icon={Hourglass} label="Aguardando resposta" count={aguardandoCount} active={navFilter.type === "waiting"} onClick={() => selectNav({ type: "waiting" })} />
      <SubNavItem icon={Clock} label="Não atendidas" count={unattendedCount} active={navFilter.type === "unattended"} onClick={() => selectNav({ type: "unattended" })} />
      <SubNavItem icon={AtSign} label="Menções" active={navFilter.type === "mentions"} onClick={() => selectNav({ type: "mentions" })} />
      <SubNavItem icon={Users} label="Participantes" active={navFilter.type === "participants"} onClick={() => selectNav({ type: "participants" })} />
      {channels.length > 0 && (
        <SubNavGroup title="Canais" icon={MessageSquare}>
          {channels.map((ch) => (
            <SubNavItem
              key={ch}
              icon={MessageSquare}
              label={channelLabel(ch === "outro" ? null : ch)}
              count={resumo ? resumo.canais.find((x) => x.canal === ch)?.nao_lidas ?? 0 : naoLidasOnde((c) => (c.connector_kind || "outro") === ch)}
              naoLidas
              active={navFilter.type === "channel" && navFilter.value === ch}
              onClick={() => selectNav({ type: "channel", value: ch })}
            />
          ))}
        </SubNavGroup>
      )}
      {numerosList.length > 1 && (
        <SubNavGroup title="Números" icon={Smartphone}>
          {numerosList.map((n) => (
            <NumeroNaLateral
              key={n}
              info={infoDoNumero(n)}
              conversas={resumoDoNumero.get(n)?.total ?? convs.filter((c) => c.canal_rotulo === n).length}
              naoLidas={resumoDoNumero.get(n)?.nao_lidas ?? naoLidasOnde((c) => c.canal_rotulo === n)}
              active={navFilter.type === "numero" && navFilter.value === n}
              onClick={() => selectNav({ type: "numero", value: n })}
            />
          ))}
        </SubNavGroup>
      )}
      {agentsList.length > 1 && (
        <SubNavGroup title="Agentes" icon={Bot}>
          {agentsList.map((ag) => (
            <SubNavItem
              key={ag}
              icon={Bot}
              label={ag}
              count={naoLidasDoAgente(ag)}
              naoLidas
              active={navFilter.type === "agent" && navFilter.value === ag}
              onClick={() => selectNav({ type: "agent", value: ag })}
            />
          ))}
        </SubNavGroup>
      )}
      {tagsDaLateral.length > 0 && (
        <SubNavGroup title="Etiquetas" icon={Tag}>
          {tagsDaLateral.map((t) => (
            <SubNavItem
              key={t}
              label={t}
              dotColor={corEtiqueta(t)}
              count={resumo ? resumo.etiquetas.find((x) => x.nome === t)?.nao_lidas ?? 0 : naoLidasOnde((c) => (c.tags || []).includes(t))}
              naoLidas
              active={navFilter.type === "tag" && navFilter.value === t}
              onClick={() => selectNav({ type: "tag", value: t })}
            />
          ))}
        </SubNavGroup>
      )}
      {teams.length > 0 && (
        <SubNavGroup title="Times" icon={Users}>
          {teams.map((tm) => (
            <SubNavItem
              key={tm.id}
              icon={Users}
              label={tm.name}
              count={resumo ? resumo.times.find((x) => x.id === tm.id)?.nao_lidas ?? 0 : naoLidasOnde((c) => c.team_id === tm.id)}
              naoLidas
              active={navFilter.type === "team" && navFilter.value === tm.id}
              onClick={() => selectNav({ type: "team", value: tm.id })}
            />
          ))}
        </SubNavGroup>
      )}
    </div>
  );

  // Menu recolhido: os mesmos atalhos, só o ícone (o nome no hover). Números com a foto e o cartão.
  const subNavRecolhido = (
    <div className="flex flex-col items-center gap-0.5">
      <RailItem icon={Inbox} label="Todas as conversas" count={totalCount} active={navFilter.type === "all"} onClick={() => selectNav({ type: "all" })} />
      <RailItem icon={MessageSquareDot} label="Não lidas" count={naoLidasCount} destaque active={navFilter.type === "unread"} onClick={() => selectNav({ type: "unread" })} />
      <RailItem icon={Hourglass} label="Aguardando resposta" count={aguardandoCount} destaque active={navFilter.type === "waiting"} onClick={() => selectNav({ type: "waiting" })} />
      <RailItem icon={Clock} label="Não atendidas" count={unattendedCount} destaque active={navFilter.type === "unattended"} onClick={() => selectNav({ type: "unattended" })} />
      <RailItem icon={AtSign} label="Menções" active={navFilter.type === "mentions"} onClick={() => selectNav({ type: "mentions" })} />
      <RailItem icon={Users} label="Participantes" active={navFilter.type === "participants"} onClick={() => selectNav({ type: "participants" })} />
      {numerosList.length > 1 && (
        <>
          <span className={`my-2 h-px w-7 ${FC.hairBg}`} />
          {numerosList.map((n) => (
            <NumeroNaLateral
              key={n}
              compacto
              info={infoDoNumero(n)}
              conversas={resumoDoNumero.get(n)?.total ?? convs.filter((c) => c.canal_rotulo === n).length}
              naoLidas={resumoDoNumero.get(n)?.nao_lidas ?? naoLidasOnde((c) => c.canal_rotulo === n)}
              active={navFilter.type === "numero" && navFilter.value === n}
              onClick={() => selectNav({ type: "numero", value: n })}
            />
          ))}
        </>
      )}
      {agentsList.length > 1 && (
        <>
          <span className={`my-2 h-px w-7 ${FC.hairBg}`} />
          {agentsList.map((ag) => (
            <RailItem
              key={ag}
              icon={Bot}
              label={ag}
              count={naoLidasDoAgente(ag)}
              destaque
              active={navFilter.type === "agent" && navFilter.value === ag}
              onClick={() => selectNav({ type: "agent", value: ag })}
            />
          ))}
        </>
      )}
    </div>
  );

  return (
    <>
      {!embed && subNavSlot && createPortal(subNav, subNavSlot)}
      {/* 09/11/2026 (M7): no embed não há barra de 60 px em cima — o layout só tem o pt-6 (24 px),
          que ficava como vão branco entre o CRM e o Atendimento. Desconta e ocupa a altura toda. */}
      <div className={`relative -mx-8 -mb-8 ${embed ? "-mt-6 h-screen" : "h-[calc(100vh-60px)] border-t"} flex bg-white dark:bg-[#0c0e12] border-[#EDEDED] dark:border-[#23272e]`}>
      {/* ═══════════ ZONA 1 — sub-nav (só no modo embed; standalone usa o sidebar) ═══════════ */}
      {embed && (
        <aside
          style={{ width: menuRecolhido ? 60 : colMenu.largura }}
          className={`relative shrink-0 border-r ${FC.hair} flex flex-col min-h-0 ${FC.base} ${colMenu.arrastando ? "" : "transition-[width] duration-200"}`}
        >
          {!menuRecolhido && <BordaArrastavel iniciar={colMenu.iniciar} resetar={colMenu.resetar} />}
          <div className={`h-14 shrink-0 flex items-center border-b ${FC.hair} ${menuRecolhido ? "justify-center" : "justify-between pl-4 pr-2"}`}>
            {!menuRecolhido && <h1 className="text-[15px] font-[550] text-[#262626] dark:text-[#e6e8eb]">Conversas</h1>}
            <button
              type="button"
              onClick={alternarMenu}
              title={menuRecolhido ? "Mostrar o menu" : "Recolher o menu e dar mais espaço às conversas"}
              aria-label={menuRecolhido ? "Mostrar o menu" : "Recolher o menu"}
              aria-expanded={!menuRecolhido}
              className={iconBtn}
            >
              {menuRecolhido ? <PanelLeftOpen className="w-[18px] h-[18px]" /> : <PanelLeftClose className="w-[18px] h-[18px]" />}
            </button>
          </div>
          <nav className={`flex-1 overflow-y-auto sidebar-scroll min-h-0 ${menuRecolhido ? "px-1.5 py-3" : "px-2 py-3"}`}>
            {menuRecolhido ? subNavRecolhido : subNav}
          </nav>
        </aside>
      )}
      {/* ═══════════ ZONA 2 — lista ═══════════ */}
      <section
        style={{ width: colLista.largura }}
        className={`relative shrink-0 border-r ${FC.hair} flex-col min-h-0 bg-white dark:bg-[#0c0e12] ${listaRecolhida && openConv ? "hidden" : "flex"}`}
      >
        <BordaArrastavel iniciar={colLista.iniciar} resetar={colLista.resetar} />
        <div className={`shrink-0 px-4 pt-3.5 pb-2.5 border-b ${FC.hair}`}>
          {selecionando ? (
            // seleção, como no WhatsApp: a barra toma o lugar do título até marcar ou cancelar (Esc também sai)
            <div data-selecao className="flex items-center justify-between gap-2">
              <div className="flex items-center gap-1 min-w-0">
                <button onClick={sairDaSelecao} className={`${iconBtn} -ml-1.5`} title="Cancelar a seleção (Esc)" aria-label="Cancelar a seleção">
                  <X className="w-4 h-4" />
                </button>
                <span className="text-[14px] font-medium text-[#262626] dark:text-[#e6e8eb] truncate tabular-nums" aria-live="polite">
                  {(() => {
                    const n = filteredConvs.filter((c) => escolhidas.has(c.id)).length;
                    return n ? `${n} ${n === 1 ? "selecionada" : "selecionadas"}` : "Escolha as conversas";
                  })()}
                </span>
              </div>
              <Button
                variant="secondary"
                size="sm"
                onClick={marcarEscolhidasLidas}
                disabled={marcandoLidas || !filteredConvs.some((c) => escolhidas.has(c.id))}
              >
                <CheckCheck className="w-3.5 h-3.5" /> Marcar como lidas
              </Button>
            </div>
          ) : (
          <div className="flex items-center justify-between gap-2">
            <h2 className="text-[15px] font-medium text-[#262626] dark:text-[#e6e8eb] truncate">{navTitle}</h2>
            <div className="flex items-center gap-0.5 shrink-0">
              {me?.ve_tudo && (
              <div className="relative">
                <button onClick={() => setCleanMenu((v) => !v)} className={iconBtn} title="Limpar">
                  <Trash2 className="w-4 h-4" />
                </button>
                {cleanMenu && (
                  <>
                    <div className="fixed inset-0 z-10" onClick={() => setCleanMenu(false)} />
                    <div className={`absolute right-0 mt-1 z-20 w-60 bg-white dark:bg-[#16191f] border ${FC.hair} rounded-xl shadow-lg py-1 overflow-hidden`}>
                      <button onClick={() => bulkDelete("closed")} className="w-full text-left px-3 py-2 text-[13px] text-[#262626] dark:text-[#e6e8eb] hover:bg-black/[0.04] dark:hover:bg-white/[0.04]">
                        Excluir resolvidas
                        <span className="block text-[11px] text-[#262626]/[0.5] dark:text-[#8b93a0]">Remove as conversas já encerradas</span>
                      </button>
                      <button onClick={() => bulkDelete("all")} className="w-full text-left px-3 py-2 text-[13px] text-[#c0362c] dark:text-[#ff6b5e] hover:bg-[#c0362c]/[0.06] dark:hover:bg-[#ff6b5e]/[0.10]">
                        Excluir todas
                        <span className="block text-[11px] text-[#c0362c]/60 dark:text-[#ff6b5e]/60">Apaga todas as conversas do agente</span>
                      </button>
                    </div>
                  </>
                )}
              </div>
              )}
              <div className="relative">
                <button onClick={() => setPedeTelefone((v) => !v)} className={iconBtn} title="Nova conversa" aria-label="Nova conversa">
                  <MessageSquarePlus className="w-4 h-4" />
                </button>
                {pedeTelefone && (
                  <>
                    <div className="fixed inset-0 z-10" onClick={() => setPedeTelefone(false)} />
                    <form
                      onSubmit={(e) => {
                        e.preventDefault();
                        if (telefoneNovo.replace(/\D/g, "").length < 10) {
                          toast.error("Digite o telefone com DDD");
                          return;
                        }
                        setOpenConv(null);
                        setOpenId(null);
                        setNovaConversaTel(telefoneNovo.trim());
                        setTelefoneNovo("");
                        setPedeTelefone(false);
                      }}
                      className={`absolute right-0 mt-1 z-20 w-64 bg-white dark:bg-[#16191f] border ${FC.hair} rounded-xl shadow-lg p-3`}
                    >
                      <label className="block text-[12px] font-medium text-[#262626]/[0.56] dark:text-[#8b93a0] mb-1.5">Telefone do contato</label>
                      <input
                        autoFocus
                        value={telefoneNovo}
                        onChange={(e) => setTelefoneNovo(e.target.value)}
                        inputMode="tel"
                        placeholder="(11) 98765-4321"
                        className="w-full h-8 px-3 text-[13px] rounded-[8px] bg-[#F1F3F5] dark:bg-[#0c0e12] text-[#262626] dark:text-slate-200 outline-none focus:shadow-[0_0_0_2px_#003083] dark:focus:shadow-[0_0_0_2px_#5b9bff]"
                      />
                      <button type="submit" className={`${btnPrimary} mt-2 w-full`}>
                        Continuar
                      </button>
                      <p className="mt-1.5 text-[10.5px] leading-4 text-[#262626]/40 dark:text-[#6b7280]">
                        No número oficial, a primeira mensagem é um modelo aprovado.
                      </p>
                    </form>
                  </>
                )}
              </div>
              <button onClick={() => load()} className={iconBtn} title="Atualizar">
                <RefreshCw className="w-4 h-4" />
              </button>
              <div className="relative">
                <button
                  onClick={() => setMenuLista((v) => !v)}
                  className={iconBtn}
                  title="Mais opções da lista"
                  aria-label="Mais opções da lista"
                  aria-expanded={menuLista}
                >
                  <EllipsisVertical className="w-4 h-4" />
                </button>
                {menuLista && (
                  <>
                    <div className="fixed inset-0 z-10" onClick={() => setMenuLista(false)} />
                    <div className={`absolute right-0 mt-1 z-20 w-64 bg-white dark:bg-[#16191f] border ${FC.hair} rounded-xl shadow-lg py-1 overflow-hidden`}>
                      <button
                        autoFocus
                        onClick={marcarTodasLidas}
                        disabled={marcandoLidas || leitura === "lidas"}
                        className="w-full text-left px-3 py-2 flex items-start gap-2.5 text-[13px] text-[#262626] dark:text-[#e6e8eb] hover:bg-black/[0.04] dark:hover:bg-white/[0.04] disabled:opacity-50 disabled:pointer-events-none"
                      >
                        <CheckCheck className={`w-4 h-4 mt-0.5 shrink-0 ${FC.mut}`} />
                        <span className="min-w-0">
                          Marcar todas como lidas
                          <span className="block text-[11px] text-[#262626]/[0.5] dark:text-[#8b93a0]">
                            {leitura === "lidas"
                              ? "Esta lista só tem conversas lidas"
                              : termoDaBusca
                                ? "As não lidas desta pesquisa, para a equipe toda"
                                : soOQueATelaMostra()
                                  ? "As não lidas que aparecem aqui, para a equipe toda"
                                  : "As não lidas desta lista, para a equipe toda"}
                          </span>
                        </span>
                      </button>
                      <button
                        onClick={() => {
                          setMenuLista(false);
                          setMenuConversa(null);
                          setEscolhidas(new Set());
                          setSelecionando(true);
                        }}
                        className="w-full text-left px-3 py-2 flex items-start gap-2.5 text-[13px] text-[#262626] dark:text-[#e6e8eb] hover:bg-black/[0.04] dark:hover:bg-white/[0.04]"
                      >
                        <ListChecks className={`w-4 h-4 mt-0.5 shrink-0 ${FC.mut}`} />
                        <span className="min-w-0">
                          Selecionar conversas
                          <span className="block text-[11px] text-[#262626]/[0.5] dark:text-[#8b93a0]">Escolha quais marcar como lidas</span>
                        </span>
                      </button>
                    </div>
                  </>
                )}
              </div>
              {openConv && (
                <button onClick={() => alternarLista(true)} className={iconBtn} title="Recolher a lista e dar mais espaço à conversa" aria-label="Recolher a lista">
                  <PanelLeftClose className="w-4 h-4" />
                </button>
              )}
            </div>
          </div>
          )}
          {/* busca */}
          <div className="relative mt-2.5">
            <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-[#262626]/40 dark:text-[#6b7280] pointer-events-none" />
            <input
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="Pesquisar conversas…"
              className={`w-full h-8 pl-8 pr-3 text-[13px] rounded-[8px] bg-[#F1F3F5] dark:bg-[#16191f] text-[#262626] dark:text-slate-200 placeholder:text-[#262626]/40 dark:placeholder:text-[#6b7280] outline-none focus:shadow-[0_0_0_2px_#003083] dark:focus:shadow-[0_0_0_2px_#5b9bff] transition-shadow`}
            />
          </div>
          {/* 02/12/2026 — leitura, como no WhatsApp: soma com a escolha da lateral (número, agente, etiqueta…) */}
          <div className="flex items-center gap-1 mt-2 overflow-x-auto sidebar-scroll" role="group" aria-label="Filtrar por leitura">
            {LEITURAS.map((o) => {
              const ativo = leitura === o.k;
              const n = o.k === "nao_lidas" ? naoLidasDaLateral : null;
              return (
                <button
                  key={o.k}
                  type="button"
                  aria-pressed={ativo}
                  onClick={() => escolherLeitura(o.k)}
                  className={`shrink-0 h-7 px-2.5 inline-flex items-center gap-1.5 text-[12px] rounded-full border transition-colors ${
                    ativo
                      ? "border-transparent bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.14] text-[#003083] dark:text-[#8ab4ff] font-medium"
                      : `${FC.hair} text-[#262626]/[0.64] dark:text-[#8b93a0] hover:bg-black/[0.04] dark:hover:bg-white/[0.05]`
                  }`}
                >
                  {o.label}
                  {n ? <span className="tabular-nums text-[11px] opacity-80">{n > 999 ? "999+" : n}</span> : null}
                </button>
              );
            })}
          </div>
          {/* abas de fila */}
          <div className="flex items-center gap-0.5 mt-2 overflow-x-auto sidebar-scroll">
            {scopeTabs.map((t) => (
              <button
                key={t.k}
                onClick={() => { setScope(t.k); load(t.k); }}
                className={`shrink-0 h-8 px-2 text-[12.5px] rounded-[7px] transition-colors ${
                  scope === t.k
                    ? "bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.14] text-[#003083] dark:text-[#8ab4ff] font-medium"
                    : "text-[#262626]/[0.56] dark:text-[#8b93a0] hover:bg-black/[0.04] dark:hover:bg-white/[0.05]"
                }`}
              >
                {t.label}
              </button>
            ))}
          </div>
          {/* período de criação (todos) + responsável (só quem vê a conta inteira) */}
          <div className="mt-2 flex items-center gap-1.5">
            <Select<ModoPeriodo>
              className="flex-1 min-w-0"
              value={periodo.modo}
              options={PERIODOS}
              onChange={(v) =>
                setPeriodo((p) =>
                  v === "datas"
                    ? { modo: v, de: p.de || `${hojeNoBrasil().slice(0, 8)}01`, ate: p.ate || hojeNoBrasil() }
                    : { ...p, modo: v },
                )
              }
            />
            {me?.ve_tudo && (
              <Select<number>
                className="flex-1 min-w-0"
                value={responsavel}
                options={opcoesResponsavel}
                onChange={setResponsavel}
              />
            )}
          </div>
          {periodo.modo === "datas" && (
            <div className="mt-1.5 flex items-center gap-1.5">
              <input
                type="date"
                aria-label="Criadas a partir de"
                value={periodo.de}
                onChange={(e) => setPeriodo((p) => ({ ...p, de: e.target.value }))}
                className={campoData}
              />
              <span className={`text-[12px] shrink-0 ${FC.mut}`}>até</span>
              <input
                type="date"
                aria-label="Criadas até"
                value={periodo.ate}
                onChange={(e) => setPeriodo((p) => ({ ...p, ate: e.target.value }))}
                className={campoData}
              />
            </div>
          )}
          {datasTrocadas ? (
            <p className="mt-1.5 px-1 text-[11px] leading-snug text-[#c0362c] dark:text-[#ff6b5e]">A data de início é depois da data final.</p>
          ) : filtroAtivo && !loading ? (
            <div className={`mt-1.5 px-1 flex items-start gap-2 text-[11px] leading-snug ${FC.mut}`}>
              <span className="min-w-0">{resumoDoFiltro}</span>
              <button
                type="button"
                onClick={() => { setPeriodo(PERIODO_LIVRE); setResponsavel(TODOS_RESPONSAVEIS); }}
                className="ml-auto shrink-0 text-[#003083] dark:text-[#8ab4ff] hover:underline underline-offset-2"
              >
                {/* não «Limpar»: é o nome da lixeira do topo, que apaga conversas */}
                Limpar filtros
              </button>
            </div>
          ) : null}
          {me && me.ve_tudo === false && (
            <p className={`mt-1.5 px-1 text-[11px] leading-snug ${FC.mut}`}>Você vê as conversas dos seus números e as atribuídas a você.</p>
          )}
        </div>

        <div className="flex-1 overflow-y-auto sidebar-scroll min-h-0">
          {loading && (
            <div className={`divide-y ${FC.hair}`}>
              {[0, 1, 2, 3, 4, 5].map((i) => (
                <div key={i} className="px-3 py-3 flex items-center gap-3">
                  <SkeletonBar className="h-9 w-9 rounded-full shrink-0" />
                  <div className="flex-1 space-y-2">
                    <div className="flex items-center gap-2"><SkeletonBar className="h-3 w-28" /><SkeletonBar className="h-2.5 w-10 ml-auto" /></div>
                    <SkeletonBar className="h-2.5 w-3/4" />
                  </div>
                </div>
              ))}
            </div>
          )}

          {!loading && filteredConvs.length === 0 && (
            <div className="py-14 px-5">
              {termoDaBusca && buscando ? (
                <EmptyHint icon={Search} text="Procurando em todas as conversas…" />
              ) : termoDaBusca ? (
                <EmptyHint
                  icon={Search}
                  text={`Nenhuma conversa encontrada para "${search}"${filtrosDaBusca.length ? ` em: ${filtrosDaBusca.join(" · ")}` : ""}.`}
                  ctaLabel={filtrosDaBusca.length ? "Procurar em todas as conversas" : undefined}
                  ctaAcao={procurarEmTudo}
                />
              ) : navFilter.type === "mentions" ? (
                <EmptyHint icon={AtSign} text="Nenhuma menção — quando alguém te marcar numa nota interna (@você), a conversa aparece aqui." />
              ) : navFilter.type === "participants" ? (
                <EmptyHint icon={Users} text="Você ainda não participa de nenhuma conversa (atribuída a você ou onde foi marcado)." />
              ) : navFilter.type === "waiting" ? (
                <EmptyHint icon={Hourglass} text="Nenhuma família esperando resposta — toda mensagem que chegou já foi respondida, pela IA ou pela equipe." />
              ) : leitura === "nao_lidas" ? (
                <EmptyHint icon={CheckCheck} text="Nenhuma conversa não lida aqui — tudo o que chegou já foi visto." />
              ) : leitura === "lidas" ? (
                <EmptyHint icon={MessageSquareDot} text="Nenhuma conversa lida aqui — todas têm mensagem nova esperando." />
              ) : leitura === "aguardando" ? (
                <EmptyHint icon={Hourglass} text="Nenhuma família esperando resposta aqui — toda mensagem que chegou já foi respondida." />
              ) : navFilter.type === "tag" ? (
                <EmptyHint icon={Tag} text={`Nenhuma conversa com #${navFilter.value}.`} />
              ) : (
                <EmptyHint icon={MessageSquare} text="Nenhuma conversa aqui — elas aparecem quando clientes falarem com o agente." ctaLabel="Conectar canal" ctaTo="/admin/canais" />
              )}
            </div>
          )}

          {!loading && filteredConvs.length > 0 && (
            <div data-selecao className={`divide-y ${FC.hair}`}>
              {filteredConvs.map((c) => {
                const name = nomeDaConversa(c);
                const selected = c.id === openId;
                const dot = STATUS_META[c.status]?.dot || STATUS_META.active.dot;
                const naoLidas = selected ? 0 : c.nao_lidas || 0;
                const menuAberto = menuConversa?.conv.id === c.id;
                const escolhida = selecionando && escolhidas.has(c.id);
                return (
                  <div
                    key={c.id}
                    role={selecionando ? "checkbox" : "button"}
                    aria-checked={selecionando ? escolhida : undefined}
                    tabIndex={0}
                    onClick={() => (selecionando ? alternarEscolhida(c.id) : openConversation(c))}
                    onKeyDown={(e) => {
                      if (e.target !== e.currentTarget) return;
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        if (selecionando) alternarEscolhida(c.id);
                        else openConversation(c);
                      } else if (selecionando) {
                        return;
                      } else if (e.key === "ContextMenu" || (e.shiftKey && e.key === "F10")) {
                        e.preventDefault();
                        const r = e.currentTarget.getBoundingClientRect();
                        setMenuConversa({ conv: c, x: r.right - 220, y: r.top + 28 });
                      }
                    }}
                    // botão direito abre o mesmo menu da setinha, como no WhatsApp
                    onContextMenu={(e) => {
                      e.preventDefault();
                      if (!selecionando) setMenuConversa({ conv: c, x: e.clientX, y: e.clientY });
                    }}
                    className={`group w-full text-left px-3 py-3 flex items-start gap-3 cursor-pointer transition-colors focus:outline-none focus-visible:shadow-[inset_0_0_0_2px_#003083] dark:focus-visible:shadow-[inset_0_0_0_2px_#5b9bff] ${
                      (selecionando ? escolhida : selected) ? "bg-[#003083]/[0.06] dark:bg-[#5b9bff]/[0.10]" : "hover:bg-black/[0.025] dark:hover:bg-white/[0.03]"
                    }`}
                  >
                    {selecionando && (
                      <span className="shrink-0 self-center" aria-hidden>
                        {escolhida ? (
                          <SquareCheck className="w-[18px] h-[18px] text-[#003083] dark:text-[#5b9bff]" />
                        ) : (
                          <Square className="w-[18px] h-[18px] text-[#262626]/35 dark:text-[#6b7280]" />
                        )}
                      </span>
                    )}
                    <div className="relative shrink-0">
                      <div className="w-9 h-9 rounded-full bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.14] flex items-center justify-center text-[13px] font-semibold text-[#003083] dark:text-[#5b9bff]">
                        {(name || "?").trim().charAt(0).toUpperCase()}
                      </div>
                      <span className={`absolute -bottom-0.5 -right-0.5 w-3 h-3 rounded-full border-2 border-white dark:border-[#0c0e12] ${dot}`} title={STATUS_META[c.status]?.label || ""} />
                    </div>
                    <div className="min-w-0 flex-1">
                      <div className="flex items-center gap-2">
                        <span className={`text-[14px] ${naoLidas ? "font-semibold" : "font-medium"} text-[#262626] dark:text-[#e6e8eb] truncate`}>{name}</span>
                        {c.fixada && (
                          <Pin className={`ml-auto shrink-0 w-3 h-3 ${FC.mut}`} aria-label="Fixada no topo" />
                        )}
                        <span
                          className={`${c.fixada ? "" : "ml-auto "}shrink-0 text-[11px] tabular-nums ${
                            naoLidas ? "font-medium text-[#003083] dark:text-[#5b9bff]" : FC.sub
                          }`}
                          title={c.last_message_at ? fmtCompleta(c.last_message_at) : undefined}
                        >
                          {quandoComoWhats(c.last_message_at, "lista")}
                        </span>
                      </div>
                      {/* a data de criação mora na linha da prévia, alinhada com a hora da última mensagem —
                          como etiqueta, empurrava as outras para uma segunda linha e cada conversa crescia */}
                      <div className="mt-0.5 flex items-center gap-2">
                        <p className={`min-w-0 flex-1 truncate text-[12.5px] ${FC.sub}`}>
                          {c.last_preview || <span className="italic text-[#262626]/30 dark:text-white/30">Sem prévia</span>}
                        </p>
                        {c.started_at && (() => {
                          const criada = fmtCriada(c.started_at); // uma vez por linha, não duas
                          return (
                            <span
                              className={`shrink-0 inline-flex items-center gap-1 text-[10.5px] ${FC.mut} tabular-nums`}
                              title={`Criada em ${criada.longa}`}
                            >
                              <CalendarDays className="w-2.5 h-2.5" /> criada {criada.curta}
                            </span>
                          );
                        })()}
                        {naoLidas > 0 && (
                          <span
                            className="shrink-0 min-w-[18px] h-[18px] px-1.5 rounded-full bg-[#003083] dark:bg-[#5b9bff] text-white dark:text-[#0c0e12] text-[11px] font-semibold tabular-nums inline-flex items-center justify-center"
                            title={`${naoLidas} ${naoLidas === 1 ? "mensagem não lida" : "mensagens não lidas"}`}
                          >
                            {naoLidas > 99 ? "99+" : naoLidas}
                          </span>
                        )}
                        <button
                          type="button"
                          aria-label="Mais opções da conversa"
                          aria-haspopup="menu"
                          aria-expanded={menuAberto}
                          title="Mais opções"
                          onClick={(e) => {
                            e.stopPropagation();
                            const r = e.currentTarget.getBoundingClientRect();
                            setMenuConversa(menuAberto ? null : { conv: c, x: r.right - 210, y: r.bottom + 4 });
                          }}
                          onKeyDown={(e) => e.stopPropagation()}
                          className={`${selecionando ? "hidden" : menuAberto ? "inline-flex" : "hidden group-hover:inline-flex group-focus-within:inline-flex [@media(hover:none)]:inline-flex"} shrink-0 w-5 h-5 -my-0.5 items-center justify-center rounded-md text-[#262626]/50 dark:text-[#8b93a0] hover:bg-black/[0.06] dark:hover:bg-white/[0.08] focus:outline-none focus-visible:shadow-[0_0_0_2px_#003083]`}
                        >
                          <ChevronDown className="w-3.5 h-3.5" />
                        </button>
                      </div>
                      {(c.agent_nome || c.canal_rotulo || (c.tags || []).length > 0 || c.responsavel_member_id || c.assigned_member_id) && (
                        <div className="mt-1.5 flex flex-wrap items-center gap-1.5">
                          {c.canal_rotulo && (
                            <span
                              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium bg-[#262626]/[0.05] text-[#262626]/[0.72] dark:bg-white/[0.06] dark:text-[#9aa1ab] tabular-nums"
                              title={c.canal_modo === "registro" ? "Número em modo registro (sem IA)" : "Número por onde a conversa entrou"}
                            >
                              <Smartphone className="w-2.5 h-2.5" /> {c.canal_rotulo}
                            </span>
                          )}
                          {c.agent_nome && c.canal_modo !== "registro" && (
                            <span className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium bg-[#003083]/[0.08] text-[#003083] dark:bg-[#5b9bff]/[0.16] dark:text-[#5b9bff]">
                              <Bot className="w-2.5 h-2.5" /> {c.agent_nome}
                            </span>
                          )}
                          {(c.responsavel_member_id ?? c.assigned_member_id) && (
                            <span
                              className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-medium bg-[#262626]/[0.05] text-[#262626]/[0.72] dark:bg-white/[0.06] dark:text-[#9aa1ab]"
                              title={c.responsavel_origem === "numero" ? "Responsável pelo número (conversa sem atribuição)" : "Atribuída"}
                            >
                              <User className="w-2.5 h-2.5" />{" "}
                              {nomeDoResponsavel(c.responsavel_member_id ?? c.assigned_member_id) || (c.responsavel_origem === "numero" ? "Responsável" : "Atribuída")}
                            </span>
                          )}
                          {(c.tags || []).slice(0, 2).map((t) => (
                            <span key={t} className="inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] bg-black/[0.04] dark:bg-white/[0.06] text-[#262626]/[0.72] dark:text-[#9aa1ab]">
                              <span className="w-1.5 h-1.5 rounded-full" style={{ background: corEtiqueta(t) }} />{t}
                            </span>
                          ))}
                          {(c.tags || []).length > 2 && <span className={`text-[10px] ${FC.mut}`}>+{(c.tags || []).length - 2}</span>}
                        </div>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
          {menuMsg && (
            <MenuDaConversa
              // outra mensagem/posição = menu novo (a grade de emojis nasce aberta ou fechada de novo)
              key={`${menuMsg.m.id}:${menuMsg.x}:${menuMsg.y}:${menuMsg.emojis ? 1 : 0}`}
              x={menuMsg.x}
              y={menuMsg.y}
              acoes={acoesDaMensagem(menuMsg.m, menuMsg.selecao)}
              fechar={fecharMenuMsg}
              cabecalho={
                podeReagir(menuMsg.m) ? (
                  <EmojisDoMenu
                    // a versão mais nova da mensagem: a lista recarrega enquanto o menu está aberto
                    atual={(msgs.find((x) => x.id === menuMsg.m.id) ?? menuMsg.m).reacoes_json?.nosso?.emoji}
                    abertoInicial={!!menuMsg.emojis}
                    onEscolher={(emo) => {
                      const alvo = menuMsg.m;
                      fecharMenuMsg();
                      void reagir(alvo, emo);
                    }}
                  />
                ) : undefined
              }
            />
          )}
          {menuConversa && (
            <MenuDaConversa
              x={menuConversa.x}
              y={menuConversa.y}
              acoes={acoesDaConversa(todas.find((x) => x.id === menuConversa.conv.id) ?? menuConversa.conv)}
              fechar={fecharMenuConversa}
            />
          )}
          {!loading && temMais && !termoDaBusca && filteredConvs.length > 0 && (
            <div className={`px-3 py-3 border-t ${FC.hair} flex justify-center`}>
              <button
                type="button"
                onClick={carregarMais}
                disabled={carregandoMais}
                className={`h-8 px-3 text-[12.5px] rounded-[8px] border ${FC.hair} ${FC.hover} text-[#262626]/[0.72] dark:text-[#9aa1ab] transition-colors disabled:opacity-60`}
              >
                {carregandoMais ? "Carregando…" : "Carregar mais conversas"}
              </button>
            </div>
          )}
        </div>
      </section>

      {/* ═══════════ ZONA 3 — chat ═══════════ */}
      <section className={`flex-1 flex flex-col min-w-0 min-h-0 ${FC.base}`}>
        {openConv && modeloNaConversa === openConv.id ? (
          <NovaConversa
            telefone={openConv.external_id}
            connectorId={openConv.connector_id ?? null}
            onCancelar={() => setModeloNaConversa(null)}
            onCriada={async (id) => {
              setModeloNaConversa(null);
              try {
                const det = await api.get<{ conversation?: Conversation }>(`/conversations/${id}`);
                if (det.data.conversation) await openConversation(det.data.conversation);
              } catch {
                /* o modelo já saiu; a conversa atualiza na próxima leitura */
              }
              void load(scope, true);
            }}
          />
        ) : !openConv && novaConversaTel ? (
          <NovaConversa
            telefone={novaConversaTel}
            onCancelar={() => setNovaConversaTel(null)}
            onCriada={async (id) => {
              setNovaConversaTel(null);
              try {
                const det = await api.get<{ conversation?: Conversation }>(`/conversations/${id}`);
                if (det.data.conversation) await openConversation(det.data.conversation);
              } catch {
                /* a mensagem já saiu; a conversa aparece na lista na próxima atualização */
              }
              void load(scope, true);
            }}
          />
        ) : !openConv ? (
          <div className="flex-1 flex flex-col items-center justify-center text-center px-6">
            <div className="w-12 h-12 rounded-2xl bg-[#003083]/[0.06] dark:bg-[#5b9bff]/[0.12] flex items-center justify-center mb-3">
              <Inbox className="w-6 h-6 text-[#003083] dark:text-[#5b9bff]" />
            </div>
            <p className={`text-[14px] font-medium ${FC.ink}`}>Selecione uma conversa</p>
            <p className={`text-[13px] ${FC.sub} mt-1 max-w-[280px]`}>Escolha um contato na lista pra ver as mensagens e responder.</p>
          </div>
        ) : (
          <>
            {/* 09/11/2026 (M7): quebra em duas linhas quando falta largura. Antes as ações eram
                fixas e o nome encolhia até «Ma…», com o seletor de funil por cima do «WhatsApp». */}
            <div className={`flex flex-wrap items-center justify-between gap-x-3 gap-y-2 px-5 py-3 border-b ${FC.hair} bg-white dark:bg-[#0c0e12] shrink-0`}>
              <div className="min-w-[180px] flex-1 flex items-center gap-3">
                {listaRecolhida && (
                  <button
                    onClick={() => alternarLista(false)}
                    className={`${iconBtn} -ml-2`}
                    title="Mostrar a lista de conversas"
                    aria-label="Mostrar a lista de conversas"
                  >
                    <PanelLeftOpen className="w-[18px] h-[18px]" />
                  </button>
                )}
                <div className="w-9 h-9 rounded-full bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.14] flex items-center justify-center text-[13px] font-semibold text-[#003083] dark:text-[#5b9bff] shrink-0">
                  {(nomeDaConversa(openConv) || "?").trim().charAt(0).toUpperCase()}
                </div>
                <div className="min-w-0">
                  <h2 className="text-[15px] font-medium text-[#262626] dark:text-[#e6e8eb] truncate leading-tight">
                    {nomeDaConversa(openConv)}
                  </h2>
                  <p className={`text-[12px] ${FC.mut} flex items-center gap-2 overflow-hidden whitespace-nowrap`}>
                    <span>{channelLabel(openConv.connector_kind)}</span>
                    <StatusBadge status={openConv.status} />
                    <PriorityBadge priority={openConv.priority} />
                    {bloqueio?.bloqueado && bloqueio.conversa === openConv.id && (
                      <span className="inline-flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded-full bg-[#c0362c]/[0.08] text-[#c0362c] dark:bg-[#ff6b5e]/[0.12] dark:text-[#ff6b5e]">
                        <Ban className="w-2.5 h-2.5" /> Bloqueado
                      </span>
                    )}
                    {assignedTeam && (
                      <span className="inline-flex items-center gap-1 text-[10px] px-1.5 py-0.5 rounded-full bg-black/[0.05] dark:bg-white/[0.07] text-[#262626]/[0.7] dark:text-[#cdd2da]">
                        <Users className="w-2.5 h-2.5" /> {assignedTeam.name}
                      </span>
                    )}
                  </p>
                </div>
              </div>
              <div className="flex max-w-full shrink-0 flex-wrap items-center justify-end gap-1 ml-auto">
                {/* Destino do card. Só aparece quando há mais de um funil — com
                    um só, escolher não é decisão, é clique a mais. Some depois
                    de enviado: o card já tem lugar, e trocá-lo é no CRM. */}
                {funis.length > 1 && !openConv.crm_opportunity_id && (
                  <select
                    value={funilEscolhido ?? ""}
                    onChange={(e) => setFunilEscolhido(e.target.value ? Number(e.target.value) : null)}
                    disabled={crmSending}
                    title="Funil que vai receber o card"
                    className="h-7 max-w-[190px] rounded-md border border-black/[0.10] dark:border-white/[0.12] bg-white dark:bg-[#1b1f24] px-2 text-[11px] text-[#262626] dark:text-[#cdd2da] outline-none focus:border-black/[0.25] dark:focus:border-white/[0.25]"
                  >
                    {funis.map((f) => (
                      <option key={f.pipeline_id} value={f.estagio_id}>
                        {f.nome}
                        {f.etapa_nome ? ` · ${f.etapa_nome}` : ""}
                      </option>
                    ))}
                  </select>
                )}
                {comAtalhos && (
                  <Button variant="secondary" size="sm" onClick={() => void irAoCrm("agendar-visita", openConv)} disabled={pedindoAoCrm !== null} title="Marcar ou remarcar a visita desta família">
                    <CalendarPlus className="w-3.5 h-3.5" /> Agendar visita
                  </Button>
                )}
                {comAtalhos && (
                  <Button variant="secondary" size="sm" onClick={() => void irAoCrm("abrir-card", openConv)} disabled={pedindoAoCrm !== null} title="Abrir o card desta família sem sair da conversa">
                    <IdCard className="w-3.5 h-3.5" /> Abrir card
                  </Button>
                )}
                {/* Com «Abrir card» ao lado, o «No CRM ✓» apagado só ocupava lugar. */}
                {!(comAtalhos && openConv.crm_opportunity_id) && (
                <Button
                  variant="secondary"
                  size="sm"
                  onClick={() => enviarParaCrm(openConv)}
                  disabled={crmSending || !!openConv.crm_opportunity_id}
                  title={
                    openConv.crm_opportunity_id
                      ? "Lead já enviado ao CRM do Tier Empresas"
                      : "Criar oportunidade no CRM do Tier Empresas"
                  }
                >
                  <UserPlus className="w-3.5 h-3.5" /> {openConv.crm_opportunity_id ? "No CRM ✓" : "Enviar para CRM"}
                </Button>
                )}
                {openConv.status !== "closed" && (
                  <Button variant="secondary" size="sm" onClick={() => changeStatus(openConv.id, "resolve")}>
                    <CheckCircle2 className="w-3.5 h-3.5" /> Resolver
                  </Button>
                )}
                {/* 09/11/2026 (M7): só administrador apaga — o servidor já recusava os demais, e o
                    atendente via a lixeira e levava erro ao clicar. */}
                {/* 14/11/2026 — ligar pelo WhatsApp oficial (o cartão da ligação aparece no canto). */}
                {/* 16/11/2026 (CCDA) — retomar com modelo aprovado: depois de 24 h sem mensagem do contato,
                    é o único jeito que a Meta aceita. Antes só existia em «Nova conversa». */}
                {openConv.connector_kind === "whatsapp_cloud" && (
                  <Button variant="secondary" size="sm" onClick={() => setModeloNaConversa(openConv.id)} title="Enviar um modelo aprovado nesta conversa">
                    <FileText className="w-3.5 h-3.5" /> Enviar modelo
                  </Button>
                )}
                {openConv.connector_kind === "whatsapp_cloud" && bloqueio?.disponivel && bloqueio.conversa === openConv.id && (
                  <Button
                    variant="secondary"
                    size="sm"
                    onClick={() => void alternarBloqueio(openConv)}
                    disabled={bloqueando}
                    title={
                      bloqueio.bloqueado
                        ? `Bloqueado${bloqueio.quem ? ` por ${bloqueio.quem}` : ""}. Clique para desbloquear.`
                        : "Bloquear o número no WhatsApp oficial"
                    }
                  >
                    <Ban className="w-3.5 h-3.5" /> {bloqueio.bloqueado ? "Desbloquear" : "Bloquear"}
                  </Button>
                )}
                {openConv.connector_kind === "whatsapp_cloud" && (
                  <button
                    onClick={() => pedirLigacao({ conversation_id: openConv.id, nome: openConv.contact_name || undefined })}
                    title="Ligar pelo WhatsApp"
                    className={iconBtn}
                  >
                    <Phone className="w-4 h-4" />
                  </button>
                )}
                {me?.ve_tudo && (
                  <button onClick={() => deleteConv(openConv.id)} title="Excluir conversa" className={`${iconBtn} hover:text-[#c0362c] hover:bg-[#c0362c]/[0.06] dark:hover:text-[#ff6b5e] dark:hover:bg-[#ff6b5e]/[0.10]`}>
                    <Trash2 className="w-4 h-4" />
                  </button>
                )}
                <button onClick={() => setShowContact((v) => !v)} title={showContact ? "Ocultar contato" : "Mostrar contato"} className={iconBtn}>
                  {showContact ? <PanelRightClose className="w-[18px] h-[18px]" /> : <PanelRightOpen className="w-[18px] h-[18px]" />}
                </button>
              </div>
            </div>

            {openConv.status !== "closed" && (
              <div className={`flex flex-wrap items-center gap-2 px-5 py-2.5 border-b ${FC.hair} bg-white dark:bg-[#0c0e12] shrink-0`}>
                {openConv.status === "handed_off" ? (
                  <button onClick={() => changeStatus(openConv.id, "resume")} className={btnPrimary}>
                    <Bot className="w-3.5 h-3.5" /> Devolver para a IA
                  </button>
                ) : (
                  <button onClick={() => changeStatus(openConv.id, "handoff")} className={btnPrimary}>
                    <Hand className="w-3.5 h-3.5" /> Assumir (pausar IA)
                  </button>
                )}
                {openConv.snoozed_until ? (
                  <Button variant="secondary" size="sm" onClick={() => unsnoozeConv(openConv.id)}>
                    <Clock className="w-3.5 h-3.5" /> Reativar
                  </Button>
                ) : (
                  <ActionMenu
                    label="Adiar"
                    icon={<Clock className="w-3.5 h-3.5" />}
                    items={[
                      { label: "1 hora", onSelect: () => snoozeConv(openConv.id, 60) },
                      { label: "4 horas", onSelect: () => snoozeConv(openConv.id, 240) },
                      { label: "Amanhã (24h)", onSelect: () => snoozeConv(openConv.id, 1440) },
                    ]}
                  />
                )}
                {macros.length > 0 && (
                  <ActionMenu
                    label="Macro"
                    title="Aplicar macro"
                    icon={<Zap className="w-3.5 h-3.5" />}
                    items={macros.map((m) => ({ label: m.name, onSelect: () => applyMacro(m.id) }))}
                  />
                )}
                {openConv.status === "handed_off" && <span className="text-[11px] text-[#003083] dark:text-[#8ab4ff] ml-auto">IA pausada — você está no controle</span>}
              </div>
            )}

            {marcadas.fixadas.length > 0 && (
              <div className={`shrink-0 border-b ${FC.hair} px-5 py-1`}>
                {marcadas.fixadas.map((f) => (
                  <div key={f.message_id} className="flex items-center gap-2 h-7">
                    <Pin className={`w-3 h-3 shrink-0 ${FC.mut}`} />
                    <button
                      type="button"
                      onClick={() => irParaFixada(f.message_id)}
                      className={`min-w-0 flex-1 text-left text-[12px] truncate ${FC.ink} hover:underline`}
                      title="Ir até a mensagem"
                    >
                      {f.trecho || "Mensagem"}
                    </button>
                    {f.por_nome && <span className={`shrink-0 text-[11px] ${FC.mut}`}>fixada por {f.por_nome}</span>}
                    <button
                      type="button"
                      onClick={() => void marcar(f.message_id, "fixar", false)}
                      className={`shrink-0 w-6 h-6 inline-flex items-center justify-center rounded-md ${FC.dim} ${FC.hover}`}
                      title="Desafixar"
                      aria-label="Desafixar"
                    >
                      <X className="w-3 h-3" />
                    </button>
                  </div>
                ))}
              </div>
            )}

            <div
              ref={areaMsgsRef}
              className="flex-1 overflow-y-auto sidebar-scroll px-5 py-5 space-y-3 min-h-0"
              onScroll={(e) => {
                const el = e.currentTarget;
                noFim.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
                // rolando: o dia preso no topo aparece; 2,5 s depois de parar, some (como no WhatsApp).
                // Era 1,2 s — o dono pediu um pouco mais de tempo para ler (27/11).
                rotulosDoDiaPresos(el, true);
                window.clearTimeout(paradaDaRolagem.current);
                paradaDaRolagem.current = window.setTimeout(() => rotulosDoDiaPresos(el, false), 2500);
              }}
            >
              {loadingMsgs && (
                <div className="space-y-3">
                  <div className="flex justify-start"><SkeletonBar className="h-9 w-2/5 rounded-2xl" /></div>
                  <div className="flex justify-end"><SkeletonBar className="h-9 w-1/3 rounded-2xl" /></div>
                  <div className="flex justify-start"><SkeletonBar className="h-9 w-1/2 rounded-2xl" /></div>
                </div>
              )}
              {!loadingMsgs && msgs.length === 0 && (
                <div className={`text-[12px] ${FC.mut} text-center py-8`}>Sem histórico de texto (mensagens antigas não foram gravadas; novas aparecem aqui).</div>
              )}
              {gruposPorDia(msgs.map((m, i) => {
                // 16/11/2026 (M7) — o balão só dizia a HORA: «segunda a partir das 8h» dito num domingo às 06:54
                // pareceu dito na segunda. Separador de dia entre as mensagens, como no WhatsApp.
                // 27/11/2026 — e GRUDA no topo ao rolar (sticky), também como no WhatsApp: subindo a conversa,
                // o «Ontem» fica lá em cima enquanto as mensagens de ontem passam, e o «Hoje» o empurra.
                const dia = diaDaMensagem(m.created_at);
                const separador =
                  dia && (i === 0 || dia !== diaDaMensagem(msgs[i - 1].created_at)) ? (
                    <div
                      key={`dia-${m.id}`}
                      data-separador-dia=""
                      className="sticky top-0 z-20 flex justify-center py-1 pointer-events-none transition-opacity duration-300"
                    >
                      <span
                        className={`pointer-events-auto rounded-full px-2.5 py-0.5 text-[11px] font-medium border ${FC.hair} ${FC.sub} bg-white dark:bg-[#16191f] shadow-[0_1px_2px_rgba(0,0,0,0.06)]`}
                        title={diaCompleto(m.created_at)}
                      >
                        {quandoComoWhats(m.created_at, "separador")}
                      </span>
                    </div>
                  ) : null;
                const balao = (() => {
                const isUser = m.role === "user";
                const isAgent = m.role === "agent";
                const isNote = m.role === "note";
                if (m.role === "ligacao") {
                  // 14/11/2026 — ligação pelo WhatsApp oficial (montada na leitura, não é mensagem).
                  return (
                    <div key={m.id} className="flex justify-center">
                      <div className="flex flex-col items-center gap-1.5">
                        <div className={`rounded-full px-3 py-1 text-[12px] border ${FC.hair} ${FC.sub} bg-white dark:bg-[#16191f]`}>
                          {m.content}
                          <span className={`ml-1.5 ${FC.mut}`}>
                            {fmtTime(m.created_at)}
                          </span>
                        </div>
                        {/* 14/11/2026 — gravação da ligação (navegador), no mesmo player das mensagens. */}
                        {(m.attachments_json || []).length > 0 && <MidiaDaMensagem midia={m.attachments_json || []} escuro={false} />}
                      </div>
                    </div>
                  );
                }
                if (isNote) {
                  return (
                    <div key={m.id} className="flex justify-center">
                      <div className="max-w-[88%] rounded-xl px-3 py-1.5 text-[12px] bg-amber-50 text-amber-800 border border-amber-200 dark:bg-amber-500/10 dark:text-amber-300 dark:border-amber-500/20">
                        📝 <span className="font-medium">Nota interna:</span> {m.content}
                      </div>
                    </div>
                  );
                }
                const lado = isUser ? "esquerda" : "direita";
                const cit = m.citacao_json;
                // 18/12/2026 — resposta da IA dividida no envio: um balão por mensagem que saiu, como o contato
                // viu. O PRIMEIRO é o balão da linha (menu, reação, citação): no WhatsApp a reação e a citação feitas
                // pelo painel vão para a primeira mensagem (`entrega_whatsapp.wamid_por_mensagem`). Os seguintes vêm
                // logo abaixo, só texto; o horário e os tiques fecham o grupo.
                const partes = baloesDaResposta(m);
                const seguintes = partes ? partes.slice(1) : [];
                const textoDoBalao = partes ? partes[0] : m.content;
                return (
                  <div key={m.id} id={`msg-${m.id}`} className={`flex flex-col ${isUser ? "items-start" : "items-end"}`}>
                    <div
                      // Botão direito = menu da mensagem (09/12/2026). Link, vídeo/áudio e o editor aberto seguem com
                      // o menu do navegador (nova aba, controles, corretor); Shift+direito também. A FOTO abre o nosso
                      // menu (tem «Baixar» e reagir); o do navegador continua no Shift+direito.
                      onContextMenu={(e) => {
                        const alvo = e.target as Element;
                        if (e.shiftKey || alvo.closest("a, video, audio, textarea, input")) return;
                        const sel = window.getSelection();
                        const selecao =
                          sel && !sel.isCollapsed && sel.anchorNode && e.currentTarget.contains(sel.anchorNode) ? sel.toString().trim() : "";
                        if (!acoesDaMensagem(m, selecao).length && !podeReagir(m)) return;
                        e.preventDefault();
                        setMenuMsg({ m, x: e.clientX, y: e.clientY, selecao });
                      }}
                      className={`group relative max-w-[78%] px-3.5 py-2.5 text-[13px] leading-relaxed whitespace-pre-wrap break-words shadow-[0_1px_1px_rgba(0,0,0,0.04)] transition-shadow duration-500 ${
                        destacada === m.id ? "ring-2 ring-[#003083]/40 dark:ring-[#8ab4ff]/50" : ""
                      } ${
                        isUser
                          ? `rounded-2xl rounded-tl-md bg-white dark:bg-[#16191f] border ${FC.hair} ${FC.ink}`
                          : isAgent
                            ? "rounded-2xl rounded-tr-md bg-[#003083] text-white dark:bg-[#5b9bff] dark:text-[#0c0e12]"
                            : `rounded-2xl rounded-tr-md bg-[#003083]/[0.07] dark:bg-[#5b9bff]/[0.12] border border-[#003083]/[0.08] dark:border-[#5b9bff]/[0.16] ${FC.ink}`
                      }`}
                    >
                      {editandoId === m.id && openConv ? (
                        <EditorDoBalao
                          inicial={m.content || ""}
                          onCancelar={() => setEditandoId(null)}
                          onSalvar={async (texto) => {
                            try {
                              const { data } = await api.post<Message>(
                                `/conversations/${openConv.id}/mensagens/${m.id}/editar`,
                                { texto },
                              );
                              setMsgs((prev) => prev.map((x) => (x.id === m.id ? { ...x, ...data } : x)));
                              setEditandoId(null);
                            } catch (e: any) {
                              const d = e?.response?.data?.detail;
                              toast.error(typeof d === "string" ? d : "Não consegui editar");
                            }
                          }}
                        />
                      ) : (() => {
                        const media = m.attachments_json || [];
                        const placeholder = !!m.content && /^\[(image|audio|video|document|sticker|file)\]$/i.test(m.content.trim());
                        // 21/12/2026 — o áudio do CONTATO agora fica guardado: com o player na tela, o texto do
                        // balão é a TRANSCRIÇÃO da máquina (ou a falta dela), não algo que a pessoa escreveu.
                        const temAudio = isUser && media.some((a) => a.kind === "audio" && !!a.url && !a.erro);
                        const audioSemTexto = temAudio && m.content?.trim() === "[áudio não compreendido]";
                        const showText = m.content && !(placeholder && media.length > 0) && !audioSemTexto;
                        const marcaCls = isAgent ? "text-white/75 dark:text-[#0c0e12]/65" : FC.sub;
                        return (
                          <>
                            {m.apagada_em ? (
                              <div className={`flex items-center gap-1 mb-1 text-[11px] font-medium ${marcaCls}`}>
                                <Ban className="w-3 h-3" /> Apagada para todos · só a equipe vê
                              </div>
                            ) : m.encaminhada ? (
                              <div
                                className={`flex items-center gap-1 mb-0.5 text-[11px] italic ${marcaCls}`}
                                title={openConv?.connector_kind === "whatsapp_cloud" ? "No número oficial o contato não vê a marca «Encaminhada»: para ele, chega como mensagem nova." : undefined}
                              >
                                <Forward className="w-3 h-3" /> Encaminhada
                              </div>
                            ) : null}
                            <div className={m.apagada_em ? "opacity-60" : undefined}>
                            {cit && (
                              <CitacaoNoBalao
                                autor={autorDe(cit)}
                                texto={cit.texto}
                                escuro={isAgent}
                                onIr={cit.message_id && msgs.some((x) => x.id === cit.message_id) ? () => irParaMensagem(cit.message_id!) : undefined}
                              />
                            )}
                            <MidiaDaMensagem midia={media} escuro={isAgent} />
                            {showText && temAudio && !placeholder && (
                              <div className={`mb-0.5 text-[11px] italic ${marcaCls}`}>Transcrição automática</div>
                            )}
                            {audioSemTexto ? (
                              <span className={`text-[12px] italic ${marcaCls}`}>Não deu para transcrever — ouça o áudio</span>
                            ) : showText ? renderRich(textoDoBalao || m.content!) : !m.content && media.length === 0 ? <span className="opacity-60 italic">[sem texto]</span> : null}
                            </div>
                          </>
                        );
                      })()}
                      {openConv && editandoId !== m.id && !m.apagada_em && podeEditarMensagem(m, me?.member_id) && (
                        <BotaoEditar onClick={() => setEditandoId(m.id)} />
                      )}
                      {openConv && openConv.status !== "closed" && editandoId !== m.id && !m.apagada_em && podeCitar(m, openConv.connector_kind) && (
                        <BotaoResponder lado={lado} onClick={() => citar(m)} />
                      )}
                      {/* Reagir pelo painel: QR e oficial (09/12/2026). O «+» abre o menu já com todos os emojis. */}
                      {openConv && podeReagir(m) && (
                        <BarraDeReacao
                          lado={lado}
                          atual={m.reacoes_json?.nosso?.emoji}
                          onReagir={(emoji) => reagir(m, emoji)}
                          onMais={(el) => {
                            el.blur();
                            const r = el.getBoundingClientRect();
                            setMenuMsg({ m, x: r.left, y: r.bottom + 4, selecao: "", emojis: true });
                          }}
                        />
                      )}
                    </div>
                    {/* Em vários balões, a NOSSA reação fica no 1º (é onde ela chega no celular) e a do contato no fim
                        da resposta: o registro não guarda em qual balão ele reagiu, e o fim é onde ela já aparecia. */}
                    <ChipsDeReacao reacoes={seguintes.length ? { nosso: m.reacoes_json?.nosso } : m.reacoes_json ?? null} lado={lado} />
                    {seguintes.map((t, k) => (
                      <div
                        key={`parte-${k}`}
                        className={`max-w-[78%] mt-1 px-3.5 py-2.5 text-[13px] leading-relaxed whitespace-pre-wrap break-words shadow-[0_1px_1px_rgba(0,0,0,0.04)] rounded-2xl bg-[#003083]/[0.07] dark:bg-[#5b9bff]/[0.12] border border-[#003083]/[0.08] dark:border-[#5b9bff]/[0.16] ${FC.ink}`}
                      >
                        {renderRich(t)}
                      </div>
                    ))}
                    {seguintes.length > 0 && <ChipsDeReacao reacoes={{ contato: m.reacoes_json?.contato }} lado={lado} />}
                    <span className={`text-[10px] mt-1 px-1 flex items-center gap-1 ${FC.mut}`}>
                      {isAgent ? <><User className="w-2.5 h-2.5" /> {(m.member_id && m.member_id !== me?.member_id && members.find((x) => x.id === m.member_id)?.nome) || "Você"}</> : isUser ? null : <><Bot className="w-2.5 h-2.5" /> IA</>}
                      {fmtTime(m.created_at) && <span>{isUser ? "" : "· "}{fmtTime(m.created_at)}</span>}
                      {m.editada_em && <span title="A mensagem foi editada">· Editada</span>}
                      {marcadas.fixadas.some((f) => f.message_id === m.id) && (
                        <span title="Fixada no topo da conversa" className="inline-flex"><Pin className="w-2.5 h-2.5" /></span>
                      )}
                      {marcadas.favoritas.includes(m.id) && (
                        <span title="Nas suas favoritas" className="inline-flex"><Star className="w-2.5 h-2.5 fill-current" /></span>
                      )}
                      {m.apagada_em && (
                        <span title="Apagada para todos pelo painel — o contato vê «Esta mensagem foi apagada»">
                          · Apagada por {m.apagada_por?.nome || "alguém da equipe"} às {fmtTime(m.apagada_em)}
                        </span>
                      )}
                      {!isUser && <TiqueDeEntrega estado={m.entrega} erro={m.entrega_erro} />}
                      {!isUser && !isAgent && (
                        <>
                          <button
                            onClick={() => abrirDebug(m)}
                            className="hover:text-[#003083] dark:hover:text-[#5b9bff] transition-colors"
                            title="Ver o prompt exato enviado ao LLM"
                          >
                            🔍
                          </button>
                          <button
                            onClick={() => openTeach(m)}
                            className="inline-flex items-center gap-0.5 hover:text-[#0a8f5a] dark:hover:text-[#3ec17f] transition-colors"
                            title="Ensinar o agente com esta resposta (vira conhecimento)"
                          >
                            <GraduationCap className="w-3 h-3" /> Ensinar
                          </button>
                        </>
                      )}
                    </span>
                    {/* 16/11/2026 (CCDA) — o motivo por extenso, debaixo do balão: no rodapé de 10 px ele
                        sumia, e «por que não chegou» é o que a equipe precisa ler para agir. */}
                    {!isUser && m.entrega === "falhou" && (
                      <p className="mt-1 px-1 max-w-[440px] text-[11.5px] leading-snug text-red-700 dark:text-red-400">
                        <b className="font-medium">Por que não chegou:</b> {m.entrega_erro || "a Meta não informou o motivo"}
                      </p>
                    )}
                  </div>
                );
                })();
                return { id: m.id, separador, balao };
              }))}
              <div ref={msgsEndRef} />
            </div>
            {debugMsg && createPortal(
              <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/40 backdrop-blur-sm px-4" onClick={() => setDebugMsg(null)}>
                <div className={`w-full max-w-[760px] max-h-[85vh] overflow-hidden rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair} flex flex-col`} onClick={(e) => e.stopPropagation()}>
                  <div className={`flex items-center justify-between px-4 h-12 border-b ${FC.hair} shrink-0`}>
                    <h3 className={`text-[14px] font-medium ${FC.ink}`}>🔍 Debug — prompt enviado ao LLM</h3>
                    <button onClick={() => setDebugMsg(null)} className={iconBtn}><X className="w-4 h-4" /></button>
                  </div>
                  <div className="overflow-y-auto sidebar-scroll p-4 space-y-3">
                    <div className={`text-[12px] ${FC.sub}`}>
                      modelo <b className={FC.ink}>{debugMsg.model_used || "—"}</b> · tokens {debugMsg.tokens_in}/{debugMsg.tokens_out}
                    </div>
                    {([
                      ["System prompt", debugMsg.system_prompt_sent, true],
                      ["Memory (entre conversas)", debugMsg.memory_block, false],
                      ["RAG (knowledge)", debugMsg.rag_block, false],
                      ["Tool calls", debugMsg.tool_calls_json ? JSON.stringify(debugMsg.tool_calls_json, null, 2) : "", false],
                    ] as [string, string, boolean][]).map(([title, body, open]) => (
                      <details key={title} open={open}>
                        <summary className={`cursor-pointer text-[12px] font-medium ${FC.ink}`}>{title}</summary>
                        <pre className={`mt-1 p-2 rounded-lg bg-[#F1F3F5] dark:bg-[#16191f] text-[11px] leading-relaxed whitespace-pre-wrap break-words max-h-72 overflow-y-auto ${FC.sub}`}>{body || "(vazio / não gravado)"}</pre>
                      </details>
                    ))}
                  </div>
                </div>
              </div>,
              document.body,
            )}

            {encaminhando && openConv && encaminhando.convId === openConv.id && (
              <EncaminharMensagem
                trecho={(() => {
                  const m = encaminhando.m;
                  const anexos = anexosParaBaixar(m);
                  const n = anexos.length;
                  const arquivos = n === 1 ? "1 arquivo" : `${n} arquivos`;
                  // áudio vai sem o texto: o texto dele é a transcrição da máquina, não algo que alguém escreveu
                  if (anexos.some(({ a }) => a.kind === "audio")) return n === 1 ? "Áudio" : arquivos;
                  const t = trechoDoBalao(m.content, m.attachments_json);
                  const temTexto = !!m.content && !/^\[[a-z_]+\]$/i.test(m.content.trim());
                  return temTexto && n ? `${t} · ${arquivos}` : t || arquivos;
                })()}
                recentes={todas.filter((c) => ehWhatsApp(c) && c.id !== openConv.id).slice(0, 40).map(destinoDe)}
                buscar={buscarDestinos}
                onFechar={fecharEncaminhar}
                onEnviar={(ids) => encaminharPara(encaminhando.m, encaminhando.convId, ids)}
              />
            )}
            {janelaConfirmar}

            {teach && createPortal(
              <div className="fixed inset-0 z-[80] flex items-center justify-center bg-black/40 backdrop-blur-sm px-4" onClick={() => !teaching && setTeach(null)}>
                <div className={`w-full max-w-[560px] max-h-[85vh] overflow-hidden rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair} flex flex-col`} onClick={(e) => e.stopPropagation()}>
                  <div className={`flex items-center justify-between px-4 h-12 border-b ${FC.hair} shrink-0`}>
                    <h3 className={`text-[14px] font-medium ${FC.ink} inline-flex items-center gap-2`}>
                      <GraduationCap className="w-4 h-4 text-[#0a8f5a]" /> Ensinar o agente
                    </h3>
                    <button onClick={() => !teaching && setTeach(null)} className={iconBtn}><X className="w-4 h-4" /></button>
                  </div>
                  <div className="overflow-y-auto sidebar-scroll p-4 space-y-3">
                    <p className={`text-[12px] ${FC.sub}`}>
                      Revise ou corrija a resposta. Ela vira <b className={FC.ink}>conhecimento indexado</b> que o agente passa a consultar nas próximas conversas (RAG). Dá pra editar ou remover depois em <b className={FC.ink}>Knowledge</b>.
                    </p>
                    <div>
                      <label className={`block text-[12px] ${FC.sub} mb-1`}>Pergunta do cliente <span className={FC.mut}>(opcional)</span></label>
                      <textarea
                        value={teach.question}
                        onChange={(e) => setTeach((p) => (p ? { ...p, question: e.target.value } : p))}
                        rows={2}
                        placeholder="Ex: Vocês atendem no domingo?"
                        className={`block w-full resize-y rounded-[10px] border ${FC.hair} bg-white dark:bg-[#14171c] px-3 py-2 text-[13px] leading-relaxed outline-none focus:shadow-[0_0_0_2px_#003083] dark:focus:shadow-[0_0_0_2px_#5b9bff] ${FC.ink}`}
                      />
                    </div>
                    <div>
                      <label className={`block text-[12px] ${FC.sub} mb-1`}>Resposta canônica <span className="text-[#E5484D]">*</span></label>
                      <textarea
                        value={teach.answer}
                        onChange={(e) => setTeach((p) => (p ? { ...p, answer: e.target.value } : p))}
                        rows={5}
                        placeholder="A resposta correta que o agente deve saber…"
                        className={`block w-full resize-y rounded-[10px] border ${FC.hair} bg-white dark:bg-[#14171c] px-3 py-2 text-[13px] leading-relaxed outline-none focus:shadow-[0_0_0_2px_#003083] dark:focus:shadow-[0_0_0_2px_#5b9bff] ${FC.ink}`}
                      />
                    </div>
                  </div>
                  {confirmandoTeach && (
                    <div role="alert" className="mx-4 mb-1 rounded-[10px] border border-[#F5A524]/40 bg-[#F5A524]/[0.08] px-3 py-2.5 text-[12px] leading-relaxed text-[#7A4D00] dark:text-[#F5C46B]">
                      <b>Tem certeza?</b> Esta resposta vira conhecimento que o agente consulta nas próximas conversas com os
                      clientes, sempre que a pergunta for parecida. Não muda a instrução (persona) do agente. Dá para
                      remover depois em <b>Knowledge</b>.
                    </div>
                  )}
                  <div className={`flex items-center justify-end gap-2 px-4 py-3 border-t ${FC.hair} shrink-0`}>
                    <Button
                      variant="secondary"
                      size="sm"
                      onClick={() => (confirmandoTeach ? setConfirmandoTeach(false) : setTeach(null))}
                      disabled={teaching}
                    >
                      {confirmandoTeach ? "Voltar" : "Cancelar"}
                    </Button>
                    <button
                      onClick={() => (confirmandoTeach ? saveTeach() : setConfirmandoTeach(true))}
                      disabled={teaching || !teach.answer.trim()}
                      className={`${btnPrimary} disabled:opacity-40 disabled:pointer-events-none`}
                    >
                      <GraduationCap className="w-3.5 h-3.5" />{" "}
                      {teaching ? "Ensinando…" : confirmandoTeach ? "Sim, ensinar" : "Ensinar agente"}
                    </button>
                  </div>
                </div>
              </div>,
              document.body,
            )}

            {openConv.connector_kind === "whatsapp_cloud" && janelaFechada(msgs) && (
              <div className={`flex flex-wrap items-center gap-x-3 gap-y-1.5 border-t ${FC.hair} px-5 py-2.5 bg-amber-50/60 dark:bg-amber-500/[0.06] shrink-0`}>
                <p className="flex-1 min-w-[220px] text-[12.5px] text-amber-800 dark:text-amber-300">
                  Faz mais de 24 horas que o contato não escreve: pelo WhatsApp oficial, a conversa só volta com um modelo aprovado.
                </p>
                <Button size="sm" onClick={() => setModeloNaConversa(openConv.id)}>
                  <FileText className="w-3.5 h-3.5" /> Enviar modelo
                </Button>
              </div>
            )}
            {openConv.status !== "closed" && (
              <div className={`border-t ${FC.hair} px-5 py-3 bg-white dark:bg-[#0c0e12] shrink-0`}>
                <div className="flex items-center gap-1 mb-2">
                  <button onClick={() => setNoteMode(false)} className={`text-[12px] h-8 px-3 rounded-[10px] inline-flex items-center justify-center gap-1.5 transition-all active:scale-[0.98] ${!noteMode ? "bg-[#003083]/[0.08] text-[#003083] dark:bg-[#5b9bff]/[0.14] dark:text-[#5b9bff] font-medium" : `${FC.sub} hover:bg-black/[0.04] dark:hover:bg-white/[0.04]`}`}>Responder</button>
                  <button onClick={() => setNoteMode(true)} className={`text-[12px] h-8 px-3 rounded-[10px] inline-flex items-center justify-center gap-1.5 transition-all active:scale-[0.98] ${noteMode ? "bg-amber-50 text-amber-700 dark:bg-amber-500/10 dark:text-amber-300 font-medium" : `${FC.sub} hover:bg-black/[0.04] dark:hover:bg-white/[0.04]`}`}>📝 Nota interna</button>
                </div>
                {noteMode && (
                  <div className="mb-2 flex flex-wrap items-center gap-2">
                    {mentions.length === 0 ? (
                      <span className={`text-[11.5px] ${FC.mut}`}>Digite <b className="font-semibold">@</b> para avisar alguém da equipe</span>
                    ) : (
                      <EtiquetasDeMencao
                        pessoas={members.map((m) => ({ id: m.id, nome: m.nome, avatar_url: m.avatar_url }))}
                        marcadas={mentions}
                        tirar={(id) => setMentions((prev) => prev.filter((x) => x !== id))}
                      />
                    )}
                  </div>
                )}
                <div className={`relative rounded-2xl border transition-shadow ${noteMode ? "border-amber-200 dark:border-amber-700/50 bg-amber-50/40 dark:bg-amber-900/10 focus-within:shadow-[0_0_0_2px_#f59e0b]" : `${FC.hair} bg-white dark:bg-[#14171c] focus-within:shadow-[0_0_0_2px_#003083] dark:focus-within:shadow-[0_0_0_2px_#5b9bff]`}`}>
                  {citando && !noteMode && (
                    <FaixaRespondendo
                      autor={autorDe({ role: citando.role, member_id: citando.member_id })}
                      texto={trechoDoBalao(citando.content, citando.attachments_json)}
                      onFechar={() => setCitando(null)}
                    />
                  )}
                  {anexo && !noteMode && (
                    <div className="flex items-center gap-2.5 mx-3 mt-3 p-2 rounded-xl bg-[#262626]/[0.04] dark:bg-white/[0.05]">
                      {anexoPrevia ? (
                        <img src={anexoPrevia} alt="" className="w-12 h-12 rounded-lg object-cover shrink-0" />
                      ) : (
                        <span className="w-12 h-12 rounded-lg shrink-0 inline-flex items-center justify-center bg-[#003083]/[0.08] text-[#003083] dark:bg-[#5b9bff]/[0.14] dark:text-[#5b9bff]">
                          <FileText className="w-5 h-5" />
                        </span>
                      )}
                      <span className="min-w-0 flex-1">
                        <span className={`block text-[12.5px] font-medium truncate ${FC.ink}`}>{anexo.name}</span>
                        <span className={`block text-[11px] ${FC.mut}`}>
                          {(anexo.size / 1024 / 1024).toFixed(anexo.size < 1024 * 1024 ? 2 : 1)} MB · o texto abaixo vai junto
                        </span>
                      </span>
                      <button type="button" onClick={() => setAnexo(null)} className={iconBtn} title="Tirar o arquivo">
                        <X className="w-4 h-4" />
                      </button>
                    </div>
                  )}
                  {mencao.aberta && (
                    <ListaDeMencoes lista={mencao.lista} idx={mencao.idx} setIdx={mencao.setIdx} escolher={mencao.escolher} />
                  )}
                  <textarea
                    ref={taRef}
                    data-rascunho="1"
                    value={replyText}
                    onChange={(e) => { setReplyText(e.target.value); autoGrowTextarea(e.target); requestAnimationFrame(mencao.atualizar); }}
                    onClick={() => mencao.atualizar()}
                    onKeyUp={(e) => { if (e.key === "ArrowLeft" || e.key === "ArrowRight" || e.key === "Home" || e.key === "End") mencao.atualizar(); }}
                    onKeyDown={(e) => { if (mencao.teclado(e)) return; if (e.key === "Escape" && citando) { e.preventDefault(); setCitando(null); return; } if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendReply(); } }}
                    rows={1}
                    placeholder={noteMode ? "Nota visível só pra equipe (não vai pro cliente)…" : "Responder ao cliente… (Enter envia, Shift+Enter quebra linha)"}
                    className="block w-full resize-none overflow-y-auto px-4 pt-3.5 pb-1 text-[13px] leading-relaxed bg-transparent outline-none text-[#262626] dark:text-[#e6e8eb] placeholder:text-[#262626]/40 dark:placeholder:text-[#6b7280]"
                  />
                  {gravador.gravando ? (
                    // Gravando: a barra vira a do WhatsApp — descartar · tempo · enviar
                    <div className="flex items-center justify-between gap-2 px-2.5 pb-2.5 pt-1">
                      <button type="button" onClick={() => gravador.cancelar()} className={`${BOTAO_COMPOSITOR} hover:!text-[#E5484D]`} title="Descartar o áudio">
                        <Trash2 className="w-4 h-4" />
                      </button>
                      <span className={`flex items-center gap-2 text-[13px] tabular-nums ${FC.ink}`}>
                        <span className="w-2.5 h-2.5 rounded-full bg-[#E5484D] animate-pulse" /> Gravando {tempo(gravador.segundos)}
                      </span>
                      <button onClick={enviarGravacao} disabled={sending} className="h-8 w-8 shrink-0 inline-flex items-center justify-center rounded-full text-white transition-all active:scale-[0.92] disabled:opacity-40 bg-[#003083] hover:bg-[#002266] dark:bg-[#5b9bff] dark:text-[#0c0e12] dark:hover:bg-[#7eb0ff]" title="Enviar o áudio">
                        <ArrowUp className="w-4 h-4" />
                      </button>
                    </div>
                  ) : (
                    <div className="flex items-center justify-between px-2.5 pb-2.5 pt-1">
                      <div className="flex items-center gap-1">
                        <EmojiBotao onEscolher={inserirNoCursor} />
                        {!noteMode && (
                          <>
                            <button type="button" onClick={() => anexoInputRef.current?.click()} className={BOTAO_COMPOSITOR} title="Anexar foto, documento ou vídeo" disabled={sending}>
                              <Paperclip className="w-4 h-4" />
                            </button>
                            <input
                              ref={anexoInputRef}
                              type="file"
                              className="hidden"
                              accept="image/*,video/*,audio/*,.pdf,.doc,.docx,.xls,.xlsx,.ppt,.pptx,.txt,.csv,.zip"
                              onChange={(e) => {
                                const f = e.target.files?.[0] || null;
                                e.target.value = "";
                                if (f && f.size > 25 * 1024 * 1024) {
                                  toast.error("Arquivo maior que 25 MB");
                                  return;
                                }
                                setAnexo(f);
                                taRef.current?.focus();
                              }}
                            />
                            <CannedPicker onInsert={(c) => setReplyText((prev) => (prev ? prev + "\n" + c : c))} />
                          </>
                        )}
                      </div>
                      {noteMode || replyText.trim() || anexo ? (
                        <button onClick={sendReply} disabled={sending || (!replyText.trim() && !(anexo && !noteMode))} className={`h-8 w-8 shrink-0 inline-flex items-center justify-center rounded-full text-white transition-all active:scale-[0.92] disabled:opacity-40 disabled:pointer-events-none ${noteMode ? "bg-amber-500 hover:bg-amber-600" : "bg-[#003083] hover:bg-[#002266] dark:bg-[#5b9bff] dark:text-[#0c0e12] dark:hover:bg-[#7eb0ff]"}`} title="Enviar">
                          <ArrowUp className="w-4 h-4" />
                        </button>
                      ) : (
                        <button onClick={iniciarGravacao} disabled={sending} className="h-8 w-8 shrink-0 inline-flex items-center justify-center rounded-full text-white transition-all active:scale-[0.92] disabled:opacity-40 bg-[#003083] hover:bg-[#002266] dark:bg-[#5b9bff] dark:text-[#0c0e12] dark:hover:bg-[#7eb0ff]" title="Gravar áudio">
                          <Mic className="w-4 h-4" />
                        </button>
                      )}
                    </div>
                  )}
                </div>
                <p className={`text-[11px] ${FC.mut} mt-1.5`}>{noteMode ? "A nota fica registrada na conversa, visível só pra equipe." : "Ao responder, você assume a conversa e a IA fica pausada."}</p>
              </div>
            )}
          </>
        )}
      </section>

      {/* ═══════════ ZONA 4 — contato / ações ═══════════ */}
      {openConv && showContact && (
        <aside
          className={`${painelLargura === 384 ? "w-[384px]" : "w-[320px]"} shrink-0 border-l ${FC.hair} flex flex-col min-h-0 bg-white dark:bg-[#0c0e12] ${
            // Sem espaço para o chat (ou a pessoa escolheu): por cima do chat, com sombra.
            contatoPorCima ? "absolute inset-y-0 right-0 z-30 max-w-[92%] shadow-[-12px_0_32px_rgba(0,0,0,0.12)]" : ""
          }`}
        >
          <div className={`h-14 shrink-0 flex items-center justify-between gap-1 px-4 border-b ${FC.hair}`}>
            <h3 className="text-[14px] font-medium text-[#262626] dark:text-[#e6e8eb]">Contato</h3>
            <div className="flex items-center gap-0.5">
              <button
                onClick={alternarContatoModo}
                className={iconBtn}
                title={contatoPorCima ? "Abrir ao lado do chat" : "Abrir por cima do chat"}
                aria-label={contatoPorCima ? "Abrir ao lado do chat" : "Abrir por cima do chat"}
              >
                {contatoPorCima ? <Columns2 className="w-4 h-4" /> : <Layers className="w-4 h-4" />}
              </button>
              <button onClick={() => setShowContact(false)} className={iconBtn} title="Fechar"><X className="w-4 h-4" /></button>
            </div>
          </div>

          <div className="flex-1 overflow-y-auto sidebar-scroll min-h-0">
            {/* cartão do contato */}
            <div className={`px-5 py-6 flex flex-col items-center text-center border-b ${FC.hair}`}>
              {/* Sem degradê nem anel (o design system não usa): cor chapada a 8%, como os avatares da lista. */}
              <div className="w-14 h-14 rounded-full flex items-center justify-center text-[20px] font-medium text-[#003083] dark:text-[#8ab4ff] select-none bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.14]">
                {(nomeDaConversa(openConv) || "?").trim().charAt(0).toUpperCase()}
              </div>
              <p className="mt-3 text-[16px] font-medium text-[#262626] dark:text-[#e6e8eb] leading-tight">{nomeDaConversa(openConv)}</p>
              {openConv.external_id && (
                <button
                  type="button"
                  onClick={() => {
                    navigator.clipboard?.writeText(telefoneDaConversa(openConv));
                    toast.success("Número copiado");
                  }}
                  title="Copiar número"
                  className={`group mt-1 inline-flex items-center gap-1.5 text-[13px] tabular-nums ${FC.sub} hover:text-[#262626] dark:hover:text-[#e6e8eb] transition-colors`}
                >
                  {telefoneDaConversa(openConv)}
                  <Copy className="w-3 h-3 opacity-0 group-hover:opacity-100 transition-opacity" />
                </button>
              )}
              <div className="mt-3"><StatusBadge status={openConv.status} /></div>
            </div>

            {/* M7-258 (15/10/2026) — tarefa do card no CRM, de dentro da conversa. */}
            <AccordionSection title="Tarefas no CRM">
              <TarefasCrm key={openConv.id} conversaId={openConv.id} crmOpportunityId={openConv.crm_opportunity_id ?? null} />
            </AccordionSection>

            {/* 14/10/2026: cargo do ERP que não atribui conversas (ex.: Consultora do
                CCDA — o Ganho dela já passa o card para a Secretaria) não vê esta
                seção. A rota recusa do mesmo jeito (403); isto é para a tela não
                oferecer o que o servidor nega. */}
            {me?.pode_atribuir !== false && (
            <AccordionSection title="Ações da conversa">
              <div className="space-y-3.5">
                <div>
                  {/* 16/11/2026 (CCDA): «Responsável», não «Agente atribuído» — aqui «agente» é a IA, e
                      quem se escolhe é a PESSOA que responde pela conversa (a mesma de «Não atendidas»). */}
                  <label className={rotuloCls}>Responsável</label>
                  {activeMembers.length > 0 ? (
                    <Select
                      value={openConv.assigned_member_id ?? 0}
                      onChange={(v) => saveAssign(openConv.id, v === 0 ? null : (v as number))}
                      placeholder="Ninguém"
                      options={[
                        {
                          value: 0,
                          label: <span className={FC.sub}>Ninguém</span>,
                          icon: <span className="h-[22px] w-[22px] shrink-0 rounded-full border border-dashed border-[#262626]/30 dark:border-white/25" />,
                        },
                        ...activeMembers.map((m) => ({
                          value: m.id,
                          icon: <MiniAvatar nome={m.nome} url={m.avatar_url} online={!!presencaDe.get(m.id)?.online} />,
                          label: (
                            <span className="flex min-w-0 items-baseline gap-1.5">
                              <span className="truncate">{m.nome}</span>
                              {m.cargo && <span className={`shrink-0 text-[11.5px] ${FC.mut}`}>{m.cargo}</span>}
                            </span>
                          ),
                        })),
                      ]}
                    />
                  ) : (
                    <a href="/admin/equipe" className={`${campoCls} flex items-center justify-between gap-2 ${FC.mut}`}>
                      <span className="truncate">Ninguém na equipe ainda</span>
                      <span className="inline-flex items-center gap-1 text-[12px] shrink-0 hover:text-[#003083] dark:hover:text-[#5b9bff]">
                        Adicionar <ArrowUpRight className="w-3.5 h-3.5" />
                      </span>
                    </a>
                  )}
                </div>
                <div>
                  <label className={rotuloCls}>Time atribuído</label>
                  {teams.length > 0 ? (
                    <Select
                      value={openConv.team_id ?? 0}
                      onChange={(v) => saveTeam(openConv.id, v === 0 ? null : (v as number))}
                      placeholder="Nenhum"
                      options={[{ value: 0, label: <span className={FC.sub}>Nenhum</span> }, ...teams.map((t) => ({ value: t.id, label: t.name }))]}
                    />
                  ) : (
                    // Sem times: um campo como os outros (não a caixa tracejada), dizendo o estado
                    // e onde resolver.
                    <a href="/admin/equipe" className={`${campoCls} flex items-center justify-between gap-2 ${FC.mut}`}>
                      <span className="truncate">Nenhum time criado</span>
                      <span className="inline-flex items-center gap-1 text-[12px] shrink-0 hover:text-[#003083] dark:hover:text-[#5b9bff]">
                        Criar <ArrowUpRight className="w-3.5 h-3.5" />
                      </span>
                    </a>
                  )}
                </div>
                <div>
                  <label className={rotuloCls}>Prioridade</label>
                  <Select
                    value={openConv.priority || "none"}
                    onChange={(v) => savePriority(openConv.id, v as string)}
                    options={PRIORITY_OPTS}
                  />
                </div>
              </div>
            </AccordionSection>
            )}

            <AccordionSection title="Etiquetas da conversa">
              {/* 12/11/2026 (CCDA): escolher numa lista larga, no padrão do Chatwoot — o campo
                  tracejado de 80 px era apertado demais para escolher. */}
              <SeletorDeEtiquetas
                etiquetas={etiquetas}
                aplicadas={openConv.tags || []}
                corDe={corEtiqueta}
                podeGerenciar={["owner", "admin"].includes(me?.role ?? "")}
                onChange={(proximas) => saveTags(openConv.id, proximas)}
              />
            </AccordionSection>

            <AccordionSection title="Macros" defaultOpen={false}>
              {macros.length > 0 ? (
                // Lista, alinhada à esquerda (era uma pilha de botões centralizados sem borda).
                <div className="-mx-2 space-y-0.5">
                  {macros.map((m) => (
                    <button key={m.id} onClick={() => applyMacro(m.id)} className={`w-full flex items-center gap-2 h-8 px-2 rounded-[8px] text-left text-[13px] ${FC.ink} ${FC.hover} transition-colors active:scale-[0.99]`}>
                      <Zap className={`w-3.5 h-3.5 shrink-0 ${FC.mut}`} /> <span className="truncate">{m.name}</span>
                    </button>
                  ))}
                </div>
              ) : <SoonHint text="Nenhuma macro criada ainda." />}
            </AccordionSection>

            <AccordionSection title="Informação da conversa" defaultOpen={false}>
              <dl className={`divide-y ${FC.hair} text-[13px]`}>
                <Linha rotulo="Status"><StatusBadge status={openConv.status} /></Linha>
                <Linha rotulo="Mensagens"><span className="tabular-nums">{openConv.msg_count}</span></Linha>
                <Linha rotulo="Última mensagem"><span className="tabular-nums">{fmtCompleta(openConv.last_message_at)}</span></Linha>
                <Linha rotulo="Canal">{channelLabel(openConv.connector_kind)}</Linha>
                {openConv.canal_rotulo && (
                  <Linha rotulo="Número">
                    <span className="tabular-nums">{openConv.canal_rotulo}{openConv.canal_modo === "registro" ? " · sem IA" : ""}</span>
                  </Linha>
                )}
                {openConv.csat_state === "done" && openConv.csat_score != null && (
                  <Linha rotulo="CSAT"><span className="text-amber-600 dark:text-amber-400 font-medium">⭐ {openConv.csat_score}/5</span></Linha>
                )}
              </dl>
            </AccordionSection>

            <AccordionSection title="Conversas anteriores" count={priorConvs.length} defaultOpen={false}>
              {priorConvs.length > 0 ? (
                <div className="-mx-2 space-y-0.5">
                  {priorConvs.map((c) => (
                    <button key={c.id} onClick={() => openConversation(c)} className={`w-full text-left px-2 h-8 rounded-[8px] ${FC.hover} transition-colors`}>
                      <div className="flex items-center justify-between gap-2">
                        <span className={`text-[13px] truncate ${FC.ink}`}>{c.last_preview || "Conversa"}</span>
                        <span
                          className={`text-[12px] ${FC.mut} tabular-nums shrink-0`}
                          title={c.last_message_at ? fmtCompleta(c.last_message_at) : undefined}
                        >
                          {quandoComoWhats(c.last_message_at, "lista")}
                        </span>
                      </div>
                    </button>
                  ))}
                </div>
              ) : <SoonHint text="Nenhuma conversa anterior deste contato." />}
            </AccordionSection>

            {/* O «Canal» saiu daqui: já está em «Informação da conversa». */}
            <AccordionSection title="Atributos do contato" defaultOpen={false}>
              <dl className={`divide-y ${FC.hair} text-[13px]`}>
                <Linha rotulo="Nome">{openConv.crm_nome || openConv.contact_name || "—"}</Linha>
                {openConv.crm_nome && openConv.contact_name && openConv.contact_name.trim() !== openConv.crm_nome.trim() && (
                  <Linha rotulo="No WhatsApp">{openConv.contact_name}</Linha>
                )}
                <Linha rotulo="Telefone"><span className="tabular-nums">{telefoneDaConversa(openConv)}</span></Linha>
                {openConv.agenda_nome && openConv.agenda_nome.trim() !== nomeDaConversa(openConv) && (
                  <Linha rotulo="Na agenda">{openConv.agenda_nome}</Linha>
                )}
                <Linha rotulo="ID externo" titulo={openConv.external_id || ""}>
                  <span className={`font-mono text-[11.5px] ${FC.sub}`}>{openConv.external_id || "—"}</span>
                </Linha>
              </dl>
            </AccordionSection>
            <AccordionSection title="Notas do contato" defaultOpen={false}><SoonHint text="Notas internas aparecem no histórico do chat (modo Nota interna)." /></AccordionSection>
            <AccordionSection title="Anexos" count={attachments.length} defaultOpen={false}>
              {attachments.length > 0 ? (
                <div className="space-y-2">
                  {attachments.some((a) => a.kind === "image") && (
                    <div className="grid grid-cols-3 gap-1.5">
                      {attachments.filter((a) => a.kind === "image").map((a, i) => (
                        <a key={i} href={a.url} target="_blank" rel="noreferrer" title={a.label} className={`block aspect-square rounded-[8px] overflow-hidden border ${FC.hair} bg-black/[0.03] dark:bg-white/[0.05]`}>
                          <img src={a.url} alt={a.label} loading="lazy" className="w-full h-full object-cover" />
                        </a>
                      ))}
                    </div>
                  )}
                  {attachments.filter((a) => a.kind !== "image").map((a, i) => (
                    <a
                      key={i}
                      href={a.url}
                      target="_blank"
                      rel="noreferrer"
                      title={a.url}
                      className={`-mx-2 flex items-center gap-2 px-2 h-8 rounded-[8px] text-[13px] ${FC.ink} ${FC.hover} transition-colors`}
                    >
                      <Paperclip className={`w-3.5 h-3.5 shrink-0 ${FC.mut}`} />
                      <span className="truncate flex-1">{a.label}</span>
                      <ExternalLink className={`w-3 h-3 shrink-0 ${FC.mut}`} />
                    </a>
                  ))}
                </div>
              ) : (
                <SoonHint text="Sem anexos nesta conversa. Fotos, documentos e links compartilhados no chat aparecem aqui." />
              )}
            </AccordionSection>
            <AccordionSection title="Participantes da conversa" defaultOpen={false}>
              {assignedMember && (
                <div className="flex items-center gap-2 mb-3">
                  <MiniAvatar nome={assignedMember.nome} url={assignedMember.avatar_url} online={!!presencaDe.get(assignedMember.id)?.online} />
                  <span className={`text-[13px] truncate ${FC.ink}`}>{assignedMember.nome}</span>
                  <span className={`ml-auto text-[11px] px-2 h-5 inline-flex items-center rounded-full bg-black/[0.04] dark:bg-white/[0.06] ${FC.sub} shrink-0`}>Atribuído</span>
                </div>
              )}
              <p className={`text-[13px] leading-relaxed ${FC.sub}`}>
                Mencione um colega com <b className={FC.ink}>@nome</b> numa <b className={FC.ink}>Nota interna</b> pra adicioná-lo: ele recebe a notificação e a conversa aparece em <b className={FC.ink}>Menções</b>.
              </p>
            </AccordionSection>
          </div>
        </aside>
      )}
      </div>
    </>
  );
}
