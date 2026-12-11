import hashlib
import json
import os
import sys
import threading
from pathlib import Path

import pytest

from smart_organizer.cli import main as cli_main
from smart_organizer.db.database import backup, connect, schema_version
from smart_organizer.devices import registry
from smart_organizer.indexing import metadata, queries
from smart_organizer.indexing.scanner import scan_folder


# ---------------------------------------------------------------- helpers
def write(p: Path, data: bytes | str, mtime: float | None = None) -> Path:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data.encode() if isinstance(data, str) else data)
    if mtime is not None:
        os.utime(p, (mtime, mtime))
    return p


def snapshot(root: Path) -> dict:
    """Empreinte complète de l'arborescence (contenu + mtime) pour prouver qu'elle est intacte."""
    snap = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for n in filenames:
            p = Path(dirpath) / n
            if p.is_symlink():
                snap[str(p)] = ("link", os.readlink(p))
                continue
            st = p.stat()
            snap[str(p)] = (hashlib.sha256(p.read_bytes()).hexdigest(), st.st_mtime_ns, st.st_size)
    return snap


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "Photos"
    db = tmp_path / "appdata" / "so.db"
    conn = connect(db)
    dev = registry.add_device(conn, "PC perso", "personal_computer", is_compute=True)
    return conn, dev, root, db


def make_tree(root: Path):
    write(root / "a.txt", "hello")
    write(root / "sub" / "b.pdf", b"%PDF-1.4 fake")
    write(root / "sub" / "copy_of_a.txt", "hello")
    write(root / "deep" / "x" / "y" / "c.mp4", b"\x00" * 5000)
    write(root / "Thumbs.db", b"junk")
    write(root / "setup.exe", b"MZ")
    write(root / "film.crdownload", b"partial")


# ---------------------------------------------------------------- schema
def test_migrations_are_idempotent(tmp_path):
    db = tmp_path / "x.db"
    c1 = connect(db)
    v = schema_version(c1)
    c1.close()
    c2 = connect(db)
    assert schema_version(c2) == v == 1


# ---------------------------------------------------------------- full scan
def test_first_scan_indexes_everything(env):
    conn, dev, root, _ = env
    make_tree(root)
    fid = registry.add_folder(conn, dev, root)
    r = scan_folder(conn, fid)
    assert r.status == "completed"
    assert r.files_new == 6 and r.files_seen == 6
    assert r.files_skipped == 1  # Thumbs.db exclu
    rows = {x["rel_path"]: x for x in conn.execute("SELECT * FROM files")}
    assert set(rows) == {"a.txt", "sub/b.pdf", "sub/copy_of_a.txt", "deep/x/y/c.mp4",
                         "setup.exe", "film.crdownload"}
    assert rows["a.txt"]["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert rows["sub/b.pdf"]["kind"] == "document"
    assert rows["sub/b.pdf"]["mime_type"] == "application/pdf"
    assert rows["deep/x/y/c.mp4"]["kind"] == "video"
    assert rows["setup.exe"]["kind"] == "installer"
    assert rows["film.crdownload"]["kind"] == "temporary"


def test_scan_never_modifies_source_files(env):
    conn, dev, root, _ = env
    make_tree(root)
    before = snapshot(root)
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    scan_folder(conn, fid, verify=True)
    assert snapshot(root) == before
    # Aucun fichier ajouté dans le dossier source
    assert set(snapshot(root)) == set(before)


# ---------------------------------------------------------------- incremental
def test_rescan_is_incremental(env, monkeypatch):
    conn, dev, root, _ = env
    make_tree(root)
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)

    calls = []
    real = metadata.sha256_file
    monkeypatch.setattr("smart_organizer.indexing.scanner.sha256_file",
                        lambda p: calls.append(p) or real(p))
    r = scan_folder(conn, fid)
    assert calls == []  # rien n'est relu
    assert r.files_unchanged == 6 and r.files_new == 0 and r.bytes_hashed == 0


def test_rescan_detects_new_changed_and_missing(env):
    conn, dev, root, _ = env
    make_tree(root)
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)

    write(root / "a.txt", "hello world", mtime=1_700_000_000)   # modifié
    write(root / "new.jpg", b"not really a jpeg")              # nouveau
    (root / "setup.exe").unlink()                              # supprimé par l'utilisateur
    r = scan_folder(conn, fid)
    assert (r.files_new, r.files_changed, r.files_missing) == (1, 1, 1)
    row = conn.execute("SELECT status FROM files WHERE rel_path='setup.exe'").fetchone()
    assert row["status"] == "missing"  # conservé dans l'index, jamais effacé
    a = conn.execute("SELECT sha256 FROM files WHERE rel_path='a.txt'").fetchone()
    assert a["sha256"] == hashlib.sha256(b"hello world").hexdigest()

    # Le fichier revient : il redevient présent
    write(root / "setup.exe", b"MZ")
    scan_folder(conn, fid)
    assert conn.execute("SELECT status FROM files WHERE rel_path='setup.exe'").fetchone()[0] == "present"


def test_touched_but_identical_content_counts_as_unchanged(env):
    conn, dev, root, _ = env
    write(root / "a.txt", "same")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    os.utime(root / "a.txt", (1_600_000_000, 1_600_000_000))
    r = scan_folder(conn, fid)
    assert r.files_unchanged == 1 and r.files_changed == 0 and r.bytes_hashed == 4


# ---------------------------------------------------------------- resume
def test_interrupted_scan_resumes_without_rework(env, monkeypatch):
    conn, dev, root, _ = env
    for i in range(50):
        write(root / f"d{i % 5}" / f"f{i:03}.txt", f"content {i}")
    fid = registry.add_folder(conn, dev, root)

    r1 = scan_folder(conn, fid, batch_size=7, max_files=20)
    assert r1.status == "interrupted" and r1.files_new == 20
    assert conn.execute("SELECT status FROM scan_runs WHERE id=?", (r1.scan_id,)).fetchone()[0] == "interrupted"

    hashed = []
    real = metadata.sha256_file
    monkeypatch.setattr("smart_organizer.indexing.scanner.sha256_file",
                        lambda p: hashed.append(p) or real(p))
    r2 = scan_folder(conn, fid, batch_size=7)
    assert r2.resumed and r2.scan_id == r1.scan_id and r2.status == "completed"
    assert len(hashed) == 30            # seuls les 30 restants sont lus
    assert r2.files_new == 50 and r2.files_seen == 50 and r2.files_missing == 0
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 50


def test_stop_event_interrupts_cleanly(env):
    conn, dev, root, _ = env
    for i in range(30):
        write(root / f"f{i}.txt", str(i))
    fid = registry.add_folder(conn, dev, root)
    stop = threading.Event()
    seen = []

    def progress(p):
        seen.append(p)
        stop.set()  # l'utilisateur clique « Pause » après le premier lot

    r = scan_folder(conn, fid, batch_size=10, progress=progress, stop_event=stop)
    assert r.status == "interrupted" and r.files_new == 10
    r2 = scan_folder(conn, fid)
    assert r2.status == "completed" and r2.files_new == 30


def test_crash_mid_scan_is_resumable(env, monkeypatch):
    conn, dev, root, _ = env
    for i in range(20):
        write(root / f"f{i:02}.txt", str(i))
    fid = registry.add_folder(conn, dev, root)
    real = metadata.sha256_file
    n = {"c": 0}

    def boom(p):
        n["c"] += 1
        if n["c"] == 13:
            raise MemoryError("simulated crash")
        return real(p)

    monkeypatch.setattr("smart_organizer.indexing.scanner.sha256_file", boom)
    with pytest.raises(MemoryError):
        scan_folder(conn, fid, batch_size=5)
    monkeypatch.setattr("smart_organizer.indexing.scanner.sha256_file", real)
    # les 2 lots validés (10 fichiers) sont conservés
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 10
    r = scan_folder(conn, fid, batch_size=5)
    assert r.resumed and r.status == "completed"
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 20


# ---------------------------------------------------------------- errors / skips
def test_unreadable_file_is_reported_not_marked_missing(env, monkeypatch):
    conn, dev, root, _ = env
    write(root / "ok.txt", "ok")
    write(root / "secret.txt", "secret")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)

    write(root / "secret.txt", "secret changed")
    real = metadata.sha256_file

    def deny(p):
        if str(p).endswith("secret.txt"):
            raise PermissionError(13, "Permission denied", str(p))
        return real(p)

    monkeypatch.setattr("smart_organizer.indexing.scanner.sha256_file", deny)
    r = scan_folder(conn, fid)
    assert r.files_error == 1 and r.files_missing == 0
    assert [(i["rel_path"], i["reason"]) for i in r.issues] == [("secret.txt", "permission_denied")]
    assert conn.execute("SELECT status FROM files WHERE rel_path='secret.txt'").fetchone()[0] == "present"


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root ignore les permissions")
def test_unreadable_directory_real_permissions(env):
    conn, dev, root, _ = env
    write(root / "locked" / "x.txt", "x")
    write(root / "open.txt", "o")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    os.chmod(root / "locked", 0)
    try:
        r = scan_folder(conn, fid)
    finally:
        os.chmod(root / "locked", 0o755)
    assert r.files_missing == 0 and r.files_error == 1


def test_unreadable_directory_keeps_its_files_present(env, monkeypatch):
    conn, dev, root, _ = env
    write(root / "locked" / "x.txt", "x")
    write(root / "locked" / "y" / "z.txt", "z")
    write(root / "lockedness.txt", "not under locked/")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    (root / "lockedness.txt").unlink()

    real_scandir = os.scandir

    def fake_scandir(path):
        if str(path).endswith("locked"):
            raise PermissionError(13, "Permission denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr("smart_organizer.indexing.scanner.os.scandir", fake_scandir)
    r = scan_folder(conn, fid)
    assert r.files_error == 1
    assert r.files_missing == 1  # seul le vrai fichier supprimé
    status = dict(conn.execute("SELECT rel_path, status FROM files").fetchall())
    assert status == {"locked/x.txt": "present", "locked/y/z.txt": "present",
                      "lockedness.txt": "missing"}


@pytest.mark.skipif(os.name == "nt", reason="liens symboliques POSIX")
def test_symlinks_are_not_followed(env, tmp_path):
    conn, dev, root, _ = env
    outside = write(tmp_path / "outside" / "private.txt", "do not index")
    write(root / "real.txt", "r")
    os.symlink(outside, root / "link.txt")
    os.symlink(outside.parent, root / "linkdir")
    fid = registry.add_folder(conn, dev, root)
    r = scan_folder(conn, fid)
    assert r.files_new == 1
    assert {i["reason"] for i in r.issues} == {"symlink"}
    assert r.files_skipped == 2


@pytest.mark.skipif(sys.platform != "linux", reason="noms non UTF-8 possibles seulement sous Linux")
def test_non_utf8_filename_is_reported(env):
    conn, dev, root, _ = env
    write(root / "ok.txt", "ok")
    root_b = os.fsencode(root)
    with open(os.path.join(root_b, b"bad\xff.txt"), "wb") as fh:
        fh.write(b"x")
    fid = registry.add_folder(conn, dev, root)
    r = scan_folder(conn, fid)
    assert r.status == "completed" and r.files_new == 1
    assert [i["reason"] for i in r.issues] == ["undecodable_name"]


def test_database_inside_scanned_folder_is_skipped(tmp_path):
    root = tmp_path / "home"
    write(root / "doc.txt", "d")
    conn = connect(root / "so.db")
    dev = registry.add_device(conn, "PC", "personal_computer")
    fid = registry.add_folder(conn, dev, root)
    r = scan_folder(conn, fid)
    assert r.files_new == 1
    assert "smart_organizer_database" in {i["reason"] for i in r.issues}


def test_excluded_patterns(env):
    conn, dev, root, _ = env
    write(root / "keep.txt", "k")
    write(root / "node_modules" / "lib.js", "x")
    write(root / "cache" / "a.tmp", "x")
    fid = registry.add_folder(conn, dev, root, exclude_patterns=["node_modules", "cache/*"])
    r = scan_folder(conn, fid)
    assert r.files_new == 1


def test_disconnected_drive_raises_and_marks_nothing_missing(env):
    conn, dev, root, _ = env
    write(root / "a.txt", "a")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    root.rename(root.with_name("unplugged"))
    with pytest.raises(FileNotFoundError):
        scan_folder(conn, fid)
    assert conn.execute("SELECT status FROM files").fetchone()[0] == "present"


# ---------------------------------------------------------------- media metadata
def test_image_dimensions_and_exif(env):
    PIL = pytest.importorskip("PIL.Image")
    conn, dev, root, _ = env
    root.mkdir(parents=True)
    img = PIL.new("RGB", (64, 48), "red")
    exif = img.getexif()
    exif[272] = "SM-S918B"
    exif.get_ifd(0x8769)[36867] = "2025:07:14 18:30:00"
    img.save(root / "photo.jpg", exif=exif)
    write(root / "broken.jpg", b"\xff\xd8 not an image")
    fid = registry.add_folder(conn, dev, root)
    r = scan_folder(conn, fid)
    row = conn.execute("SELECT * FROM files WHERE rel_path='photo.jpg'").fetchone()
    assert (row["width"], row["height"]) == (64, 48)
    assert row["taken_at"] == "2025-07-14T18:30:00"
    assert row["camera_model"] == "SM-S918B"
    assert r.files_new == 2  # l'image corrompue est quand même indexée
    assert ("broken.jpg", "metadata_unreadable") in {(i["rel_path"], i["reason"]) for i in r.issues}


# ---------------------------------------------------------------- duplicates & queries
def test_exact_duplicates_across_folders(env, tmp_path):
    conn, dev, root, _ = env
    write(root / "a.jpg", b"same bytes" * 100)
    write(root / "b.jpg", b"same bytes" * 100)
    ext = registry.add_device(conn, "Disque externe", "external_drive")
    write(tmp_path / "Backup" / "a_copy.jpg", b"same bytes" * 100)
    write(tmp_path / "Backup" / "other.jpg", b"different")
    write(root / "empty1", b"")
    write(root / "empty2", b"")
    f1 = registry.add_folder(conn, dev, root)
    f2 = registry.add_folder(conn, ext, tmp_path / "Backup")
    scan_folder(conn, f1)
    scan_folder(conn, f2)
    groups = queries.exact_duplicates(conn)
    assert len(groups) == 1  # les fichiers vides ne sont pas des doublons utiles
    g = groups[0]
    assert g["count"] == 3 and g["redundant_bytes"] == 2000
    assert {f["device"] for f in g["files"]} == {"PC perso", "Disque externe"}


def test_find_files_and_overview(env):
    conn, dev, root, _ = env
    make_tree(root)
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    assert [r["rel_path"] for r in queries.find_files(conn, kind="video")] == ["deep/x/y/c.mp4"]
    assert [r["rel_path"] for r in queries.find_files(conn, min_size=1000)] == ["deep/x/y/c.mp4"]
    assert len(queries.find_files(conn, name="copy_")) == 1   # '_' n'est pas un joker
    o = queries.overview(conn)
    assert o["files_present"] == 6 and o["exact_duplicate_groups"] == 1


# ---------------------------------------------------------------- permissions & devices
def test_work_computer_disabled_by_default(env, tmp_path):
    conn, *_ = env
    with pytest.raises(registry.PermissionDenied):
        registry.add_device(conn, "PC Kuba", "work_computer")
    registry.set_work_computer_allowed(conn, True)
    wid = registry.add_device(conn, "PC Kuba", "work_computer", is_compute=True)
    folder = tmp_path / "work"
    folder.mkdir()
    fid = registry.add_folder(conn, wid, folder)
    registry.set_work_computer_allowed(conn, False)  # retrait de l'autorisation
    with pytest.raises(registry.PermissionDenied):
        scan_folder(conn, fid)


def test_revoked_device_cannot_be_scanned_but_index_is_kept(env):
    conn, dev, root, _ = env
    write(root / "a.txt", "a")
    fid = registry.add_folder(conn, dev, root)
    scan_folder(conn, fid)
    registry.revoke_device(conn, dev)
    with pytest.raises(registry.PermissionDenied):
        scan_folder(conn, fid)
    with pytest.raises(registry.PermissionDenied):
        registry.add_folder(conn, dev, root)
    assert conn.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1
    actions = [h["action"] for h in queries.history(conn)]
    assert "device.revoke" in actions and "scan.finish" in actions


def test_backup(env, tmp_path):
    conn, dev, root, _ = env
    write(root / "a.txt", "a")
    scan_folder(conn, registry.add_folder(conn, dev, root))
    dest = backup(conn, tmp_path / "bk" / "copy.db")
    c2 = connect(dest)
    assert c2.execute("SELECT COUNT(*) FROM files").fetchone()[0] == 1


# ---------------------------------------------------------------- CLI (contrat JSON)
def test_cli_end_to_end(tmp_path, capsys):
    db = str(tmp_path / "cli.db")
    root = tmp_path / "Downloads"
    write(root / "facture.pdf", b"%PDF")
    write(root / "facture (1).pdf", b"%PDF")

    def run(*args):
        assert cli_main(["--db", db, "--json", *args]) == 0
        return json.loads(capsys.readouterr().out)

    dev = run("device", "add", "--name", "PC", "--kind", "personal_computer")["device_id"]
    run("folder", "add", "--device", str(dev), str(root))
    res = run("scan")
    assert res[0]["status"] == "completed" and res[0]["files_new"] == 2
    dups = run("duplicates")
    assert len(dups) == 1 and dups[0]["count"] == 2
    st = run("status")
    assert st["files_present"] == 2
    assert cli_main(["--db", db, "--json", "device", "add", "--name", "K", "--kind", "work_computer"]) == 2
    err = json.loads(capsys.readouterr().out)
    assert err["type"] == "PermissionDenied"
    assert (root / "facture (1).pdf").exists()  # rien n'a été supprimé
