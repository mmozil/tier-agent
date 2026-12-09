"""Login pelo Google com e-mail de MEMBRO (09/12/2026).

Antes, o Google criava uma conta trial nova com o e-mail do membro — e dali em diante
o login por senha também caía nela (dono vem antes de membro). Agora membro ativo entra
como membro, e membro desligado/convidado não ganha conta nova.
"""

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response

from routes import auth


class _Resp:
    status_code = 200

    def __init__(self, email):
        self._email = email

    def json(self):
        return {"email": self._email, "email_verified": True, "name": "Marcelo"}


class _Cli:
    def __init__(self, email):
        self._email = email

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, *a, **k):
        return _Resp(self._email)


class _Db:
    def __init__(self):
        self.adicionados = []

    def add(self, obj):
        self.adicionados.append(obj)

    async def commit(self):
        pass

    async def refresh(self, obj):
        obj.id = 999
        obj.is_admin = False


def _rodar(monkeypatch, email, tenant, member):
    monkeypatch.setattr(auth.settings, "google_client_id", "x", raising=False)
    monkeypatch.setattr(auth.httpx, "AsyncClient", lambda **k: _Cli(email))

    async def _ft(db, e):
        return tenant

    async def _fm(db, e):
        assert e == email.lower()
        return member

    monkeypatch.setattr(auth, "_find_tenant", _ft)
    monkeypatch.setattr(auth, "_find_member", _fm)
    db = _Db()
    out = asyncio.run(
        auth.google_login(auth.GoogleLoginIn(access_token="t"), Response(), db=db, tier_session=None)
    )
    return out, db


def _membro(status="active"):
    return SimpleNamespace(id=1, tenant_id=3, email="marcelo@tier.finance", nome="Marcelo", role="admin", status=status)


def test_membro_ativo_entra_como_membro_e_nao_cria_conta(monkeypatch):
    out, db = _rodar(monkeypatch, "Marcelo@tier.finance", None, _membro())
    assert out.member_id == 1 and out.tenant_id == 3 and out.role == "admin"
    assert db.adicionados == []


@pytest.mark.parametrize("status", ["disabled", "invited"])
def test_membro_desligado_ou_convidado_nao_ganha_conta_nova(monkeypatch, status):
    with pytest.raises(HTTPException) as e:
        _rodar(monkeypatch, "marcelo@tier.finance", None, _membro(status))
    assert e.value.status_code == 403


def test_email_desconhecido_continua_criando_conta(monkeypatch):
    out, db = _rodar(monkeypatch, "novo@exemplo.com", None, None)
    assert len(db.adicionados) == 1 and out.tenant_id == 999


def test_dono_continua_entrando_como_dono(monkeypatch):
    dono = SimpleNamespace(id=2, email="dono@x.com", is_admin=False)
    out, db = _rodar(monkeypatch, "dono@x.com", dono, _membro())
    assert out.tenant_id == 2 and out.member_id is None and db.adicionados == []
