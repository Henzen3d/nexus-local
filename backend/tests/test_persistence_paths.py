"""Etapa 00.5A: banco configurável por DB_PATH e proteção opt-in de produção.

Todos os bancos aqui são sintéticos e vivem em ``tmp_path``. Nenhum teste abre
``backend/nexuslocal.db`` nem qualquer backup do checkout.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import aiosqlite
import pytest

from backend import database as dbmod

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_DB = REPO_ROOT / "backend" / "nexuslocal.db"

# Ambiente de subprocesso sem herdar a configuração do projeto. A lista contém
# só o necessário para iniciar o Python; DB_* é definido explicitamente.
ENV_ALLOWLIST = (
    "PATH", "PATHEXT", "COMSPEC", "SystemRoot", "SYSTEMDRIVE", "WINDIR",
    "TEMP", "TMP", "USERPROFILE", "HOMEDRIVE", "HOMEPATH", "HOME",
    "PROGRAMDATA", "PROGRAMFILES", "APPDATA", "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS",
)
CONFIG_PREFIXES = ("DB_", "NEXUS_", "JWT_", "CLOUDFLARE_", "VITE_", "PROACTIVE_", "ATTACHMENTS_")


def _minimal_env(**extra: str) -> dict[str, str]:
    env = {key: os.environ[key] for key in ENV_ALLOWLIST if key in os.environ}
    for key in list(env):
        if key.upper().startswith(CONFIG_PREFIXES):
            env.pop(key)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def _backup(source: Path, target: Path) -> None:
    """Cópia consistente no padrão .backup (segura com WAL)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(source))) as src, closing(sqlite3.connect(str(target))) as dst:
        src.backup(dst)
        dst.commit()


def _integrity(path: Path) -> str:
    with closing(sqlite3.connect(str(path))) as conn:
        return conn.execute("PRAGMA integrity_check;").fetchone()[0]


def test_db_path_defaults_to_checkout_and_env_overrides(tmp_path):
    """O padrão continua backend/nexuslocal.db; DB_PATH só muda o alvo."""
    env = _minimal_env()
    default_out = subprocess.check_output(
        [sys.executable, "-c", "from backend.database import DB_PATH; print(DB_PATH)"],
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
    ).strip()
    assert Path(default_out) == REAL_DB

    custom = tmp_path / "fora do checkout" / "nexuslocal.db"
    env["DB_PATH"] = str(custom)
    custom_out = subprocess.check_output(
        [sys.executable, "-c", "from backend.database import DB_PATH; print(DB_PATH)"],
        cwd=str(REPO_ROOT),
        env=env,
        text=True,
    ).strip()
    assert Path(custom_out) == custom


async def test_new_database_still_allowed_when_guard_is_off(monkeypatch, tmp_path):
    """Dev/testes: um caminho novo continua recebendo o esquema."""
    monkeypatch.delenv("DB_REQUIRE_EXISTING", raising=False)
    target = tmp_path / "dev" / "novo.db"
    target.parent.mkdir()
    monkeypatch.setattr(dbmod, "DB_PATH", target)

    dbmod.enforce_existing_database()
    await dbmod.init_db()

    assert target.is_file()
    assert dbmod.database_readiness(target) is None


async def test_guard_blocks_missing_database(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")
    target = tmp_path / "ausente" / "nexuslocal.db"
    monkeypatch.setattr(dbmod, "DB_PATH", target)

    with pytest.raises(dbmod.DatabaseNotReadyError, match="ausente"):
        await dbmod.init_db()

    assert not target.exists(), "o guard não pode criar o banco ausente"


async def test_guard_blocks_empty_and_non_sqlite_files(monkeypatch, tmp_path):
    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")

    empty = tmp_path / "vazio.db"
    empty.write_bytes(b"")
    monkeypatch.setattr(dbmod, "DB_PATH", empty)
    with pytest.raises(dbmod.DatabaseNotReadyError, match="vazio"):
        await dbmod.init_db()

    garbage = tmp_path / "lixo.db"
    garbage.write_bytes(b"nao e um sqlite\n" * 64)
    monkeypatch.setattr(dbmod, "DB_PATH", garbage)
    with pytest.raises(dbmod.DatabaseNotReadyError, match="SQLite"):
        await dbmod.init_db()

    directory = tmp_path / "diretorio.db"
    directory.mkdir()
    monkeypatch.setattr(dbmod, "DB_PATH", directory)
    with pytest.raises(dbmod.DatabaseNotReadyError):
        dbmod.enforce_existing_database()


async def test_guard_blocks_sqlite_without_schema(monkeypatch, tmp_path):
    """SQLite válido porém sem o esquema do app = banco não pronto."""
    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")
    target = tmp_path / "sem-esquema.db"
    conn = sqlite3.connect(str(target))
    try:
        conn.execute("CREATE TABLE outro (id TEXT PRIMARY KEY)")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setattr(dbmod, "DB_PATH", target)
    with pytest.raises(dbmod.DatabaseNotReadyError, match="esquema incompleto"):
        await dbmod.init_db()


async def test_guard_accepts_ready_database(monkeypatch, tmp_path):
    target = tmp_path / "pronto.db"
    monkeypatch.delenv("DB_REQUIRE_EXISTING", raising=False)
    monkeypatch.setattr(dbmod, "DB_PATH", target)
    await dbmod.init_db()

    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")
    await dbmod.init_db()  # não levanta
    assert dbmod.database_readiness(target) is None


def test_guard_is_opt_in(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "nao-existe.db")
    monkeypatch.delenv("DB_REQUIRE_EXISTING", raising=False)
    dbmod.enforce_existing_database()  # sem flag: no-op

    for value in ("1", "true", "YES", " on "):
        monkeypatch.setenv("DB_REQUIRE_EXISTING", value)
        with pytest.raises(dbmod.DatabaseNotReadyError):
            dbmod.enforce_existing_database()

    monkeypatch.setenv("DB_REQUIRE_EXISTING", "0")
    dbmod.enforce_existing_database()


async def test_data_survives_reopen(monkeypatch, tmp_path):
    target = tmp_path / "persistente.db"
    monkeypatch.setattr(dbmod, "DB_PATH", target)
    await dbmod.init_db()

    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO providers (id, name, base_url) VALUES ('sintetico', 'Sintético', 'https://example.invalid/v1')"
        )
        await db.commit()

    # Reabre como um novo processo faria e roda init_db de novo.
    await dbmod.init_db()
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        async with db.execute("SELECT name FROM providers WHERE id='sintetico'") as cur:
            row = await cur.fetchone()
    assert row == ("Sintético",)


async def test_database_uses_wal_mode(monkeypatch, tmp_path):
    monkeypatch.setattr(dbmod, "DB_PATH", tmp_path / "wal.db")
    await dbmod.init_db()

    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        async with db.execute("PRAGMA journal_mode;") as cur:
            mode = (await cur.fetchone())[0]
    assert str(mode).lower() == "wal"

    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO providers (id, name, base_url) VALUES ('wal', 'WAL', 'https://example.invalid/v1')"
        )
        await db.commit()
        assert Path(f"{dbmod.DB_PATH}-wal").exists() or Path(f"{dbmod.DB_PATH}-shm").exists()


async def test_backup_and_restore_are_consistent(monkeypatch, tmp_path):
    source = tmp_path / "origem.db"
    monkeypatch.setattr(dbmod, "DB_PATH", source)
    await dbmod.init_db()
    async with aiosqlite.connect(dbmod.DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO providers (id, name, base_url) VALUES ('antes', 'Antes', 'https://example.invalid/v1')"
        )
        await db.commit()

    backup = tmp_path / "backups" / "origem-20261212.db"
    _backup(source, backup)
    assert _integrity(backup) == "ok"

    # Simula perda do original e restauração a partir da cópia.
    for suffix in ("", "-wal", "-shm"):
        Path(f"{source}{suffix}").unlink(missing_ok=True)
    _backup(backup, source)
    assert _integrity(source) == "ok"

    conn = sqlite3.connect(str(source))
    try:
        assert conn.execute("SELECT name FROM providers WHERE id='antes'").fetchone() == ("Antes",)
    finally:
        conn.close()

    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")
    await dbmod.init_db()
    assert dbmod.database_readiness(source) is None


async def test_paths_with_spaces(monkeypatch, tmp_path):
    root = tmp_path / "nexus dados persistentes"
    target = root / "banco de dados" / "nexuslocal.db"
    target.parent.mkdir(parents=True)
    monkeypatch.delenv("DB_REQUIRE_EXISTING", raising=False)
    monkeypatch.setattr(dbmod, "DB_PATH", target)
    await dbmod.init_db()

    monkeypatch.setenv("DB_REQUIRE_EXISTING", "1")
    await dbmod.init_db()

    backup = root / "cópia de segurança" / "backup com espaço.db"
    _backup(target, backup)
    assert _integrity(backup) == "ok"
    assert dbmod.database_readiness(backup) is None


def test_tests_never_point_to_the_live_database():
    """Salvaguarda: o conftest redireciona DB_PATH para um diretório temporário."""
    configured = Path(os.environ["DB_PATH"])
    assert configured != REAL_DB
    assert "nexuslocal-tests-" in str(configured)
    assert dbmod.DB_PATH != REAL_DB
