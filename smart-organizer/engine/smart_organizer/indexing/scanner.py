"""Indexation incrémentale et reprenable d'un dossier autorisé.

Garanties :
- lecture seule : aucun fichier source n'est créé, modifié, déplacé ni supprimé ;
- incrémental : un fichier dont (taille, mtime) n'a pas changé n'est pas relu ;
- reprenable : une analyse interrompue (Ctrl+C, arrêt, plantage) reprend là où elle
  s'était arrêtée, les lots déjà validés ne sont pas retraités ;
- traçable : chaque fichier ignoré ou en erreur est enregistré avec son motif ;
- un fichier disparu est marqué `missing`, jamais effacé de l'index.
"""
from __future__ import annotations

import fnmatch
import json
import os
import sqlite3
import stat
import threading
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable

from ..db.database import log_action
from ..devices.registry import assert_folder_scannable
from .metadata import classify_kind, extension_of, guess_mime, read_media_info, sha256_file

DEFAULT_EXCLUDES = [
    "$RECYCLE.BIN", "System Volume Information", ".Trash*", ".Trashes",
    ".Spotlight-V100", ".fseventsd", ".DocumentRevisions-V100", "__pycache__",
    "Thumbs.db", "desktop.ini", ".DS_Store", "._*",
]

COUNTERS = ("files_seen", "files_new", "files_changed", "files_unchanged",
            "files_missing", "files_skipped", "files_error", "bytes_hashed")


@dataclass
class ScanResult:
    scan_id: int
    folder_id: int
    status: str
    resumed: bool
    files_seen: int = 0
    files_new: int = 0
    files_changed: int = 0
    files_unchanged: int = 0
    files_missing: int = 0
    files_skipped: int = 0
    files_error: int = 0
    bytes_hashed: int = 0
    issues: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


class ScanInterrupted(Exception):
    pass


def _db_files(conn: sqlite3.Connection) -> set[str]:
    """Fichiers de la base elle-même, à ne jamais indexer s'ils sont dans le dossier."""
    out: set[str] = set()
    for row in conn.execute("PRAGMA database_list"):
        if row["file"]:
            base = os.path.realpath(row["file"])
            out.update({base, base + "-wal", base + "-shm", base + "-journal"})
    return out


def _is_excluded(name: str, rel_path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel_path, p) for p in patterns)


def _valid_utf8(s: str) -> bool:
    try:
        s.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


class _Scan:
    def __init__(self, conn, folder, *, verify, batch_size, progress, stop_event, max_files):
        self.conn = conn
        self.folder = folder
        self.root = folder["path"]
        self.verify = verify
        self.batch_size = batch_size
        self.progress = progress
        self.stop_event = stop_event
        self.max_files = max_files
        self.patterns = DEFAULT_EXCLUDES + json.loads(folder["exclude_patterns"] or "[]")
        self.self_files = _db_files(conn)
        self.counts = {k: 0 for k in COUNTERS}
        self.in_batch = 0
        self.processed_this_call = 0

    # -- run lifecycle ---------------------------------------------------------
    def open_run(self) -> tuple[int, bool]:
        row = self.conn.execute(
            "SELECT * FROM scan_runs WHERE folder_id = ? AND status IN ('running','interrupted') "
            "ORDER BY id DESC LIMIT 1", (self.folder["id"],)).fetchone()
        if row is not None:  # reprise (interruption propre ou plantage)
            self.counts = {k: row[k] for k in COUNTERS}
            self.conn.execute("UPDATE scan_runs SET status='running', "
                              "resumed_count = resumed_count + 1 WHERE id = ?", (row["id"],))
            log_action(self.conn, "scan.resume", "scan", row["id"], {"folder_id": self.folder["id"]})
            return row["id"], True
        cur = self.conn.execute("INSERT INTO scan_runs(folder_id, status) VALUES (?, 'running')",
                                (self.folder["id"],))
        log_action(self.conn, "scan.start", "scan", cur.lastrowid, {"folder_id": self.folder["id"]})
        return cur.lastrowid, False

    def save_counters(self, status: str | None = None) -> None:
        sets = ", ".join(f"{k} = ?" for k in COUNTERS)
        params = [self.counts[k] for k in COUNTERS]
        if status:
            sets += ", status = ?"
            params.append(status)
            if status in ("completed", "failed"):
                sets += ", finished_at = strftime('%Y-%m-%dT%H:%M:%fZ','now')"
        self.conn.execute(f"UPDATE scan_runs SET {sets} WHERE id = ?", (*params, self.scan_id))

    def checkpoint(self) -> None:
        self.save_counters()
        self.conn.execute("COMMIT")
        self.conn.execute("BEGIN")
        self.in_batch = 0
        if self.progress:
            self.progress({"scan_id": self.scan_id, **self.counts})

    # -- issues ----------------------------------------------------------------
    def issue(self, rel_path: str, severity: str, reason: str, detail: str | None = None) -> None:
        if not _valid_utf8(rel_path):
            rel_path = rel_path.encode("utf-8", "surrogateescape").decode("utf-8", "replace")
        if self._issue_already_logged(rel_path, reason):
            return  # reprise : déjà compté
        self.conn.execute("INSERT INTO scan_issues(scan_id, rel_path, severity, reason, detail) "
                          "VALUES (?,?,?,?,?)", (self.scan_id, rel_path, severity, reason, detail))
        self.counts["files_skipped" if severity == "skipped" else "files_error"] += 1

    # -- walking ---------------------------------------------------------------
    def walk(self):
        """Parcours itératif, trié, sans suivre les liens symboliques."""
        stack = [""]
        while stack:
            rel_dir = stack.pop()
            abs_dir = os.path.join(self.root, rel_dir) if rel_dir else self.root
            try:
                with os.scandir(abs_dir) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except PermissionError as e:
                yield ("issue", rel_dir or ".", "error", "permission_denied", str(e))
                continue
            except FileNotFoundError as e:
                yield ("issue", rel_dir or ".", "skipped", "vanished", str(e))
                continue
            except OSError as e:
                yield ("issue", rel_dir or ".", "error", "io_error", str(e))
                continue
            subdirs = []
            for entry in entries:
                rel = f"{rel_dir}/{entry.name}" if rel_dir else entry.name
                if _is_excluded(entry.name, rel, self.patterns):
                    yield ("issue", rel, "skipped", "excluded", None)
                    continue
                try:
                    if entry.is_symlink():
                        yield ("issue", rel, "skipped", "symlink", None)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        subdirs.append(rel)
                        continue
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError as e:
                    yield ("issue", rel, "skipped", "vanished", str(e))
                    continue
                except OSError as e:
                    yield ("issue", rel, "error", "stat_failed", str(e))
                    continue
                if not stat.S_ISREG(st.st_mode):
                    yield ("issue", rel, "skipped", "not_regular_file", None)
                    continue
                if os.path.realpath(entry.path) in self.self_files:
                    yield ("issue", rel, "skipped", "smart_organizer_database", None)
                    continue
                yield ("file", rel, entry.path, st)
            stack.extend(reversed(subdirs))  # ordre déterministe

    # -- per file --------------------------------------------------------------
    def process_file(self, rel: str, abs_path: str, st: os.stat_result) -> None:
        if not _valid_utf8(rel):
            self.issue(rel, "skipped", "undecodable_name", "nom de fichier non UTF-8")
            return
        row = self.conn.execute(
            "SELECT id, size_bytes, mtime_ns, sha256, last_seen_scan_id FROM files "
            "WHERE folder_id = ? AND rel_path = ?", (self.folder["id"], rel)).fetchone()
        if row is not None and row["last_seen_scan_id"] == self.scan_id:
            return  # déjà traité avant l'interruption : reprise
        self.counts["files_seen"] += 1
        unchanged = (row is not None and row["sha256"] is not None and not self.verify
                     and row["size_bytes"] == st.st_size and row["mtime_ns"] == st.st_mtime_ns)
        if unchanged:
            self.conn.execute(
                "UPDATE files SET status='present', last_seen_scan_id=?, "
                "last_seen_at=strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id=?",
                (self.scan_id, row["id"]))
            self.counts["files_unchanged"] += 1
            return
        try:
            digest, nbytes = sha256_file(abs_path)
        except FileNotFoundError as e:
            self.counts["files_seen"] -= 1
            self.issue(rel, "skipped", "vanished", str(e))
            return
        except PermissionError as e:
            self.counts["files_seen"] -= 1
            self.issue(rel, "error", "permission_denied", str(e))
            return
        except OSError as e:
            self.counts["files_seen"] -= 1
            self.issue(rel, "error", "read_failed", str(e))
            return
        self.counts["bytes_hashed"] += nbytes
        name = os.path.basename(rel)
        kind = classify_kind(name)
        try:
            media = read_media_info(abs_path, kind)
        except Exception as e:  # image corrompue : on l'indexe quand même, on signale
            from .metadata import MediaInfo
            media = MediaInfo()
            self.conn.execute(
                "INSERT INTO scan_issues(scan_id, rel_path, severity, reason, detail) "
                "VALUES (?,?,?,?,?)", (self.scan_id, rel, "error", "metadata_unreadable", repr(e)))
        values = dict(
            folder_id=self.folder["id"], rel_path=rel, name=name, extension=extension_of(name),
            kind=kind, mime_type=guess_mime(name), size_bytes=st.st_size,
            mtime_ns=st.st_mtime_ns, ctime_ns=getattr(st, "st_birthtime_ns", None) or st.st_ctime_ns,
            sha256=digest, scan_id=self.scan_id, width=media.width, height=media.height,
            taken_at=media.taken_at, camera_model=media.camera_model)
        if row is None:
            self.conn.execute(
                "INSERT INTO files(folder_id, rel_path, name, extension, kind, mime_type, size_bytes,"
                " mtime_ns, ctime_ns, sha256, hashed_at, last_seen_scan_id, width, height, taken_at,"
                " camera_model) VALUES (:folder_id,:rel_path,:name,:extension,:kind,:mime_type,"
                ":size_bytes,:mtime_ns,:ctime_ns,:sha256,strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
                ":scan_id,:width,:height,:taken_at,:camera_model)", values)
            self.counts["files_new"] += 1
        else:
            values["id"] = row["id"]
            self.conn.execute(
                "UPDATE files SET kind=:kind, mime_type=:mime_type, size_bytes=:size_bytes,"
                " mtime_ns=:mtime_ns, ctime_ns=:ctime_ns, sha256=:sha256,"
                " hashed_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'), status='present',"
                " last_seen_scan_id=:scan_id, last_seen_at=strftime('%Y-%m-%dT%H:%M:%fZ','now'),"
                " width=:width, height=:height, taken_at=:taken_at, camera_model=:camera_model,"
                " analysis_version=0 WHERE id=:id", values)
            if row["sha256"] == digest:
                self.counts["files_unchanged"] += 1  # date modifiée, contenu identique
            else:
                self.counts["files_changed"] += 1

    def finish(self) -> None:
        # Un fichier illisible n'est pas un fichier disparu : on protège tout ce qui se
        # trouve sous un chemin en erreur avant de marquer les absents.
        for r in self.conn.execute(
                "SELECT DISTINCT rel_path FROM scan_issues WHERE scan_id = ? AND severity = 'error' "
                "AND reason IN ('permission_denied','io_error','stat_failed','read_failed')",
                (self.scan_id,)).fetchall():
            p = r["rel_path"]
            if p == ".":
                cond, params = "1", ()
            else:
                cond, params = "(rel_path = ? OR substr(rel_path, 1, ?) = ?)", (p, len(p) + 1, p + "/")
            self.conn.execute(
                f"UPDATE files SET last_seen_scan_id = ? WHERE folder_id = ? AND status = 'present' "
                f"AND {cond}", (self.scan_id, self.folder["id"], *params))
        cur = self.conn.execute(
            "UPDATE files SET status='missing' WHERE folder_id = ? AND status = 'present' "
            "AND (last_seen_scan_id IS NULL OR last_seen_scan_id != ?)",
            (self.folder["id"], self.scan_id))
        self.counts["files_missing"] += cur.rowcount

    def should_stop(self) -> bool:
        if self.stop_event is not None and self.stop_event.is_set():
            return True
        return self.max_files is not None and self.processed_this_call >= self.max_files

    def run(self) -> ScanResult:
        conn = self.conn
        conn.execute("BEGIN")
        try:
            self.scan_id, resumed = self.open_run()
            for item in self.walk():
                if self.should_stop():
                    raise ScanInterrupted()
                if item[0] == "issue":
                    _, rel, severity, reason, detail = item
                    self.issue(rel, severity, reason, detail)
                else:
                    _, rel, abs_path, st = item
                    self.process_file(rel, abs_path, st)
                    self.processed_this_call += 1
                self.in_batch += 1
                if self.in_batch >= self.batch_size:
                    self.checkpoint()
            self.finish()
            self.save_counters("completed")
            log_action(conn, "scan.finish", "scan", self.scan_id, dict(self.counts))
            conn.execute("COMMIT")
            status = "completed"
        except (ScanInterrupted, KeyboardInterrupt) as exc:
            # Le lot en cours est validé : il ne sera pas retraité à la reprise.
            self.save_counters("interrupted")
            log_action(conn, "scan.interrupt", "scan", self.scan_id, dict(self.counts))
            conn.execute("COMMIT")
            if isinstance(exc, KeyboardInterrupt):
                raise
            status = "interrupted"
        except BaseException:
            conn.execute("ROLLBACK")
            conn.execute("BEGIN")
            self.conn.execute("UPDATE scan_runs SET status='interrupted' WHERE id=? AND status='running'",
                              (getattr(self, "scan_id", -1),))
            conn.execute("COMMIT")
            raise
        issues = [dict(r) for r in conn.execute(
            "SELECT rel_path, severity, reason, detail FROM scan_issues WHERE scan_id = ? ORDER BY id",
            (self.scan_id,))]
        return ScanResult(scan_id=self.scan_id, folder_id=self.folder["id"], status=status,
                          resumed=resumed, issues=issues, **self.counts)

    def _issue_already_logged(self, rel: str, reason: str) -> bool:
        # En cas de reprise, ne pas compter deux fois le même fichier ignoré.
        return self.conn.execute(
            "SELECT 1 FROM scan_issues WHERE scan_id = ? AND rel_path = ? AND reason = ?",
            (self.scan_id, rel, reason)).fetchone() is not None


def scan_folder(conn: sqlite3.Connection, folder_id: int, *, verify: bool = False,
                batch_size: int = 500, progress: Callable[[dict], None] | None = None,
                stop_event: threading.Event | None = None,
                max_files: int | None = None) -> ScanResult:
    """Analyse (ou reprend l'analyse de) un dossier autorisé.

    verify=True force le recalcul des empreintes même si taille et date sont identiques.
    max_files limite le nombre de fichiers traités dans cet appel (l'analyse reste alors
    `interrupted` et reprendra au prochain appel).
    """
    folder = assert_folder_scannable(conn, folder_id)
    if not Path(folder["path"]).is_dir():
        raise FileNotFoundError(
            f"Dossier inaccessible : {folder['path']} (disque débranché ou réseau indisponible ?)")
    return _Scan(conn, folder, verify=verify, batch_size=batch_size, progress=progress,
                 stop_event=stop_event, max_files=max_files).run()
