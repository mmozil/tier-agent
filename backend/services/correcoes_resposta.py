"""Correções da resposta ANTES de enviar, por regra do agente — pedido do CCDA em 02/12/2026.

O caso que trouxe isto: a persona do agente 26 diz que o link do Ensino Médio NÃO tem valor (o valor do Médio é o
texto de ##VALORES: «não ficam abaixo de R$2.000») — e o modelo, numa conversa (2920, 01/12), mandou o link do Médio
com a frase do Fundamental: «No link que enviei, você encontrará o valor da mensalidade…». Regra na persona é pedido;
isto aqui é garantia, igual ao `fecho_de_ajuda`.

Cada regra (lista JSON em `ta_runtime_param` escopo='agent', key='correcoes_resposta'):

    {"id": "em_sem_valor_no_link",
     "quando_contem": ["valor-1_2_3_serie"],            # vale se a resposta tem UM destes
     "exceto_se_contem": ["valor-8_ano", "8º ano", …],  # …e NENHUM destes (outra série na resposta: não mexe,
                                                         #  porque não dá para saber de qual série é cada frase)
     "tirar_frases_com": ["encontrará o valor", …],     # tira a FRASE que tem um destes (o link dela FICA)
     "acrescentar_se_faltar": {"marca": ["abaixo de R$"], "texto": "Os valores…"}}  # texto do próprio cliente

Comparação sem caixa, sem acento, sem `*`/`_` do negrito e com qualquer espaço igual (a persona do CCDA tem NBSP).

Revisão independente de 02/12 (achados corrigidos aqui):
- a frase tirada levava o LINK junto («Segue o link onde você confere o valor: https://…») — agora as URLs dela
  ficam numa linha própria;
- o texto era acrescentado mesmo sem a IA ter errado (e virava duas perguntas de visita seguidas) — agora só entra
  quando uma frase errada saiu, e sem a pergunta final se a resposta já termina em pergunta;
- emoji ou numeração que sobravam sozinhos depois do corte viravam balão cobrado — saem junto.

Sem o parâmetro = nada muda. Lido a cada resposta; regra malformada é ignorada; nunca levanta. A resposta corrigida é
a que vai para o registro, para o canal, para a memória e para o trace.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata

logger = logging.getLogger(__name__)

PARAM_KEY = "correcoes_resposta"

# fronteira de frase DENTRO da linha: pontuação final seguida de espaço (URL «ccda.com.br/x» não quebra)
_FRASE = re.compile(r"(?<=[.!?…])[ \t ]+")
_URL = re.compile(r"https?://\S+|(?:www\.)\S+")
_LETRA = re.compile(r"[A-Za-zÀ-ÿ0-9]")
_SO_MARCADOR = re.compile(r"^\s*(?:[-•*]|\d+[.)])?\s*$")


def _norm(texto: str | None) -> str:
    """Sem caixa, sem acento, sem o `*`/`_` do negrito e com qualquer espaço como um espaço só."""
    s = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[*_~]", "", s)
    return re.sub(r"\s+", " ", s).strip().lower()


def _lista(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def _tem(texto_norm: str, termos: list[str]) -> bool:
    return any(_norm(t) and _norm(t) in texto_norm for t in termos)


def _tirar_frases(texto: str, termos: list[str]) -> tuple[str, int]:
    """Tira as frases que têm um dos termos, mantendo parágrafos e os LINKS delas. Devolve (texto, quantas saíram)."""
    tirou = 0
    paragrafos = []
    for par in re.split(r"\n\s*\n", texto):
        linhas = []
        for linha in par.split("\n"):
            frases = [f for f in _FRASE.split(linha) if f.strip()]
            ficam: list[str] = []
            mexeu = False
            for f in frases:
                if _tem(_norm(f), termos):
                    tirou += 1
                    mexeu = True
                    ficam.extend(_URL.findall(f))  # o link da frase errada continua indo
                else:
                    ficam.append(f.strip())
            if mexeu:
                # o que sobra sem letra (emoji, «1.», «•») não vira balão sozinho
                ficam = [f for f in ficam if _LETRA.search(f)]
                if not ficam or _SO_MARCADOR.match(" ".join(ficam)):
                    continue
            if ficam:
                linhas.append(" ".join(ficam))
            elif not mexeu and linha.strip():
                linhas.append(linha)
        if linhas:
            paragrafos.append("\n".join(linhas))
    return "\n\n".join(paragrafos), tirou


def _sem_pergunta_final(texto: str) -> str:
    """O texto sem a(s) frase(s) de pergunta do fim — para não ficar com duas perguntas seguidas."""
    frases = [f for f in _FRASE.split(texto.strip()) if f.strip()]
    while len(frases) > 1 and frases[-1].rstrip().rstrip("😉🙂😊🥰").rstrip().endswith("?"):
        frases.pop()
    return " ".join(frases)


def aplicar(texto: str | None, regras: list[dict] | None) -> tuple[str | None, list[str]]:
    """Resposta corrigida + ids das regras que mexeram nela. Pura; nunca deixa a resposta vazia."""
    if not texto or not regras:
        return texto, []
    aplicadas: list[str] = []
    for regra in regras:
        if not isinstance(regra, dict):
            continue
        quando = _lista(regra.get("quando_contem"))
        if not quando:
            continue
        n = _norm(texto)
        if not _tem(n, quando) or _tem(n, _lista(regra.get("exceto_se_contem"))):
            continue
        tirar = _lista(regra.get("tirar_frases_com"))
        novo, tirou = _tirar_frases(texto, tirar) if tirar else (texto, 0)
        extra = regra.get("acrescentar_se_faltar")
        # `sempre: true` (02/12, Augusto: «o vídeo do Médio tem que ir junto com o valor do Médio»): acrescenta o que
        # falta mesmo sem frase errada. Sem ele, só acrescenta quando corrigiu (a IA que não errou não ganha texto).
        sempre = isinstance(extra, dict) and extra.get("sempre") is True
        if not tirou and not sempre:
            continue
        acrescentou = False
        if isinstance(extra, dict):
            marcas = _lista(extra.get("marca"))
            frase = str(extra.get("texto") or "").strip()
            if marcas and frase and not _tem(_norm(novo), marcas):
                acrescentou = True
                pars = [p for p in re.split(r"\n\s*\n", novo.strip()) if p.strip()]
                if pars and pars[-1].rstrip().rstrip("😉🙂😊🥰").rstrip().endswith("?"):
                    # a resposta já termina perguntando: o texto entra ANTES dessa pergunta e sem a dele
                    pars.insert(len(pars) - 1, _sem_pergunta_final(frase))
                else:
                    pars.append(frase)
                novo = "\n\n".join(pars)
        if not novo.strip() or not (tirou or acrescentou):  # nunca manda vazio; sem mudança, sem registro
            continue
        texto = novo
        aplicadas.append(str(regra.get("id") or "sem_id"))
    return texto, aplicadas


async def regras_do_agente(agent_id: int | None) -> list[dict]:
    """As regras do agente, lidas em sessão PRÓPRIA (um erro aqui não aborta a transação do turno).

    Sem parâmetro, ou ilegível = nenhuma (a resposta nunca deixa de sair por isto)."""
    if not agent_id:
        return []
    try:
        from sqlalchemy import text as sa_text

        from core.db import db_context

        async with db_context() as s:
            valor = (
                await s.execute(
                    sa_text(
                        "SELECT value FROM ta_runtime_param WHERE escopo = 'agent' AND escopo_id = :a AND key = :k "
                        "ORDER BY id DESC LIMIT 1"
                    ),
                    {"a": agent_id, "k": PARAM_KEY},
                )
            ).scalar()
        if not valor:
            return []
        regras = json.loads(valor)
        return [r for r in regras if isinstance(r, dict)] if isinstance(regras, list) else []
    except Exception:  # noqa: BLE001
        logger.warning("correcoes_resposta: não li as regras do agente %s", agent_id, exc_info=True)
        return []
