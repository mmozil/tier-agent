// Os atalhos da conversa para o CRM (15/12/2026, CCDA — pedido do Augusto): «Abrir card» e «Agendar visita».
//
// O Atendimento mora num iframe do CRM. Quem mostra o card e a agenda é o CRM, por cima da conversa; daqui sai só o
// pedido, por `postMessage`, com os cards desta família. Assim «Voltar para a conversa» é fechar o card: nada aqui
// recarrega, e o que a pessoa estava digitando continua no campo.
//
// 🚨 Liga pelo ENDEREÇO (`?atalhos=1`), que o CRM põe só nas contas que pediram (`crm_atendimento_atalhos_users`), e só
// com a página da Tier em volta: aberto em outra aba, não há quem receba o pedido e os botões nem aparecem.
import { origemDoPai } from "@/lib/modoEmbutido";

export type CardDoContato = {
  id: number;
  titulo: string;
  situacao: string;
  numero: string | null;
  funil: string | null;
  etapa: string | null;
  /** Funil de campanha: a visita não se pendura nele. O CRM antigo não manda o campo. */
  campanha?: boolean;
};

type Acao = "abrir-card" | "agendar-visita";

/** A página de fora, quando ela é o CRM. `ancestorOrigins` (Chrome e Safari) resiste a recarregar o quadro; o Firefox
 *  só tem o `referrer`. */
function crmEmVolta(): string | null {
  if (window.parent === window) return null;
  return origemDoPai(window.location.ancestorOrigins?.[0] ?? "") ?? origemDoPai(document.referrer);
}

export function atalhosLigados(): boolean {
  return new URLSearchParams(window.location.search).get("atalhos") === "1" && crmEmVolta() !== null;
}

/** Os dígitos do telefone da conversa, ou null quando o identificador do canal não é telefone. */
export function telefoneParaOCrm(c: {
  external_id: string;
  connector_kind?: string | null;
  telefone_oculto?: string | null;
}): string | null {
  if (c.connector_kind !== "whatsapp" && c.connector_kind !== "whatsapp_cloud") return null;
  const bruto = c.external_id?.endsWith("@lid") ? c.telefone_oculto : c.external_id?.split("@")[0];
  const digitos = (bruto ?? "").replace(/\D/g, "");
  return digitos.length >= 10 && digitos.length <= 15 ? digitos : null;
}

export function pedirAoCrm(
  acao: Acao,
  dados: { conversa: number; telefone: string | null; nome: string; cards: CardDoContato[] },
): void {
  const alvo = crmEmVolta();
  if (!alvo) return;
  window.parent.postMessage(
    {
      tipo: `tier-agent:${acao}`,
      ...dados,
      // Sem nome, a conversa mostra o próprio número: isso não é nome de ninguém.
      nome: /\p{L}/u.test(dados.nome) ? dados.nome : "",
      cards: dados.cards.map(({ id, titulo, situacao, numero, funil, etapa, campanha }) => ({
        id,
        titulo,
        situacao,
        numero,
        funil,
        etapa,
        campanha: campanha === true,
      })),
    },
    alvo,
  );
}
