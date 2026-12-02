"""Correções da resposta ANTES de enviar, por regra do agente — pedido do CCDA em 02/12/2026.

O caso que trouxe isto: a persona do agente 26 diz que o link do Ensino Médio NÃO tem valor (o valor do Médio é o
texto de ##VALORES: «não ficam abaixo de R$2.000») — e o modelo, numa conversa (2920, 01/12), mandou o link do Médio
com a frase do Fundamental: «No link que enviei, você encontrará o valor da mensalidade…». Regra na persona é pedido;
isto aqui é garantia, igual ao `fecho_de_ajuda`.

Cada regra (lista JSON em `ta_runtime_param` escopo='agent', key='correcoes_resposta'):

    {"id": "em_sem_valor_no_link",
     "quando_contem": ["valor-1_2_3_serie"],            # vale se a resposta tem UM destes (sem caixa)
     "exceto_se_contem": ["valor-8_ano", …],            # …e NENHUM destes (resposta com duas séries: não mexe,
                                                         #  porque não dá para saber de qual série é cada frase)
     "tirar_frases_com": ["encontrará o valor", …],     # tira a FRASE inteira que tem um destes
     "acrescentar_se_faltar": {"marca": "não ficam abaixo de", "texto": "Os valores…"}}  # texto do próprio cliente

Sem o parâmetro = nada muda. Lido a cada resposta; regra malformada é ignorada; nunca levanta. A resposta corrigida é
a que vai para o registro E para o canal (o painel mostra o que a família recebeu, e os callbacks leem esse texto).
"""

from __future__ import annotations

import json
import logging
import re

from sqlalchemy import text as sa_text

logger = logging.getLogger(__name__)

PARAM_KEY = "correcoes_resposta"

# fronteira de frase DENTRO do parágrafo: pontuação final seguida de espaço (URL «ccda.com.br/x» não quebra)
_FRASE = re.compile(r"(?<=[.!?…])[ \t]+")


def _lista(v) -> list[str]:
    if isinstance(v, str):
        v = [v]
    return [str(x).strip() for x in (v or []) if str(x).strip()]


def _min(texto: str) -> str:
    """Sem caixa e com QUALQUER espaço (inclusive o não-separável que a persona do CCDA tem) como um espaço só."""
    return re.sub(r"\s+", " ", texto or "").lower()


def _tem(texto_min: str, termos: list[str]) -> bool:
    return any(_min(t) in texto_min for t in termos)


def _tirar_frases(texto: str, termos: list[str]) -> tuple[str, int]:
    """Tira as frases que têm um dos termos, mantendo os parágrafos. Devolve (texto, quantas saíram)."""
    tirou = 0
    paragrafos = []
    for par in re.split(r"\n\s*\n", texto):
        linhas = []
        for linha in par.split("\n"):
            frases = [f for f in _FRASE.split(linha) if f.strip()]
            ficam = [f for f in frases if not _tem(_min(f), termos)]
            tirou += len(frases) - len(ficam)
            if ficam:
                linhas.append(" ".join(f.strip() for f in ficam))
        if linhas:
            paragrafos.append("\n".join(linhas))
    return "\n\n".join(paragrafos), tirou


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
        minus = _min(texto)
        if not _tem(minus, quando) or _tem(minus, _lista(regra.get("exceto_se_contem"))):
            continue
        novo = texto
        tirar = _lista(regra.get("tirar_frases_com"))
        tirou = 0
        if tirar:
            novo, tirou = _tirar_frases(novo, tirar)
        acrescentou = False
        extra = regra.get("acrescentar_se_faltar")
        if isinstance(extra, dict):
            marca = _min(str(extra.get("marca") or "")).strip()
            frase = str(extra.get("texto") or "").strip()
            if marca and frase and marca not in _min(novo):
                novo = f"{novo.rstrip()}\n\n{frase}" if novo.strip() else frase
                acrescentou = True
        if not novo.strip():  # nunca manda vazio
            continue
        if tirou or acrescentou:
            texto = novo
            aplicadas.append(str(regra.get("id") or "sem_id"))
    return texto, aplicadas


async def regras_do_agente(db, agent_id: int | None) -> list[dict]:
    """As regras do agente. Sem parâmetro, ou ilegível = nenhuma (a resposta nunca deixa de sair por isto)."""
    if not agent_id:
        return []
    try:
        valor = (
            await db.execute(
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
