"""Accès SQLite : connexion, migrations versionnées, sauvegarde."""
from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any, Iterator

MIGRATIONS_PACKAGE = "smart_organizer.db.migrations"


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Ouvre la base (la crée si besoin) et applique les migrations manquantes."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), isolation_level=None)  # transactions explicites
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")   # lectures concurrentes pendant un scan
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA busy_timeout = 5000")
    migrate(conn)
    return conn


def _migration_files() -> list[tuple[int, str]]:
    out = []
    for entry in resources.files(MIGRATIONS_PACKAGE).iterdir():
        name = entry.name
        if name.endswith(".sql") and name[:4].isdigit():
            out.append((int(name[:4]), entry.read_text(encoding="utf-8")))
    return sorted(out)


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    current = schema_version(conn)
    for version, sql in _migration_files():
        if version <= current:
            continue
        conn.execute("BEGIN")
        try:
            for statement in _split_sql(sql):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        current = version
    return current


def _split_sql(script: str) -> list[str]:
    """Découpe un script en instructions (pas de triggers dans nos migrations)."""
    statements, buf = [], []
    for line in script.splitlines():
        stripped = line.strip()
        if stripped.startswith("--") or not stripped:
            continue
        buf.append(line)
        if stripped.endswith(";") and sqlite3.complete_statement("\n".join(buf)):
            statements.append("\n".join(buf))
            buf = []
    if buf:
        statements.append("\n".join(buf))
    return statements


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


def log_action(conn: sqlite3.Connection, action: str, target_type: str | None = None,
               target_id: int | None = None, details: dict[str, Any] | None = None,
               reversible: bool = False, undo_data: dict[str, Any] | None = None) -> int:
    cur = conn.execute(
        "INSERT INTO action_log(action, target_type, target_id, details, reversible, undo_data) "
        "VALUES (?,?,?,?,?,?)",
        (action, target_type, target_id,
         json.dumps(details, ensure_ascii=False) if details is not None else None,
         int(reversible),
         json.dumps(undo_data, ensure_ascii=False) if undo_data is not None else None),
    )
    return cur.lastrowid


def get_setting(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, "
        "updated_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now')",
        (key, value),
    )


def backup(conn: sqlite3.Connection, dest: str | Path) -> Path:
    """Copie cohérente de la base (API backup de SQLite), sans arrêter l'app."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    target = sqlite3.connect(str(dest))
    try:
        conn.backup(target)
    finally:
        target.close()
    log_action(conn, "db.backup", details={"dest": str(dest)})
    return dest
