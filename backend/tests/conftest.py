"""Configuração global dos testes.

Regra do projeto (AGENTS.md): NUNCA rodar testes contra o banco real
``backend/nexuslocal.db``. Este conftest é importado pelo pytest antes de
qualquer módulo de teste, então conseguimos apontar ``DB_PATH`` para um
arquivo temporário ANTES de ``backend.database`` ser importado.

Também garante ``JWT_SECRET`` (``backend.auth`` recusa iniciar sem ele).
"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
from pathlib import Path

import aiosqlite.core as _aio_core
import pytest

_TMP_ROOT = Path(tempfile.mkdtemp(prefix="nexuslocal-tests-"))

os.environ.setdefault("JWT_SECRET", "test-only-secret-not-for-production-0123456789")
os.environ["DB_PATH"] = str(_TMP_ROOT / "nexuslocal-test.db")
os.environ.setdefault("ATTACHMENTS_SIGNING_SECRET", "test-only-attachment-signing-secret")

# Importa só depois de definir o ambiente acima.
from backend import database as dbmod  # noqa: E402

assert dbmod.DB_PATH == Path(os.environ["DB_PATH"]), (
    "DB_PATH não foi redirecionado para o diretório temporário — "
    "backend.database foi importado antes do conftest?"
)


def _reap_orphan_aiosqlite_threads(grace_s: float = 0.25) -> None:
    """Termina threads aiosqlite órfãs deixadas por loops já fechados ao fim de um teste.

    Roda apenas no teardown (depois de qualquer asserção dentro do teste),
    evitando que uma conexão órfã de um teste derrube _wait_no_aiosqlite_threads()
    em testes posteriores da mesma sessão pytest.
    """
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        alive = [
            t for t in threading.enumerate()
            if isinstance(t, _aio_core.Connection) and t.is_alive()
        ]
        if not alive:
            return
        time.sleep(0.02)

    for conn in list(threading.enumerate()):
        if isinstance(conn, _aio_core.Connection) and conn.is_alive():
            try:
                conn._stop_running()
            except Exception:
                pass
            conn.join(timeout=1.0)


@pytest.fixture(autouse=True)
def _isolated_db_path(monkeypatch):
    """Garante que cada teste veja o DB_PATH temporário mesmo se outro teste
    tiver trocado ``dbmod.DB_PATH`` e esquecido de restaurar."""
    monkeypatch.setattr(dbmod, "DB_PATH", Path(os.environ["DB_PATH"]), raising=True)
    yield
    _reap_orphan_aiosqlite_threads()


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    shutil.rmtree(_TMP_ROOT, ignore_errors=True)
