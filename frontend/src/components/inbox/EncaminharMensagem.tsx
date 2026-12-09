/**
 * Encaminhar (09/12/2026, menu do clique direito no balão) — escolhe até 5 conversas de WhatsApp e manda o
 * balão (texto e arquivos) para elas, como no celular. No QR o contato vê «Encaminhada»; no oficial sai como
 * mensagem nova e só com a janela de 24 h aberta — o servidor recusa fora dela e diz o motivo, que aparece
 * aqui, na linha da conversa que não foi (as outras seguem).
 */
import { useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Check, Forward, Loader2, Search, X } from "lucide-react";
import { Button, FC, btnPrimary, campoCls, iconBtn } from "@/components/ds/fc";

export type DestinoDeEncaminhar = { id: number; titulo: string; subtitulo: string };
/** `parcial`: uma parte chegou e o resto falhou — o que chegou já está na conversa, e repetir duplicaria. */
export type ResultadoDeEncaminhar = { conversa: number; ok: boolean; nome?: string | null; erro?: string; parcial?: boolean };

export const MAX_DESTINOS = 5;

function normalizar(s: string): string {
  return s.normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
}

export default function EncaminharMensagem({
  trecho,
  recentes,
  buscar,
  onFechar,
  onEnviar,
}: {
  /** O que vai ser encaminhado, em uma linha — a pessoa confere antes de mandar. */
  trecho: string;
  /** Conversas já carregadas na lista (as mais recentes primeiro), sem a de origem. */
  recentes: DestinoDeEncaminhar[];
  /** Busca no servidor (a mesma da lista: sem acento e por telefone) — acha quem não está carregado. */
  buscar: (termo: string) => Promise<DestinoDeEncaminhar[]>;
  onFechar: () => void;
  onEnviar: (ids: number[]) => Promise<ResultadoDeEncaminhar[]>;
}) {
  const [termo, setTermo] = useState("");
  const [achadas, setAchadas] = useState<DestinoDeEncaminhar[] | null>(null);
  const [buscando, setBuscando] = useState(false);
  const [escolhidas, setEscolhidas] = useState<DestinoDeEncaminhar[]>([]);
  const [erros, setErros] = useState<Record<number, { texto: string; parcial: boolean }>>({});
  const [enviando, setEnviando] = useState(false);
  const campo = useRef<HTMLInputElement | null>(null);
  // a lista recarrega a cada 10 s: com a função na dependência, a busca recomeçaria a cada volta
  const buscarRef = useRef(buscar);
  buscarRef.current = buscar;

  useEffect(() => {
    campo.current?.focus();
  }, []);

  useEffect(() => {
    const tecla = (e: KeyboardEvent) => {
      if (e.key === "Escape" && !enviando) onFechar();
    };
    window.addEventListener("keydown", tecla);
    return () => window.removeEventListener("keydown", tecla);
  }, [enviando, onFechar]);

  useEffect(() => {
    const t = termo.trim();
    if (t.length < 2) {
      setAchadas(null);
      setBuscando(false);
      return;
    }
    let vale = true;
    setBuscando(true);
    const id = setTimeout(async () => {
      try {
        const lista = await buscarRef.current(t);
        if (vale) setAchadas(lista);
      } catch {
        if (vale) setAchadas([]);
      } finally {
        if (vale) setBuscando(false);
      }
    }, 350);
    return () => {
      vale = false;
      clearTimeout(id);
    };
  }, [termo]);

  const lista = useMemo(() => {
    const t = normalizar(termo.trim());
    const digitos = termo.replace(/\D/g, "");
    const casa = (c: DestinoDeEncaminhar) =>
      !t ||
      normalizar(`${c.titulo} ${c.subtitulo}`).includes(t) ||
      (digitos.length >= 3 && c.subtitulo.replace(/\D/g, "").includes(digitos));
    const vistos = new Set<number>();
    const saida: DestinoDeEncaminhar[] = [];
    for (const c of [...recentes.filter(casa), ...(achadas || [])]) {
      if (vistos.has(c.id)) continue;
      vistos.add(c.id);
      saida.push(c);
    }
    return saida.slice(0, 60);
  }, [termo, recentes, achadas]);

  const escolhidaIds = new Set(escolhidas.map((c) => c.id));
  const cheio = escolhidas.length >= MAX_DESTINOS;

  function alternar(c: DestinoDeEncaminhar) {
    if (enviando || erros[c.id]?.parcial) return; // já chegou em parte: marcar de novo duplicaria
    if (escolhidaIds.has(c.id)) {
      setEscolhidas((l) => l.filter((x) => x.id !== c.id));
      return;
    }
    if (cheio) return;
    setEscolhidas((l) => [...l, c]);
    setErros((e) => {
      const { [c.id]: _tirado, ...resto } = e;
      return resto;
    });
  }

  async function enviar() {
    if (!escolhidas.length || enviando) return;
    setEnviando(true);
    try {
      const resultados = await onEnviar(escolhidas.map((c) => c.id));
      const falhas = resultados.filter((r) => !r.ok);
      if (!falhas.length) {
        onFechar();
        return;
      }
      // ficam marcadas só as que não foram, com o motivo na linha. As que foram EM PARTE saem da seleção
      // com o aviso: o que chegou já está lá, e um segundo envio repetiria essa parte para o contato.
      const repetir = new Set(falhas.filter((f) => !f.parcial).map((f) => f.conversa));
      setEscolhidas((l) => l.filter((c) => repetir.has(c.id)));
      setErros(
        Object.fromEntries(
          falhas.map((f) => [f.conversa, { texto: f.erro || "Não foi possível enviar agora", parcial: !!f.parcial }]),
        ),
      );
    } catch {
      /* a página já avisou */
    } finally {
      setEnviando(false);
    }
  }

  return createPortal(
    <div
      className="fixed inset-0 z-[80] flex items-center justify-center bg-black/40 backdrop-blur-sm px-4"
      onClick={() => !enviando && onFechar()}
    >
      <div
        role="dialog"
        aria-modal="true"
        aria-label="Encaminhar mensagem"
        className={`w-full max-w-[480px] max-h-[85vh] overflow-hidden rounded-2xl bg-white dark:bg-[#0c0e12] shadow-2xl border ${FC.hair} flex flex-col`}
        onClick={(e) => e.stopPropagation()}
      >
        <div className={`flex items-center justify-between px-4 h-12 border-b ${FC.hair} shrink-0`}>
          <h3 className={`text-[14px] font-medium ${FC.ink} inline-flex items-center gap-2`}>
            <Forward className="w-4 h-4 opacity-70" /> Encaminhar
          </h3>
          <button onClick={() => !enviando && onFechar()} className={iconBtn} aria-label="Fechar">
            <X className="w-4 h-4" />
          </button>
        </div>

        <div className="px-4 pt-3 pb-2 space-y-2.5 shrink-0">
          <p className={`text-[12px] ${FC.sub} line-clamp-2`} title={trecho}>
            {trecho}
          </p>
          <div className="relative">
            <Search className={`absolute left-3 top-1/2 -translate-y-1/2 w-3.5 h-3.5 ${FC.mut}`} />
            <input
              ref={campo}
              value={termo}
              onChange={(e) => setTermo(e.target.value)}
              placeholder="Buscar conversa por nome ou telefone"
              className={`${campoCls} pl-8`}
            />
            {buscando && <Loader2 className={`absolute right-3 top-1/2 -translate-y-1/2 w-3.5 h-3.5 animate-spin ${FC.mut}`} />}
          </div>
          {escolhidas.length > 0 && (
            <div className="flex flex-wrap gap-1.5">
              {escolhidas.map((c) => (
                <span
                  key={c.id}
                  className={`inline-flex items-center gap-1 h-6 pl-2.5 pr-1 rounded-full text-[12px] border ${
                    erros[c.id] ? "border-red-300 text-red-700 dark:border-red-500/40 dark:text-red-300" : `${FC.hair} ${FC.ink}`
                  }`}
                >
                  <span className="max-w-[160px] truncate">{c.titulo}</span>
                  <button
                    type="button"
                    onClick={() => alternar(c)}
                    className="w-4 h-4 inline-flex items-center justify-center rounded-full hover:bg-black/[0.06] dark:hover:bg-white/[0.08]"
                    aria-label={`Tirar ${c.titulo}`}
                  >
                    <X className="w-3 h-3" />
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>

        <div className={`flex-1 min-h-[160px] overflow-y-auto sidebar-scroll border-t ${FC.hair}`}>
          {lista.length === 0 ? (
            <p className={`px-4 py-8 text-center text-[12px] ${FC.sub}`}>
              {buscando ? "Procurando…" : termo.trim() ? "Nenhuma conversa de WhatsApp com esse nome ou número" : "Nenhuma conversa de WhatsApp carregada"}
            </p>
          ) : (
            lista.map((c) => {
              const marcada = escolhidaIds.has(c.id);
              const emParte = !!erros[c.id]?.parcial;
              const travada = (!marcada && cheio) || emParte;
              return (
                <button
                  key={c.id}
                  type="button"
                  onClick={() => alternar(c)}
                  disabled={travada || enviando}
                  title={emParte ? "Parte já chegou ao contato: encaminhar de novo repetiria essa parte" : travada ? `Até ${MAX_DESTINOS} conversas por vez` : undefined}
                  className={`w-full px-4 py-2 flex items-start gap-3 text-left ${FC.hover} disabled:opacity-40 disabled:cursor-not-allowed`}
                >
                  <span
                    className={`mt-0.5 w-4 h-4 shrink-0 rounded-[5px] border inline-flex items-center justify-center ${
                      marcada ? "bg-[#003083] border-[#003083] text-white dark:bg-[#5b9bff] dark:border-[#5b9bff] dark:text-[#0c0e12]" : FC.hair
                    }`}
                  >
                    {marcada && <Check className="w-3 h-3" />}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className={`block text-[13px] truncate ${FC.ink}`}>{c.titulo}</span>
                    {c.subtitulo && <span className={`block text-[11.5px] truncate ${FC.sub}`}>{c.subtitulo}</span>}
                    {erros[c.id] && (
                      <span className="block text-[11.5px] text-red-600 dark:text-red-400">
                        {erros[c.id].parcial ? "Em parte: " : "Não foi: "}
                        {erros[c.id].texto}
                      </span>
                    )}
                  </span>
                </button>
              );
            })
          )}
        </div>

        <div className={`px-4 py-3 border-t ${FC.hair} shrink-0 space-y-2.5`}>
          <p className={`text-[11.5px] ${FC.sub}`}>
            Como ao responder: a IA para de responder nessas conversas, e as que estão sem responsável ficam com você.
          </p>
          <div className="flex items-center justify-between gap-3">
          <span className={`text-[11.5px] ${FC.mut}`}>
            {escolhidas.length}/{MAX_DESTINOS} conversas
          </span>
          <div className="flex items-center gap-2">
            <Button variant="secondary" size="sm" onClick={onFechar} disabled={enviando}>
              Cancelar
            </Button>
            <button onClick={enviar} disabled={!escolhidas.length || enviando} className={btnPrimary}>
              {enviando ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Forward className="w-3.5 h-3.5" />}
              {enviando ? "Encaminhando…" : escolhidas.length > 1 ? `Encaminhar para ${escolhidas.length}` : "Encaminhar"}
            </button>
          </div>
          </div>
        </div>
      </div>
    </div>,
    document.body,
  );
}
