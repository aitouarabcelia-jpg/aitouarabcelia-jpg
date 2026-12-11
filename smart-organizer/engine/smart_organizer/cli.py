"""Interface en ligne de commande du moteur.

Toutes les commandes acceptent --json : c'est le contrat que l'interface Tauri
utilisera (le moteur Python tourne en « sidecar » et répond en JSON).
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sqlite3
import sys
import threading
from pathlib import Path

from .db.database import backup, connect
from .devices import registry
from .indexing import queries
from .indexing.scanner import scan_folder


def default_db_path() -> Path:
    env = os.environ.get("SMART_ORGANIZER_DB")
    if env:
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share"))
    return base / "SmartOrganizer" / "smart_organizer.db"


def human(n: int) -> str:
    size = float(n)
    for unit in ("o", "Ko", "Mo", "Go", "To"):
        if size < 1024 or unit == "To":
            return f"{size:.0f} {unit}" if unit == "o" else f"{size:.1f} {unit}"
        size /= 1024
    return str(n)


def out(args, data, text: str | None = None) -> None:
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
    elif text is not None:
        print(text)


def cmd_device_add(conn, a):
    dev_id = registry.add_device(conn, a.name, a.kind, is_compute=a.compute)
    out(a, {"device_id": dev_id}, f"Appareil ajouté (id {dev_id}).")


def cmd_device_list(conn, a):
    rows = [dict(r) for r in conn.execute("SELECT * FROM devices ORDER BY id")]
    for r in rows:
        fs = [dict(f) for f in conn.execute("SELECT * FROM folders WHERE device_id=? ORDER BY id", (r["id"],))]
        for f in fs:
            s = registry.storage_info(f["path"])
            f["storage"] = s.__dict__ if s else None
            f["reachable"] = Path(f["path"]).is_dir()
        r["folders"] = fs
    if a.json:
        return out(a, rows)
    if not rows:
        print("Aucun appareil. Ajoutez-en un : device add --name ... --kind personal_computer")
    for r in rows:
        state = "actif" if r["enabled"] else "désactivé"
        print(f"[{r['id']}] {r['name']} ({r['kind']}, {state})")
        for f in r["folders"]:
            st = f["storage"]
            space = f" — libre {human(st['free'])} / {human(st['total'])}" if st else ""
            reach = "" if f["reachable"] else " — INACCESSIBLE"
            print(f"    dossier [{f['id']}] {f['path']}{' (désactivé)' if not f['enabled'] else ''}{space}{reach}")


def cmd_device_revoke(conn, a):
    registry.revoke_device(conn, a.device_id)
    out(a, {"ok": True}, "Accès révoqué. L'index existant est conservé.")


def cmd_folder_add(conn, a):
    fid = registry.add_folder(conn, a.device_id, a.path, label=a.label, exclude_patterns=a.exclude)
    out(a, {"folder_id": fid}, f"Dossier autorisé (id {fid}).")


def cmd_folder_disable(conn, a):
    registry.set_folder_enabled(conn, a.folder_id, False)
    out(a, {"ok": True}, "Dossier désactivé.")


def cmd_settings_work(conn, a):
    registry.set_work_computer_allowed(conn, a.state == "on")
    out(a, {"allow_work_computer": a.state == "on"},
        f"Ordinateur professionnel : {'autorisé' if a.state == 'on' else 'désactivé'}.")


def cmd_scan(conn, a):
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())  # Ctrl+C = arrêt propre, reprenable
    folder_ids = a.folder_id or [r["id"] for r in conn.execute(
        "SELECT f.id FROM folders f JOIN devices d ON d.id=f.device_id "
        "WHERE f.enabled=1 AND d.enabled=1 ORDER BY f.id")]

    def progress(p):
        if not a.json:
            print(f"\r  {p['files_seen']} fichiers vus, {p['files_new']} nouveaux, "
                  f"{p['files_changed']} modifiés, {p['files_error']} erreurs…", end="", flush=True)

    results = []
    for fid in folder_ids:
        if not a.json:
            print(f"Analyse du dossier {fid}…")
        try:
            r = scan_folder(conn, fid, verify=a.verify, progress=progress, stop_event=stop,
                            batch_size=a.batch_size)
        except (FileNotFoundError, registry.PermissionDenied) as e:
            results.append({"folder_id": fid, "status": "unavailable", "error": str(e)})
            if not a.json:
                print(f"  ignoré : {e}")
            continue
        results.append(r.to_dict())
        if not a.json:
            print(f"\r  {r.status}{' (reprise)' if r.resumed else ''} : {r.files_seen} vus, "
                  f"{r.files_new} nouveaux, {r.files_changed} modifiés, {r.files_unchanged} inchangés, "
                  f"{r.files_missing} disparus, {r.files_skipped} ignorés, {r.files_error} erreurs, "
                  f"{human(r.bytes_hashed)} lus.")
            errors = [i for i in r.issues if i["severity"] == "error"]
            for i in errors[:20]:
                print(f"    ERREUR {i['reason']}: {i['rel_path']}")
            if len(errors) > 20:
                print(f"    … {len(errors) - 20} autres erreurs (commande : issues)")
        if stop.is_set():
            if not a.json:
                print("Analyse interrompue. Relancez `scan` pour reprendre.")
            break
    out(a, results)


def cmd_status(conn, a):
    o = queries.overview(conn)
    if a.json:
        return out(a, o)
    print(f"Fichiers indexés : {o['files_present']} ({human(o['bytes_present'])}), disparus : {o['files_missing']}")
    for k, v in o["by_kind"].items():
        print(f"  {k:<10} {v['count']:>8}  {human(v['bytes'])}")
    print(f"Doublons exacts : {o['exact_duplicate_groups']} groupes, "
          f"{human(o['exact_duplicate_redundant_bytes'])} redondants")
    if o["last_scan"]:
        ls = o["last_scan"]
        print(f"Dernière analyse : #{ls['id']} {ls['status']} ({ls['started_at']})")


def cmd_duplicates(conn, a):
    groups = queries.exact_duplicates(conn, min_size=a.min_size)
    if a.json:
        return out(a, groups)
    if not groups:
        print("Aucun doublon exact.")
    for g in groups[: a.limit]:
        print(f"{g['count']} copies × {human(g['size_bytes'])} (récupérable : {human(g['redundant_bytes'])})")
        for f in g["files"]:
            print(f"    [{f['device']}] {Path(f['root']) / f['rel_path']}")
    print("Rien n'a été supprimé : ceci est une liste de propositions.")


def cmd_issues(conn, a):
    rows = queries.scan_issues(conn, a.scan_id, a.severity)
    if a.json:
        return out(a, rows)
    for r in rows:
        print(f"{r['severity']:<8} {r['reason']:<24} {r['rel_path']}" + (f"  ({r['detail']})" if r['detail'] else ""))
    if not rows:
        print("Aucun fichier ignoré ni erreur.")


def cmd_find(conn, a):
    rows = queries.find_files(conn, name=a.name, kind=a.kind, min_size=a.min_size, year=a.year,
                              limit=a.limit)
    if a.json:
        return out(a, rows)
    for r in rows:
        print(f"{human(r['size_bytes']):>9}  {r['kind']:<9} {Path(r['root']) / r['rel_path']}")


def cmd_history(conn, a):
    rows = queries.history(conn, a.limit)
    if a.json:
        return out(a, rows)
    for r in rows:
        print(f"{r['at']}  {r['action']:<16} {r['details'] or ''}")


def cmd_backup(conn, a):
    dest = backup(conn, a.dest)
    out(a, {"backup": str(dest)}, f"Sauvegarde écrite : {dest}")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="smart-organizer", description="Moteur local Smart Organizer")
    p.add_argument("--db", type=Path, default=None, help="chemin de la base SQLite")
    p.add_argument("--json", action="store_true", help="sortie JSON (pour l'interface)")
    sub = p.add_subparsers(dest="cmd", required=True)

    dev = sub.add_parser("device", help="gérer les appareils").add_subparsers(dest="sub", required=True)
    d = dev.add_parser("add")
    d.add_argument("--name", required=True)
    d.add_argument("--kind", required=True, choices=registry.DEVICE_KINDS)
    d.add_argument("--compute", action="store_true", help="peut exécuter les analyses")
    d.set_defaults(fn=cmd_device_add)
    dev.add_parser("list").set_defaults(fn=cmd_device_list)
    d = dev.add_parser("revoke")
    d.add_argument("device_id", type=int)
    d.set_defaults(fn=cmd_device_revoke)

    fol = sub.add_parser("folder", help="gérer les dossiers autorisés").add_subparsers(dest="sub", required=True)
    f = fol.add_parser("add")
    f.add_argument("--device", dest="device_id", type=int, required=True)
    f.add_argument("path")
    f.add_argument("--label")
    f.add_argument("--exclude", action="append", default=[], help="motif à exclure (répétable)")
    f.set_defaults(fn=cmd_folder_add)
    f = fol.add_parser("disable")
    f.add_argument("folder_id", type=int)
    f.set_defaults(fn=cmd_folder_disable)

    s = sub.add_parser("settings", help="réglages").add_subparsers(dest="sub", required=True)
    w = s.add_parser("work-computer", help="autoriser l'ordinateur professionnel (désactivé par défaut)")
    w.add_argument("state", choices=["on", "off"])
    w.set_defaults(fn=cmd_settings_work)

    sc = sub.add_parser("scan", help="indexer (ou reprendre) les dossiers autorisés")
    sc.add_argument("--folder", dest="folder_id", type=int, action="append")
    sc.add_argument("--verify", action="store_true", help="recalculer toutes les empreintes")
    sc.add_argument("--batch-size", type=int, default=500)
    sc.set_defaults(fn=cmd_scan)

    sub.add_parser("status", help="résumé de l'index").set_defaults(fn=cmd_status)

    du = sub.add_parser("duplicates", help="doublons exacts (aucune suppression)")
    du.add_argument("--min-size", type=int, default=1)
    du.add_argument("--limit", type=int, default=50)
    du.set_defaults(fn=cmd_duplicates)

    i = sub.add_parser("issues", help="fichiers ignorés et erreurs d'une analyse")
    i.add_argument("--scan", dest="scan_id", type=int)
    i.add_argument("--severity", choices=["skipped", "error"])
    i.set_defaults(fn=cmd_issues)

    fi = sub.add_parser("find", help="rechercher dans l'index")
    fi.add_argument("--name")
    fi.add_argument("--kind")
    fi.add_argument("--min-size", type=int)
    fi.add_argument("--year", type=int)
    fi.add_argument("--limit", type=int, default=50)
    fi.set_defaults(fn=cmd_find)

    h = sub.add_parser("history", help="journal des actions")
    h.add_argument("--limit", type=int, default=50)
    h.set_defaults(fn=cmd_history)

    b = sub.add_parser("backup", help="sauvegarder la base")
    b.add_argument("dest", type=Path)
    b.set_defaults(fn=cmd_backup)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    conn = connect(args.db or default_db_path())
    try:
        args.fn(conn, args)
    except (registry.PermissionDenied, KeyError, ValueError, NotADirectoryError,
            sqlite3.IntegrityError) as e:
        if args.json:
            print(json.dumps({"error": str(e), "type": type(e).__name__}, ensure_ascii=False))
        else:
            print(f"Erreur : {e}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
