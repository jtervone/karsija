"""SQLite store for events, analysed shots and settings.

The store doubles as the analysis cache: a shot is re-analysed only when its
``signature`` (path + size + mtime of every file) changes. The user-decision
columns of ``shots`` (``user_verdict``, ``rating``, ``decided_at``) are written
by the review server (``karsija serve``); a shot with 1-5 stars always has a
decision (stars alone keep it). Every change also goes into ``decisions`` so it
can be undone, until an apply carries the decision out in the library and takes
its rows off (``forget_decisions``). ``jobs`` holds the progress of background
analyses. The ``scan`` command writes neither. ``settings`` overrides
``analysis.DEFAULT_SETTINGS`` for the server; ``PUT /api/settings`` writes it.

``events.analysed_at``: when a server analysis that covered the event last finished, NULL if none has, 0 if one
has but its time is not known (events judged before schema 3 without a finished job to tell).

``shots.state``: ``present`` (in its event folder), ``moved`` (moved into the
reject folder by an apply of the server) or ``missing`` (gone
from the folder when the server last analysed the event; it keeps its decisions in
case it comes back).

``shots.xmp_rating``/``xmp_label``: the rating and label of the user's own in a shot's sidecars, read by the server's
analysis whenever the sidecars changed (``refresh_xmp``); a rating of 1-5 keeps the shot from being suggested for
rejection (``analysis.judge``).

``applies`` and ``apply_ops`` log what the server's Toteuta did in the library, so
Palauta karsitut can reverse it, or one moved shot be restored on its own (see ``apply.py``).

Paths are stored relative to the library root (``shots.key``, ``shots.files``, the paths in ``shots.sig``,
``apply_ops.src``/``dst`` and ``applies.log``), so a moved library keeps its decisions, thresholds and apply history.
A path outside the root (a restored apply's log in the cache folder) stays absolute. ``Store`` takes the root and
hands out absolute paths; ``meta.root`` is the root the database was last opened with. A renamed event folder is
recognised by its files and keeps its shots (``relink_renamed``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from collections import Counter
from collections.abc import Collection
from dataclasses import fields
from pathlib import Path, PurePosixPath
from typing import Any

from karsija import faces
from karsija.actions import (
    OWN_LABEL_VALUES,
    OWN_PAIRS,
    OWN_RATING_VALUES,
    REJECT_DIR,
    XmpError,
    existing_sidecars,
    new_sidecar,
    xmp_read,
)
from karsija.analysis import DEFAULT_SETTINGS, Shot, convert_share
from karsija.library import EVENT_DIR_RE, group_shots, inside_root, read_exif

# 4 = the old script's cache; 5 = shots without a JPEG analysed upright (turned by the RAW's own orientation);
# 6 = sharpness measured at SHARP_EDGE with noise taken off
CACHE_VERSION = 6
SCHEMA_VERSION = 9
XMP_SIG_VERSION = 1  # shots.xmp_sig: a new version reads every sidecar again
MAX_SIDECAR = 16 * 1024 * 1024  # bytes: a larger "sidecar" is not read

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id           INTEGER PRIMARY KEY,
    rel_path     TEXT NOT NULL UNIQUE,
    year         INTEGER NOT NULL,
    name         TEXT NOT NULL,
    analysed_at  REAL                           -- end of the last server analysis that covered the event
);
CREATE TABLE IF NOT EXISTS shots (
    id           INTEGER PRIMARY KEY,
    event_id     INTEGER NOT NULL REFERENCES events(id),
    key          TEXT NOT NULL UNIQUE,
    files        TEXT NOT NULL,                 -- JSON list of paths
    sig          TEXT NOT NULL,
    taken        REAL NOT NULL DEFAULT 0,
    sharp        REAL NOT NULL DEFAULT 0,
    sharp_global REAL NOT NULL DEFAULT 0,
    clip_hi      REAL NOT NULL DEFAULT 0,
    clip_lo      REAL NOT NULL DEFAULT 0,
    dhash        TEXT NOT NULL DEFAULT '',
    hist         TEXT NOT NULL DEFAULT '[]',    -- JSON list
    exif         TEXT,                          -- JSON object
    error        TEXT NOT NULL DEFAULT '',
    group_id     INTEGER,
    auto_verdict TEXT,
    reason       TEXT,
    faces        INTEGER NOT NULL DEFAULT -1,   -- main faces found, -1 = not looked for (no face model)
    face_sharp   REAL NOT NULL DEFAULT 0,       -- their mean sharpness
    face_rank    TEXT NOT NULL DEFAULT '',      -- group ranked by faces: 'agreed' or 'decided' (see analysis.judge)
    user_verdict TEXT CHECK (user_verdict IN ('keep', 'reject')),
    rating       INTEGER CHECK (rating BETWEEN 0 AND 5),
    decided_at   REAL,
    state        TEXT NOT NULL DEFAULT 'present' CHECK (state IN ('present', 'moved', 'missing')),
    xmp_sig      TEXT NOT NULL DEFAULT '',      -- the sidecars xmp_rating and xmp_label were read from (refresh_xmp)
    xmp_rating   INTEGER,                       -- the user's own rating in the sidecars (-1..5), NULL if none
    xmp_label    TEXT NOT NULL DEFAULT '',      -- the user's own label in the sidecars
    xmp_error    TEXT NOT NULL DEFAULT ''       -- sidecars that could not be read, and why
);
CREATE INDEX IF NOT EXISTS shots_event ON shots(event_id);
CREATE TABLE IF NOT EXISTS settings (
    key          TEXT PRIMARY KEY,
    value        TEXT NOT NULL                  -- JSON
);
CREATE TABLE IF NOT EXISTS decisions (         -- undo stack of user decisions
    id                INTEGER PRIMARY KEY,
    shot_id           INTEGER NOT NULL REFERENCES shots(id),
    prev_user_verdict TEXT,
    prev_rating       INTEGER,
    prev_decided_at   REAL,
    new_user_verdict  TEXT,
    new_rating        INTEGER,
    batch             INTEGER NOT NULL,         -- the writes of one action (e.g. a group accept)
    ts                REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS decisions_batch ON decisions(batch);
CREATE TABLE IF NOT EXISTS jobs (
    id           INTEGER PRIMARY KEY,
    kind         TEXT NOT NULL,                 -- 'analyse'
    scope        TEXT NOT NULL,                 -- 'all' or an event id
    total        INTEGER NOT NULL DEFAULT 0,
    done         INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed')),
    error        TEXT NOT NULL DEFAULT '',
    started      REAL,
    finished     REAL
);
CREATE TABLE IF NOT EXISTS applies (           -- Toteuta: an event's decisions carried out in the library
    id           INTEGER PRIMARY KEY,
    event_id     INTEGER NOT NULL REFERENCES events(id),
    status       TEXT NOT NULL CHECK (status IN ('running', 'done', 'failed', 'undone')),
    created_dir  INTEGER NOT NULL DEFAULT 0,    -- the apply made the event's reject folder
    log          TEXT NOT NULL DEFAULT '',      -- path of its JSON log
    error        TEXT NOT NULL DEFAULT '',
    started      REAL NOT NULL,
    finished     REAL,
    undone_at    REAL
);
CREATE TABLE IF NOT EXISTS apply_ops (         -- logged before they are carried out
    id           INTEGER PRIMARY KEY,
    apply_id     INTEGER NOT NULL REFERENCES applies(id),
    seq          INTEGER NOT NULL,
    kind         TEXT NOT NULL CHECK (kind IN ('xmp_create', 'xmp_update', 'move')),
    shot_id      INTEGER REFERENCES shots(id),
    src          TEXT NOT NULL,                 -- the sidecar written, or the file moved
    dst          TEXT,                          -- move: where to
    backup       TEXT,                          -- xmp_update: the sidecar's content before
    new_sha256   TEXT,                          -- xmp ops: SHA-256 of the content written
    done         INTEGER NOT NULL DEFAULT 0,
    restored     REAL,                          -- when its shot was restored on its own (Karsitut)
    UNIQUE (apply_id, seq)
);
CREATE TABLE IF NOT EXISTS meta (
    key          TEXT PRIMARY KEY,              -- 'root': the library root the database was last opened with
    value        TEXT NOT NULL
);
"""

_METRICS = ("taken", "sharp", "sharp_global", "clip_hi", "clip_lo", "dhash", "hist", "error", "faces", "face_sharp")
_JSON = {"hist", "exif"}
UNSET: Any = object()  # decide(): leave the field as it is


def default_db_path(root: Path) -> Path:
    """State database of ``karsija serve``: outside the library, one file per library root.

    ``$XDG_DATA_HOME/karsija/<first 16 hex of sha256(resolved root)>.sqlite``, by default under ``~/.local/share``.
    """
    base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    digest = hashlib.sha256(str(root.resolve()).encode()).hexdigest()[:16]
    return base / "karsija" / f"{digest}.sqlite"


def stored_root(path: Path) -> str | None:
    """The library root a database was last opened with, read without changing it: ``meta.root``, or in a database
    from before schema 6 the part of a shot's key before its event folder. None if it does not tell."""
    try:
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    except sqlite3.Error:
        return None
    try:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "meta" in tables:
            row = db.execute("SELECT value FROM meta WHERE key = 'root'").fetchone()
            return row[0] if row else None
        if {"shots", "events"} <= tables:
            row = db.execute(
                "SELECT s.key, e.rel_path FROM shots s JOIN events e ON e.id = s.event_id LIMIT 1"
            ).fetchone()
            if row and (i := row[0].rfind(f"/{row[1]}/")) >= 0:
                return row[0][:i] or "/"
        return None
    except sqlite3.Error:
        return None
    finally:
        db.close()


def rel_path(root: Path | None, path: str | Path) -> str:
    """``path`` relative to ``root`` as stored, or as it is when it is not under ``root`` (or there is no root)."""
    p = Path(path)
    if root is None or not p.is_absolute():
        return str(path)
    try:
        return p.relative_to(root).as_posix()
    except ValueError:
        return str(path)


def _folder_files(folder: Path) -> set[tuple[str, int, int]]:
    """``(name, size, mtime)`` of the files in an event folder and in its reject folder, as signatures have them."""
    out: set[tuple[str, int, int]] = set()
    for d in (folder, folder / REJECT_DIR):
        try:
            entries = list(os.scandir(d))
        except OSError:
            continue
        for e in entries:
            try:
                if e.is_file():
                    st = e.stat()
                    out.add((e.name, st.st_size, int(st.st_mtime)))
            except OSError:
                continue
    return out


def _sig_files(sig: str) -> set[tuple[str, int, int]]:
    """``(name, size, mtime)`` of the files in a signature."""
    out: set[tuple[str, int, int]] = set()
    for part in sig.split("|")[1:]:
        try:
            path, size, mtime = part.rsplit(":", 2)
            out.add((PurePosixPath(path).name, int(size), int(mtime)))
        except ValueError:
            continue
    return out


def _signature(files: list[tuple[str, os.stat_result]]) -> str:
    """``Store.signature`` of a shot's files, given as ``(path as stored, stat)``."""
    parts = sorted(f"{path}:{st.st_size}:{int(st.st_mtime)}" for path, st in files)
    return f"v{CACHE_VERSION}|" + "|".join(parts)


def folder_changes(root: Path, folder: Path, stored: dict[str, tuple[str, str]]) -> dict[str, int]:
    """How the shots in an event folder differ from the event's stored shots, as the next analysis would find them:
    ``new`` (not analysed, or no longer present when last analysed), ``changed`` (a file added, removed or modified
    since) and ``missing`` (present when analysed, gone now; one in the reject folder ``_karsitut/`` is not missing).

    ``stored``: ``key -> (sig, state)`` of the event's shots, the keys relative to ``root``. Reads the folder and
    its reject folder once (one ``stat`` per file, nothing is opened). Raises ``OSError`` when the folder cannot be
    listed.
    """
    stats: dict[str, os.stat_result] = {}
    with os.scandir(folder) as entries:
        for e in entries:
            try:
                if e.is_file():
                    stats[e.name] = e.stat()
            except OSError:
                continue
    try:
        with os.scandir(folder / REJECT_DIR) as entries:
            rejected = {e.name for e in entries}
    except OSError:
        rejected = set()

    # paths as the store keeps them, built from strings: pathlib per file would take seconds in a large library
    prefix = rel_path(root, folder) + "/"
    new = changed = 0
    on_disk: set[str] = set()
    for primary, files in group_shots(stats):
        key = prefix + primary
        on_disk.add(key)
        have = stored.get(key)
        if have is None or have[1] != "present":
            new += inside_root(root, [str(folder / f) for f in files])  # the analysis skips a link out of the library
        elif _signature([(prefix + f, stats[f]) for f in files]) != have[0]:
            changed += 1
    missing = sum(
        1
        for key, (_sig, state) in stored.items()
        if state == "present" and key not in on_disk and PurePosixPath(key).name not in rejected
    )
    return {"new": new, "changed": changed, "missing": missing}


class Store:
    """``root``: the library root. Paths under it are stored relative to it, and the shots and paths read come out
    absolute. Without a root (tests, tools that read the database alone) paths are stored and read as they are."""

    def __init__(self, path: Path | str, root: Path | None = None):
        self.root = root
        # the server opens one connection per request or job thread; a connection is never shared concurrently
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.execute("PRAGMA journal_mode = WAL")
        version = self.db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            self.db.close()
            raise RuntimeError(f"{path}: tietokannan versio {version} on uudempi kuin tämä karsija ({SCHEMA_VERSION})")
        if version == 1:
            self._upgrade_from_1()
        if version in (1, 2):
            self._upgrade_to_3()
        if version in (1, 2, 3):
            self._upgrade_to_4()
        if version in (1, 2, 3, 4):
            self._upgrade_to_5()
        if version in (1, 2, 3, 4, 5):
            self._upgrade_to_6()
        if version in (1, 2, 3, 4, 5, 6):
            self._upgrade_to_7()
        if version in (1, 2, 3, 4, 5, 6, 7):
            self._upgrade_to_8()
        if version in (1, 2, 3, 4, 5, 6, 7, 8):
            self._upgrade_to_9()
        self.db.executescript(SCHEMA)
        if version < SCHEMA_VERSION:
            self.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        row = self.db.execute("SELECT value FROM meta WHERE key = 'root'").fetchone()
        self.previous_root: str | None = row[0] if row else None  # the root the database was last opened with
        if root is not None and self.previous_root != str(root):
            self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('root', ?)", (str(root),))
            self.db.commit()

    def _upgrade_from_1(self) -> None:
        """Schema 2 allows ``state = 'missing'``. SQLite cannot change a CHECK constraint, so the table is rebuilt."""
        start = SCHEMA.index("CREATE TABLE IF NOT EXISTS shots")
        create = SCHEMA[start : SCHEMA.index("CREATE INDEX IF NOT EXISTS shots_event")]
        cols = ", ".join(r[1] for r in self.db.execute("PRAGMA table_info(shots)"))  # later schemas add columns
        self.db.commit()
        self.db.execute("PRAGMA foreign_keys = OFF")
        self.db.executescript(f"""
            BEGIN;
            ALTER TABLE shots RENAME TO shots_v1;
            {create}
            INSERT INTO shots ({cols}) SELECT {cols} FROM shots_v1;
            DROP TABLE shots_v1;
            COMMIT;""")
        self.db.execute("PRAGMA foreign_keys = ON")

    def _upgrade_to_3(self) -> None:
        """Schema 3 records when an event was analysed. Events with judged shots count as analysed: at the end of
        the last finished job that covered them, or at 0 (time unknown) when no job says so."""
        if "analysed_at" not in {r[1] for r in self.db.execute("PRAGMA table_info(events)")}:  # not half-upgraded
            self.db.execute("ALTER TABLE events ADD COLUMN analysed_at REAL")
        has_jobs = self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'").fetchone()
        last_job = (
            (
                "(SELECT MAX(finished) FROM jobs WHERE kind = 'analyse' AND status = 'done' "
                "AND scope IN ('all', CAST(events.id AS TEXT)))"
            )
            if has_jobs
            else "NULL"
        )
        self.db.execute(
            f"UPDATE events SET analysed_at = COALESCE({last_job}, 0) "
            "WHERE EXISTS (SELECT 1 FROM shots WHERE event_id = events.id AND auto_verdict IS NOT NULL)"
        )
        self.db.commit()

    def _upgrade_to_4(self) -> None:
        """Schema 4: stars keep a shot. Shots given stars without a decision, and such states on the undo stack (an
        undo would bring them back), become keeps; before, Space could reject them and Toteuta skipped them."""
        self.db.execute("UPDATE shots SET user_verdict = 'keep' WHERE user_verdict IS NULL AND rating BETWEEN 1 AND 5")
        if self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'decisions'").fetchone():
            for side in ("prev", "new"):
                self.db.execute(
                    f"UPDATE decisions SET {side}_user_verdict = 'keep' "
                    f"WHERE {side}_user_verdict IS NULL AND {side}_rating BETWEEN 1 AND 5"
                )
        self.db.commit()

    def _upgrade_to_5(self) -> None:
        """Schema 5 keeps the faces found in a shot and whether they ranked its group. Shots analysed before have
        ``faces`` -1 (not looked for); with a face model they are analysed again (see ``get``)."""
        have = {r[1] for r in self.db.execute("PRAGMA table_info(shots)")}
        for col, decl in (
            ("faces", "INTEGER NOT NULL DEFAULT -1"),
            ("face_sharp", "REAL NOT NULL DEFAULT 0"),
            ("face_rank", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in have:
                self.db.execute(f"ALTER TABLE shots ADD COLUMN {col} {decl}")
        self.db.commit()

    def _upgrade_to_6(self) -> None:
        """Schema 6 stores paths relative to the library root. The root they were stored under is the part of a
        shot's key before its event folder (the most common one, should they differ); paths under it lose it, any
        others stay as they are. That root becomes ``meta.root``."""
        has = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        roots: Counter[str] = Counter()
        if {"shots", "events"} <= has:
            for key, rel in self.db.execute("SELECT s.key, e.rel_path FROM shots s JOIN events e ON e.id = s.event_id"):
                if (i := key.rfind(f"/{rel}/")) >= 0:
                    roots[key[:i]] += 1
        self.db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        if not roots:
            self.db.commit()
            return
        old = roots.most_common(1)[0][0]
        prefix = old + "/"

        def strip(p: str | None) -> str | None:
            return p[len(prefix) :] if p and p.startswith(prefix) else p

        rows = self.db.execute("SELECT id, key, files, sig FROM shots").fetchall()
        self.db.executemany(
            "UPDATE shots SET key = ?, files = ?, sig = ? WHERE id = ?",
            [
                (strip(key), json.dumps([strip(f) for f in json.loads(files)]), sig.replace("|" + prefix, "|"), i)
                for i, key, files, sig in rows
            ],
        )
        if "apply_ops" in has:
            ops = self.db.execute("SELECT id, src, dst FROM apply_ops").fetchall()
            self.db.executemany(
                "UPDATE apply_ops SET src = ?, dst = ? WHERE id = ?", [(strip(s), strip(d), i) for i, s, d in ops]
            )
        if "applies" in has:
            logs = self.db.execute("SELECT id, log FROM applies").fetchall()
            self.db.executemany("UPDATE applies SET log = ? WHERE id = ?", [(strip(log), i) for i, log in logs])
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('root', ?)", (old or "/",))
        self.db.commit()

    def _upgrade_to_7(self) -> None:
        """Schema 7 records the operations of an apply whose shot was restored on its own (``apply_ops.restored``)."""
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(apply_ops)")}
        if cols and "restored" not in cols:  # no table yet: SCHEMA makes it with the column
            self.db.execute("ALTER TABLE apply_ops ADD COLUMN restored REAL")
        self.db.commit()

    def _upgrade_to_8(self) -> None:
        """Schema 8 comes with sharpness measured at a higher resolution (cache version 6), which tells slight blur
        apart better, so the scores of a group or event spread further. A stored ``rel_blur`` or ``sim_keep`` is
        carried over to the share of the new measure that cuts at about the same blur (``convert_share``);
        ``abs_blur`` means about the same as before and stays.

        Every event becomes not analysed (``analysed_at`` NULL): its stored scores are of the old measure, so
        Kirjasto offers **Analysoi** and a change of thresholds does not judge them again (``analysed_events``)
        until they are analysed again. Shots, decisions and stored verdicts stay."""
        has = {r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if "events" in has:
            self.db.execute("UPDATE events SET analysed_at = NULL")
        if "settings" not in has:
            self.db.commit()
            return
        rows = self.db.execute("SELECT key, value FROM settings WHERE key IN ('rel_blur', 'sim_keep')").fetchall()
        self.db.executemany(
            "UPDATE settings SET value = ? WHERE key = ?",
            [(json.dumps(convert_share(float(json.loads(v)))), k) for k, v in rows],
        )
        self.db.commit()

    def _upgrade_to_9(self) -> None:
        """Schema 9 keeps the rating and label of the user's own in a shot's sidecars. They are read at the next
        analysis (``refresh_xmp``), without analysing the images again."""
        if not self.db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'shots'").fetchone():
            return
        have = {r[1] for r in self.db.execute("PRAGMA table_info(shots)")}
        for col, decl in (
            ("xmp_sig", "TEXT NOT NULL DEFAULT ''"),
            ("xmp_rating", "INTEGER"),
            ("xmp_label", "TEXT NOT NULL DEFAULT ''"),
            ("xmp_error", "TEXT NOT NULL DEFAULT ''"),
        ):
            if col not in have:
                self.db.execute(f"ALTER TABLE shots ADD COLUMN {col} {decl}")
        self.db.commit()

    def to_rel(self, path: str | Path) -> str:
        """A path as stored: relative to the root when it is under it."""
        return rel_path(self.root, path)

    def to_abs(self, path: str) -> str:
        """A stored path as an absolute path (one stored absolute, or an empty one, stays as it is)."""
        return path if self.root is None or not path else str(self.root / path)

    @staticmethod
    def signature(files: list[str], root: Path | None = None, at: list[str] | None = None) -> str:
        """Cache key: path + size + mtime of every file of the shot, the path relative to ``root`` if given (as the
        store keeps it: a moved library is not analysed again). ``CACHE_VERSION`` leads it, so a shot analysed by
        an older measure is analysed again.

        ``at``: where each file is now, when that is not its path (a rejected shot in the reject folder): its size and
        mtime are read there, so a moved shot keeps the signature, and the previews, it had before the move.
        """
        return _signature([(rel_path(root, f), os.stat(now)) for f, now in zip(files, at or files, strict=True)])

    def event_id(self, rel_path: str) -> int:
        """Return the id of an event folder (``YYYY/YYYY-MM-DD...`` relative to the root), creating it if needed."""
        p = PurePosixPath(rel_path)
        self.db.execute(
            "INSERT INTO events (rel_path, year, name) VALUES (?, ?, ?) ON CONFLICT (rel_path) DO NOTHING",
            (rel_path, int(p.parts[0]), p.name),
        )
        row = self.db.execute("SELECT id FROM events WHERE rel_path = ?", (rel_path,)).fetchone()
        return int(row[0])

    def relink_renamed(self, folders: Collection[str]) -> list[tuple[str, str]]:
        """Carry the shots of event folders that are gone over to the folders they were renamed (or moved) to, with
        their decisions and applies. Returns the ``(old, new)`` folders relinked.

        ``folders``: the event folders on disk, relative to the root. An event with shots whose folder is no longer
        there was renamed to a folder without shots when at least half of its files are in that folder (or in its
        reject folder) by name, size and modification time, and no other such folder matches as well. A copy
        leaves its original in place, so it never takes the original's shots.
        """
        assert self.root is not None
        root, on_disk = self.root, set(folders)
        for attempt in range(2):  # the second time with the write lock, so two callers cannot relink at once
            with_shots = {
                rel: eid
                for eid, rel in self.db.execute(
                    "SELECT id, rel_path FROM events e WHERE EXISTS (SELECT 1 FROM shots WHERE event_id = e.id)"
                )
            }
            gone = {rel: eid for rel, eid in with_shots.items() if rel not in on_disk and not (root / rel).is_dir()}
            new = sorted(on_disk - with_shots.keys())
            if not gone or not new:
                return []
            if attempt == 0:
                self.begin_write()
        found = {rel: _folder_files(root / rel) for rel in new}
        best: dict[str, list[tuple[float, str]]] = {}  # new folder -> (score, old folder) of the events it is best for
        for old, eid in gone.items():
            files: set[tuple[str, int, int]] = set()
            for (sig,) in self.db.execute("SELECT sig FROM shots WHERE event_id = ?", (eid,)):
                files |= _sig_files(sig)
            if not files:
                continue
            ranked = sorted(((len(files & have) / len(files), rel) for rel, have in found.items()), reverse=True)
            if ranked[0][0] < 0.5 or (len(ranked) > 1 and ranked[1][0] == ranked[0][0]):
                continue  # too few files, or two folders match as well (renamed and copied): not guessed
            best.setdefault(ranked[0][1], []).append((ranked[0][0], old))
        out = []
        for rel, claims in sorted(best.items()):
            claims.sort(reverse=True)
            if len(claims) > 1 and claims[1][0] == claims[0][0]:
                continue  # two gone events match it as well
            old = claims[0][1]
            self._relink(gone[old], old, rel)
            out.append((old, rel))
        return out

    def _relink(self, old_id: int, old: str, new: str) -> None:
        """Move an event's shots and applies to the event of folder ``new``, their paths with them."""
        assert self.root is not None
        new_id = self.event_id(new)
        old_prefix, new_prefix = self.to_rel(self.root / old) + "/", self.to_rel(self.root / new) + "/"

        def move(p: str | None) -> str | None:
            return new_prefix + p[len(old_prefix) :] if p and p.startswith(old_prefix) else p

        rows = self.db.execute("SELECT id, key, files, sig FROM shots WHERE event_id = ?", (old_id,)).fetchall()
        self.db.executemany(
            "UPDATE shots SET event_id = ?, key = ?, files = ?, sig = ? WHERE id = ?",
            [
                (
                    new_id,
                    move(key),
                    json.dumps([move(f) for f in json.loads(files)]),
                    sig.replace("|" + old_prefix, "|" + new_prefix),
                    i,
                )
                for i, key, files, sig in rows
            ],
        )
        ops = self.db.execute(
            "SELECT o.id, o.src, o.dst FROM apply_ops o JOIN applies a ON a.id = o.apply_id WHERE a.event_id = ?",
            (old_id,),
        ).fetchall()
        self.db.executemany(
            "UPDATE apply_ops SET src = ?, dst = ? WHERE id = ?", [(move(s), move(d), i) for i, s, d in ops]
        )
        logs = self.db.execute("SELECT id, log FROM applies WHERE event_id = ?", (old_id,)).fetchall()
        self.db.executemany(
            "UPDATE applies SET event_id = ?, log = ? WHERE id = ?", [(new_id, move(log), i) for i, log in logs]
        )
        self.db.execute(
            "UPDATE events SET analysed_at = (SELECT analysed_at FROM events WHERE id = ?) WHERE id = ?",
            (old_id, new_id),
        )
        self.db.execute("DELETE FROM events WHERE id = ?", (old_id,))

    def get(self, key: str, sig: str) -> Shot | None:
        """Return the cached analysis of a shot if its files have not changed.

        Rows stored before EXIF metadata was kept get it read from the file here (header only, no analysis). A row
        analysed without a face model is a miss while there is one, so its faces get looked for.
        """
        row = self.db.execute(
            f"SELECT {', '.join(_METRICS)}, exif, files FROM shots WHERE key = ? AND sig = ? AND error = ''",
            (self.to_rel(key), sig),
        ).fetchone()
        if row is None:
            return None
        shot = self._shot(self.to_rel(key), row)
        if shot.faces < 0 and faces.available():
            return None
        if row[-2] is None:
            shot.exif = read_exif(shot.key, shot.files)
            self.db.execute("UPDATE shots SET exif = ? WHERE key = ?", (json.dumps(shot.exif), self.to_rel(key)))
        return shot

    def _shot(self, key: str, row: tuple[Any, ...]) -> Shot:
        """Shot from a stored key and a row of ``_METRICS + (exif, files)``, with absolute paths."""
        values = dict(zip((*_METRICS, "exif", "files"), row, strict=True))
        for k in _JSON | {"files"}:
            values[k] = json.loads(values[k]) if values[k] is not None else {}
        values["files"] = [self.to_abs(f) for f in values["files"]]
        return Shot(key=self.to_abs(key), **values)

    def put(self, event_id: int, shot: Shot, sig: str) -> None:
        """Store the metrics of an analysed shot. User decisions on an existing row are kept."""
        cols = (*_METRICS, "exif")
        self.db.execute(
            f"""INSERT INTO shots (event_id, key, files, sig, {", ".join(cols)})
                VALUES (?, ?, ?, ?, {", ".join("?" * len(cols))})
                ON CONFLICT (key) DO UPDATE SET
                    event_id = excluded.event_id, files = excluded.files, sig = excluded.sig, state = 'present',
                    {", ".join(f"{m} = excluded.{m}" for m in cols)}""",
            (
                event_id,
                self.to_rel(shot.key),
                json.dumps([self.to_rel(f) for f in shot.files]),
                sig,
                *(json.dumps(getattr(shot, c)) if c in _JSON else getattr(shot, c) for c in cols),
            ),
        )

    def event_shots(self, event_id: int, keys: set[str] | None = None) -> list[Shot]:
        """Analysed shots of an event that are still in place (not moved), optionally only the given keys, with the
        rating of the user's own in their sidecars (``own_rating``)."""
        rows = self.db.execute(
            f"SELECT key, xmp_rating, {', '.join(_METRICS)}, exif, files FROM shots "
            "WHERE event_id = ? AND state = 'present'",
            (event_id,),
        ).fetchall()
        wanted = None if keys is None else {self.to_rel(k) for k in keys}
        out = []
        for r in rows:
            if wanted is None or r[0] in wanted:
                shot = self._shot(r[0], r[2:])
                shot.own_rating = r[1]
                out.append(shot)
        return out

    def refresh_xmp(self, keys: Collection[str]) -> int:
        """Read the rating and label of the user's own from the sidecars of these shots (keys as absolute paths)
        whose sidecars changed since they were last read (``xmp_sig``: name, size and mtime of each). Returns the
        number of shots read.

        Values karsija wrote itself are not the user's own (``karsija_values``). A sidecar that cannot be read or is
        not valid XMP counts as none and its error goes into ``xmp_error``; the analysis goes on.
        """
        updates = []
        for key in keys:
            rel = self.to_rel(key)
            row = self.db.execute("SELECT files, rating, xmp_sig FROM shots WHERE key = ?", (rel,)).fetchone()
            if row is None:
                continue
            files = [self.to_abs(f) for f in json.loads(row[0])]
            found = []
            for sidecar in existing_sidecars(key, files):
                try:
                    st = sidecar.stat()
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue  # a FIFO or a device would block the analysis
                found.append((sidecar, f"{self.to_rel(sidecar)}:{st.st_size}:{st.st_mtime_ns}"))
            sig = f"x{XMP_SIG_VERSION}|" + "|".join(part for _, part in found)
            if sig == row[2]:
                continue
            ratings: list[int] = []
            labels: list[str] = []
            errors: list[str] = []
            for sidecar, part in found:
                if self.root is not None and not inside_root(self.root, [str(sidecar)]):
                    errors.append(f"{sidecar.name}: polku ei ole kirjastossa")  # a symlink out of the library
                    continue
                if int(part.rsplit(":", 2)[1]) > MAX_SIDECAR:
                    errors.append(f"{sidecar.name}: liian suuri sivutiedostoksi")
                    continue
                try:
                    text = sidecar.read_bytes().decode("utf-8")
                    rating, label = xmp_read(text)
                except (OSError, UnicodeDecodeError, XmpError) as e:
                    why = e.strerror or str(e) if isinstance(e, OSError) else str(e)
                    errors.append(f"{sidecar.name}: {why}")
                    continue
                if self.karsija_values(sidecar, text, rating, label, row[1]):
                    continue
                if rating:
                    ratings.append(rating)
                if label:
                    labels.append(label)
            updates.append(
                (sig, max(ratings) if ratings else None, labels[0] if labels else "", "; ".join(errors), rel)
            )
        self.db.executemany(
            "UPDATE shots SET xmp_sig = ?, xmp_rating = ?, xmp_label = ?, xmp_error = ? WHERE key = ?", updates
        )
        return len(updates)

    def karsija_values(
        self, sidecar: Path, text: str, rating: int | None, label: str, user_rating: int | None = None
    ) -> bool:
        """The rating and label of a sidecar are ones karsija wrote, not the user's own: none at all, a pair only
        karsija's verdicts give (``OWN_PAIRS``: 3 / Green, 1 / Yellow, -1 / Red as ``scan --write-xmp`` writes them,
        and the 5 / Green earlier versions wrote for the best), a sidecar exactly as karsija creates one for its
        values (``scan --write-xmp`` or an apply on a shot without one), the very content an apply wrote into it that
        is not restored (nor its shot on its own), or, in a sidecar such an apply last wrote and another program has
        rewritten since, values that apply would write (``user_rating``: the shot's stars in karsija)."""
        if not rating and not label:
            return True
        if (rating, label) in OWN_PAIRS:
            return True
        if rating is not None and text == new_sidecar(rating, label):
            return True
        ops = self.db.execute(
            "SELECT o.new_sha256, CASE WHEN o.restored IS NULL THEN a.status ELSE 'undone' END "
            "FROM apply_ops o JOIN applies a ON a.id = o.apply_id "
            "WHERE o.src = ? AND o.kind IN ('xmp_create', 'xmp_update') AND o.done = 1 ORDER BY a.id DESC, o.seq DESC",
            (self.to_rel(sidecar),),
        ).fetchall()
        written = [sha for sha, status in ops if status != "undone"]
        if hashlib.sha256(text.encode("utf-8")).hexdigest() in written:
            return True
        if not ops or ops[0][1] == "undone":
            return False
        ratings = {None, *(int(v) for v in OWN_RATING_VALUES if v)}
        return (rating in ratings or (rating is not None and rating == user_rating)) and label in OWN_LABEL_VALUES

    def mark_missing(self, event_id: int, on_disk: set[str]) -> None:
        """After scanning an event folder: shots not found are ``missing`` and lose their group and suggestion,
        missing shots that are back are ``present`` again, and so are moved shots put back into the folder by hand (an
        unchanged file is a cache hit, which would not store it again). Moved shots not in the folder are left alone.
        """
        on_disk = {self.to_rel(k) for k in on_disk}
        rows = self.db.execute(
            "SELECT key, state FROM shots WHERE event_id = ? AND state IN ('present', 'missing', 'moved')", (event_id,)
        ).fetchall()
        self.db.executemany(
            "UPDATE shots SET state = 'missing', group_id = NULL, auto_verdict = NULL, reason = NULL, face_rank = '' "
            "WHERE key = ?",
            [(k,) for k, st in rows if st == "present" and k not in on_disk],
        )
        self.db.executemany(
            "UPDATE shots SET state = 'present' WHERE key = ?",
            [(k,) for k, st in rows if st in ("missing", "moved") and k in on_disk],
        )

    def save_verdicts(self, shots: list[Shot]) -> None:
        """Store group and automatic verdict of judged shots. Shots in no group (errors) get ``group_id`` NULL."""
        self.db.executemany(
            "UPDATE shots SET group_id = ?, auto_verdict = ?, reason = ?, face_rank = ? WHERE key = ?",
            [(s.group if s.group >= 0 else None, s.verdict, s.reason, s.face_rank, self.to_rel(s.key)) for s in shots],
        )

    def analysed_events(self) -> list[int]:
        """Events a server analysis has covered (``analysed_at`` set)."""
        return [r[0] for r in self.db.execute("SELECT id FROM events WHERE analysed_at IS NOT NULL ORDER BY id")]

    def mark_analysed(self, event_ids: Collection[int], when: float) -> None:
        self.db.executemany("UPDATE events SET analysed_at = ? WHERE id = ?", [(when, i) for i in event_ids])

    def mark_moved(self, keys: list[str]) -> None:
        """Record that the files of these shots were moved into the reject folder."""
        self.db.executemany("UPDATE shots SET state = 'moved' WHERE key = ?", [(self.to_rel(k),) for k in keys])

    def import_legacy_cache(self, path: Path, root: Path) -> int:
        """Copy analyses from the old ``cache.sqlite`` of karsija.py. Returns the number of shots imported.

        Its signatures carry an older cache version (``v4``), so the imported shots are analysed again on the next
        run all the same.
        Rows outside ``root`` or outside a ``YYYY/YYYY-MM-DD...`` event folder are skipped.
        """
        names = {f.name for f in fields(Shot)}
        legacy = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
        try:
            rows = legacy.execute("SELECT key, sig, data FROM shots").fetchall()
        finally:
            legacy.close()
        imported = 0
        for key, sig, data in rows:
            try:
                rel = Path(key).parent.relative_to(root)
            except ValueError:
                continue
            if len(rel.parts) != 2 or not re.fullmatch(r"\d{4}", rel.parts[0]) or not EVENT_DIR_RE.match(rel.parts[1]):
                continue
            shot = Shot(**{k: v for k, v in json.loads(data).items() if k in names})
            if self.db.execute("SELECT 1 FROM shots WHERE key = ?", (self.to_rel(key),)).fetchone():
                continue
            if self.root is not None:  # its signatures have absolute paths
                sig = sig.replace(f"|{str(self.root).rstrip('/')}/", "|")
            self.put(self.event_id(rel.as_posix()), shot, sig)
            imported += 1
        return imported

    def get_settings(self) -> dict[str, float]:
        """Stored settings only; see ``settings()`` for the values in effect."""
        return {k: json.loads(v) for k, v in self.db.execute("SELECT key, value FROM settings")}

    def settings(self) -> dict[str, float]:
        """Grouping and judging thresholds in effect: the defaults overridden by the stored values."""
        stored = self.get_settings()
        return {k: stored.get(k, v) for k, v in DEFAULT_SETTINGS.items()}

    def set_settings(self, values: dict[str, float | None]) -> None:
        """Store settings; ``None`` removes the stored value, so the default applies again."""
        self.db.executemany(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            [(k, json.dumps(v)) for k, v in values.items() if v is not None],
        )
        self.db.executemany("DELETE FROM settings WHERE key = ?", [(k,) for k, v in values.items() if v is None])

    # ----------------------------------------------------------------------- #
    # Decisions
    # ----------------------------------------------------------------------- #
    def decide(self, changes: list[tuple[int, Any, Any]]) -> int:
        """Record user decisions ``(shot_id, user_verdict, rating)`` as one undoable batch; ``UNSET`` keeps a field.

        Returns the batch number.
        """
        self.begin_write()
        now = time.time()
        batch = int(self.db.execute("SELECT COALESCE(MAX(batch), 0) + 1 FROM decisions").fetchone()[0])
        for shot_id, verdict, rating in changes:
            prev_verdict, prev_rating, prev_at = self.db.execute(
                "SELECT user_verdict, rating, decided_at FROM shots WHERE id = ?", (shot_id,)
            ).fetchone()
            new_verdict = prev_verdict if verdict is UNSET else verdict
            new_rating = prev_rating if rating is UNSET else rating
            self.db.execute(
                "UPDATE shots SET user_verdict = ?, rating = ?, decided_at = ? WHERE id = ?",
                (new_verdict, new_rating, now, shot_id),
            )
            self.db.execute(
                """INSERT INTO decisions (shot_id, prev_user_verdict, prev_rating, prev_decided_at,
                                          new_user_verdict, new_rating, batch, ts)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (shot_id, prev_verdict, prev_rating, prev_at, new_verdict, new_rating, batch, now),
            )
        return batch

    def begin_write(self) -> None:
        """Take the write lock now, so that what is read next cannot change before the transaction commits (e.g.
        two requests reading the same last batch, or a job judging with settings a request is changing)."""
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")

    def undo(self) -> tuple[int | None, list[int]]:
        """Undo the last decision batch. Returns the batch number and the ids of the shots restored."""
        self.begin_write()
        row = self.db.execute("SELECT MAX(batch) FROM decisions").fetchone()
        if row[0] is None:
            return None, []
        batch = int(row[0])
        rows = self.db.execute(
            "SELECT id, shot_id, prev_user_verdict, prev_rating, prev_decided_at FROM decisions "
            "WHERE batch = ? ORDER BY id DESC",
            (batch,),
        ).fetchall()
        for _id, shot_id, verdict, rating, decided_at in rows:  # newest first, so the oldest state wins
            self.db.execute(
                "UPDATE shots SET user_verdict = ?, rating = ?, decided_at = ? WHERE id = ?",
                (verdict, rating, decided_at, shot_id),
            )
        self.db.execute("DELETE FROM decisions WHERE batch = ?", (batch,))
        return batch, sorted({r[1] for r in rows})

    def forget_decisions(self, shot_ids: Collection[int]) -> None:
        """Take these shots' decisions off the undo stack (they stay in ``shots``)."""
        self.db.executemany("DELETE FROM decisions WHERE shot_id = ?", [(i,) for i in shot_ids])

    # ----------------------------------------------------------------------- #
    # Jobs
    # ----------------------------------------------------------------------- #
    def create_job(self, kind: str, scope: str) -> int:
        cur = self.db.execute("INSERT INTO jobs (kind, scope) VALUES (?, ?)", (kind, scope))
        return int(cur.lastrowid or 0)

    def update_job(self, job_id: int, **values: Any) -> None:
        cols = [c for c in values if c in ("total", "done", "status", "error", "started", "finished")]
        self.db.execute(
            f"UPDATE jobs SET {', '.join(f'{c} = ?' for c in cols)} WHERE id = ?",
            (*(values[c] for c in cols), job_id),
        )

    def job(self, job_id: int) -> dict[str, Any] | None:
        cur = self.db.execute(
            "SELECT id, kind, scope, total, done, status, error, started, finished FROM jobs WHERE id = ?", (job_id,)
        )
        row = cur.fetchone()
        return dict(zip((d[0] for d in cur.description), row, strict=True)) if row else None

    def fail_unfinished_jobs(self) -> None:
        """Mark jobs of a previous server run that never finished."""
        self.db.execute(
            "UPDATE jobs SET status = 'failed', error = 'keskeytyi: palvelin pysäytettiin kesken analyysin', "
            "finished = ? WHERE status IN ('queued', 'running')",
            (time.time(),),
        )

    def commit(self) -> None:
        self.db.commit()

    def close(self) -> None:
        self.db.close()
