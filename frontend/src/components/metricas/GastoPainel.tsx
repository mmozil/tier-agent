// GastoPainel — o gasto da conta puxado de QUEM COBRA, no jeito da tela «Activity» do OpenRouter
// (21/12/2026, CCDA). Antes a tela Métricas dizia R$ 0: o provedor não tinha preço cadastrado.
//
// IA (OpenRouter, US$) e WhatsApp oficial (Meta, R$) ficam SEPARADOS e sem conversão de câmbio —
// cada um na moeda em que é cobrado. De onde vem cada número: backend/services/gasto.py.
//   · mês / hoje / créditos da IA → a própria chave no OpenRouter (exato)
//   · gasto por dia → custo exato de cada resposta (`usage.cost`); dias antes disso, estimado
//     por tokens × preço público do modelo (marcado com «≈»)
//   · WhatsApp → volume da Meta × tabela publicada (a Meta não devolve o valor para conta de parceiro)
//
// Cores: paleta categórica padrão validada (scripts/validate_palette.js) nos dois fundos do Agent,
// atribuída à ENTIDADE (modelo em ordem alfabética, categoria fixa) — nunca ao ranking.
import { useEffect, useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { MessageSquare, Receipt, Sparkles } from "lucide-react";

import { api } from "@/lib/api";
import { FC, HairCells, Row, SegToggle, EmptyHint, useIsDark } from "@/components/ds/fc";

export interface ContaOpenRouter {
  provider_id: number;
  modelo_padrao?: string;
  rotulo?: string;
  hoje_usd?: number | null;
  semana_usd?: number | null;
  mes_usd?: number | null;
  total_usd?: number | null;
  creditos_usd?: number | null;
  creditos_restantes_usd?: number | null;
  erro?: string;
}
interface IaDia {
  dia: string;
  modelo: string;
  req: number;
  tokens_in: number;
  tokens_out: number;
  custo_usd: number;
  estimado_usd: number;
}
interface IaModelo {
  modelo: string;
  req: number;
  tokens_in: number;
  tokens_out: number;
  custo_usd: number;
  estimado_usd: number;
}
interface WaDia {
  dia: string;
  categoria: string;
  pagas: number;
  gratis: number;
  custo_brl: number;
}
interface WaCategoria {
  categoria: string;
  pagas: number;
  gratis: number;
  custo_brl: number;
  tarifa_brl: number | null;
}
export interface Gasto {
  periodo: { dias: number; desde: string; ate: string };
  ia: {
    por_dia: IaDia[];
    por_modelo: IaModelo[];
    total_periodo_usd: number;
    estimado_usd: number;
    modelos_sem_preco?: string[];
    contas: ContaOpenRouter[];
    erro?: string;
  };
  whatsapp: {
    numeros: { connector_id: number; final: string | null; nome: string | null }[];
    por_dia: WaDia[];
    por_categoria: WaCategoria[];
    total_periodo_brl: number;
    tarifa_fonte: string;
    erro?: string;
  };
}
interface Chamada {
  id: number;
  quando: string | null;
  modelo: string | null;
  tokens_in: number;
  tokens_out: number;
  chamadas: number;
  custo_usd: number | null;
  exato: boolean;
  latency_ms: number;
  conversation_id: number;
  contato: string | null;
}

// Paleta categórica padrão (dataviz), passos claro/escuro. Validada: claro tem WARN de contraste nos
// slots 2–4 → alívio pela legenda com valores e pelas tabelas abaixo do gráfico (table view).
const SLOTS_CLARO = ["#257de0", "#f47230", "#00b894", "#f2a600"];
const SLOTS_ESCURO = ["#338ced", "#e76624", "#00a888", "#d28e05"];
const SUPERFICIE = { claro: "#F9F9F9", escuro: "#0c0e12" };
const CAT_ORDEM = ["MARKETING", "UTILITY", "SERVICE", "AUTHENTICATION"];
const CAT_NOME: Record<string, string> = {
  MARKETING: "Marketing",
  MARKETING_LITE: "Marketing (Lite)",
  UTILITY: "Utilidade",
  SERVICE: "Atendimento",
  AUTHENTICATION: "Autenticação",
};
const OUTROS = "Outros";

export function usd(v: number | null | undefined, casas?: number): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  const c = casas ?? (Math.abs(v) > 0 && Math.abs(v) < 0.01 ? 4 : 2);
  return `US$ ${v.toLocaleString("pt-BR", { minimumFractionDigits: c, maximumFractionDigits: c })}`;
}
export function brl(v: number | null | undefined): string {
  if (v === null || v === undefined || !Number.isFinite(v)) return "—";
  return `R$ ${v.toLocaleString("pt-BR", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}
const n = (v: number) => (v || 0).toLocaleString("pt-BR");
const nomeModelo = (m: string) => m.split("/").pop() || m;

/** Todos os dias da janela (dia sem gasto aparece como barra vazia, não some do eixo). */
function diasDoPeriodo(desde: string, ate: string): string[] {
  const out: string[] = [];
  const d = new Date(`${desde}T12:00:00`);
  const fim = new Date(`${ate}T12:00:00`);
  while (d <= fim && out.length < 400) {
    out.push(d.toISOString().slice(0, 10));
    d.setDate(d.getDate() + 1);
  }
  return out;
}

type Fonte = "ia" | "wa";
type Medida = "gasto" | "tokens" | "req";

export default function GastoPainel({ gasto, days }: { gasto: Gasto | null; days: number }) {
  const dark = useIsDark();
  const slots = dark ? SLOTS_ESCURO : SLOTS_CLARO;
  const [fonte, setFonte] = useState<Fonte>("ia");
  const [medida, setMedida] = useState<Medida>("gasto");
  const [chamadas, setChamadas] = useState<Chamada[]>([]);

  useEffect(() => {
    api
      .get<Chamada[]>("/metrics/chamadas", { params: { limit: 30 } })
      .then((r) => setChamadas(r.data || []))
      .catch(() => setChamadas([]));
  }, [days]);

  // Séries da IA: até 3 modelos (ordem alfabética = cor fixa por modelo) + «Outros».
  const seriesIa = useMemo(() => {
    const modelos = [...new Set((gasto?.ia.por_modelo || []).map((m) => m.modelo))].sort();
    return modelos.length <= 4 ? modelos : [...modelos.slice(0, 3), OUTROS];
  }, [gasto]);
  // Categorias na ordem fixa; as que a Meta criar depois (ex.: MARKETING_LITE) entram no fim, em ordem
  // alfabética, para o gráfico nunca deixar de fora o que a tabela mostra.
  const ordemWa = useMemo(() => {
    const presentes = new Set((gasto?.whatsapp.por_categoria || []).map((c) => c.categoria));
    const extras = [...presentes].filter((c) => !CAT_ORDEM.includes(c)).sort();
    return [...CAT_ORDEM, ...extras];
  }, [gasto]);
  const seriesWa = useMemo(() => {
    const presentes = new Set((gasto?.whatsapp.por_categoria || []).map((c) => c.categoria));
    return ordemWa.filter((c) => presentes.has(c));
  }, [gasto, ordemWa]);

  const corIa = (s: string) => slots[Math.max(0, seriesIa.indexOf(s)) % slots.length];
  const corWa = (s: string) => slots[Math.max(0, ordemWa.indexOf(s)) % slots.length];

  const dados = useMemo(() => {
    if (!gasto) return [];
    const dias = diasDoPeriodo(gasto.periodo.desde, gasto.periodo.ate);
    const base = new Map(dias.map((d) => [d, { dia: d.slice(8, 10) + "/" + d.slice(5, 7), _est: 0 } as Record<string, number | string>]));
    if (fonte === "ia") {
      for (const r of gasto.ia.por_dia) {
        const linha = base.get(r.dia);
        if (!linha) continue;
        const s = seriesIa.includes(r.modelo) ? r.modelo : OUTROS;
        const v = medida === "gasto" ? r.custo_usd : medida === "tokens" ? r.tokens_in + r.tokens_out : r.req;
        linha[s] = ((linha[s] as number) || 0) + v;
        if (medida === "gasto") linha._est = ((linha._est as number) || 0) + r.estimado_usd;
      }
    } else {
      for (const r of gasto.whatsapp.por_dia) {
        const linha = base.get(r.dia);
        if (!linha) continue;
        const v = medida === "gasto" ? r.custo_brl : r.pagas + r.gratis;
        linha[r.categoria] = ((linha[r.categoria] as number) || 0) + v;
      }
    }
    return [...base.values()];
  }, [gasto, fonte, medida, seriesIa]);

  if (!gasto) return null;

  const series = fonte === "ia" ? seriesIa : seriesWa;
  const cor = fonte === "ia" ? corIa : corWa;
  const rotulo = (s: string) => (fonte === "ia" ? (s === OUTROS ? OUTROS : nomeModelo(s)) : CAT_NOME[s] || s);
  const fmt = (v: number) =>
    medida === "gasto" ? (fonte === "ia" ? usd(v) : brl(v)) : n(Math.round(v));
  const totalSerie = (s: string) => dados.reduce((acc, d) => acc + ((d[s] as number) || 0), 0);

  const conta = gasto.ia.contas.find((c) => !c.erro) || gasto.ia.contas[0];
  // ritmo = gasto do mês ÷ dias corridos do mês (UTC, como o OpenRouter conta o mês)
  const hojeUtc = new Date();
  const ritmoDia = conta?.mes_usd ? conta.mes_usd / Math.max(1, hojeUtc.getUTCDate()) : null;
  const diasRestantes =
    conta?.creditos_restantes_usd != null && ritmoDia ? Math.floor(conta.creditos_restantes_usd / ritmoDia) : null;
  const creditoCurto = diasRestantes !== null && diasRestantes < 14;

  const wa = gasto.whatsapp;
  const pagas = wa.por_categoria.reduce((a, c) => a + c.pagas, 0);
  const gratis = wa.por_categoria.reduce((a, c) => a + c.gratis, 0);
  const temEstimado = fonte === "ia" && medida === "gasto" && gasto.ia.estimado_usd > 0;

  const medidas =
    fonte === "ia"
      ? [
          { value: "gasto" as Medida, label: "Gasto" },
          { value: "tokens" as Medida, label: "Tokens" },
          { value: "req" as Medida, label: "Respostas" },
        ]
      : [
          { value: "gasto" as Medida, label: "Gasto" },
          { value: "req" as Medida, label: "Mensagens" },
        ];

  return (
    <>
      {/* Cabeçalho da seção */}
      <Row>
        <div className="flex flex-wrap items-start justify-between gap-4 p-6">
          <div>
            <h3 className={`text-[20px] font-[500] leading-7 fc-crisp tracking-[-0.1px] ${FC.ink}`}>Gasto</h3>
            <p className={`text-[13px] ${FC.sub}`}>
              Puxado de quem cobra — IA pelo OpenRouter (US$), WhatsApp oficial pela Meta (R$). Cada um na sua moeda.
            </p>
          </div>
          <SegToggle
            value={fonte}
            options={[
              { value: "ia" as Fonte, label: "IA · OpenRouter" },
              { value: "wa" as Fonte, label: "WhatsApp · Meta" },
            ]}
            onChange={(v) => {
              setFonte(v);
              setMedida("gasto");
            }}
          />
        </div>
      </Row>

      {/* Números da fonte */}
      <Row>
        {fonte === "ia" ? (
          <HairCells cols={4}>
            <Celula
              rotulo="Este mês"
              valor={usd(conta?.mes_usd)}
              dica={conta?.erro ? conta.erro : "exato · da chave no OpenRouter"}
            />
            <Celula
              rotulo="Hoje · semana"
              valor={`${usd(conta?.hoje_usd)} · ${usd(conta?.semana_usd)}`}
              dica="dia e semana do OpenRouter (UTC)"
              pequeno
            />
            <Celula
              rotulo={`Nos últimos ${gasto.periodo.dias} dias`}
              valor={`${gasto.ia.estimado_usd > 0 ? "≈ " : ""}${usd(gasto.ia.total_periodo_usd)}`}
              dica={
                gasto.ia.estimado_usd > 0
                  ? `respostas da IA · ${usd(gasto.ia.estimado_usd)} estimado por tokens`
                  : "respostas da IA · exato"
              }
            />
            <Celula
              rotulo="Créditos restantes"
              valor={usd(conta?.creditos_restantes_usd)}
              dica={
                conta?.creditos_usd != null
                  ? `de ${usd(conta.creditos_usd, 0)}${diasRestantes !== null ? ` · ~${diasRestantes} dias no ritmo do mês` : ""}`
                  : "sem dado de crédito"
              }
              alerta={creditoCurto}
            />
          </HairCells>
        ) : (
          <HairCells cols={4}>
            <Celula
              rotulo={`Nos últimos ${gasto.periodo.dias} dias`}
              valor={brl(wa.total_periodo_brl)}
              dica={wa.erro ? `Meta: ${wa.erro}` : "volume da Meta × tabela da Meta"}
            />
            <Celula rotulo="Mensagens pagas" valor={n(pagas)} dica="marketing, utilidade, autenticação" />
            <Celula rotulo="Mensagens grátis" valor={n(gratis)} dica="atendimento na franquia e entrada por anúncio" />
            <Celula
              rotulo="Números"
              valor={wa.numeros.length ? wa.numeros.map((x) => `…${x.final || x.connector_id}`).join(" · ") : "—"}
              dica={wa.numeros.length ? wa.numeros.map((x) => x.nome).filter(Boolean).join(" · ") : "nenhum número oficial"}
              pequeno
            />
          </HairCells>
        )}
      </Row>

      {/* Gráfico por dia — barras empilhadas, uma série por modelo / categoria */}
      <Row>
        <div className="p-6">
          <div className="flex flex-wrap items-center justify-between gap-3 mb-4">
            <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5">
              {series.map((s) => (
                <span key={s} className={`inline-flex items-center gap-1.5 text-[12px] ${FC.sub}`}>
                  <span className="w-2.5 h-2.5 rounded-[3px]" style={{ background: cor(s) }} aria-hidden />
                  <span className={FC.ink}>{rotulo(s)}</span>
                  <span className="tabular-nums">{fmt(totalSerie(s))}</span>
                </span>
              ))}
            </div>
            <SegToggle value={medida} options={medidas} onChange={setMedida} compacto />
          </div>
          {series.length ? (
            <div style={{ width: "100%", height: 240 }} role="img" aria-label={`${medida} por dia`}>
              <ResponsiveContainer>
                <BarChart data={dados} margin={{ top: 4, right: 8, left: 0, bottom: 0 }} barCategoryGap="22%">
                  <CartesianGrid stroke={dark ? "#23272e" : "#EDEDED"} vertical={false} />
                  <XAxis dataKey="dia" stroke={dark ? "#6b7280" : "#9AA4B2"} fontSize={11} axisLine={false} tickLine={false} minTickGap={12} />
                  <YAxis
                    stroke={dark ? "#6b7280" : "#9AA4B2"}
                    fontSize={11}
                    axisLine={false}
                    tickLine={false}
                    width={64}
                    tickFormatter={(v: number) =>
                      medida === "gasto" ? (fonte === "ia" ? `$${v < 1 ? v.toFixed(2) : v.toFixed(0)}` : `R$${v.toFixed(0)}`) : v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(0)}k` : String(v)
                    }
                  />
                  <Tooltip
                    cursor={{ fill: dark ? "rgba(255,255,255,0.04)" : "rgba(0,0,0,0.04)" }}
                    content={({ active, payload, label }) => {
                      if (!active || !payload?.length) return null;
                      const linha = payload[0].payload as Record<string, number | string>;
                      const tot = series.reduce((a, s) => a + ((linha[s] as number) || 0), 0);
                      const est = (linha._est as number) || 0;
                      return (
                        <div className="rounded-lg border border-[#EDEDED] dark:border-[#23272e] bg-white dark:bg-[#15181d] px-3 py-2 text-[12px] shadow-[0_4px_16px_-6px_rgba(0,0,0,0.12)]">
                          <div className={`mb-1 ${FC.sub}`}>{label}</div>
                          {series.map((s) =>
                            (linha[s] as number) ? (
                              <div key={s} className="flex items-center gap-2">
                                <span className="w-2 h-2 rounded-[2px]" style={{ background: cor(s) }} aria-hidden />
                                <span className={FC.ink}>{rotulo(s)}</span>
                                <span className={`ml-auto pl-4 tabular-nums ${FC.ink}`}>{fmt(linha[s] as number)}</span>
                              </div>
                            ) : null,
                          )}
                          <div className={`mt-1 pt-1 border-t ${FC.hair} flex justify-between gap-4 tabular-nums ${FC.ink}`}>
                            <span className={FC.sub}>Total</span>
                            <span>{fmt(tot)}</span>
                          </div>
                          {est > 0 && <div className={`mt-0.5 ${FC.sub}`}>≈ {fmt(est)} estimado por tokens</div>}
                        </div>
                      );
                    }}
                  />
                  {series.map((s, i) => (
                    <Bar
                      key={s}
                      dataKey={s}
                      stackId="a"
                      fill={cor(s)}
                      stroke={dark ? SUPERFICIE.escuro : SUPERFICIE.claro}
                      strokeWidth={1}
                      radius={i === series.length - 1 ? [4, 4, 0, 0] : [0, 0, 0, 0]}
                      isAnimationActive={false}
                    />
                  ))}
                </BarChart>
              </ResponsiveContainer>
            </div>
          ) : (
            <EmptyHint
              icon={fonte === "ia" ? Sparkles : MessageSquare}
              text={fonte === "ia" ? "Nenhuma resposta da IA no período." : "Nenhum número oficial com mensagens no período."}
            />
          )}
          <p className={`mt-3 text-[12px] ${FC.sub}`}>
            {fonte === "ia"
              ? temEstimado
                ? "≈ Respostas de antes de 21/12/2026 não guardavam o custo: entram estimadas por tokens × preço público do modelo. Daqui para a frente é o custo exato que o OpenRouter informa em cada resposta. O «Este mês» vem da chave e inclui o que não é resposta de conversa (resumos, testes)."
                : "Custo exato que o OpenRouter informa em cada resposta. O «Este mês» vem da chave e inclui o que não é resposta de conversa (resumos, testes)."
              : `${wa.tarifa_fonte}: marketing R$ 0,3217 · utilidade, autenticação e atendimento R$ 0,0350 por mensagem paga. A Meta classifica o que é pago e o que é grátis; não informa o valor para conta cobrada por parceiro.`}
          </p>
        </div>
      </Row>

      {/* Tabelas — a «table view» do gráfico */}
      <Row>
        <HairCells cols={2}>
          {fonte === "ia" ? (
            <div className="p-6">
              <Titulo icone={Sparkles}>Por modelo</Titulo>
              <Tabela
                cols={["Modelo", "Respostas", "Tokens (entrada / saída)", "Gasto"]}
                linhas={gasto.ia.por_modelo.map((m) => [
                  <span key="m" className="inline-flex items-center gap-1.5 font-mono text-[11px]">
                    <span className="w-2 h-2 rounded-[2px]" style={{ background: corIa(seriesIa.includes(m.modelo) ? m.modelo : OUTROS) }} aria-hidden />
                    {m.modelo}
                  </span>,
                  n(m.req),
                  `${n(m.tokens_in)} / ${n(m.tokens_out)}`,
                  `${m.estimado_usd > 0 ? "≈ " : ""}${usd(m.custo_usd)}`,
                ])}
                vazio="Nenhuma resposta da IA no período."
              />
            </div>
          ) : (
            <div className="p-6">
              <Titulo icone={MessageSquare}>Por categoria</Titulo>
              <Tabela
                cols={["Categoria", "Pagas", "Grátis", "Tarifa", "Gasto"]}
                linhas={wa.por_categoria.map((c) => [
                  <span key="c" className="inline-flex items-center gap-1.5">
                    <span className="w-2 h-2 rounded-[2px]" style={{ background: corWa(c.categoria) }} aria-hidden />
                    {CAT_NOME[c.categoria] || c.categoria}
                  </span>,
                  n(c.pagas),
                  n(c.gratis),
                  c.tarifa_brl != null ? brl(c.tarifa_brl).replace("R$ ", "R$ ") : "—",
                  brl(c.custo_brl),
                ])}
                vazio="Nenhuma mensagem do número oficial no período."
              />
            </div>
          )}
          <div className="p-6">
            <Titulo icone={Receipt}>Últimas respostas da IA</Titulo>
            <Tabela
              cols={["Quando", "Contato", "Tokens", "Tempo", "Custo"]}
              linhas={chamadas.slice(0, 12).map((c) => [
                <span key="q" className={`tabular-nums text-[12px] ${FC.sub}`}>
                  {c.quando ? new Date(c.quando).toLocaleString("pt-BR", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—"}
                </span>,
                <Link key="ct" to={`/admin/conversas?open=${c.conversation_id}`} className={`text-[12px] hover:underline ${FC.ink}`}>
                  {c.contato || `#${c.conversation_id}`}
                </Link>,
                <span key="t" className="tabular-nums text-[12px]" title={`${c.chamadas} chamada(s) ao modelo · ${c.modelo || "?"}`}>
                  {n(c.tokens_in + c.tokens_out)}
                </span>,
                <span key="l" className="tabular-nums text-[12px]">{(c.latency_ms / 1000).toFixed(1)} s</span>,
                <span key="c" className="tabular-nums text-[12px]" title={c.exato ? "custo exato do OpenRouter" : "estimado por tokens × preço"}>
                  {c.custo_usd == null ? "—" : `${c.exato ? "" : "≈ "}${usd(c.custo_usd)}`}
                </span>,
              ])}
              vazio="Nenhuma resposta da IA ainda."
            />
          </div>
        </HairCells>
      </Row>
    </>
  );
}

function Celula({
  rotulo,
  valor,
  dica,
  alerta = false,
  pequeno = false,
}: {
  rotulo: string;
  valor: string;
  dica?: string;
  alerta?: boolean;
  pequeno?: boolean;
}) {
  return (
    <div className="p-6">
      <div className={`text-[11px] font-semibold uppercase tracking-wide mb-2 ${FC.sub}`}>{rotulo}</div>
      <div className={`tabular-nums ${pequeno ? "text-[16px]" : "text-[24px]"} font-medium leading-none tracking-[-0.2px] ${FC.ink}`}>
        {valor}
      </div>
      {dica && (
        <div className={`text-[12px] mt-1.5 ${alerta ? "text-[#b54708] dark:text-[#f5a524] font-medium" : FC.sub}`}>
          {alerta && <span aria-hidden>⚠ </span>}
          {dica}
        </div>
      )}
    </div>
  );
}

function Titulo({ icone: Icone, children }: { icone: React.ComponentType<{ className?: string }>; children: React.ReactNode }) {
  return (
    <h3 className={`flex items-center gap-2 text-[16px] font-[500] leading-6 mb-3 ${FC.ink}`}>
      <Icone className={`w-4 h-4 ${FC.sub}`} />
      {children}
    </h3>
  );
}

function Tabela({ cols, linhas, vazio }: { cols: string[]; linhas: React.ReactNode[][]; vazio: string }) {
  if (!linhas.length) return <div className={`py-6 text-center text-[13px] ${FC.sub}`}>{vazio}</div>;
  return (
    <div className="overflow-x-auto">
      <table className="w-full">
        <thead>
          <tr className={`border-b ${FC.hair}`}>
            {cols.map((c, i) => (
              <th
                key={c}
                className={`pb-2 text-[11px] font-semibold uppercase tracking-wider ${FC.sub} ${i === cols.length - 1 ? "text-right" : "text-left"} ${i === 0 ? "pr-3" : "px-3"}`}
              >
                {c}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {linhas.map((l, ri) => (
            <tr key={ri} className={`border-b ${FC.hair} last:border-b-0 ${FC.hover}`}>
              {l.map((cel, ci) => (
                <td
                  key={ci}
                  className={`py-2 text-[13px] ${FC.ink} ${ci === l.length - 1 ? "text-right" : "text-left"} ${ci === 0 ? "pr-3" : "px-3"}`}
                >
                  {cel}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}
