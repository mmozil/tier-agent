/**
 * Reação com emoji nos balões (21/10/2026) — como no WhatsApp: passa o mouse no
 * balão, escolhe o emoji, o contato vê embaixo da mensagem dele. Clicar de novo no
 * mesmo emoji tira. Só aparece em mensagem com chave do WhatsApp (as novas).
 */
import { useState } from "react";
import { Plus } from "lucide-react";
import { FC } from "@/components/ds/fc";

export const EMOJIS_DE_REACAO = ["👍", "❤️", "😂", "😮", "😢", "🙏"];

/** 09/12/2026 — o «+» do WhatsApp: mais emojis para reagir, os mais usados em atendimento. */
export const MAIS_EMOJIS = [
  "😀", "😃", "😄", "😁", "😊", "🙂", "😉", "😍",
  "🥰", "😘", "🤗", "🤩", "😎", "🤔", "🙄", "😅",
  "🥲", "😭", "😡", "😱", "😴", "🤝", "👏", "🙌",
  "👌", "✌️", "🤞", "💪", "👀", "🎉", "🥳", "🎂",
  "🎁", "💙", "💚", "💛", "🧡", "💜", "🔥", "⭐",
  "✅", "❌", "⚠️", "📌", "📅", "📚", "✏️", "🏫",
];

/**
 * Fileira de emojis no topo do menu do balão, com o «+» que abre a grade (09/12/2026).
 * Clicar no emoji que já é a reação tira a reação, como na barra do hover.
 */
export function EmojisDoMenu({
  atual,
  abertoInicial = false,
  onEscolher,
}: {
  atual?: string | null;
  abertoInicial?: boolean;
  onEscolher: (emoji: string) => void;
}) {
  const [aberto, setAberto] = useState(abertoInicial);
  const botao = (emo: string, grande: boolean) => {
    const ja = atual === emo;
    return (
      <button
        key={emo}
        type="button"
        title={ja ? "Tirar a reação" : `Reagir com ${emo}`}
        aria-pressed={ja}
        onClick={() => onEscolher(ja ? "" : emo)}
        className={`${grande ? "h-8 w-8 text-[17px]" : "h-7 w-7 text-[16px]"} rounded-full leading-none transition-transform hover:scale-125 focus:outline-none focus-visible:ring-2 focus-visible:ring-[#003083]/40 ${
          ja ? "bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.16]" : ""
        }`}
      >
        {emo}
      </button>
    );
  };
  // a reação atual que não está nas 6 também aparece na fileira, para dar para tirar
  const fila = atual && !EMOJIS_DE_REACAO.includes(atual) ? [...EMOJIS_DE_REACAO, atual] : EMOJIS_DE_REACAO;
  return (
    <div aria-label="Reagir">
      <div className="flex items-center gap-0.5">
        {fila.map((e) => botao(e, true))}
        <button
          type="button"
          title={aberto ? "Menos emojis" : "Mais emojis"}
          aria-expanded={aberto}
          onClick={() => setAberto((v) => !v)}
          className={`ml-0.5 h-8 w-8 rounded-full inline-flex items-center justify-center border ${FC.hair} ${FC.mut} hover:bg-black/[0.04] dark:hover:bg-white/[0.06] focus:outline-none focus-visible:ring-2 focus-visible:ring-[#003083]/40 ${
            aberto ? "bg-black/[0.04] dark:bg-white/[0.06]" : ""
          }`}
        >
          <Plus className={`w-4 h-4 transition-transform ${aberto ? "rotate-45" : ""}`} />
        </button>
      </div>
      {aberto && <div className="mt-1.5 grid grid-cols-8 gap-0.5">{MAIS_EMOJIS.map((e) => botao(e, false))}</div>}
    </div>
  );
}

export type Reacoes = {
  nosso?: { emoji: string; nome?: string | null; pelo_celular?: boolean } | null;
  contato?: { emoji: string } | null;
} | null;

/** A barra de emojis que aparece ao passar o mouse no balão (o pai tem `group`). */
export function BarraDeReacao({
  atual,
  lado,
  onReagir,
  onMais,
}: {
  atual?: string | null;
  lado: "esquerda" | "direita";
  onReagir: (emoji: string) => Promise<void> | void;
  /** «+»: abre o menu do balão com a grade de emojis aberta (09/12/2026). */
  onMais?: (el: HTMLElement) => void;
}) {
  const [enviando, setEnviando] = useState(false);
  // 09/12/2026 — a barra fica ACIMA do balão (antes entrava 12 px nele e cobria o texto).
  // O `pb-1.5` transparente é a ponte: o mouse sai do balão e chega na barra sem perder o hover.
  return (
    <div
      className={`absolute bottom-full pb-1.5 ${lado === "direita" ? "right-2" : "left-2"} z-10 opacity-0 pointer-events-none transition-opacity group-hover:opacity-100 group-hover:pointer-events-auto focus-within:opacity-100 focus-within:pointer-events-auto`}
    >
      <div
        className={`flex items-center gap-0.5 rounded-full border ${FC.hair} bg-white dark:bg-[#16191f] px-1 py-0.5 shadow-[0_2px_8px_rgba(0,0,0,0.08)]`}
      >
      {EMOJIS_DE_REACAO.map((e) => (
        <button
          key={e}
          type="button"
          disabled={enviando}
          onClick={async () => {
            setEnviando(true);
            try {
              await onReagir(atual === e ? "" : e);
            } finally {
              setEnviando(false);
            }
          }}
          title={atual === e ? "Tirar a reação" : `Reagir com ${e}`}
          aria-pressed={atual === e}
          className={`h-6 w-6 rounded-full text-[14px] leading-none transition-transform hover:scale-125 disabled:opacity-50 ${
            atual === e ? "bg-[#003083]/[0.08] dark:bg-[#5b9bff]/[0.16]" : ""
          }`}
        >
          {e}
        </button>
      ))}
      {onMais && (
        <button
          type="button"
          title="Mais emojis"
          onClick={(ev) => onMais(ev.currentTarget)}
          className={`h-6 w-6 rounded-full inline-flex items-center justify-center ${FC.mut} hover:bg-black/[0.05] dark:hover:bg-white/[0.08]`}
        >
          <Plus className="w-3.5 h-3.5" />
        </button>
      )}
      </div>
    </div>
  );
}

/** As reações já feitas, embaixo do balão: a do contato e a nossa. */
export function ChipsDeReacao({ reacoes, lado }: { reacoes: Reacoes; lado: "esquerda" | "direita" }) {
  const itens = [
    reacoes?.contato?.emoji ? { emoji: reacoes.contato.emoji, quem: "O contato reagiu" } : null,
    reacoes?.nosso?.emoji
      ? {
          emoji: reacoes.nosso.emoji,
          quem: reacoes.nosso.pelo_celular
            ? "Reagido pelo celular do número"
            : `Reagido por ${reacoes.nosso.nome || "alguém da equipe"}`,
        }
      : null,
  ].filter(Boolean) as { emoji: string; quem: string }[];
  if (!itens.length) return null;
  return (
    // `relative z-[1]`: o balão é `relative`, e sem isto ele era pintado POR CIMA da reação (09/12/2026).
    <div className={`relative z-[1] -mt-2 flex gap-1 ${lado === "direita" ? "justify-end pr-2" : "justify-start pl-2"}`}>
      {itens.map((i) => (
        <span
          key={i.quem}
          title={i.quem}
          className={`inline-flex h-5 min-w-5 items-center justify-center rounded-full border ${FC.hair} bg-white dark:bg-[#16191f] px-1 text-[12px] leading-none shadow-[0_1px_2px_rgba(0,0,0,0.06)]`}
        >
          {i.emoji}
        </span>
      ))}
    </div>
  );
}
