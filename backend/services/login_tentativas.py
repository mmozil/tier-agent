"""Trava de senha errada no login do Agent — POR PESSOA, nunca a plataforma inteira (31/12/2026).

O `/auth/login` do Agent não tinha limite NENHUM: dava para chutar a senha de dono ou de membro sem
parar. A regra é a MESMA do ERP (`tier-finance/backend/services/login_tentativas.py`, 13/11/2026):

- par IP + e-mail: 5 erros em 1 min → espera 1 min. Um escritório inteiro sai por um IP só; travar
  pelo IP prenderia todos pelo erro de um.
- e-mail, de qualquer IP: 20 erros em 15 min → a conta espera 5 min (quem troca de IP para insistir).
- IP, de qualquer e-mail: 30 erros em 1 min → o IP espera 1 min (uma senha em muitas contas).

🚨 Diferença do ERP: aqui a conta fica no REDIS, não na memória. O Agent roda com 2 workers — na
memória cada um contaria o seu e o atacante teria o dobro de chutes.

Conta igual com e-mail que existe e que não existe: a espera não serve para descobrir quem tem
cadastro. Redis fora do ar → o login segue SEM a trava (com aviso no log): a trava não pode virar o
motivo de ninguém entrar.
"""

from __future__ import annotations

import hashlib
import logging
import math

from core.config import get_settings

logger = logging.getLogger(__name__)

# nome → (erros, janela em s, espera em s)
REGRAS = {
    "par": (5, 60, 60),
    "email": (20, 15 * 60, 5 * 60),
    "ip": (30, 60, 60),
}
FRASES = {
    "par": "Muitas tentativas erradas com este e-mail.",
    "email": "Muitas tentativas erradas nesta conta. Por segurança, ela ficou em espera.",
    "ip": "Muitas tentativas erradas a partir desta conexão.",
}


def ip_do_pedido(request) -> str:
    """IP de quem está do outro lado (Cloudflare → Traefik → uvicorn). O `request.client` é o do
    Traefik para todo mundo: usá-lo faria um balde só para todos os clientes."""
    h = request.headers
    ip = (h.get("cf-connecting-ip") or "").strip() or (h.get("x-forwarded-for") or "").split(",")[0].strip()
    return (ip or (request.client.host if request.client else ""))[:64]


def _alvos(ip: str, email: str) -> dict[str, str]:
    # hash: o e-mail digitado não fica legível no Redis
    e = hashlib.sha256((email or "").strip().lower().encode()).hexdigest()[:32]
    return {"par": f"{ip}|{e}", "email": e, "ip": ip}


def texto_espera(segundos: int) -> str:
    if segundos >= 120:
        return f"{math.ceil(segundos / 60)} minutos"
    return "1 segundo" if segundos == 1 else f"{segundos} segundos"


def mensagem(motivo: str, segundos: int) -> str:
    return f"{FRASES[motivo]} Aguarde {texto_espera(segundos)} e tente de novo."


async def _redis():
    import redis.asyncio as redis_async

    return redis_async.from_url(
        get_settings().redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2
    )


async def _maior_espera(r, alvos: dict[str, str]) -> tuple[str, int] | None:
    maior: tuple[str, int] | None = None
    for nome, alvo in alvos.items():
        ttl = int(await r.ttl(f"ta:login:trava:{nome}:{alvo}") or 0)
        if ttl > 0 and (maior is None or ttl > maior[1]):
            maior = (nome, ttl)
    return maior


async def espera(ip: str, email: str) -> tuple[str, int] | None:
    """(motivo, segundos) se está em espera; senão None. Chamar ANTES de conferir a senha — senão
    quem está travado continua sabendo se acertou."""
    try:
        r = await _redis()
        try:
            return await _maior_espera(r, _alvos(ip, email))
        finally:
            await r.aclose()
    except Exception:  # noqa: BLE001
        logger.warning("login: trava de tentativas indisponível (Redis)", exc_info=True)
        return None


async def registrar_erro(ip: str, email: str) -> tuple[str, int] | None:
    """Conta uma senha errada. Devolve a espera se ESTE erro travou: a pessoa já sai da 5ª tentativa
    sabendo que tem de esperar."""
    try:
        r = await _redis()
        try:
            alvos = _alvos(ip, email)
            for nome, alvo in alvos.items():
                limite, janela, tempo = REGRAS[nome]
                chave = f"ta:login:erros:{nome}:{alvo}"
                # cria com validade e soma: INCR é atômico entre os workers
                await r.set(chave, 0, ex=janela, nx=True)
                if int(await r.incr(chave)) >= limite:
                    await r.set(f"ta:login:trava:{nome}:{alvo}", "1", ex=tempo)
                    await r.delete(chave)
            return await _maior_espera(r, alvos)
        finally:
            await r.aclose()
    except Exception:  # noqa: BLE001
        logger.warning("login: não contei a senha errada (Redis)", exc_info=True)
        return None


async def registrar_acerto(ip: str, email: str) -> None:
    """Entrou: zera os erros DESTE par. As contas por e-mail e por IP ficam — são de ataque."""
    try:
        r = await _redis()
        try:
            await r.delete(f"ta:login:erros:par:{_alvos(ip, email)['par']}")
        finally:
            await r.aclose()
    except Exception:  # noqa: BLE001
        logger.warning("login: não zerei os erros (Redis)", exc_info=True)
