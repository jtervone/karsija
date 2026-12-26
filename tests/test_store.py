from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict
from pathlib import Path

import pytest
from conftest import EXIF_META, Library

from karsija import store as store_module
from karsija.actions import xmp_set
from karsija.analysis import DEFAULT_SETTINGS, Shot
from karsija.store import (
    CACHE_VERSION,
    SCHEMA,
    SCHEMA_VERSION,
    UNSET,
    Store,
    default_db_path,
    folder_changes,
)


def make_shot(path: Path) -> Shot:
    path.write_bytes(b"jpeg")
    return Shot(
        key=str(path),
        files=[str(path)],
        taken=1.5,
        sharp=42.0,
        sharp_global=7.0,
        clip_hi=0.01,
        clip_lo=0.02,
        dhash="ab" * 32,
        hist=[0.5, 0.25],
    )


def test_cache_hit_and_miss_on_mtime_change(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    shot = make_shot(tmp_path / "a.jpg")
    sig = Store.signature(shot.files)
    event = store.event_id("2025/2025-06-01-test")
    store.put(event, shot, sig)
    store.commit()

    hit = store.get(shot.key, Store.signature(shot.files))
    assert hit == shot

    st = os.stat(shot.key)
    os.utime(shot.key, (st.st_atime, st.st_mtime + 10))
    new_sig = Store.signature(shot.files)
    assert new_sig != sig
    assert store.get(shot.key, new_sig) is None


def test_signature_covers_every_file(tmp_path: Path) -> None:
    raw, jpg = tmp_path / "a.nef", tmp_path / "a.jpg"
    raw.write_bytes(b"raw")
    jpg.write_bytes(b"jpeg")
    sig = Store.signature([str(raw), str(jpg)])
    assert f"{raw}:3:" in sig and f"{jpg}:4:" in sig
    jpg.write_bytes(b"longer jpeg")
    assert Store.signature([str(raw), str(jpg)]) != sig


@pytest.mark.parametrize("old", ["v4", "v5"])  # the old script's cache; RAW-only shots analysed upright
def test_older_analyses_are_misses(tmp_path: Path, old: str) -> None:
    """Sharpness is measured differently since cache version 6: no shot analysed before may be reused."""
    raw, jpg = tmp_path / "a.nef", tmp_path / "a.jpg"
    raw.write_bytes(b"raw")
    jpg.write_bytes(b"jpeg")
    assert CACHE_VERSION == 6
    for files in ([str(raw)], [str(jpg)], [str(jpg), str(raw)]):
        assert Store.signature(files).startswith(f"v{CACHE_VERSION}|")
    store = Store(tmp_path / "karsija.sqlite")
    sig = Store.signature([str(jpg), str(raw)])
    store.put(
        store.event_id("2025/2025-06-01-x"),
        Shot(key=str(raw), files=[str(jpg), str(raw)], sharp=50.0),
        sig.replace(f"v{CACHE_VERSION}|", f"{old}|", 1),
    )
    assert store.get(str(raw), sig) is None
    store.close()


def test_upgrade_to_8_carries_shares_over(tmp_path: Path) -> None:
    """Stored rel_blur and sim_keep become the shares of the new measure; abs_blur and the rest stay. Events become
    not analysed."""
    path = tmp_path / "karsija.sqlite"
    store = Store(path)
    store.set_settings({"abs_blur": 12.5, "rel_blur": 0.302, "sim_keep": 0.909, "gap": 5.0})
    event = store.event_id("2025/2025-06-01-x")
    store.put(event, Shot(key="/lib/a.jpg", files=["/lib/a.jpg"], sharp=50.0), "v5|a")
    store.mark_analysed([event], 1000.0)
    store.commit()
    store.db.execute("PRAGMA user_version = 7")  # as main's schema 7 (restored operations) left it
    store.close()

    store = Store(path)
    assert store.get_settings() == {"abs_blur": 12.5, "rel_blur": 0.067, "sim_keep": 0.722, "gap": 5.0}
    # old scores: the event is not analysed until it is analysed again, so a rejudge leaves it alone; its shots stay
    assert store.analysed_events() == []
    assert [s.sharp for s in store.event_shots(event)] == [50.0]
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    store.close()
    assert Store(path).get_settings()["rel_blur"] == 0.067  # once only


def test_put_keeps_user_decisions(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    shot = make_shot(tmp_path / "a.jpg")
    event = store.event_id("2025/2025-06-01-test")
    store.put(event, shot, "sig1")
    store.db.execute("UPDATE shots SET user_verdict = 'reject', rating = 2 WHERE key = ?", (shot.key,))

    shot.sharp = 50.0
    store.put(event, shot, "sig2")
    row = store.db.execute("SELECT sharp, sig, user_verdict, rating FROM shots WHERE key = ?", (shot.key,)).fetchone()
    assert row == (50.0, "sig2", "reject", 2)


def test_save_verdicts(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    shot = make_shot(tmp_path / "a.jpg")
    store.put(store.event_id("2025/2025-06-01-test"), shot, "sig")
    shot.group, shot.verdict, shot.reason = 3, "best", "2 samankaltaista"
    store.save_verdicts([shot])
    row = store.db.execute("SELECT group_id, auto_verdict, reason FROM shots").fetchone()
    assert row == (3, "best", "2 samankaltaista")


def test_events(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    a = store.event_id("2025/2025-06-01-test")
    assert store.event_id("2025/2025-06-01-test") == a
    b = store.event_id("2024/2024-12-24")
    assert b != a
    rows = store.db.execute("SELECT rel_path, year, name FROM events ORDER BY id").fetchall()
    assert rows == [("2025/2025-06-01-test", 2025, "2025-06-01-test"), ("2024/2024-12-24", 2024, "2024-12-24")]


def test_settings_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    store = Store(path)
    assert store.get_settings() == {}
    store.set_settings({"abs_blur": 10.0, "hamming": 40})
    store.set_settings({"abs_blur": 12.5})
    store.commit()
    store.close()
    assert Store(path).get_settings() == {"abs_blur": 12.5, "hamming": 40}


def test_mark_moved_and_back(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    shot = make_shot(tmp_path / "a.jpg")
    event = store.event_id("2025/2025-06-01-test")
    store.put(event, shot, "sig")
    store.mark_moved([shot.key])
    assert store.db.execute("SELECT state FROM shots").fetchone() == ("moved",)
    store.put(event, shot, "sig2")  # moved back and analysed again
    assert store.db.execute("SELECT state FROM shots").fetchone() == ("present",)


def test_schema_version(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    Store(path).close()
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    store.db.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    store.close()
    with pytest.raises(RuntimeError, match="uudempi"):
        Store(path)


def test_import_legacy_cache(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    event = root / "2025" / "2025-06-01-test"
    event.mkdir(parents=True)
    inside = make_shot(event / "a.jpg")
    outside = make_shot(tmp_path / "b.jpg")
    not_event = make_shot(root / "c.jpg")
    legacy = sqlite3.connect(tmp_path / "cache.sqlite")
    legacy.execute("CREATE TABLE shots (key TEXT PRIMARY KEY, sig TEXT, data TEXT)")
    for s in (inside, outside, not_event):
        d = asdict(s)
        for k in ("group", "verdict", "reason"):
            d.pop(k)
        legacy.execute("INSERT INTO shots VALUES (?, ?, ?)", (s.key, Store.signature(s.files), json.dumps(d)))
    legacy.commit()
    legacy.close()

    store = Store(tmp_path / "karsija.sqlite")
    assert store.import_legacy_cache(tmp_path / "cache.sqlite", root) == 1
    assert store.get(inside.key, Store.signature(inside.files)) == inside
    assert store.get(outside.key, Store.signature(outside.files)) is None
    assert store.db.execute("SELECT rel_path FROM events").fetchall() == [("2025/2025-06-01-test",)]


def test_exif_roundtrip_and_backfill(tmp_path: Path, library: Library) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    src = library.path("sharp.jpg")
    shot = Shot(key=str(src), files=[str(src)], exif={"iso": 400})
    sig = Store.signature(shot.files)
    store.put(store.event_id("2025/2025-06-01-test"), shot, sig)
    assert store.get(shot.key, sig) == shot

    # rows of schema 1 have no EXIF: it is read from the file on the next cache hit, without re-analysis
    store.db.execute("UPDATE shots SET exif = NULL")
    hit = store.get(shot.key, sig)
    assert hit is not None and hit.exif == {**EXIF_META, "datetime_original": "2025:06:01 12:00:00"}
    assert json.loads(store.db.execute("SELECT exif FROM shots").fetchone()[0]) == hit.exif


def without_analysed_at(schema: str) -> str:
    """Schema before version 3."""
    return re.sub(r",\n\s*analysed_at[^\n]*", "", schema)


def test_upgrade_from_schema_1(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    v1 = without_analysed_at(SCHEMA).replace("'moved', 'missing'", "'moved'")
    v1 = v1[: v1.index("CREATE TABLE IF NOT EXISTS decisions")]
    db = sqlite3.connect(path)
    db.executescript(v1 + "PRAGMA user_version = 1;")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-01-test', 2025, '2025-06-01-test')")
    db.execute("INSERT INTO shots (event_id, key, files, sig, user_verdict) VALUES (1, '/a.jpg', '[]', 's', 'keep')")
    db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("UPDATE shots SET state = 'missing'")
    db.close()

    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.db.execute("SELECT key, user_verdict FROM shots").fetchall() == [("/a.jpg", "keep")]
    store.mark_missing(1, set())
    assert store.db.execute("SELECT state FROM shots").fetchone() == ("missing",)
    assert store.create_job("analyse", "all") == 1
    assert store.db.execute("PRAGMA foreign_key_check").fetchall() == []
    assert {r[0] for r in store.db.execute("SELECT name FROM sqlite_master")} >= {"shots_event", "decisions", "jobs"}
    assert store.db.execute("SELECT analysed_at FROM events").fetchall() == [(None,)]


@pytest.fixture
def keep_analysed_at(monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave out the schema 8 step, which marks every event as not analysed, to see what the schema 3 step set."""
    monkeypatch.setattr(Store, "_upgrade_to_8", lambda self: None)


@pytest.mark.usefixtures("keep_analysed_at")
def test_upgrade_from_schema_1_without_jobs(tmp_path: Path) -> None:
    """A judged event of a schema-1 database without a jobs table counts as analysed, time unknown."""
    path = tmp_path / "karsija.sqlite"
    v1 = without_analysed_at(SCHEMA).replace("'moved', 'missing'", "'moved'")
    db = sqlite3.connect(path)
    db.executescript(v1[: v1.index("CREATE TABLE IF NOT EXISTS decisions")] + "PRAGMA user_version = 1;")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-01-test', 2025, '2025-06-01-test')")
    db.execute("INSERT INTO shots (event_id, key, files, sig, auto_verdict) VALUES (1, '/a.jpg', '[]', 's', 'best')")
    db.commit()
    db.close()
    assert Store(path).db.execute("SELECT analysed_at FROM events").fetchall() == [(0,)]


def test_upgrade_from_schema_2_ends_not_analysed(tmp_path: Path) -> None:
    """All the way to schema 8, an event judged before is not analysed: its scores are of the old measure."""
    path = tmp_path / "karsija.sqlite"
    db = sqlite3.connect(path)
    db.executescript(without_analysed_at(SCHEMA) + "PRAGMA user_version = 2;")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-01-judged', 2025, '2025-06-01-judged')")
    db.execute("INSERT INTO shots (event_id, key, files, sig, auto_verdict) VALUES (1, '/a.jpg', '[]', 's', 'best')")
    db.commit()
    db.close()
    store = Store(path)
    assert store.analysed_events() == []
    assert store.db.execute("SELECT auto_verdict FROM shots").fetchall() == [("best",)]


def test_upgrade_to_schema_4_keeps_starred_shots(tmp_path: Path) -> None:
    """Stars given before they implied a keep: the shot, and the same state on the undo stack, become keeps."""
    path = tmp_path / "karsija.sqlite"
    db = sqlite3.connect(path)
    db.executescript(SCHEMA + "PRAGMA user_version = 3;")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-01-test', 2025, '2025-06-01-test')")
    rows = [("/a.jpg", None, 4), ("/b.jpg", None, 0), ("/c.jpg", "reject", 2), ("/d.jpg", None, None)]
    db.executemany(
        "INSERT INTO shots (event_id, key, files, sig, user_verdict, rating) VALUES (1, ?, '[]', 's', ?, ?)", rows
    )
    db.execute(
        "INSERT INTO decisions (shot_id, prev_user_verdict, prev_rating, new_user_verdict, new_rating, batch, ts) "
        "VALUES (1, NULL, NULL, NULL, 4, 1, 0), (2, NULL, 3, NULL, 0, 2, 0)"
    )
    db.commit()
    db.close()

    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.db.execute("SELECT key, user_verdict, rating FROM shots ORDER BY id").fetchall() == [
        ("/a.jpg", "keep", 4),
        ("/b.jpg", None, 0),
        ("/c.jpg", "reject", 2),
        ("/d.jpg", None, None),
    ]
    assert store.db.execute(
        "SELECT prev_user_verdict, prev_rating, new_user_verdict, new_rating FROM decisions ORDER BY id"
    ).fetchall() == [(None, None, "keep", 4), ("keep", 3, None, 0)]


@pytest.mark.usefixtures("keep_analysed_at")
def test_upgrade_from_schema_2(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    db = sqlite3.connect(path)
    db.executescript(without_analysed_at(SCHEMA) + "PRAGMA user_version = 2;")
    for name in ("2025-06-01-judged", "2025-06-02-not-judged", "2025-06-03-empty"):
        db.execute("INSERT INTO events (rel_path, year, name) VALUES (?, 2025, ?)", (f"2025/{name}", name))
    db.execute("INSERT INTO shots (event_id, key, files, sig, auto_verdict) VALUES (1, '/a.jpg', '[]', 's', 'best')")
    db.execute("INSERT INTO shots (event_id, key, files, sig) VALUES (2, '/b.jpg', '[]', 's')")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-04-no-job', 2025, '2025-06-04-no-job')")
    db.execute("INSERT INTO shots (event_id, key, files, sig, auto_verdict) VALUES (4, '/c.jpg', '[]', 's', 'keep')")
    db.execute("INSERT INTO jobs (kind, scope, status, finished) VALUES ('analyse', '1', 'done', 100)")
    db.execute("INSERT INTO jobs (kind, scope, status, finished) VALUES ('analyse', '1', 'done', 200)")
    db.execute("INSERT INTO jobs (kind, scope, status, finished) VALUES ('analyse', '1', 'failed', 300)")
    db.execute("INSERT INTO jobs (kind, scope, status, finished) VALUES ('analyse', '2', 'done', 150)")
    db.commit()
    db.close()

    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    analysed = store.db.execute("SELECT name, analysed_at FROM events ORDER BY id").fetchall()
    # the end of the last finished job that covered the event; 0 when no job tells
    assert analysed == [
        ("2025-06-01-judged", 200),
        ("2025-06-02-not-judged", None),
        ("2025-06-03-empty", None),
        ("2025-06-04-no-job", 0),
    ]
    store.close()
    assert Store(path).db.execute("SELECT COUNT(*) FROM events").fetchone() == (4,)  # reopening does not upgrade again


def test_mark_analysed(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    a, b = store.event_id("2025/2025-06-01-a"), store.event_id("2025/2025-06-02-b")
    store.mark_analysed({a}, 123.0)
    assert store.db.execute("SELECT id, analysed_at FROM events ORDER BY id").fetchall() == [(a, 123.0), (b, None)]


def test_mark_missing(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    event = store.event_id("2025/2025-06-01-test")
    a, b, c = (make_shot(tmp_path / n) for n in ("a.jpg", "b.jpg", "c.jpg"))
    for s in (a, b, c):
        store.put(event, s, "sig")
        s.group, s.verdict, s.reason = 1, "keep", ""
    store.save_verdicts([a, b, c])
    store.mark_moved([c.key])
    state = lambda: store.db.execute("SELECT state, group_id, auto_verdict FROM shots ORDER BY id").fetchall()  # noqa: E731

    store.mark_missing(event, {a.key})
    assert state() == [("present", 1, "keep"), ("missing", None, None), ("moved", 1, "keep")]
    assert [s.key for s in store.event_shots(event)] == [a.key]
    store.mark_missing(event, {a.key, b.key})
    assert state()[1] == ("present", None, None)
    store.mark_missing(event, {a.key, b.key, c.key})  # moved back into the folder by hand
    assert state()[2] == ("present", 1, "keep")


def test_settings_in_effect(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    assert store.settings() == DEFAULT_SETTINGS
    store.set_settings({"gap": 5.0})
    assert store.settings() == {**DEFAULT_SETTINGS, "gap": 5.0}


def test_decide_and_undo(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    event = store.event_id("2025/2025-06-01-test")
    ids = []
    for name in ("a.jpg", "b.jpg"):
        store.put(event, make_shot(tmp_path / name), "sig")
        ids.append(store.db.execute("SELECT id FROM shots WHERE key = ?", (str(tmp_path / name),)).fetchone()[0])
    state = lambda: store.db.execute("SELECT user_verdict, rating FROM shots ORDER BY id").fetchall()  # noqa: E731

    assert store.decide([(ids[0], "keep", 4)]) == 1
    assert store.decide([(ids[0], "reject", UNSET), (ids[1], UNSET, 2)]) == 2
    assert state() == [("reject", 4), (None, 2)]
    assert store.undo() == (2, ids)
    assert state() == [("keep", 4), (None, None)]
    assert store.undo() == (1, [ids[0]])
    assert state() == [(None, None), (None, None)]
    assert store.db.execute("SELECT decided_at FROM shots WHERE decided_at IS NOT NULL").fetchall() == []
    assert store.undo() == (None, [])


def test_same_shot_twice_in_a_batch_undoes_to_the_first_state(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    store.put(store.event_id("2025/2025-06-01-test"), make_shot(tmp_path / "a.jpg"), "sig")
    store.decide([(1, "keep", UNSET), (1, "reject", 1)])
    store.undo()
    assert store.db.execute("SELECT user_verdict, rating FROM shots").fetchone() == (None, None)


def test_jobs(tmp_path: Path) -> None:
    store = Store(tmp_path / "karsija.sqlite")
    a, b = store.create_job("analyse", "all"), store.create_job("analyse", "3")
    store.update_job(a, status="done", total=2, done=2, finished=1.0, ignored="x")
    job = store.job(a)
    assert job is not None and (job["status"], job["total"], job["done"]) == ("done", 2, 2)
    store.fail_unfinished_jobs()
    assert [store.job(i)["status"] for i in (a, b)] == ["done", "failed"]  # type: ignore[index]
    assert store.job(99) is None


def test_default_db_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    path = default_db_path(tmp_path / "lib")
    assert path.parent == tmp_path / "data" / "karsija" and path.suffix == ".sqlite"
    assert default_db_path(tmp_path / "lib" / ".." / "lib") == path
    assert default_db_path(tmp_path / "other") != path
    monkeypatch.delenv("XDG_DATA_HOME")
    assert default_db_path(tmp_path / "lib").parent == Path.home() / ".local" / "share" / "karsija"


def test_settings_cleared_back_to_default(tmp_path: Path) -> None:
    store = Store(tmp_path / "k.sqlite")
    store.set_settings({"gap": 5.0, "hamming": 20})
    store.set_settings({"gap": None})
    assert store.get_settings() == {"hamming": 20}
    assert store.settings() == {**DEFAULT_SETTINGS, "hamming": 20}


def test_upgrade_to_6_stores_paths_relative_to_the_root(tmp_path: Path) -> None:
    """A schema 5 database has absolute paths: after the upgrade they are relative, so the moved library is found."""
    old = tmp_path / "old"
    event = old / "2025" / "2025-06-01-x"
    event.mkdir(parents=True)
    path = tmp_path / "karsija.sqlite"
    store = Store(path)  # without a root, paths are stored as they are given: absolute, as schema 5 had them
    event_id = store.event_id("2025/2025-06-01-x")
    shot = make_shot(event / "a.jpg")
    store.put(event_id, shot, Store.signature(shot.files))
    store.db.execute("UPDATE shots SET user_verdict = 'reject'")
    rejects = event / "_karsitut"
    outside = tmp_path / "undone" / "2" / "karsija-apply-2.json"
    store.db.execute(
        "INSERT INTO applies (event_id, status, log, started) VALUES (?, 'done', ?, 0), (?, 'undone', ?, 0)",
        (event_id, str(rejects / "karsija-apply-1.json"), event_id, str(outside)),
    )
    store.db.execute(
        "INSERT INTO apply_ops (apply_id, seq, kind, shot_id, src, dst) VALUES (1, 0, 'move', 1, ?, ?)",
        (shot.key, str(rejects / "a.jpg")),
    )
    store.set_settings({"gap": 1.5})
    store.db.execute("DROP TABLE meta")
    store.db.execute("PRAGMA user_version = 5")
    store.commit()
    store.close()

    new = tmp_path / "new"
    old.rename(new)
    store = Store(path, new)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.previous_root == str(old)
    assert store.db.execute("SELECT value FROM meta WHERE key = 'root'").fetchone() == (str(new),)
    key, files, sig = store.db.execute("SELECT key, files, sig FROM shots").fetchone()
    assert (key, json.loads(files)) == ("2025/2025-06-01-x/a.jpg", ["2025/2025-06-01-x/a.jpg"])
    moved = str(new / "2025" / "2025-06-01-x" / "a.jpg")
    assert sig == Store.signature([moved], new)
    hit = store.get(moved, Store.signature([moved], new))  # not analysed again after the move
    assert hit is not None and hit.key == moved and hit.files == [moved] and hit.sharp == 42.0
    assert store.db.execute("SELECT src, dst FROM apply_ops").fetchone() == (
        "2025/2025-06-01-x/a.jpg",
        "2025/2025-06-01-x/_karsitut/a.jpg",
    )
    assert store.db.execute("SELECT log FROM applies ORDER BY id").fetchall() == [
        ("2025/2025-06-01-x/_karsitut/karsija-apply-1.json",),
        (str(outside),),  # outside the library: stays absolute
    ]
    assert store.db.execute("SELECT user_verdict FROM shots").fetchone() == ("reject",)
    assert store.get_settings() == {"gap": 1.5}
    store.close()


def test_store_with_a_root_keeps_paths_relative(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    (root / "2025" / "2025-06-01-x").mkdir(parents=True)
    shot = make_shot(root / "2025" / "2025-06-01-x" / "a.jpg")
    store = Store(tmp_path / "karsija.sqlite", root)
    event_id = store.event_id("2025/2025-06-01-x")
    store.put(event_id, shot, Store.signature(shot.files, root))
    assert store.db.execute("SELECT key, files FROM shots").fetchone() == (
        "2025/2025-06-01-x/a.jpg",
        '["2025/2025-06-01-x/a.jpg"]',
    )
    (got,) = store.event_shots(event_id, {shot.key})
    assert (got.key, got.files) == (shot.key, shot.files)
    shot.verdict, shot.group = "blurry", 0
    store.save_verdicts([shot])
    store.mark_missing(event_id, set())
    assert store.db.execute("SELECT auto_verdict, state FROM shots").fetchone() == (None, "missing")
    store.mark_missing(event_id, {shot.key})
    store.mark_moved([shot.key])
    assert store.db.execute("SELECT state FROM shots").fetchone() == ("moved",)
    assert store.to_abs("/elsewhere/x.json") == "/elsewhere/x.json"
    assert store.to_rel("/elsewhere/x.json") == "/elsewhere/x.json"


# --------------------------------------------------------------------------- #
# Ratings and labels of other programs in the sidecars
# --------------------------------------------------------------------------- #
FIXTURES = Path(__file__).parent / "fixtures"


def sidecar_values(store: Store, key: str) -> tuple[int | None, str, str]:
    return store.db.execute("SELECT xmp_rating, xmp_label, xmp_error FROM shots WHERE key = ?", (key,)).fetchone()


@pytest.fixture
def xmp_lib(tmp_path: Path) -> tuple[Store, Path, Path]:
    root = tmp_path / "lib"
    event = root / "2025" / "2025-06-01-x"
    event.mkdir(parents=True)
    store = Store(tmp_path / "karsija.sqlite", root)
    event_id = store.event_id("2025/2025-06-01-x")
    for name in ("a.jpg", "b.jpg"):
        shot = make_shot(event / name)
        store.put(event_id, shot, Store.signature(shot.files, root))
    store.commit()
    return store, root, event


def test_refresh_xmp_reads_the_users_own_values(xmp_lib: tuple[Store, Path, Path]) -> None:
    store, _root, event = xmp_lib
    (event / "a.jpg.xmp").write_bytes((FIXTURES / "darktable.nef.xmp").read_bytes())  # 1 star
    (event / "a.xmp").write_bytes((FIXTURES / "digikam.xmp").read_bytes())  # 2 stars, Blue
    keys = [str(event / "a.jpg"), str(event / "b.jpg")]
    assert store.refresh_xmp(keys) == 2
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg") == (2, "Blue", "")  # the highest rating of the two
    assert sidecar_values(store, "2025/2025-06-01-x/b.jpg") == (None, "", "")
    shots = {Path(s.key).name: s for s in store.event_shots(1)}
    assert (shots["a.jpg"].own_rating, shots["b.jpg"].own_rating) == (2, None)


def test_refresh_xmp_reads_only_changed_sidecars(
    xmp_lib: tuple[Store, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _root, event = xmp_lib
    sidecar = event / "a.xmp"
    sidecar.write_bytes((FIXTURES / "digikam.xmp").read_bytes())
    keys = [str(event / "a.jpg"), str(event / "b.jpg")]
    assert store.refresh_xmp(keys) == 2
    assert store.refresh_xmp(keys) == 0  # nothing changed: nothing read

    sidecar.write_text(sidecar.read_text().replace('xmp:Rating="2"', 'xmp:Rating="5"').replace("Blue", "Purple"))
    st = sidecar.stat()
    os.utime(sidecar, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
    assert store.refresh_xmp(keys) == 1
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg") == (5, "Purple", "")

    sidecar.unlink()
    assert store.refresh_xmp(keys) == 1
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg") == (None, "", "")


def test_refresh_xmp_survives_an_invalid_sidecar(xmp_lib: tuple[Store, Path, Path]) -> None:
    store, _root, event = xmp_lib
    (event / "a.jpg.xmp").write_text("<x:xmpmeta xmlns:x='adobe:ns:meta/'><broken></x:xmpmeta>")
    (event / "a.xmp").write_bytes((FIXTURES / "digikam.xmp").read_bytes())
    (event / "b.xmp").write_bytes(b"\xff\xfe not utf-8")
    assert store.refresh_xmp([str(event / "a.jpg"), str(event / "b.jpg")]) == 2
    rating, label, error = sidecar_values(store, "2025/2025-06-01-x/a.jpg")
    assert (rating, label) == (2, "Blue") and error.startswith("a.jpg.xmp: virheellinen XML")
    rating, label, error = sidecar_values(store, "2025/2025-06-01-x/b.jpg")
    assert (rating, label) == (None, "") and error.startswith("b.xmp: ")


def test_refresh_xmp_reads_no_sidecar_outside_the_library(xmp_lib: tuple[Store, Path, Path], tmp_path: Path) -> None:
    store, _root, event = xmp_lib
    outside = tmp_path / "outside.xmp"
    outside.write_bytes((FIXTURES / "digikam.xmp").read_bytes())
    (event / "a.xmp").symlink_to(outside)
    store.refresh_xmp([str(event / "a.jpg")])
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg") == (None, "", "a.xmp: polku ei ole kirjastossa")


def write_xmp(path: Path, rating: int, label: str = "") -> str:
    text = (FIXTURES / "digikam.xmp").read_text().replace('xmp:Rating="2"', f'xmp:Rating="{rating}"')
    text = text.replace('xmp:Label="Blue"', f'xmp:Label="{label}"' if label else "")
    path.write_text(text)
    return text


def test_values_karsija_writes_are_not_the_users_own(xmp_lib: tuple[Store, Path, Path]) -> None:
    store, _root, event = xmp_lib
    a, b = event / "a.xmp", event / "b.xmp"
    keys = [str(event / "a.jpg"), str(event / "b.jpg")]

    # what scan --write-xmp writes for a blurry shot, and for a similar one
    write_xmp(a, -1, "Red")
    write_xmp(b, 1, "Yellow")
    store.refresh_xmp(keys)
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (None, "")
    assert sidecar_values(store, "2025/2025-06-01-x/b.jpg")[:2] == (None, "")

    # an apply wrote the user's 4 stars of karsija into a.xmp: its very content is karsija's
    text = write_xmp(a, 4, "Green")
    store.db.execute("UPDATE shots SET rating = 4, user_verdict = 'keep' WHERE key = '2025/2025-06-01-x/a.jpg'")
    store.db.execute("INSERT INTO applies (id, event_id, status, started) VALUES (1, 1, 'done', 0)")
    store.db.execute(
        "INSERT INTO apply_ops (apply_id, seq, kind, shot_id, src, new_sha256, done) "
        "VALUES (1, 0, 'xmp_update', 1, '2025/2025-06-01-x/a.xmp', ?, 1)",
        (hashlib.sha256(text.encode()).hexdigest(),),
    )
    store.refresh_xmp(keys)
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (None, "")

    # another program rewrote it with the same values: still karsija's
    a.write_text(text.replace("<dc:subject>", "<!-- rewritten --><dc:subject>"))
    store.refresh_xmp(keys)
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (None, "")

    # ... the user changed the stars there: the user's own
    write_xmp(a, 2, "Green")
    store.refresh_xmp(keys)
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (2, "Green")

    # the apply restored: what it wrote is the user's own again, should the same content be there
    store.db.execute("UPDATE applies SET status = 'undone'")
    a.write_text(text)
    store.refresh_xmp(keys)
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (4, "Green")


def test_upgrade_to_9_adds_the_sidecar_columns(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    db = sqlite3.connect(path)
    schema = re.sub(r",\s*xmp_sig[^;]*?xmp_error\s+TEXT NOT NULL DEFAULT ''\s+-- [^\n]*\n", "\n", SCHEMA)
    assert "xmp_sig" not in schema
    db.executescript(schema)
    db.execute("INSERT INTO events (id, rel_path, year, name) VALUES (1, '2025/2025-06-01-x', 2025, 'x')")
    db.execute("INSERT INTO shots (event_id, key, files, sig) VALUES (1, '2025/2025-06-01-x/a.jpg', '[]', 's')")
    db.execute("PRAGMA user_version = 8")
    db.commit()
    db.close()
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.db.execute("SELECT xmp_sig, xmp_rating, xmp_label, xmp_error FROM shots").fetchone() == (
        "",
        None,
        "",
        "",
    )
    store.close()


def test_a_sidecar_karsija_created_is_not_the_users_own(xmp_lib: tuple[Store, Path, Path]) -> None:
    """scan --write-xmp writes 3 without a label for a keep: in a sidecar it created, that is recognised."""
    store, _root, event = xmp_lib
    xmp_set(event / "a.jpg", 3, "")
    xmp_set(event / "b.jpg", 4, "Purple")
    store.refresh_xmp([str(event / "a.jpg"), str(event / "b.jpg")])
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (None, "")
    # the same values in a sidecar of another program's: the user's own
    write_xmp(event / "a.xmp", 3)
    store.refresh_xmp([str(event / "a.jpg")])
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (3, "")


def test_refresh_xmp_passes_over_odd_and_huge_files(
    xmp_lib: tuple[Store, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    store, _root, event = xmp_lib
    os.mkfifo(event / "a.xmp")  # reading it would block
    (event / "b.xmp").write_bytes((FIXTURES / "digikam.xmp").read_bytes())
    monkeypatch.setattr(store_module, "MAX_SIDECAR", 100)
    assert store.refresh_xmp([str(event / "a.jpg"), str(event / "b.jpg")]) == 2
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg") == (None, "", "")
    assert sidecar_values(store, "2025/2025-06-01-x/b.jpg") == (None, "", "b.xmp: liian suuri sivutiedostoksi")


def test_folder_changes(tmp_path: Path) -> None:
    root = tmp_path / "lib"
    folder = root / "2025" / "2025-06-01-x"
    folder.mkdir(parents=True)
    for n in ["same.jpg", "edited.jpg", "paired.NEF", "deleted.jpg", "culled.jpg", "gone.jpg", "back.jpg", "moved.jpg"]:
        (folder / n).write_bytes(b"x")
    (folder / "paired.jpg").write_bytes(b"x")

    def stored(name: str, *files: str, state: str = "present") -> tuple[str, tuple[str, str]]:
        paths = [str(folder / f) for f in (files or [name])]
        return f"2025/2025-06-01-x/{name}", (Store.signature(paths, root), state)

    shots = dict(
        [
            stored("same.jpg"),
            stored("edited.jpg"),
            stored("paired.NEF", "paired.NEF"),  # its JPEG was added since
            stored("deleted.jpg"),
            stored("culled.jpg"),
            stored("gone.jpg", state="missing"),  # already missing when analysed: not counted again
            stored("back.jpg", state="missing"),  # missing then, back now: new
            stored("moved.jpg", state="moved"),  # moved by an apply: not missing, and back here it is new
        ]
    )
    for n in ["gone.jpg", "back.jpg", "moved.jpg"]:
        (folder / n).unlink()  # not here when analysed
    assert folder_changes(root, folder, shots) == {"new": 0, "changed": 1, "missing": 0}

    (folder / "new.jpg").write_bytes(b"x")
    (folder / "new.xmp").write_bytes(b"x")  # a sidecar is no shot
    (folder / ".hidden.jpg").write_bytes(b"x")
    os.utime(folder / "edited.jpg", (1, 1))
    (folder / "deleted.jpg").unlink()
    (folder / "back.jpg").write_bytes(b"x")
    (folder / "moved.jpg").write_bytes(b"x")  # restored by hand
    (folder / "_karsitut").mkdir()
    (folder / "culled.jpg").rename(folder / "_karsitut" / "culled.jpg")
    (folder / "_karsitut" / "other.jpg").write_bytes(b"x")  # what the reject folder holds is no new shot
    assert folder_changes(root, folder, shots) == {"new": 3, "changed": 2, "missing": 1}

    with pytest.raises(OSError):
        folder_changes(root, root / "2025" / "2025-06-02-gone", shots)


def test_upgrade_to_7_records_restored_operations(tmp_path: Path) -> None:
    path = tmp_path / "v6.sqlite"
    v6 = SCHEMA.replace(
        "    restored     REAL,                          -- when its shot was restored on its own (Karsitut)\n", ""
    )
    assert v6 != SCHEMA
    db = sqlite3.connect(path)
    db.executescript(v6 + "PRAGMA user_version = 6;")
    db.execute("INSERT INTO events (id, rel_path, year, name) VALUES (1, '2025/2025-06-01-x', 2025, 'x')")
    db.execute("INSERT INTO applies (id, event_id, status, started) VALUES (1, 1, 'done', 0)")
    db.execute("INSERT INTO apply_ops (apply_id, seq, kind, src, done) VALUES (1, 0, 'xmp_create', 'a.xmp', 1)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.db.execute("SELECT done, restored FROM apply_ops").fetchone() == (1, None)


def test_what_a_shot_restored_on_its_own_had_written_is_the_users_own(xmp_lib: tuple[Store, Path, Path]) -> None:
    """Karsitut restored one shot: the content its apply wrote (put back by the user, say) is no longer karsija's."""
    store, _root, event = xmp_lib
    text = write_xmp(event / "a.xmp", 4)
    store.db.execute("INSERT INTO applies (id, event_id, status, started) VALUES (1, 1, 'done', 0)")
    store.db.execute(
        "INSERT INTO apply_ops (apply_id, seq, kind, shot_id, src, new_sha256, done) "
        "VALUES (1, 0, 'xmp_update', 1, '2025/2025-06-01-x/a.xmp', ?, 1)",
        (hashlib.sha256(text.encode()).hexdigest(),),
    )
    store.refresh_xmp([str(event / "a.jpg")])
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (None, "")
    store.db.execute("UPDATE apply_ops SET restored = 1")
    store.db.execute("UPDATE shots SET xmp_sig = ''")  # the restore rewrites the sidecar: read again
    store.refresh_xmp([str(event / "a.jpg")])
    assert sidecar_values(store, "2025/2025-06-01-x/a.jpg")[:2] == (4, "")
