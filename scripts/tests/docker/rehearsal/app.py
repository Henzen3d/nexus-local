"""Aplicativo mínimo do ensaio Docker da etapa 00.5B.

Não é o NexusLocal: exercita só o contrato dos dados persistentes no Compose
(bind de diretório, DB_PATH, guarda real de backend/db_guard.py, WAL, -wal e
-shm no host, recriação de container, backup e restauração).

Comandos:
    init           cria o esquema (respeita DB_REQUIRE_EXISTING)
    write N        insere N mensagens sintéticas em WAL
    count          imprime a contagem de mensagens
    hold N         grava 1 mensagem, sinaliza pronto e segura a conexão por N s
    backup         grava .backup em $BACKUPS_DIR/nexuslocal-backup.db
    restore        restaura o .backup sobre $DB_PATH
    verify         imprime journal_mode e integrity_check
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import db_guard

DB_PATH = Path(os.getenv("DB_PATH", "/app/nexusdata/nexuslocal.db"))
BACKUPS_DIR = Path(os.getenv("BACKUPS_DIR", "/app/backups"))
READY_FLAG = Path(os.getenv("READY_FLAG", "/app/storage/ready"))
BACKUP_FILE = BACKUPS_DIR / "nexuslocal-backup.db"

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS users (id TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, content TEXT NOT NULL);
"""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), timeout=10.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def _count() -> int:
    with closing(_connect()) as conn:
        return conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]


def cmd_init() -> None:
    db_guard.enforce_existing_database(DB_PATH)
    with closing(_connect()) as conn:
        conn.executescript(SCHEMA)
        conn.commit()
    print(f"init ok em {DB_PATH}")


def cmd_write(amount: int) -> None:
    db_guard.enforce_existing_database(DB_PATH)
    with closing(_connect()) as conn:
        conn.executemany(
            "INSERT INTO messages (content) VALUES (?)",
            [(f"sintetica-{time.time_ns()}-{i}",) for i in range(amount)],
        )
        conn.commit()
    print(f"count={_count()}")


def cmd_hold(seconds: int) -> None:
    db_guard.enforce_existing_database(DB_PATH)
    with closing(_connect()) as conn:
        conn.execute("INSERT INTO messages (content) VALUES ('sintetica-hold')")
        conn.commit()
        READY_FLAG.parent.mkdir(parents=True, exist_ok=True)
        READY_FLAG.write_text("ready", encoding="utf-8")
        print("ready", flush=True)
        time.sleep(seconds)


def cmd_backup() -> None:
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(DB_PATH))) as source, closing(sqlite3.connect(str(BACKUP_FILE))) as target:
        source.backup(target)
        target.commit()
    print(f"backup em {BACKUP_FILE}")


def cmd_restore() -> None:
    if not BACKUP_FILE.is_file():
        raise FileNotFoundError(f"backup ausente: {BACKUP_FILE}")
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(BACKUP_FILE))) as source, closing(sqlite3.connect(str(DB_PATH))) as target:
        source.backup(target)
        target.commit()
    print(f"restore em {DB_PATH}")


def cmd_count() -> None:
    db_guard.enforce_existing_database(DB_PATH)
    print(f"count={_count()}")


def cmd_verify() -> None:
    db_guard.enforce_existing_database(DB_PATH)
    with closing(_connect()) as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        check = conn.execute("PRAGMA integrity_check;").fetchone()[0]
    print(f"journal_mode={mode} integrity={check}")


def main(argv: list[str]) -> int:
    command = argv[1] if len(argv) > 1 else "count"
    try:
        if command == "init":
            cmd_init()
        elif command == "write":
            cmd_write(int(argv[2]) if len(argv) > 2 else 1)
        elif command == "hold":
            cmd_hold(int(argv[2]) if len(argv) > 2 else 5)
        elif command == "backup":
            cmd_backup()
        elif command == "restore":
            cmd_restore()
        elif command == "count":
            cmd_count()
        elif command == "verify":
            cmd_verify()
        else:
            print(f"comando desconhecido: {command}", file=sys.stderr)
            return 64
    except db_guard.DatabaseNotReadyError as exc:
        print(f"[GUARD] {exc}", file=sys.stderr)
        return 3
    except (FileNotFoundError, sqlite3.Error, ValueError) as exc:
        print(f"[ERRO] {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
