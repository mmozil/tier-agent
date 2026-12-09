/**
 * Responder citando um balão (09/12/2026) — como no WhatsApp: passa o mouse no
 * balão, clica na seta, a faixa «Respondendo a…» aparece em cima da caixa de texto;
 * o contato recebe a resposta com o quote nativo, e o balão daqui mostra o trecho
 * citado (clicar leva até ele). Quando o CONTATO cita, o balão dele mostra o mesmo.
 *
 * Só dá para citar mensagem com a chave do WhatsApp (`wa_message_id`) — a da IA e as
 * antigas não guardaram. O servidor confere de novo e explica quando recusa.
 */
import { Reply, X } from "lucide-react";
import { FC } from "@/components/ds/fc";

export type Citacao = {
  wa_id?: string;
  texto?: string | null;
  message_id?: number;
  role?: string;
  member_id?: number | null;
} | null;

/** Canais em que o WhatsApp monta o quote: QR (Engine) e oficial (Meta). */
const CANAIS_QUE_CITAM = new Set(["whatsapp", "whatsapp_cloud"]);

/** Tiques que provam que a Meta devolveu a chave do balão (falhou = a pessoa não recebeu). */
const ENTREGA_COM_CHAVE = new Set(["enviada", "entregue", "lida"]);

export function podeCitar(
  m: { role: string; wa_message_id?: string | null; entrega?: string | null },
  canal: string | null | undefined,
): boolean {
  if (!CANAIS_QUE_CITAM.has(canal || "") || m.role === "note" || m.role === "ligacao") return false;
  if (m.wa_message_id) return true;
  // No oficial a mensagem nossa não guarda a chave: o servidor acha pelo status de entrega
  // (09/12/2026). É o jeito de corrigir uma resposta errada, já que a Meta não deixa editar.
  return canal === "whatsapp_cloud" && (m.role === "agent" || m.role === "assistant") && ENTREGA_COM_CHAVE.has(m.entrega || "");
}

/** Quem disse a mensagem citada — o mesmo rótulo do rodapé do balão. */
export function autorDaCitacao(
  c: { role?: string; member_id?: number | null } | null | undefined,
  ctx: { contato?: string | null; meuId?: number | null; nomeDoMembro: (id: number) => string | undefined },
): string {
  if (!c?.role) return "Mensagem anterior";
  if (c.role === "user") return ctx.contato || "Contato";
  if (c.role === "assistant") return "IA";
  if (c.role === "agent") {
    if (!c.member_id || c.member_id === ctx.meuId) return "Você";
    return ctx.nomeDoMembro(c.member_id) || "Equipe";
  }
  return "Mensagem anterior";
}

/** O trecho de um balão para a faixa e para o quote: texto ou o rótulo da mídia. */
export function trechoDoBalao(content: string | null | undefined, anexos?: { kind?: string }[] | null): string {
  const t = (content || "").trim();
  if (t && !/^\[[a-z_]+\]$/i.test(t)) return t;
  const kind = anexos?.[0]?.kind;
  return kind === "image" ? "📷 Foto" : kind === "video" ? "🎥 Vídeo" : kind === "audio" ? "🎤 Áudio" : kind === "document" ? "📄 Documento" : t;
}

/** A seta que aparece AO LADO do balão ao passar o mouse (o pai tem `group`), como no
 *  WhatsApp Web. Em cima do balão ela brigaria com a barra de reações nos balões curtos.
 *  O recuo (`pl-2`/`pr-2`) é ponte de hover: o mouse sai do balão e chega na seta sem ela sumir. */
export function BotaoResponder({ lado, onClick }: { lado: "esquerda" | "direita"; onClick: () => void }) {
  return (
    <span
      className={`absolute top-1/2 -translate-y-1/2 z-10 ${lado === "esquerda" ? "-right-9 pl-2" : "-left-9 pr-2"} opacity-0 pointer-events-none transition-opacity focus-within:opacity-100 focus-within:pointer-events-auto group-hover:opacity-100 group-hover:pointer-events-auto`}
    >
      <button
        type="button"
        onClick={onClick}
        title="Responder citando esta mensagem"
        aria-label="Responder citando esta mensagem"
        className={`inline-flex h-7 w-7 items-center justify-center rounded-full border ${FC.hair} bg-white text-[#3c4257] shadow-[0_2px_8px_rgba(0,0,0,0.08)] hover:text-[#003083] dark:bg-[#16191f] dark:text-slate-300 dark:hover:text-[#8ab4ff]`}
      >
        <Reply className="h-3.5 w-3.5" />
      </button>
    </span>
  );
}

/** O trecho citado DENTRO do balão — clicar leva até a mensagem original, quando ela está aqui. */
export function CitacaoNoBalao({
  autor,
  texto,
  escuro,
  onIr,
}: {
  autor: string;
  texto?: string | null;
  escuro: boolean;
  onIr?: () => void;
}) {
  const corpo = (
    <>
      <span className={`block text-[11.5px] font-semibold ${escuro ? "text-white dark:text-[#0c0e12]" : "text-[#003083] dark:text-[#8ab4ff]"}`}>{autor}</span>
      <span className={`block text-[12px] leading-snug line-clamp-2 whitespace-pre-wrap ${escuro ? "text-white/80 dark:text-[#0c0e12]/75" : FC.sub}`}>
        {texto || "O WhatsApp não mandou o trecho desta mensagem"}
      </span>
    </>
  );
  const cls = `mb-1.5 block w-full rounded-lg border-l-[3px] px-2.5 py-1.5 text-left ${
    escuro
      ? "border-white/70 bg-white/15 dark:border-[#0c0e12]/40 dark:bg-[#0c0e12]/10"
      : "border-[#003083] bg-[#003083]/[0.05] dark:border-[#8ab4ff] dark:bg-[#5b9bff]/[0.10]"
  }`;
  return onIr ? (
    <button type="button" onClick={onIr} className={`${cls} transition-opacity hover:opacity-80`} title="Ir até a mensagem citada">
      {corpo}
    </button>
  ) : (
    <span className={cls}>{corpo}</span>
  );
}

/** A faixa «Respondendo a…» em cima da caixa de texto. */
export function FaixaRespondendo({ autor, texto, onFechar }: { autor: string; texto: string; onFechar: () => void }) {
  return (
    <div className="flex items-center gap-2 mx-3 mt-3 rounded-xl border-l-[3px] border-[#003083] bg-[#003083]/[0.05] py-1.5 pl-2.5 pr-1.5 dark:border-[#8ab4ff] dark:bg-[#5b9bff]/[0.10]">
      <Reply className="h-3.5 w-3.5 shrink-0 text-[#003083] dark:text-[#8ab4ff]" />
      <span className="min-w-0 flex-1">
        <span className="block text-[11.5px] font-semibold text-[#003083] dark:text-[#8ab4ff]">Respondendo a {autor}</span>
        <span className={`block truncate text-[12px] ${FC.sub}`}>{texto || "Mensagem sem texto"}</span>
      </span>
      <button
        type="button"
        onClick={onFechar}
        title="Responder sem citar (Esc)"
        aria-label="Responder sem citar"
        className={`inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-full ${FC.sub} hover:bg-black/[0.05] dark:hover:bg-white/[0.06]`}
      >
        <X className="h-3.5 w-3.5" />
      </button>
    </div>
  );
}
