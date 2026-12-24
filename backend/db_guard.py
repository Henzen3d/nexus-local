"""Prontidão do banco persistente (etapas 00.5A/00.5B).

Módulo **somente stdlib**: pode rodar no backend, em scripts operacionais e na
imagem mínima do ensaio Docker sem puxar o pacote ``backend`` nem inicializar
banco por efeito colateral de import.

Contrato:

* ``database_readiness(path)`` devolve um motivo curto ou ``None``.
* ``validate_existing_database(path)`` levanta ``DatabaseNotReadyError``.
* ``enforce_existing_database(path)`` só valida com ``DB_REQUIRE_EXISTING``
  ativo (1/true/yes/on). Desligado por padrão: dev/testes criam bancos novos.

A verificação nunca cria, migra ou grava no arquivo.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Optional
from urllib.parse import quote

SQLITE_HEADER = b"SQLite format 3\x00"
REQUIRED_DB_TABLES = ("users",)
TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
REQUIRE_EXISTING_ENV = "DB_REQUIRE_EXISTING"


class DatabaseNotReadyError(RuntimeError):
    """Banco persistente ausente, vazio ou sem o esquema esperado."""


def env_truthy(name: str = REQUIRE_EXISTING_ENV) -> bool:
    return (os.getenv(name) or "").strip().lower() in TRUE_VALUES


def database_readiness(path: "str | Path | None") -> Optional[str]:
    """Devolve o motivo quando o banco não está pronto; ``None`` quando ok.

    "Vazio" cobre 0 byte, cabeçalho inválido e SQLite válido sem as tabelas
    mínimas. Um banco com esquema aplicado e nenhum dado é aceito.
    """
    if str(path) == ":memory:":
        return None  # banco em memória não é persistente; nada a proteger
    target = Path(path)
    if not target.exists():
        return "arquivo ausente"
    if not target.is_file():
        return "caminho não é um arquivo"
    try:
        size = target.stat().st_size
    except OSError as exc:
        return f"arquivo inacessível ({exc.__class__.__name__})"
    if size < len(SQLITE_HEADER):
        return f"arquivo vazio ({size} bytes)"
    try:
        with target.open("rb") as handle:
            header = handle.read(len(SQLITE_HEADER))
    except OSError as exc:
        return f"arquivo inacessível ({exc.__class__.__name__})"
    if header != SQLITE_HEADER:
        return "arquivo não é um SQLite válido"

    # mode=rw abre sem criar e permite o -shm exigido pelo WAL.
    uri = f"file:{quote(target.resolve().as_posix(), safe='/:')}?mode=rw"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        return f"SQLite ilegível ({exc.__class__.__name__})"
    try:
        for table in REQUIRED_DB_TABLES:
            row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
                (table,),
            ).fetchone()
            if not row:
                return f"esquema incompleto (tabela {table} ausente)"
    except sqlite3.Error as exc:
        return f"SQLite ilegível ({exc.__class__.__name__})"
    finally:
        conn.close()
    return None


def validate_existing_database(path: "str | Path") -> None:
    """Levanta ``DatabaseNotReadyError`` quando o banco não está pronto."""
    reason = database_readiness(path)
    if reason:
        raise DatabaseNotReadyError(
            f"banco persistente não utilizável em {path}: {reason}. "
            f"Restaure o arquivo ou desligue {REQUIRE_EXISTING_ENV}."
        )


def enforce_existing_database(path: "str | Path") -> None:
    """Valida apenas com ``DB_REQUIRE_EXISTING`` ativo; caso contrário, no-op."""
    if not env_truthy():
        return
    validate_existing_database(path)
