"""O que o CRM já sabe da família, dito à IA ANTES de ela perguntar (CCDA, 11/12/2026).

Caso real (conversa 3454): a mãe faltou à visita, quis marcar outro dia e a IA pediu SETE dados
em quatro mensagens. Quatro já estavam no card e, por ser remarcação, nenhum era necessário.
Ordem do dono: antes de perguntar, a IA consulta o CRM; família com visita vai direto ao horário.

Aqui ficam só as regras PURAS. Quem consulta o ERP (`GET /crm-agenda/{slug}/familia`) e monta as
ferramentas é `agenda_tools`; quem põe o bloco no prompt e freia a pergunta repetida é
`tier_engine`.

🚨 Os dados da família NÃO vão para o prompt nem para o log: ficam no servidor e completam o
agendamento na hora de gravar. A IA recebe só os NOMES dos campos, o primeiro nome do aluno e a
série, que é o que ela precisa para falar da pessoa certa.
🚨 O que a família diz na conversa ganha do cadastro. Se ela fala de OUTRO filho, o cadastro deste
não vale.
"""

from __future__ import annotations

import copy
import re
import unicodedata
from typing import Any

TITULO = "# SITUAÇÃO DESTA FAMÍLIA (o sistema acabou de conferir no CRM; vale mais que qualquer roteiro de perguntas acima)"

#: O modelo, sem o dado, às vezes preenche o campo com uma desculpa («já informado»). Casa a frase
#: INTEIRA: «Já temos um filho estudando aí» e «Não tem escola ainda» são respostas de verdade.
_SEM_VALOR = re.compile(
    r"^(?:(?:n/?a|null|none|undefined|pendente|desconhecid[oa]|\{.*\}|\[.*\]|"
    r"n[aã]o (?:(?:foi )?(?:informad[oa]s?|fornecid[oa]s?|dit[oa]s?|especificad[oa]s?|perguntad[oa]s?)|"
    r"informou|inform[oa]|sei|sei informar|consta|temos)|"
    r"j[aá] (?:(?:foi )?(?:informad[oa]s?|fornecid[oa]s?|cadastrad[oa]s?)|informou|temos|consta|est[aá]|no)|"
    r"(?:conforme|no|do|cadastrad[oa]s?)|cadastro)"
    r"(?: (?:(?:conforme|consta|est[aá]|n[oa]|d[oa]|pel[oa]|o) )*"
    r"(?:cadastro|sistema|crm|conversa|fam[ií]lia|respons[aá]vel|cliente|m[aã]e))?"
    r"[\W_]*|[\W_]*)$",
    re.I,
)

#: Rótulo da agenda → como a pergunta aparece no texto da IA.
_PERGUNTA_NO_TEXTO: tuple[tuple[re.Pattern[str], re.Pattern[str]], ...] = (
    (re.compile(r"nascimento"), re.compile(r"nascimento|quando (?:ele|ela) nasceu", re.I)),
    (re.compile(r"onde estuda|escola atual"), re.compile(r"onde (?:\w+ ){0,3}estuda|escola atual|estuda atualmente", re.I)),
    (re.compile(r"como conheceu"), re.compile(r"como (?:\w+ ){0,2}conhec|como (?:\w+ ){0,2}ficou sabendo", re.I)),
    (re.compile(r"por que|porque|motivo"), re.compile(r"por ?qu[eê] (?:\w+ ){0,2}(?:deseja|quer|quis|pretende)|motivo (?:da|de) (?:mudan|troca)", re.I)),
)
_NOME_DO_RESPONSAVEL = re.compile(r"nome completo(?! d(?:[oa]s? (?:alun|seu|sua|crian|filh)|el[ea]\b))", re.I)
_NOME_DO_ALUNO = re.compile(r"nome (?:completo )?d[oa]s? (?:alun|seu filh|sua filh|crian)", re.I)
#: Um dado SÓ só conta como pedido de cadastro quando fala de marcar a visita: «qual a data de
#: nascimento dele?» para conferir a SÉRIE é pergunta legítima.
_PARA_MARCAR = re.compile(
    r"(?:confirm|conclu|finaliz|fech|faz|fa[cç]|segu|prosseg|continu)\w*(?: \w+){0,3} "
    r"(?:agendamento|visita|reserva|remarca)|"
    r"para (?:eu )?(?:agendar|marcar|remarcar)\b",
    re.I,
)
#: A frase PEDE alguma coisa (a confirmação da visita cita dados e não pede nenhum).
_PEDE = re.compile(
    r"\?|\bprecis(?:o|amos|arei|aria|aremos)\b|\binform(?:e|ar)\b|\bme (?:passa|passe|envi|mand|dig|diz|cont)|"
    r"\bpoderia\b|\bpode me\b|\bpor favor\b",
    re.I,
)
#: Frase sobre documento de matrícula ou chegada à escola: cita os mesmos dados e não é o cadastro.
_NAO_E_CADASTRO = re.compile(
    r"document|\btrazer\b|\btraga|\blevar\b|\bleve\b|matr[ií]cul|certid[aã]o|hist[oó]rico|declara[cç]|boletim|"
    r"portaria|recep[cç]",
    re.I,
)
#: A família falou de mais de uma criança: pedir os dados da outra é o certo.
_OUTRO_FILHO = re.compile(
    r"outr[oa]s? (?:\w+ )?(?:filh|crian|alun|menin)|\birm[ãa](?:o|os|s)?\b|irm[ãa]o?zinh|"
    r"\b(?:\d|dois|duas|tr[eê]s|meus|minhas|os|as) (?:\w+ )?(?:filh[oa]s|crian[cç]as)|segund[oa] filh|ca[cç]ula|g[eê]me[oa]|"
    r"\b[oa] mais (?:velh|nov)[oa]|\bsobrinh|\bentead|\bnet[oa]s?\b|"
    r"tamb[eé]m (?:pro|pra|para) (?:meu|minha|[oa]) (?:filh|menin)|filh[oa] (?:\w+ )?tamb[eé]m",
    re.I,
)
#: «minha filha Ana»: o nome dito ao lado do parentesco.
_FILHO_COM_NOME = re.compile(r"(?i:\b(?:minha|meu|d[oa]|pr[oa]) filh[oa]),? (?i:[oa] )?([A-ZÀ-Ú][a-zà-ú]{2,})")


def _limpo(texto: Any) -> str:
    t = unicodedata.normalize("NFKD", str(texto or ""))
    return re.sub(r"\s+", " ", "".join(c for c in t if not unicodedata.combining(c)).lower()).strip()


def sem_valor(valor: Any) -> bool:
    """O campo veio vazio, ou com uma desculpa no lugar do dado."""
    return bool(_SEM_VALOR.match(str(valor or "").strip()))


# ─────────────────────────────────────────────────────────────────────────────
# O cadastro, na língua da ferramenta
# ─────────────────────────────────────────────────────────────────────────────
def conhecidos_do_cadastro(cadastro: dict | None, agendar_schema: dict, extras_map: dict[str, str]) -> dict[str, str]:
    """{parâmetro de agendar_visita: valor} que o CRM já sabe. Só parâmetro que existe no schema."""
    cad = cadastro or {}
    props = ((agendar_schema.get("function") or {}).get("parameters") or {}).get("properties") or {}
    saida: dict[str, str] = {}
    for chave in ("nome", "empresa", "assunto"):
        valor = str(cad.get(chave) or "").strip()
        if not valor or chave not in props:
            continue
        opcoes = props[chave].get("enum")
        if opcoes and valor not in opcoes:
            continue
        saida[chave] = valor
    por_rotulo = {rotulo: param for param, rotulo in extras_map.items()}
    for r in cad.get("respostas") or []:
        param = por_rotulo.get(str((r or {}).get("label") or ""))
        valor = str((r or {}).get("resposta") or "").strip()
        if param and valor and not sem_valor(valor):
            saida[param] = valor
    return saida


def _nomes(valor: Any) -> set[str]:
    return set(_limpo(valor).split()) - {"de", "da", "do", "das", "dos", "e"}


def fala_de_outro_aluno(args: dict, conhecidos: dict[str, str]) -> bool:
    """A família está marcando para OUTRO filho: o nome dito (ou, sem nome, a série) não é o do cadastro.

    🚨 O primeiro nome igual não basta: «Maria Eduarda Souza» e «Maria Clara Souza» são irmãs. Um dos
    nomes tem de estar inteiro dentro do outro; senão a IA pergunta, como sempre."""
    dito, sabido = _nomes(args.get("empresa")), _nomes(conhecidos.get("empresa"))
    if dito and sabido and not sem_valor(args.get("empresa")):
        return not (dito <= sabido or sabido <= dito)
    serie, serie_sabida = args.get("assunto"), conhecidos.get("assunto")
    return bool(serie and serie_sabida and not sem_valor(serie) and serie != serie_sabida)


def _so_um_pedaco(dito: Any, sabido: Any) -> bool:
    """«Pedro» é só um pedaço de «Pedro Lima da Silva»: o nome inteiro é o do cadastro."""
    a, b = set(_limpo(dito).split()), set(_limpo(sabido).split())
    return bool(a) and a < b


def completar_com_cadastro(args: dict, conhecidos: dict[str, str] | None) -> dict:
    """Os argumentos do modelo, com o que falta vindo do cadastro.

    🚨 De QUEM é a visita, o modelo tem de dizer (`quem_e_o_aluno`): com dois filhos, completar o
    nome por conta própria marcaria para a criança errada."""
    saida = dict(args or {})
    if not conhecidos:
        return saida
    outro = fala_de_outro_aluno(saida, conhecidos)
    for chave, valor in conhecidos.items():
        if outro and chave != "nome":
            continue
        vazio = sem_valor(saida.get(chave)) and chave != "empresa"
        if vazio or (chave in ("nome", "empresa") and _so_um_pedaco(saida.get(chave), valor)):
            saida[chave] = valor
    return saida


def quem_e_o_aluno(args: dict, conhecidos: dict[str, str] | None) -> str | None:
    """A recusa do agendamento quando o modelo não disse de quem é a visita — ou None."""
    aluno = (conhecidos or {}).get("empresa")
    if not aluno or not sem_valor((args or {}).get("empresa")):
        return None
    primeiro = aluno.split()[0]
    return (
        f"[NÃO agendado ainda: diga de quem é a visita. Se é para {primeiro}, o aluno do cadastro, chame "
        f"agendar_visita de novo com empresa=«{primeiro}», sem perguntar nada à família. Se ela falou de OUTRO "
        "filho, peça o nome completo dele.]"
    )


def agendar_com_cadastro(agendar_schema: dict, conhecidos: dict[str, str] | None) -> dict:
    """O schema de agendar_visita sem exigir do modelo o que o cadastro já tem."""
    if not conhecidos:
        return agendar_schema
    novo = copy.deepcopy(agendar_schema)
    params = novo["function"]["parameters"]
    params["required"] = [r for r in params.get("required") or [] if r not in conhecidos or r == "empresa"]
    for chave in conhecidos:
        prop = params["properties"].get(chave)
        if prop and chave == "empresa":
            primeiro = conhecidos[chave].split()[0]
            prop["description"] = (
                f"JÁ TEMOS no cadastro: não pergunte. Preencha só «{primeiro}» se a visita é para {primeiro}. Se a "
                "família falou de OUTRO filho, peça e preencha o nome completo desse outro. "
                + str(prop.get("description") or "")
            )
        elif prop:
            prop["description"] = (
                "JÁ TEMOS no cadastro: não pergunte e não preencha. Só preencha se o cliente disser, por conta "
                "própria, um valor diferente. " + str(prop.get("description") or "")
            )
    return novo


# ─────────────────────────────────────────────────────────────────────────────
# O bloco do prompt
# ─────────────────────────────────────────────────────────────────────────────
def _rotulo_curto(param: str, config: dict, extras_map: dict[str, str]) -> str:
    labels = (config or {}).get("labels") or {}
    padrao = {"nome": "nome completo", "empresa": "nome do aluno", "assunto": "série"}
    bruto = str(labels.get(param) or extras_map.get(param) or padrao.get(param) or param)
    curto = re.sub(r"\s*\([^)]*\)", "", bruto).strip(" ?:*.")
    return curto[:1].lower() + curto[1:] if curto else param


def _lista(itens: list[str]) -> str:
    return itens[0] if len(itens) == 1 else f"{', '.join(itens[:-1])} e {itens[-1]}"


def _quando(visita: dict) -> str:
    return f"{visita.get('dia_br') or ''} às {visita.get('hora') or ''}".strip()


_SEM_DADOS = (
    "NÃO peça dado nenhum (nome, série, nascimento, escola, como conheceu, motivo): para remarcar não é preciso."
)
_REMARCAR = (
    "Assim que ela escolher um horário, chame remarcar_visita na mesma hora, com o 'inicio' exato. Nunca use "
    "agendar_visita para ela."
)
#: O CRM guarda uma visita viva por telefone: a do irmão, junto, moveria a deste.
_OUTRO_FILHO_LIGA = (
    "Só se ela disser claramente que quer OUTRA visita, para OUTRO filho: essa não dá para marcar por aqui, oriente "
    "a ligar na secretaria."
)


def _linhas_da_visita(info: dict) -> list[str]:
    """O que a IA precisa saber da visita — vazio quando o agendamento segue como sempre."""
    if not info.get("tem_visita"):
        return []
    visita = info.get("visita") or {}
    quando, passou = _quando(visita), bool(visita.get("passou"))
    motivo = info.get("motivo")
    if info.get("pode_remarcar"):
        if passou:
            return [
                f"Esta família tinha visita marcada para {quando} e não veio. Se ela quiser marcar, remarcar ou "
                "escolher um horário, é REMARCAÇÃO (horarios_para_remarcar e depois remarcar_visita).",
                _SEM_DADOS,
                _REMARCAR,
                "Não puxe o assunto da falta e não cobre: só acolha se ela contar o motivo.",
                _OUTRO_FILHO_LIGA,
            ]
        return [
            f"Esta família JÁ TEM visita marcada para {quando}. Se ela perguntar, confirme esse dia e essa hora.",
            "Não ofereça outra visita e NÃO mande o link de agendamento (ficariam duas visitas). Se ela quiser mudar o dia ou a hora, é REMARCAÇÃO "
            "(horarios_para_remarcar e depois remarcar_visita).",
            _SEM_DADOS,
            _REMARCAR,
            _OUTRO_FILHO_LIGA,
        ]
    if motivo == "segundo_reagendamento":
        situacao = (
            f"Esta família JÁ TEM visita marcada para {quando}, e ela já foi remarcada uma vez. Se perguntar, "
            "confirme esse dia e essa hora."
            if not passou and visita.get("status") == "CONFIRMADO" and visita.get("dia_br")
            else "Esta família já remarcou a visita uma vez."
        )
        return [
            situacao,
            "Se ela quiser mudar ou marcar de novo, NÃO ofereça horários, NÃO mande o link de agendamento e NÃO peça "
            "dado nenhum: envie logo a "
            "mensagem do SEGUNDO reagendamento das suas instruções (ligar na secretaria).",
        ]
    if motivo in ("card_fechado", "sem_card") and visita.get("dia_br") and not passou:
        return [
            f"Esta família JÁ TEM visita marcada para {quando}. Se ela perguntar, confirme esse dia e essa hora.",
            "Você não consegue mudar essa visita por aqui: se ela quiser mudar, NÃO peça dado nenhum e oriente a "
            "ligar na secretaria. Não agende outra e não mande o link de agendamento.",
        ]
    # Telefone de duas famílias, ou visita que passou sem desfecho: segue como sempre.
    return []


def _linhas_do_aviso(info: dict) -> list[str]:
    """A família avisou (agora ou há pouco) e a equipe JÁ recebeu: a IA agradece, não manda ligar.

    `aviso` só vem do ERP com alguém avisado de fato (15/12/2026, ver `agenda_aviso`)."""
    aviso, quando = info.get("aviso"), _quando(info.get("visita") or {})
    if aviso == "atraso":
        return [
            f"Ela avisou que vai se ATRASAR para a visita de hoje ({quando}), e a equipe JÁ FOI AVISADA pelo sistema. "
            "Agradeça numa frase curta e diga que já avisou a equipe. NÃO mande ligar na secretaria. NÃO diga até que "
            "horas ela pode chegar e NÃO garanta que será atendida depois da hora: se ela perguntar, diga que passou "
            "a pergunta para a equipe. Não ofereça outro horário, a não ser que ela peça."
        ]
    if aviso == "nao_vem":
        linhas = [
            f"Ela avisou que não consegue vir, ou que quer mudar, a visita de {quando}, e a equipe JÁ FOI AVISADA pelo "
            "sistema. NÃO mande ligar na secretaria para avisar nem para cancelar. Se ela disser que agora consegue vir, "
            "confirme a visita."
        ]
        if info.get("pode_remarcar"):
            # 15/12/2026 (Augusto): cancelou, a IA tenta reagendar antes de encerrar. 🚨 Ensaio do mesmo dia: com
            # «se só quiser cancelar, não insista» no texto, «quero cancelar a visita» voltou a ser só despedida.
            linhas.append(
                "Mesmo que ela só tenha pedido para CANCELAR, tente REAGENDAR antes de encerrar, ainda nesta resposta (vale "
                "mais que a regra de só dizer que a equipe já sabe): chame horarios_para_remarcar e então, numa mensagem só, "
                "agradeça o aviso, pergunte «Você deseja reagendar uma nova visita?» e ofereça os horários que vieram. É a "
                "mesma visita em outro dia, não uma segunda visita. Se ela já disse o dia que prefere, consulte esse dia."
            )
            linhas.append(
                "Faça essa pergunta UMA vez só na conversa. Se você já perguntou, ou se ela já disse que não quer outro dia, "
                "não insista: diga que a equipe já sabe e que é só chamar aqui quando quiser marcar de novo."
            )
        else:
            linhas.append(
                "Agradeça o aviso. Se ela só quer cancelar, não insista: diga que a equipe já sabe e que é só chamar aqui "
                "quando quiser marcar de novo."
            )
        if info.get("motivo") == "segundo_reagendamento":
            linhas.append("Só se ela quiser marcar OUTRO dia vale a mensagem do segundo reagendamento (ligar na secretaria).")
        return linhas
    return []


def montar_situacao(
    info: dict | None, config: dict, agendar_schema: dict, extras_map: dict[str, str]
) -> dict[str, Any]:
    """`_situacao_sem_aviso` mais o que a família avisou da visita, no fim do bloco.

    `avisou` = «atraso» ou «nao_vem» já entregue à equipe · `ligar_e_o_certo` = o caminho que sobra para
    ela é o telefone (segundo reagendamento, visita sem desfecho): o freio do «ligue» não fala."""
    situacao = _situacao_sem_aviso(info, config, agendar_schema, extras_map)
    linhas = _linhas_do_aviso(info) if isinstance(info, dict) else []
    if linhas:
        situacao["texto"] = "\n".join([situacao["texto"] or TITULO, *(f"- {x}" for x in linhas)])
        situacao["avisou"] = info["aviso"]
        situacao["ligar_e_o_certo"] = info["aviso"] == "nao_vem" and not info.get("pode_remarcar")
    return situacao


def _situacao_sem_aviso(
    info: dict | None, config: dict, agendar_schema: dict, extras_map: dict[str, str]
) -> dict[str, Any]:
    """O que o turno precisa saber da família.

    `texto` = bloco do prompt ("" = nada a dizer) · `sem_dados` = nenhum dado é necessário ·
    `conhecidos` = valores do cadastro (só para o servidor) · `faltam` = rótulos a perguntar ·
    `sem_visita` = o CRM AFIRMOU que não há visita (sem resposta, ou na dúvida, é False) ·
    `aluno` = primeiro nome do cadastro · `visita_marcada` = (dia, hora) da visita por acontecer."""
    vazio: dict[str, Any] = {
        "texto": "", "sem_dados": False, "conhecidos": {}, "faltam": [], "sem_visita": False, "aluno": "",
        "visita_marcada": None,
    }
    if not isinstance(info, dict):
        return vazio
    cadastro = info.get("cadastro") or {}
    visita = info.get("visita") or {}
    vazio["sem_visita"] = info.get("tem_visita") is False
    vazio["aluno"] = str(cadastro.get("empresa") or " ").split(" ")[0]
    if visita.get("dia_br") and visita.get("hora") and visita.get("status") == "CONFIRMADO" and not visita.get("passou"):
        vazio["visita_marcada"] = (str(visita["dia_br"]), str(visita["hora"]))
    linhas = _linhas_da_visita(info)
    if linhas:
        return {**vazio, "texto": "\n".join([TITULO, *(f"- {x}" for x in linhas)]), "sem_dados": True}

    conhecidos = conhecidos_do_cadastro(cadastro, agendar_schema, extras_map)
    if not conhecidos:
        return vazio
    required = ((agendar_schema.get("function") or {}).get("parameters") or {}).get("required") or []
    faltam = [_rotulo_curto(r, config, extras_map) for r in required if r != "inicio" and r not in conhecidos]
    sabidos = []
    for chave in [r for r in required if r in conhecidos]:
        rotulo = _rotulo_curto(chave, config, extras_map)
        if chave == "empresa":
            rotulo += f" ({conhecidos[chave].split()[0]})"
        elif chave == "assunto":
            rotulo += f" ({conhecidos[chave]})"
        sabidos.append(rotulo)
    linhas = [f"Para marcar a visita, JÁ TEMOS no cadastro: {_lista(sabidos)}. NÃO peça nada disso."]
    if faltam:
        linhas.append(
            f"Quando ela escolher o horário, peça SÓ o que falta, numa frase só, sem lista: {_lista(faltam)}. "
            "Use a frase de pedir os dados das suas instruções, com esses itens no lugar da lista."
        )
    else:
        linhas.append(
            "Não falta nada: assim que ela escolher o horário, chame agendar_visita na mesma hora, sem pedir dado "
            "nenhum."
        )
    if "empresa" in conhecidos:
        linhas.append(
            "Se ela disser que a visita é para OUTRO filho, o cadastro não vale: peça os dados desse filho."
        )
    return {
        **vazio,
        "texto": "\n".join([TITULO, *(f"- {x}" for x in linhas)]),
        "conhecidos": conhecidos,
        "faltam": faltam,
    }


# ─────────────────────────────────────────────────────────────────────────────
# O freio: a IA pediu o que já temos
# ─────────────────────────────────────────────────────────────────────────────
def hora_da_visita_citada(texto: str, situacao: dict) -> str:
    """A hora da visita que a família JÁ TEM, se o texto fala do dia dela («15/12» ou «dia 15»).

    É a única hora que a IA pode dizer sem consultar a agenda."""
    dia, hora = situacao.get("visita_marcada") or ("", "")
    if not dia or not re.search(rf"(?<!\d){re.escape(dia)}|\bdia {int(dia[:2])}\b", texto or ""):
        return ""
    return hora


def falou_de_outro_filho(falas: str, situacao: dict) -> bool:
    """A família falou de mais de uma criança, ou do filho com um nome que não é o do cadastro?"""
    falas = falas or ""
    if _OUTRO_FILHO.search(falas):
        return True
    aluno = _limpo(situacao.get("aluno"))
    return any(_limpo(n) != aluno for n in _FILHO_COM_NOME.findall(falas))


def _dados_pedidos(texto: str, situacao: dict, extras_map: dict[str, str]) -> set[str]:
    """Os dados do cadastro que o texto PEDE, dos que já temos (ou de todos, se nenhum é preciso)."""
    todos = bool(situacao.get("sem_dados"))
    conhecidos = situacao.get("conhecidos") or {}
    pedidos: set[str] = set()
    for frase in re.split(r"(?<=[.!?])\s+", texto or ""):
        if not _PEDE.search(frase) or _NAO_E_CADASTRO.search(frase):
            continue
        if (todos or "empresa" in conhecidos) and _NOME_DO_ALUNO.search(frase):
            pedidos.add("empresa")
        if (todos or "nome" in conhecidos) and _NOME_DO_RESPONSAVEL.search(frase):
            pedidos.add("nome")
        for param, rotulo in extras_map.items():
            if not (todos or param in conhecidos):
                continue
            if any(r.search(_limpo(rotulo)) and t.search(frase) for r, t in _PERGUNTA_NO_TEXTO):
                pedidos.add(param)
    return pedidos


def _e_pedido_de_cadastro(texto: str, situacao: dict, extras_map: dict[str, str]) -> bool:
    """UM dado quando a frase é de marcar a visita; DOIS (é lista de cadastro); ou o nome completo do
    responsável, que não se pede para mais nada."""
    pedidos = _dados_pedidos(texto, situacao, extras_map)
    return "nome" in pedidos or len(pedidos) >= 2 or bool(pedidos and _PARA_MARCAR.search(texto))


def pediu_o_que_ja_temos(texto: str, situacao: dict, extras_map: dict[str, str], falas: str = "") -> bool:
    """A resposta pede, para marcar a visita, dado que o cadastro já tem (ou que não é preciso)?

    `falas` = o que a família escreveu: se ela falou de outro filho, pedir os dados dele é o certo."""
    if not texto or not (situacao.get("sem_dados") or situacao.get("conhecidos")):
        return False
    return not falou_de_outro_filho(falas, situacao) and _e_pedido_de_cadastro(texto, situacao, extras_map)


#: A família não viu a resposta freada: «desculpe a confusão» não faria sentido para ela.
_NAO_COMENTE = " A família não viu a sua resposta anterior: não peça desculpas e não comente este aviso."


def mensagem_do_freio(situacao: dict) -> str:
    """O que o motor diz ao modelo quando ele pede o que não devia.

    🚨 Não manda chamar ferramenta: se a família está falando do irmão, remarcar moveria a visita
    errada. Quem decide a ação é o modelo, com a SITUAÇÃO e a ressalva do outro filho à vista."""
    if situacao.get("sem_dados"):
        return (
            "(sistema) Você pediu dados, mas esta família JÁ TEM visita no sistema: não é preciso dado nenhum. Refaça a "
            "resposta sem pedir dados, seguindo a SITUAÇÃO DESTA FAMÍLIA. Se ela estiver falando de OUTRO filho, não "
            "mude a visita que existe: oriente a ligar na secretaria." + _NAO_COMENTE
        )
    aluno = situacao.get("aluno") or "o aluno do cadastro"
    outro = f" Se a visita for para OUTRO filho, que não {aluno}, peça os dados desse outro filho."
    faltam = situacao.get("faltam") or []
    if faltam:
        return (
            f"(sistema) Você pediu dado que JÁ TEMOS no cadastro. Refaça pedindo SÓ isto, numa frase só: "
            f"{_lista(faltam)}.{outro}{_NAO_COMENTE}"
        )
    return (
        "(sistema) Você pediu dado que JÁ TEMOS no cadastro: não falta nada. Refaça a resposta sem pedir dados, "
        f"seguindo a SITUAÇÃO DESTA FAMÍLIA.{outro}{_NAO_COMENTE}"
    )


#: A família resiste a passar os dados (dono, 11/12/2026: não insistir, mandar o link com educação).
_RESISTE = re.compile(
    # «já passei tudo isso», «já te informei»; «já falei com meu marido» não é
    r"\bj[aá] (?:(?:te|lhe|lhes|os|as|havia|tinha) )*(?:passei|passado|informei|informado|falei|falado|disse|dei|"
    r"respondi|respondido|enviei|enviado|preenchi|preenchido|mandei|mandado)\b"
    r"(?:\s*(?:[.,!?]|$)| (?:tudo|isso|ess[ea]s?|todos?|todas?|antes|por telefone|(?:o|os|meus?|minhas?|as) "
    r"(?:\w+ )?(?:dados?|informa|nomes?)|(?:pra|para) (?:voc|vcs?\b)))|"
    r"\bn[aã]o (?:quero|vou|gosto de|gostaria de|posso) (?:ficar )?"
    r"(?:(?:informando|informar|respondendo|responder|preenchendo|preencher)\b|"
    r"(?:passando|passar|dando|dar|falando|falar)\b[^.!?]{0,25}(?:dado|informa|nome|isso|nascimento|cpf|pessoa))|"
    r"\bprefiro n[aã]o (?:informar|passar|dizer|falar|responder|dar)\b|\bburocra|tudo isso ?\?|"
    r"(?:\bprecis\w*|\bpr?a qu[eê]|\bpara qu[eê]|\bpor ?qu[eê]|\btem que)[^.!?]{0,30}"
    r"(?:tudo isso|isso tudo|tant[oa]s? (?:dado|informa|pergunta)|tod[oa]s ess[ea]s)|"
    r"(?:quant|tant|muit)[oa]s? (?:pergunta|informa[cç]|dados?\b)",
    re.I,
)


def insistiu_com_quem_resiste(
    texto: str, fala: str, situacao: dict, extras_map: dict[str, str], history: list[dict] | None
) -> bool:
    """A IA já tinha pedido os dados, a família resistiu e a resposta pede de novo?

    🚨 Só para quem o CRM AFIRMA que não tem visita: o link marca uma visita NOVA, e para quem já tem
    ficariam duas. Sem resposta do CRM, ou telefone de duas famílias, não fala."""
    if not situacao.get("sem_visita") or not _RESISTE.search(fala or ""):
        return False
    ja_pediu = [str(h.get("content") or "") for h in (history or []) if h.get("role") == "assistant"][-6:]
    todos = {"sem_dados": True}
    return _e_pedido_de_cadastro(texto, todos, extras_map) and any(
        _e_pedido_de_cadastro(x, todos, extras_map) for x in ja_pediu
    )


MSG_RESISTENTE = (
    "(sistema) A família está resistindo a passar os dados e você pediu de novo. Se ela JÁ escreveu esses dados "
    "nesta conversa, use-os e siga com o agendamento. Senão, NÃO peça mais nada: com educação e numa frase só, passe o "
    "link de agendamento que está nas suas instruções para ela mesma escolher o melhor horário (letra da FAMÍLIA "
    "RESISTENTE). A família não viu a sua resposta anterior: não comente este aviso."
)


# ─────────────────────────────────────────────────────────────────────────────
# As respostas que iam se perder
# ─────────────────────────────────────────────────────────────────────────────
def guardar_respostas(turno: dict | None, args: dict | None, extras_map: dict[str, str]) -> None:
    """O agendamento foi recusado porque é remarcação: o que a família respondeu fica para a remarcação."""
    if turno is None:
        return
    guardado = turno.setdefault("respostas", {})
    for chave in ("empresa", "assunto", *extras_map):
        valor = str((args or {}).get(chave) or "").strip()
        if not sem_valor(valor):
            guardado[chave] = valor[:300]


def respostas_da_remarcacao(turno: dict | None, args: dict | None, extras_map: dict[str, str]) -> dict[str, Any]:
    """Os campos a mais do POST /remarcar — vazio quando a família não disse nada."""
    dados = dict((turno or {}).get("respostas") or {})
    for chave in ("empresa", "assunto", *extras_map):
        valor = str((args or {}).get(chave) or "").strip()
        if not sem_valor(valor):
            dados[chave] = valor[:300]
    corpo: dict[str, Any] = {}
    extras = [{"label": rotulo, "resposta": dados[p]} for p, rotulo in extras_map.items() if dados.get(p)]
    if extras:
        corpo["respostas_extras"] = extras
    if dados.get("empresa"):
        corpo["aluno"] = dados["empresa"]
    if dados.get("assunto"):
        corpo["assunto"] = dados["assunto"]
    return corpo


# ─────────────────────────────────────────────────────────────────────────────
# O freio: mandou ligar quem já avisou
# ─────────────────────────────────────────────────────────────────────────────
#: Mandar ligar, com o verbo ou com o telefone. «Secretaria» sozinha não é: ela atende, recebe documento.
_MANDA_LIGAR = re.compile(r"(?<!te )(?<!lhe )\b(?:ligue|liguem|ligar)\b|\b4043\W?0461\b", re.I)
#: A família perguntou do telefone, ou de sábado (só por telefone, regra do colégio): ligar é a resposta.
_PEDIU_TELEFONE = re.compile(r"telefone|\blig(?:ar|o|uei|a)\b|n[uú]mero|contato|s[aá]bado|\bquem (?:eu )?fal", re.I)


def mandou_ligar_quem_avisou(texto: str, fala: str, situacao: dict, falas: str = "", ferramentas: str = "") -> bool:
    """A mensagem de AGORA é o aviso, a equipe já recebeu, e a resposta manda ligar mesmo assim?

    O aviso vale até a visita, e nesse meio-tempo ligar pode ser o certo: por isso só na mensagem do aviso,
    e nunca quando a ferramenta do turno mandou ligar (limite de reagendamentos, agenda fora) ou quando a
    conversa é sobre outro filho (a visita dele é por telefone)."""
    from services.agenda_aviso import tipo_do_aviso

    if not situacao.get("avisou") or situacao.get("ligar_e_o_certo"):
        return False
    if tipo_do_aviso(fala) in (None, "vem") or _MANDA_LIGAR.search(ferramentas or "") or "secretaria" in _limpo(ferramentas):
        return False
    if falou_de_outro_filho(falas, situacao):
        return False
    if re.search(r"s[aá]bado", texto or "", re.I) or _PEDIU_TELEFONE.search(fala or ""):
        return False
    return bool(_MANDA_LIGAR.search(texto or ""))


MSG_NAO_MANDE_LIGAR = (
    "(sistema) Você mandou a família ligar, mas a equipe JÁ FOI AVISADA pelo sistema. Refaça a resposta sem telefone e sem "
    "mandar ligar: agradeça o aviso, diga que a equipe já foi avisada e siga a SITUAÇÃO DESTA FAMÍLIA." + _NAO_COMENTE
)
