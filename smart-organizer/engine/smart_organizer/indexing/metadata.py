"""Empreintes et métadonnées. Toutes les ouvertures de fichiers sont en lecture seule."""
from __future__ import annotations

import hashlib
import mimetypes
from dataclasses import dataclass
from pathlib import Path

CHUNK = 1024 * 1024

KIND_BY_EXT: dict[str, str] = {}
for _kind, _exts in {
    "image": "jpg jpeg png gif bmp tif tiff webp heic heif raw cr2 cr3 nef arw dng orf rw2",
    "video": "mp4 mov avi mkv wmv m4v 3gp webm mts m2ts mpg mpeg",
    "audio": "mp3 wav flac aac m4a ogg opus wma",
    "document": "pdf doc docx odt rtf txt md xls xlsx ods csv ppt pptx odp epub html htm xml json",
    "archive": "zip rar 7z tar gz bz2 xz tgz",
    "installer": "exe msi dmg pkg deb rpm apk appimage msix",
    "temporary": "tmp temp crdownload part partial download bak swp",
}.items():
    for _e in _exts.split():
        KIND_BY_EXT[_e] = _kind

# Types MIME manquants dans certaines installations.
mimetypes.add_type("image/heic", ".heic")
mimetypes.add_type("image/heif", ".heif")
mimetypes.add_type("image/webp", ".webp")


def extension_of(name: str) -> str:
    suffix = Path(name).suffix
    return suffix[1:].lower() if suffix else ""


def classify_kind(name: str) -> str:
    if name.startswith("~$") or name.startswith(".~lock"):
        return "temporary"
    return KIND_BY_EXT.get(extension_of(name), "other")


def guess_mime(name: str) -> str | None:
    return mimetypes.guess_type(name, strict=False)[0]


def sha256_file(path: str | Path) -> tuple[str, int]:
    """Retourne (empreinte hexadécimale, octets lus). Lecture seule, par blocs."""
    h = hashlib.sha256()
    total = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(CHUNK)
            if not chunk:
                break
            h.update(chunk)
            total += len(chunk)
    return h.hexdigest(), total


@dataclass
class MediaInfo:
    width: int | None = None
    height: int | None = None
    taken_at: str | None = None
    camera_model: str | None = None


try:  # Pillow est optionnel : sans lui, on indexe sans dimensions ni EXIF.
    from PIL import Image  # type: ignore
    PIL_AVAILABLE = True
except ImportError:  # pragma: no cover
    Image = None  # type: ignore
    PIL_AVAILABLE = False

# Formats lus nativement par Pillow (HEIC/RAW : prévus via pillow-heif / rawpy plus tard).
PIL_EXTS = {"jpg", "jpeg", "png", "gif", "bmp", "tif", "tiff", "webp"}

_EXIF_IFD = 0x8769
_TAG_DATETIME_ORIGINAL = 36867
_TAG_DATETIME = 306
_TAG_MODEL = 272


def _exif_date_to_iso(value: object) -> str | None:
    # Format EXIF : "YYYY:MM:DD HH:MM:SS"
    if not isinstance(value, str) or len(value) < 19:
        return None
    s = value.strip().replace("\x00", "")
    try:
        date, time = s[:19].split(" ")
        y, m, d = date.split(":")
        if not (y.isdigit() and m.isdigit() and d.isdigit()) or y == "0000":
            return None
        return f"{y}-{m}-{d}T{time}"
    except ValueError:
        return None


def read_media_info(path: str | Path, kind: str) -> MediaInfo:
    """Lit dimensions et EXIF des images. Lève une exception si l'image est illisible."""
    if kind != "image" or not PIL_AVAILABLE or extension_of(str(path)) not in PIL_EXTS:
        return MediaInfo()
    with Image.open(path) as img:  # n'écrit jamais, ne décode que l'en-tête
        info = MediaInfo(width=img.width, height=img.height)
        exif = img.getexif()
        if exif:
            sub = exif.get_ifd(_EXIF_IFD)
            info.taken_at = _exif_date_to_iso(sub.get(_TAG_DATETIME_ORIGINAL)) or \
                _exif_date_to_iso(exif.get(_TAG_DATETIME))
            model = exif.get(_TAG_MODEL)
            if isinstance(model, str):
                info.camera_model = model.strip("\x00 ").strip() or None
    return info
