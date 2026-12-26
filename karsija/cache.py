"""Preview cache upkeep: ``karsija cache prune`` removes the previews no current shot uses.

A preview is named after the signature of its shot (``previews.preview_path``), so a changed file gets a new one and
the old one stays behind, as do the previews of shots that are gone. Several libraries may share one preview folder
(the default one is shared by all), so ``serve`` registers its library in ``<preview folder>/libraries/`` and the
prune keeps every preview that a shot of any registered (or named) library uses.

Only files at the top of the preview folder that karsija names (``<32 hex>-<size>.jpg``, and the temporary files
``previews.save`` leaves behind when it is killed) are ever removed; nothing is looked for in subfolders. A preview
newer than the start of the prune (less ``GRACE``) is kept: a server running at the same time may have just made it
for a shot that changed while the libraries were being listed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

from karsija import previews
from karsija.library import collect_shots, find_event_dirs
from karsija.store import Store

LIBRARIES_DIR = "libraries"
GRACE = 60  # seconds: previews made this long before the prune started, or later, are kept
TEMP_MAX_AGE = 3600  # seconds: an unfinished preview older than this was left by a process that died

_SIZE = "|".join(map(re.escape, [*previews.SIZES, previews.ORIGINAL]))
PREVIEW_NAME = re.compile(rf"(?P<etag>[0-9a-f]{{32}})-(?:{_SIZE})\.jpg")
TEMP_NAME = re.compile(rf"\.[0-9a-f]{{32}}-(?:{_SIZE})-[^/]*\.tmp")


@dataclass
class Library:
    root: Path
    db: Path | None = None
    registration: Path | None = None  # its file in the preview folder, None if only named on the command line


@dataclass
class CacheScan:
    used_count: int = 0
    used_bytes: int = 0
    unused: list[tuple[Path, int]] = field(default_factory=list)  # (file, size)

    @property
    def unused_bytes(self) -> int:
        return sum(size for _, size in self.unused)


def _digest(root: Path) -> str:
    return hashlib.sha256(str(root).encode()).hexdigest()[:16]


def register_library(cache_dir: Path, root: Path, db_path: Path) -> None:
    """Record that the library at ``root`` (database ``db_path``) keeps previews in ``cache_dir``. Best effort: the
    server runs without it, and ``cache_error`` has already warned about a folder that cannot be written."""
    folder = cache_dir / LIBRARIES_DIR
    data = json.dumps({"root": str(root), "db": str(db_path)}, ensure_ascii=False)
    dest = folder / f"{_digest(root)}.json"
    try:
        if dest.read_text(encoding="utf-8") == data:
            return
    except (OSError, UnicodeDecodeError):
        pass
    try:
        folder.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            os.replace(tmp, dest)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
    except OSError:
        pass


def registered_libraries(cache_dir: Path) -> list[Library]:
    """The libraries ``serve`` has registered in ``cache_dir``. Unreadable registrations are skipped."""
    out = []
    for p in sorted((cache_dir / LIBRARIES_DIR).glob("*.json")):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            root, db = Path(data["root"]), data.get("db")
        except (OSError, ValueError, KeyError, TypeError):
            continue
        out.append(Library(root=root, db=Path(db) if db else None, registration=p))
    return out


def available(root: Path) -> bool:
    """The library is there: a folder with event folders. An unmounted disk often leaves its empty mount point, and
    pruning against an empty library would remove all of its previews."""
    try:
        return root.is_dir() and bool(find_event_dirs(root))
    except OSError:
        return False


def _db_files(db_path: Path) -> list[list[str]]:
    """The files of every shot in a server database, read-only. ``[]`` when it cannot be read."""
    try:
        db = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=30)
    except sqlite3.Error:
        return []
    try:
        return [json.loads(r[0]) for r in db.execute("SELECT files FROM shots")]
    except (sqlite3.Error, ValueError):
        return []
    finally:
        db.close()


def used_etags(lib: Library) -> tuple[set[str], int, list[Path]]:
    """Names (``previews.etag``) of the previews the library's shots use now, the number of shots on disk, and the
    event folders that could not be listed.

    The shots are read from the event folders as the analysis reads them, and from the server database as the
    preview requests read them, so a preview either of them would serve is kept. The shots of a folder that could
    not be listed are unknown, so the caller must not remove anything when there are such folders.
    """
    on_disk: list[list[str]] = []
    unreadable: list[Path] = []
    for ev in find_event_dirs(lib.root):
        try:
            on_disk += [files for _, files in collect_shots(ev)]
        except OSError:
            unreadable.append(ev)
    # the database keeps paths relative to the root (absolute in one from before schema 6): root / path is both
    in_db = [[str(lib.root / f) for f in files] for files in _db_files(lib.db)] if lib.db and lib.db.is_file() else []
    etags = set()
    for files in [*on_disk, *in_db]:
        try:
            # relative to the root, as the server names the previews (Store.signature(files, root))
            etags.add(previews.etag(Store.signature(files, lib.root)))
        except (OSError, TypeError):
            continue  # gone (or changed into a folder) since it was listed: no current preview
    return etags, len(on_disk), unreadable


def scan_cache(cache_dir: Path, used: set[str], started: float) -> CacheScan:
    """Sort the previews at the top of ``cache_dir`` into used and unused. Files of other names, folders and symlinks
    are not looked at."""
    result = CacheScan()
    try:
        entries = list(os.scandir(cache_dir))
    except FileNotFoundError:
        return result
    for entry in entries:
        preview = PREVIEW_NAME.fullmatch(entry.name)
        temp = TEMP_NAME.fullmatch(entry.name)
        if not preview and not temp:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if temp:
            if st.st_mtime < started - TEMP_MAX_AGE:
                result.unused.append((Path(entry.path), st.st_size))
        elif preview and (preview["etag"] in used or st.st_mtime >= started - GRACE):
            result.used_count += 1
            result.used_bytes += st.st_size
        else:
            result.unused.append((Path(entry.path), st.st_size))
    result.unused.sort()
    return result


def remove(files: Iterable[tuple[Path, int]]) -> tuple[int, int, list[str]]:
    """Remove the files; returns the count and bytes removed and an error message for each that could not be."""
    count = size = 0
    errors = []
    for path, n in files:
        try:
            path.unlink()
        except FileNotFoundError:
            continue  # removed meanwhile (another prune)
        except OSError as e:
            errors.append(f"{path.name}: {e.strerror or e}")
            continue
        count += 1
        size += n
    return count, size, errors


def human_size(n: int) -> str:
    """``734 kt``, ``1,2 Mt``, ``3,4 Gt``: decimal units, Finnish decimal comma."""
    for unit, scale in (("Gt", 10**9), ("Mt", 10**6)):
        if n >= scale:
            return f"{n / scale:.1f} {unit}".replace(".", ",")
    return f"{round(n / 1000)} kt" if n >= 1000 else f"{n} t"
