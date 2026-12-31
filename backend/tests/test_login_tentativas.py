"""Trava de senha errada no `/auth/login` do Agent (31/12/2026), pela rota de verdade. Redis de mentira
com relógio próprio e banco SQLite na memória."""

import os

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://teste:teste@localhost/teste")
os.environ.setdefault("JWT_SECRET", "segredo-so-de-teste-com-mais-de-32-caracteres")
os.environ.setdefault("FERNET_KEY", "chave-so-de-teste-com-mais-de-32-caracteres")

from types import SimpleNamespace  # noqa: E402

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from core.db import get_db  # noqa: E402
from routes import auth as rota  # noqa: E402
from services import login_tentativas as lt  # noqa: E402


class _Redis:
    def __init__(self):
        self.d, self.vence, self.agora = {}, {}, 0.0

    def _vivo(self, k):
        if k in self.d and self.vence.get(k, 1e18) <= self.agora:
            self.d.pop(k), self.vence.pop(k, None)
        return k in self.d

    async def set(self, k, v, ex=None, nx=False):
        if nx and self._vivo(k):
            return None
        self.d[k], self.vence[k] = v, self.agora + ex
        return True

    async def incr(self, k):
        self.d[k] = int(self.d[k]) + 1 if self._vivo(k) else 1
        return self.d[k]

    async def ttl(self, k):
        return int(self.vence[k] - self.agora) if self._vivo(k) else -2

    async def delete(self, *ks):
        for k in ks:
            self.d.pop(k, None)

    async def aclose(self):
        pass


@pytest.fixture
def cena(monkeypatch):
    r = _Redis()

    async def _r():
        return r

    dono = SimpleNamespace(id=1, email="dono@a.com", password_hash=rota.pwd_ctx.hash("certa-123"), is_admin=False)
    membro = SimpleNamespace(
        id=7, tenant_id=1, email="membro@a.com", nome="M", role="atendente", status="active",
        password_hash=rota.pwd_ctx.hash("certa-456"),
    )

    async def _t(db, email):
        return dono if email == dono.email else None

    async def _m(db, email):
        return membro if email == membro.email else None

    monkeypatch.setattr(lt, "_redis", _r)
    monkeypatch.setattr(rota, "_find_tenant", _t)
    monkeypatch.setattr(rota, "_find_member", _m)
    app = FastAPI()
    app.include_router(rota.router)
    app.dependency_overrides[get_db] = lambda: None
    cli = TestClient(app)

    def entrar(email, senha, ip="1.1.1.1"):
        return cli.post("/auth/login", json={"email": email, "password": senha}, headers={"CF-Connecting-IP": ip})

    return SimpleNamespace(r=r, entrar=entrar)


@pytest.mark.parametrize("email,certa", [("dono@a.com", "certa-123"), ("membro@a.com", "certa-456")])
def test_quinta_errada_trava_e_a_senha_certa_espera(cena, email, certa):
    assert [cena.entrar(email, "x").status_code for _ in range(5)] == [401] * 4 + [429]
    r = cena.entrar(email, certa)
    assert r.status_code == 429 and r.headers["Retry-After"] == "60" and "Aguarde 60 segundos" in r.json()["detail"]
    cena.r.agora += 61
    assert cena.entrar(email, certa).status_code == 200


def test_nao_trava_colega_no_mesmo_ip_nem_a_conta_em_outro_ip(cena):
    for _ in range(5):
        cena.entrar("dono@a.com", "x")
    assert cena.entrar("membro@a.com", "certa-456").status_code == 200
    assert cena.entrar("dono@a.com", "certa-123", ip="2.2.2.2").status_code == 200


def test_acerto_zera_os_erros_do_par(cena):
    for _ in range(3):
        for _ in range(4):
            assert cena.entrar("dono@a.com", "x").status_code == 401
        assert cena.entrar("dono@a.com", "certa-123").status_code == 200


def test_trocar_de_ip_nao_da_mais_chutes_a_conta(cena):
    codigos = [cena.entrar("dono@a.com", "x", ip=f"9.9.9.{i}").status_code for i in range(20)]
    assert codigos == [401] * 19 + [429]
    r = cena.entrar("dono@a.com", "certa-123", ip="8.8.8.8")
    assert r.status_code == 429 and "5 minutos" in r.json()["detail"]


def test_uma_senha_em_muitas_contas_trava_o_ip(cena):
    codigos = [cena.entrar(f"p{i}@a.com", "x").status_code for i in range(30)]
    assert codigos == [401] * 29 + [429]
    assert cena.entrar("dono@a.com", "certa-123").status_code == 429


def test_email_sem_conta_responde_igual(cena):
    com = [cena.entrar("dono@a.com", "x", ip="3.3.3.3") for _ in range(5)]
    sem = [cena.entrar("ninguem@a.com", "x", ip="4.4.4.4") for _ in range(5)]
    assert [(r.status_code, r.text) for r in com] == [(r.status_code, r.text) for r in sem]


def test_maiuscula_no_email_nao_escapa_da_conta(cena):
    for e in ("ninguem@a.com", "Ninguem@a.com", "NINGUEM@a.com", "nInguem@a.com"):
        cena.entrar(e, "x")
    assert cena.entrar("ninguEm@a.com", "x").status_code == 429


def test_redis_fora_do_ar_nao_impede_o_login(cena, monkeypatch):
    async def _cai():
        raise ConnectionError("sem redis")

    monkeypatch.setattr(lt, "_redis", _cai)
    assert cena.entrar("dono@a.com", "x").status_code == 401
    assert cena.entrar("dono@a.com", "certa-123").status_code == 200


def test_o_email_nao_fica_legivel_no_redis(cena):
    cena.entrar("dono@a.com", "x")
    assert cena.r.d and not any("dono" in k for k in cena.r.d)
