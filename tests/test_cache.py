from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

import pytest
from conftest import T0, save_jpeg, texture

from karsija import cache
from karsija.cli import main
from karsija.previews import preview_path
from karsija.store import Store

OLD = time.time() - 3 * 24 * 3600  # mtime of previews made days ago


def make_library(base: Path, names: list[str]) -> Path:
    event = base / "2025" / "2025-06-01-x"
    event.mkdir(parents=True)
    for i, name in enumerate(names):
        save_jpeg(event / name, texture(i, 64, 48), T0)
    return base


def preview_of(cache_dir: Path, files: list[Path], size: str = "grid", data: bytes = b"x" * 1000) -> Path:
    """A fake preview of the shot of ``files`` (in ``<root>/YYYY/<event>/``) as they are now, made days ago, named as
    the server names it: by the signature relative to the resolved root."""
    root = files[0].resolve().parents[2]
    dest = preview_path(cache_dir, Store.signature([str(f.resolve()) for f in files], root), size)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)
    os.utime(dest, (OLD, OLD))
    return dest


def aged(path: Path, data: bytes = b"x" * 1000, mtime: float = OLD) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def setup(tmp_path: Path) -> dict[str, Any]:
    """Two libraries sharing one preview folder, with used, stale and foreign files in it."""
    previews = tmp_path / "previews"
    a = make_library(tmp_path / "a", ["a1.jpg", "a2.jpg", "gone.jpg"])
    b = make_library(tmp_path / "b", ["b1.jpg"])
    ev_a, ev_b = a / "2025" / "2025-06-01-x", b / "2025" / "2025-06-01-x"
    gone = preview_of(previews, [ev_a / "gone.jpg"])
    (ev_a / "gone.jpg").unlink()
    changed = [preview_of(previews, [ev_a / "a2.jpg"], size) for size in ("grid", "full")]
    os.utime(ev_a / "a2.jpg", (OLD - 100, OLD - 100))  # a changed file: its old previews are stale
    used = [
        preview_of(previews, [ev_a / "a1.jpg"]),
        preview_of(previews, [ev_a / "a1.jpg"], "full"),
        preview_of(previews, [ev_a / "a2.jpg"]),
        preview_of(previews, [ev_b / "b1.jpg"]),
    ]
    old_temp = aged(previews / f".{'0' * 32}-full-abc.tmp")
    fresh_temp = aged(previews / f".{'1' * 32}-full-abc.tmp", mtime=time.time())
    just_made = aged(previews / f"{'2' * 32}-grid.jpg", mtime=time.time())  # a running server made it just now
    foreign = [
        aged(previews / "notes.jpg"),
        aged(previews / f"{'3' * 32}-thumb.jpg"),
        aged(previews / f"{'4' * 32}-grid.jpeg"),
        aged(previews / "sub" / f"{'5' * 32}-grid.jpg"),
    ]
    link = previews / f"{'6' * 32}-grid.jpg"
    link.symlink_to(ev_b / "b1.jpg")
    cache.register_library(previews, a.resolve(), tmp_path / "a.sqlite")
    return {
        "previews": previews,
        "a": a,
        "b": b,
        "used": used,
        "stale": [gone, *changed, old_temp],
        "kept": [*used, fresh_temp, just_made, *foreign, link, ev_b / "b1.jpg"],
    }


def test_prune_dry_run_then_delete(setup: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    previews, b = setup["previews"], setup["b"]
    args = ["cache", "prune", str(b), "--previews", str(previews)]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert f"{setup['a'].resolve()} (2 kuvaa)" in out and f"{b.resolve()} (1 kuvaa)" in out
    assert "Välimuistissa 9 esikatselua (9 kt): käytössä 5 esikatselua (5 kt), käyttämättä 4 esikatselua (4 kt)." in out
    assert "Mitään ei poistettu" in out
    assert all(p.exists() for p in setup["stale"])
    assert len(cache.registered_libraries(previews)) == 1  # a dry run writes nothing

    assert main([*args, "--delete"]) == 0
    out = capsys.readouterr().out
    assert "Poistettu 4 esikatselua (4 kt). Välimuistin koko nyt 5 kt." in out
    assert not any(p.exists() for p in setup["stale"])
    assert all(p.exists() or p.is_symlink() for p in setup["kept"])
    # the library named on the command line is registered for the next prune
    assert {lib.root for lib in cache.registered_libraries(previews)} == {setup["a"].resolve(), b.resolve()}


def test_prune_counts_full_resolution_images(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """The full-resolution images cached for 100 % zoom are pruned like the other sizes."""
    previews = tmp_path / "previews"
    lib = make_library(tmp_path / "lib", ["o.jpg"])
    used = preview_of(previews, [lib / "2025" / "2025-06-01-x" / "o.jpg"], "original")
    stale = aged(previews / f"{'7' * 32}-original.jpg")
    stale_temp = aged(previews / f".{'8' * 32}-original-abc.tmp")
    assert main(["cache", "prune", str(lib), "--previews", str(previews), "--delete"]) == 0
    assert "Poistettu 2 esikatselua" in capsys.readouterr().out
    assert used.exists() and not stale.exists() and not stale_temp.exists()


def test_prune_without_a_library_removes_the_previews_of_one_not_named(
    setup: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """b is neither registered nor named: its preview counts as unused (the listing shows which libraries count)."""
    assert main(["cache", "prune", "--previews", str(setup["previews"])]) == 0
    out = capsys.readouterr().out
    assert str(setup["b"].resolve()) not in out
    assert "käyttämättä 5 esikatselua" in out


@pytest.mark.parametrize("relative", [True, False])  # as stored since schema 6, and before it
def test_prune_keeps_previews_the_database_serves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], relative: bool
) -> None:
    """A shot whose files the database groups differently from the folder listing keeps its preview."""
    lib = make_library(tmp_path / "lib", ["x.jpg", "y.jpg"])
    ev = lib / "2025" / "2025-06-01-x"
    previews = tmp_path / "p"
    pair = preview_of(previews, [ev / "x.jpg", ev / "y.jpg"])
    db = tmp_path / "db.sqlite"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE shots (files TEXT)")
        files = [str((ev / n).relative_to(lib) if relative else ev.resolve() / n) for n in ("x.jpg", "y.jpg")]
        conn.execute("INSERT INTO shots VALUES (?)", (json.dumps(files),))
    conn.close()
    cache.register_library(previews, lib.resolve(), db)
    assert main(["cache", "prune", "--previews", str(previews), "--delete"]) == 0
    assert pair.exists()
    assert "Poistettu 0 esikatselua" in capsys.readouterr().out


def test_prune_refuses_when_a_library_is_unavailable(setup: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    previews, a = setup["previews"], setup["a"]
    events = a / "2025"
    events.rename(a / "elsewhere")  # an unmounted disk leaves an empty mount point
    assert main(["cache", "prune", str(setup["b"]), "--previews", str(previews), "--delete"]) == 1
    assert "eivät ole saatavilla" in capsys.readouterr().err
    assert all(p.exists() for p in setup["stale"])

    # forgotten, its previews go and so does its registration
    assert main(["cache", "prune", str(setup["b"]), "--previews", str(previews), "--forget", str(a), "--delete"]) == 0
    assert f"{a.resolve()} (unohdetaan)" in capsys.readouterr().out
    assert not any(p.exists() for p in setup["used"][:3])
    assert setup["used"][3].exists()
    assert {lib.root for lib in cache.registered_libraries(previews)} == {setup["b"].resolve()}


def test_prune_refuses_a_named_root_that_is_not_a_folder(
    setup: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A typo in a named root says so, not that the library is unavailable (and to --forget it, which can't work)."""
    previews, typo = setup["previews"], setup["b"].parent / "bb"
    assert main(["cache", "prune", str(typo), "--previews", str(previews), "--delete"]) == 1
    err = capsys.readouterr().err
    assert f"Kansiota ei löydy: {typo.resolve()}" in err and "--forget" not in err
    assert all(p.exists() for p in setup["stale"])
    assert {lib.root for lib in cache.registered_libraries(previews)} == {setup["a"].resolve()}


def test_prune_named_root_without_events_gets_no_forget_hint(
    setup: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """--forget can't be given for a root that is also named: the hint is only for the registered ones."""
    empty = setup["b"].parent / "empty"
    empty.mkdir()
    assert main(["cache", "prune", str(empty), "--previews", str(setup["previews"]), "--delete"]) == 1
    err = capsys.readouterr().err
    assert "eivät ole saatavilla" in err and "--forget" not in err


@pytest.mark.skipif(os.geteuid() == 0, reason="root can list any folder")
def test_prune_refuses_when_an_event_folder_cannot_be_listed(
    setup: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """The shots of a folder that can't be listed are unknown: their previews must not count as unused."""
    event = setup["a"] / "2025" / "2025-06-01-x"
    event.chmod(0o300)  # no read: the folder is found but can't be listed
    try:
        assert main(["cache", "prune", str(setup["b"]), "--previews", str(setup["previews"]), "--delete"]) == 1
    finally:
        event.chmod(0o755)
    captured = capsys.readouterr()
    assert "ei voi lukea" in captured.err and str(event.resolve()) in captured.err
    assert "Poistettu" not in captured.out
    assert all(p.exists() for p in setup["stale"] + setup["used"])


def test_used_etags_reports_unreadable_event_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lib = make_library(tmp_path / "lib", ["x.jpg"])
    ev = (lib / "2025" / "2025-06-01-x").resolve()

    def fail(event_dir: Path) -> list[tuple[str, list[str]]]:
        raise PermissionError(13, "Permission denied", str(event_dir))

    monkeypatch.setattr(cache, "collect_shots", fail)
    etags, shots, unreadable = cache.used_etags(cache.Library(root=lib.resolve(), db=None))
    assert (etags, shots, unreadable) == (set(), 0, [ev])


def test_prune_forget_must_be_registered(setup: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> None:
    previews = setup["previews"]
    assert main(["cache", "prune", "--previews", str(previews), "--forget", str(setup["b"])]) == 1
    assert "Kirjastoa ei ole rekisteröity" in capsys.readouterr().err


def test_prune_needs_a_library(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    previews = tmp_path / "p"
    stale = aged(previews / f"{'0' * 32}-grid.jpg")
    assert main(["cache", "prune", "--previews", str(previews), "--delete"]) == 1
    assert "Anna kirjastojen juuret" in capsys.readouterr().err
    assert stale.exists()


def test_prune_without_a_preview_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["cache", "prune", "--previews", str(tmp_path / "none")]) == 0
    assert "ei poistettavaa" in capsys.readouterr().out


def test_prune_refuses_a_preview_folder_in_the_library(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lib = make_library(tmp_path / "lib", ["x.jpg"])
    stale = aged(lib / "previews" / f"{'0' * 32}-grid.jpg")
    assert main(["cache", "prune", str(lib), "--previews", str(lib / "previews"), "--delete"]) == 1
    assert "ovat sisäkkäin" in capsys.readouterr().err
    assert stale.exists()
    assert main(["cache", "prune", str(lib / "2025"), "--previews", str(lib), "--delete"]) == 1
    assert stale.exists()


def test_prune_refuses_the_undone_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    lib = make_library(tmp_path / "lib", ["x.jpg"])
    undone = tmp_path / "cache" / "karsija" / "undone"
    kept = aged(undone / f"{'0' * 32}-grid.jpg")
    assert main(["cache", "prune", str(lib), "--previews", str(undone), "--delete"]) == 1
    assert "palautuskansiossa" in capsys.readouterr().err
    assert kept.exists()


def test_registered_libraries_skips_broken_files(tmp_path: Path) -> None:
    aged(tmp_path / cache.LIBRARIES_DIR / "x.json", b"{not json")
    aged(tmp_path / cache.LIBRARIES_DIR / "y.json", b'{"db": "z"}')
    assert cache.registered_libraries(tmp_path) == []


@pytest.mark.parametrize(
    ("n", "text"), [(0, "0 t"), (999, "999 t"), (1500, "2 kt"), (734_000, "734 kt"), (1_250_000, "1,2 Mt")]
)
def test_human_size(n: int, text: str) -> None:
    assert cache.human_size(n) == text


def test_human_size_gigabytes() -> None:
    assert cache.human_size(3_400_000_000) == "3,4 Gt"
