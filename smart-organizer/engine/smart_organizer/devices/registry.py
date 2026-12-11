"""Gestion des appareils et des dossiers autorisés.

Règle : l'ordinateur professionnel (kind='work_computer') est refusé tant que
le réglage `allow_work_computer` n'a pas été activé explicitement (désactivé par défaut).
"""
from __future__ import annotations

import json
import shutil
import sqlite3
import uuid
from dataclasses import dataclass
from pathlib import Path

from ..db.database import get_setting, log_action, set_setting, transaction

DEVICE_KINDS = ("personal_computer", "work_computer", "external_drive",
                "android_phone", "network_share", "other")


class PermissionDenied(Exception):
    """Opération refusée par la politique d'autorisations."""


@dataclass
class StorageInfo:
    total: int
    used: int
    free: int


def work_computer_allowed(conn: sqlite3.Connection) -> bool:
    return get_setting(conn, "allow_work_computer", "0") == "1"


def set_work_computer_allowed(conn: sqlite3.Connection, allowed: bool) -> None:
    with transaction(conn):
        set_setting(conn, "allow_work_computer", "1" if allowed else "0")
        if not allowed:
            # Révoque immédiatement tout appareil professionnel existant.
            conn.execute("UPDATE devices SET enabled = 0 WHERE kind = 'work_computer'")
        log_action(conn, "settings.allow_work_computer", details={"allowed": allowed})


def add_device(conn: sqlite3.Connection, name: str, kind: str, *,
               is_source: bool = True, is_compute: bool = False) -> int:
    if kind not in DEVICE_KINDS:
        raise ValueError(f"type d'appareil inconnu : {kind}")
    if kind == "work_computer" and not work_computer_allowed(conn):
        raise PermissionDenied(
            "L'ordinateur professionnel est désactivé par défaut. Activez-le "
            "explicitement (réglage allow_work_computer) uniquement si les règles "
            "informatiques de votre entreprise l'autorisent.")
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO devices(uid, name, kind, is_source, is_compute) VALUES (?,?,?,?,?)",
            (str(uuid.uuid4()), name, kind, int(is_source), int(is_compute)))
        device_id = cur.lastrowid
        log_action(conn, "device.add", "device", device_id, {"name": name, "kind": kind})
    return device_id


def set_device_enabled(conn: sqlite3.Connection, device_id: int, enabled: bool) -> None:
    row = conn.execute("SELECT kind FROM devices WHERE id = ?", (device_id,)).fetchone()
    if row is None:
        raise KeyError(device_id)
    if enabled and row["kind"] == "work_computer" and not work_computer_allowed(conn):
        raise PermissionDenied("Ordinateur professionnel non autorisé.")
    with transaction(conn):
        conn.execute("UPDATE devices SET enabled = ?, revoked_at = NULL WHERE id = ?",
                     (int(enabled), device_id))
        log_action(conn, "device.enable" if enabled else "device.disable", "device", device_id)


def revoke_device(conn: sqlite3.Connection, device_id: int) -> None:
    """Révoque l'appareil et tous ses dossiers. L'index reste consultable, rien n'est supprimé."""
    with transaction(conn):
        conn.execute("UPDATE devices SET enabled = 0, "
                     "revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE id = ?", (device_id,))
        conn.execute("UPDATE folders SET enabled = 0, "
                     "revoked_at = strftime('%Y-%m-%dT%H:%M:%fZ','now') WHERE device_id = ?",
                     (device_id,))
        log_action(conn, "device.revoke", "device", device_id)


def add_folder(conn: sqlite3.Connection, device_id: int, path: str | Path, *,
               label: str | None = None, exclude_patterns: list[str] | None = None) -> int:
    dev = conn.execute("SELECT enabled FROM devices WHERE id = ?", (device_id,)).fetchone()
    if dev is None:
        raise KeyError(f"appareil {device_id} introuvable")
    if not dev["enabled"]:
        raise PermissionDenied("Appareil désactivé ou révoqué.")
    p = Path(path).expanduser()
    if not p.is_dir():
        raise NotADirectoryError(str(p))
    resolved = str(p.resolve())
    with transaction(conn):
        cur = conn.execute(
            "INSERT INTO folders(device_id, path, label, exclude_patterns) VALUES (?,?,?,?)",
            (device_id, resolved, label, json.dumps(exclude_patterns or [])))
        folder_id = cur.lastrowid
        log_action(conn, "folder.add", "folder", folder_id, {"path": resolved})
    return folder_id


def set_folder_enabled(conn: sqlite3.Connection, folder_id: int, enabled: bool) -> None:
    with transaction(conn):
        conn.execute("UPDATE folders SET enabled = ?, revoked_at = CASE WHEN ? THEN NULL "
                     "ELSE strftime('%Y-%m-%dT%H:%M:%fZ','now') END WHERE id = ?",
                     (int(enabled), int(enabled), folder_id))
        log_action(conn, "folder.enable" if enabled else "folder.revoke", "folder", folder_id)


def assert_folder_scannable(conn: sqlite3.Connection, folder_id: int) -> sqlite3.Row:
    row = conn.execute(
        "SELECT f.*, d.enabled AS device_enabled, d.kind AS device_kind "
        "FROM folders f JOIN devices d ON d.id = f.device_id WHERE f.id = ?",
        (folder_id,)).fetchone()
    if row is None:
        raise KeyError(f"dossier {folder_id} introuvable")
    if not row["enabled"] or not row["device_enabled"]:
        raise PermissionDenied("Dossier ou appareil désactivé / révoqué.")
    if row["device_kind"] == "work_computer" and not work_computer_allowed(conn):
        raise PermissionDenied("Ordinateur professionnel non autorisé.")
    return row


def storage_info(path: str | Path) -> StorageInfo | None:
    try:
        u = shutil.disk_usage(path)
    except OSError:
        return None
    return StorageInfo(total=u.total, used=u.used, free=u.free)
