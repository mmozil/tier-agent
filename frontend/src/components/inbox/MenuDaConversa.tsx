import { useEffect, useLayoutEffect, useRef, useState, type ComponentType, type ReactNode } from "react";
import { createPortal } from "react-dom";

import { FC } from "@/components/ds/fc";

/** Uma ação do menu de uma conversa da lista (02/12/2026): marcar lida/não lida, fixar/desafixar. */
export interface AcaoDaConversa {
  chave: string;
  icone: ComponentType<{ className?: string }>;
  rotulo: string;
  fazer: () => void;
  /** 09/12/2026 — ação que muda o que o CONTATO vê sem volta (apagar para todos): em vermelho. */
  perigo?: boolean;
}

/**
 * Menu de uma conversa da lista, como o do WhatsApp: abre pela setinha da linha ou pelo botão direito.
 * Fica preso à tela (nunca sai pela borda) e fecha com clique fora, Esc, rolagem ou janela redimensionada.
 * 09/12/2026 — também é o menu do botão direito no BALÃO; `cabecalho` é a fileira de emojis de reagir.
 */
export function MenuDaConversa({
  x,
  y,
  acoes,
  fechar,
  cabecalho,
}: {
  x: number;
  y: number;
  acoes: AcaoDaConversa[];
  fechar: () => void;
  cabecalho?: ReactNode;
}) {
  const ref = useRef<HTMLDivElement | null>(null);
  const [pos, setPos] = useState({ left: x, top: y });

  // Cabe na tela: abre para a esquerda/para cima quando o clique foi perto da borda.
  // 09/12/2026 — mede de novo quando o menu CRESCE (o «+» abre a grade de emojis): sem isso a
  // grade saía pela borda de baixo quando o clique era no fim da tela.
  useLayoutEffect(() => {
    const el = ref.current;
    if (!el) return;
    const ajustar = () => {
      const { width, height } = el.getBoundingClientRect();
      const margem = 8;
      const left = Math.max(margem, Math.min(x, window.innerWidth - width - margem));
      const top = Math.max(margem, y + height + margem > window.innerHeight ? y - height : y);
      setPos((p) => (p.left === left && p.top === top ? p : { left, top }));
    };
    ajustar();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(ajustar);
    ro.observe(el);
    return () => ro.disconnect();
  }, [x, y]);

  useEffect(() => {
    // ao fechar, o foco volta para onde estava (a linha ou a setinha), não para o topo da página
    const antes = document.activeElement as HTMLElement | null;
    const fora = (e: MouseEvent) => {
      // a própria setinha que abriu o menu fecha no clique dela (senão fecharia aqui e reabriria no clique)
      const alvo = e.target as Element | null;
      if (alvo?.closest?.('[aria-haspopup="menu"][aria-expanded="true"]')) return;
      if (ref.current && !ref.current.contains(e.target as Node)) fechar();
    };
    const tecla = (e: KeyboardEvent) => {
      if (e.key === "Escape") fechar();
    };
    document.addEventListener("mousedown", fora);
    document.addEventListener("keydown", tecla);
    window.addEventListener("resize", fechar);
    // a PESSOA rolando tira a linha de baixo do menu; a rolagem sozinha do painel de mensagens não fecha
    window.addEventListener("wheel", fechar, { capture: true, passive: true });
    window.addEventListener("touchmove", fechar, { capture: true, passive: true });
    ref.current?.querySelector<HTMLButtonElement>("button")?.focus();
    return () => {
      document.removeEventListener("mousedown", fora);
      document.removeEventListener("keydown", tecla);
      window.removeEventListener("resize", fechar);
      window.removeEventListener("wheel", fechar, { capture: true });
      window.removeEventListener("touchmove", fechar, { capture: true });
      const solto = !document.activeElement || document.activeElement === document.body;
      // sem rolar: quem fechou rolando a lista não é puxado de volta para a linha
      if (antes && document.contains(antes) && solto) antes.focus({ preventScroll: true });
    };
  }, [fechar]);

  return createPortal(
    <div
      ref={ref}
      role="menu"
      style={{ left: pos.left, top: pos.top }}
      // setas, Home e End andam pelos itens, como em qualquer menu
      onKeyDown={(e) => {
        const itens = Array.from(ref.current?.querySelectorAll<HTMLButtonElement>('[role="menuitem"]') || []);
        const i = itens.indexOf(document.activeElement as HTMLButtonElement);
        const ir = (j: number) => {
          e.preventDefault();
          itens[(j + itens.length) % itens.length]?.focus();
        };
        if (e.key === "ArrowDown") ir(i + 1);
        else if (e.key === "ArrowUp") ir(i - 1);
        else if (e.key === "Home") ir(0);
        else if (e.key === "End") ir(itens.length - 1);
        else if (e.key === "Tab") fechar();
      }}
      className={`fixed z-50 min-w-[210px] py-1 bg-white dark:bg-[#16191f] border ${FC.hair} rounded-xl shadow-lg`}
    >
      {cabecalho && <div className={`px-2 pt-0.5 pb-1.5 mb-1 border-b ${FC.hair}`}>{cabecalho}</div>}
      {acoes.map((a) => (
        <button
          key={a.chave}
          type="button"
          role="menuitem"
          onClick={() => {
            fechar();
            a.fazer();
          }}
          className={`w-full h-8 px-3 flex items-center gap-2.5 text-left text-[13px] ${a.perigo ? "text-red-600 dark:text-red-400" : FC.ink} ${FC.hover} focus:outline-none focus-visible:bg-black/[0.04] dark:focus-visible:bg-white/[0.04]`}
        >
          <a.icone className="w-4 h-4 opacity-60 shrink-0" />
          {a.rotulo}
        </button>
      ))}
    </div>,
    document.body,
  );
}
