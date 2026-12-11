"""Requêtes de lecture sur l'index (utilisées par la CLI et, plus tard, par l'interface)."""
from __future__ import annotations

import sqlite3


def overview(conn: sqlite3.Connection) -> dict:
    by_kind = {r["kind"]: {"count": r["n"], "bytes": r["b"]} for r in conn.execute(
        "SELECT kind, COUNT(*) n, COALESCE(SUM(size_bytes),0) b FROM files "
        "WHERE status='present' GROUP BY kind ORDER BY kind")}
    totals = conn.execute(
        "SELECT COUNT(*) n, COALESCE(SUM(size_bytes),0) b, "
        "SUM(status='missing') missing FROM files").fetchone()
    dup = exact_duplicate_summary(conn)
    last = conn.execute("SELECT * FROM scan_runs ORDER BY id DESC LIMIT 1").fetchone()
    return {
        "files_present": totals["n"] - (totals["missing"] or 0),
        "files_missing": totals["missing"] or 0,
        "bytes_present": sum(v["bytes"] for v in by_kind.values()),
        "by_kind": by_kind,
        "exact_duplicate_groups": dup["groups"],
        "exact_duplicate_redundant_bytes": dup["redundant_bytes"],
        "last_scan": dict(last) if last else None,
    }


def exact_duplicates(conn: sqlite3.Connection, min_size: int = 1) -> list[dict]:
    """Groupes de fichiers au contenu strictement identique (même SHA-256)."""
    groups = []
    rows = conn.execute(
        "SELECT sha256, size_bytes, COUNT(*) n FROM files WHERE status='present' "
        "AND sha256 IS NOT NULL AND size_bytes >= ? GROUP BY sha256 HAVING n > 1 "
        "ORDER BY size_bytes * (n - 1) DESC", (min_size,)).fetchall()
    for r in rows:
        members = [dict(m) for m in conn.execute(
            "SELECT f.id, fo.path AS root, f.rel_path, f.size_bytes, f.mtime_ns, d.name AS device "
            "FROM files f JOIN folders fo ON fo.id = f.folder_id JOIN devices d ON d.id = fo.device_id "
            "WHERE f.sha256 = ? AND f.status='present' ORDER BY f.mtime_ns, f.rel_path", (r["sha256"],))]
        groups.append({"sha256": r["sha256"], "size_bytes": r["size_bytes"], "count": r["n"],
                       "redundant_bytes": r["size_bytes"] * (r["n"] - 1), "files": members})
    return groups


def exact_duplicate_summary(conn: sqlite3.Connection) -> dict:
    r = conn.execute(
        "SELECT COUNT(*) g, COALESCE(SUM(size_bytes * (n - 1)),0) b FROM ("
        " SELECT size_bytes, COUNT(*) n FROM files WHERE status='present' AND sha256 IS NOT NULL"
        " AND size_bytes > 0 GROUP BY sha256 HAVING n > 1)").fetchone()
    return {"groups": r["g"], "redundant_bytes": r["b"]}


def scan_issues(conn: sqlite3.Connection, scan_id: int | None = None,
                severity: str | None = None) -> list[dict]:
    if scan_id is None:
        row = conn.execute("SELECT MAX(id) FROM scan_runs").fetchone()
        scan_id = row[0]
    q = "SELECT scan_id, rel_path, severity, reason, detail, created_at FROM scan_issues WHERE scan_id = ?"
    params: list = [scan_id]
    if severity:
        q += " AND severity = ?"
        params.append(severity)
    return [dict(r) for r in conn.execute(q + " ORDER BY id", params)]


def find_files(conn: sqlite3.Connection, *, name: str | None = None, kind: str | None = None,
               min_size: int | None = None, year: int | None = None,
               include_missing: bool = False, limit: int = 100) -> list[dict]:
    q = ("SELECT f.id, fo.path AS root, f.rel_path, f.kind, f.size_bytes, f.taken_at, f.status, "
         "f.sha256 FROM files f JOIN folders fo ON fo.id = f.folder_id WHERE 1=1")
    params: list = []
    if not include_missing:
        q += " AND f.status = 'present'"
    if name:
        q += " AND f.name LIKE ? ESCAPE '\\'"
        params.append("%" + name.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
    if kind:
        q += " AND f.kind = ?"
        params.append(kind)
    if min_size is not None:
        q += " AND f.size_bytes >= ?"
        params.append(min_size)
    if year is not None:
        q += (" AND COALESCE(substr(f.taken_at,1,4), strftime('%Y', f.mtime_ns / 1000000000, "
              "'unixepoch')) = ?")
        params.append(str(year))
    q += " ORDER BY f.size_bytes DESC LIMIT ?"
    params.append(limit)
    return [dict(r) for r in conn.execute(q, params)]


def history(conn: sqlite3.Connection, limit: int = 50) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT id, at, action, target_type, target_id, details FROM action_log "
        "ORDER BY id DESC LIMIT ?", (limit,))]
