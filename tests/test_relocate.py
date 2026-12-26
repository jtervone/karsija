"""Decisions follow the library: a moved library, a renamed event folder and a copied one (issue #34)."""

from __future__ import annotations

import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import EVENT, Library
from fastapi.testclient import TestClient

from karsija.cli import main, moved_libraries
from karsija.server import create_app
from karsija.store import Store, default_db_path

BASE = "http://127.0.0.1:8765"
RENAMED = Path("2025") / "2025-06-01-renamed"


@contextmanager
def running(root: Path, db: Path, undone: Path) -> Iterator[TestClient]:
    app = create_app(root, db, workers=2, undone_dir=undone)
    with TestClient(app, base_url=BASE) as client:
        yield client


def wait(client: TestClient, job_id: int) -> dict[str, Any]:
    deadline = time.time() + 120
    while time.time() < deadline:
        job: dict[str, Any] = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("done", "failed"):
            return job
        time.sleep(0.1)
    raise AssertionError(f"job {job_id} did not finish")


def analyse(client: TestClient, scope: Any = "all") -> dict[str, Any]:
    job = wait(client, client.post("/api/analyse", json={"scope": scope}).json()["job_id"])
    assert job["status"] == "done", job["error"]
    return job


def events(client: TestClient) -> dict[str, dict[str, Any]]:
    """Events of the library by folder."""
    return {ev["rel_path"]: ev for y in client.get("/api/library").json()["years"] for ev in y["events"]}


def shots(client: TestClient, event_id: int) -> dict[str, dict[str, Any]]:
    data = client.get(f"/api/events/{event_id}").json()
    return {s["name"]: s for g in data["groups"] for s in g["shots"]}


def decide_and_apply(client: TestClient, event_id: int) -> int:
    """Reject motion.jpg, keep sharp.jpg with 4 stars, and carry it out; returns the apply's id."""
    by_name = shots(client, event_id)
    assert client.patch(f"/api/shots/{by_name['motion.jpg']['id']}", json={"user_verdict": "reject"}).is_success
    assert client.patch(f"/api/shots/{by_name['sharp.jpg']['id']}", json={"rating": 4}).is_success
    token = client.get(f"/api/events/{event_id}/apply-plan").json()["confirm_token"]
    resp = client.post(f"/api/events/{event_id}/apply", json={"confirm_token": token})
    assert resp.status_code == 200, resp.text
    return int(resp.json()["apply"]["id"])


def assert_decisions_kept(client: TestClient, event_id: int) -> None:
    by_name = shots(client, event_id)
    assert "motion.jpg" not in by_name  # moved into the reject folder by the apply
    assert (by_name["sharp.jpg"]["user_verdict"], by_name["sharp.jpg"]["rating"]) == ("keep", 4)


@pytest.fixture
def root(library: Library, tmp_path: Path) -> Path:
    root = tmp_path / "lib"
    shutil.copytree(library.root, root)
    return root


def test_moved_library_keeps_decisions_thresholds_and_applies(root: Path, tmp_path: Path) -> None:
    db, undone = tmp_path / "karsija.sqlite", tmp_path / "undone"
    with running(root, db, undone) as client:
        analyse(client)
        event_id = events(client)[EVENT.as_posix()]["id"]
        apply_id = decide_and_apply(client, event_id)
        assert client.put("/api/settings", json={"hamming": 30}).is_success

    moved = tmp_path / "elsewhere" / "lib"
    moved.parent.mkdir()
    root.rename(moved)
    with running(moved, db, undone) as client:
        assert events(client)[EVENT.as_posix()]["id"] == event_id
        assert_decisions_kept(client, event_id)
        assert client.get("/api/settings").json()["hamming"] == 30
        assert analyse(client)["total"] == 0  # the analyses still count: nothing is analysed again
        (applied,) = client.get(f"/api/events/{event_id}/applies").json()["applies"]
        assert (applied["id"], applied["status"]) == (apply_id, "done")
        assert applied["log"] == f"{EVENT.as_posix()}/_karsitut/karsija-apply-{apply_id}.json"
        resp = client.post(f"/api/applies/{apply_id}/restore", headers={"Content-Type": "application/json"})
        assert resp.status_code == 200, resp.text
        assert (moved / EVENT / "motion.jpg").is_file()
        assert shots(client, event_id)["motion.jpg"]["user_verdict"] == "reject"


def test_renamed_event_keeps_decisions_and_applies(root: Path, tmp_path: Path) -> None:
    db, undone = tmp_path / "karsija.sqlite", tmp_path / "undone"
    with running(root, db, undone) as client:
        analyse(client)
        apply_id = decide_and_apply(client, events(client)[EVENT.as_posix()]["id"])

        (root / EVENT).rename(root / RENAMED)
        listed = events(client)
        assert list(listed) == [RENAMED.as_posix()]
        event_id = listed[RENAMED.as_posix()]["id"]
        assert analyse(client, event_id)["total"] == 0
        assert_decisions_kept(client, event_id)
        assert listed[RENAMED.as_posix()]["analysed_at"] is not None
        (applied,) = client.get(f"/api/events/{event_id}/applies").json()["applies"]
        assert applied["id"] == apply_id
        resp = client.post(f"/api/applies/{apply_id}/restore", headers={"Content-Type": "application/json"})
        assert resp.status_code == 200, resp.text
        assert (root / RENAMED / "motion.jpg").is_file()
        assert not (root / RENAMED / "_karsitut").exists()


def test_renamed_event_is_recognised_by_an_analysis_of_it(root: Path, tmp_path: Path) -> None:
    """The library view registered the new folder before the analysis: the analysis of it still relinks."""
    db, undone = tmp_path / "karsija.sqlite", tmp_path / "undone"
    with running(root, db, undone) as client:
        analyse(client)
        decide_and_apply(client, events(client)[EVENT.as_posix()]["id"])
        (root / EVENT).rename(root / RENAMED)
        store = Store(db, root.resolve())
        new_id = store.event_id(RENAMED.as_posix())  # registered without its shots, as by an older listing
        store.commit()
        store.close()
        assert analyse(client, new_id)["total"] == 0
        assert_decisions_kept(client, new_id)


def test_copied_event_does_not_take_the_decisions(root: Path, tmp_path: Path) -> None:
    db, undone = tmp_path / "karsija.sqlite", tmp_path / "undone"
    copy = Path("2025") / "2025-06-01-copy"
    with running(root, db, undone) as client:
        analyse(client)
        event_id = events(client)[EVENT.as_posix()]["id"]
        decide_and_apply(client, event_id)
        shutil.copytree(root / EVENT, root / copy)  # times kept: the files match the original's
        analyse(client)
        listed = events(client)
        assert listed[copy.as_posix()]["reviewed"] == 0
        assert listed[copy.as_posix()]["shots"] == 9  # motion.jpg is in its reject folder
        assert client.get(f"/api/events/{listed[copy.as_posix()]['id']}/applies").json()["applies"] == []
        assert_decisions_kept(client, event_id)


def test_renamed_and_copied_event_is_not_guessed(root: Path, tmp_path: Path) -> None:
    db, undone = tmp_path / "karsija.sqlite", tmp_path / "undone"
    copy = Path("2025") / "2025-06-01-copy"
    with running(root, db, undone) as client:
        analyse(client)
        decide_and_apply(client, events(client)[EVENT.as_posix()]["id"])
        (root / EVENT).rename(root / RENAMED)
        shutil.copytree(root / RENAMED, root / copy)
        analyse(client)
        listed = events(client)
        assert listed[RENAMED.as_posix()]["reviewed"] == listed[copy.as_posix()]["reviewed"] == 0


# --------------------------------------------------------------------------- #
# karsija relocate
# --------------------------------------------------------------------------- #
@pytest.fixture
def data_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    return tmp_path / "data"


def make_db(root: Path) -> Path:
    db = default_db_path(root)
    db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(db, root.resolve())
    store.set_settings({"gap": 1.5})
    store.commit()
    store.close()
    return db


def test_relocate_moves_the_database_to_the_new_root(tmp_path: Path, data_home: Path) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    (old / "2025").mkdir(parents=True)
    src = make_db(old)
    old.rename(new)
    assert moved_libraries(src.parent) == [(str(old.resolve()), src)]
    Store(default_db_path(new), new.resolve()).close()  # the empty one a server made for the new root

    assert main(["relocate", str(old), str(new)]) == 0
    assert not src.exists()
    store = Store(default_db_path(new), new.resolve())
    assert store.get_settings() == {"gap": 1.5}
    assert store.previous_root == str(new.resolve())
    store.close()
    assert moved_libraries(src.parent) == []


def test_relocate_does_not_replace_a_database_in_use(
    tmp_path: Path, data_home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    new.mkdir()
    src, dst = make_db(old), make_db(new)
    assert main(["relocate", str(old), str(new)]) == 1
    assert "on jo oma tietokanta" in capsys.readouterr().err
    assert src.exists() and dst.exists()


def test_relocate_needs_the_old_database(tmp_path: Path, data_home: Path) -> None:
    (tmp_path / "new").mkdir()
    assert main(["relocate", str(tmp_path / "old"), str(tmp_path / "new")]) == 1


def test_relocate_moves_the_preview_registration(
    tmp_path: Path, data_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from karsija import cache
    from karsija.previews import default_cache_dir

    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    old, new = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    src = make_db(old)
    previews = default_cache_dir().resolve()
    cache.register_library(previews, old.resolve(), src)
    old.rename(new)
    assert main(["relocate", str(old), str(new)]) == 0
    assert [(lib.root, lib.db) for lib in cache.registered_libraries(previews)] == [
        (new.resolve(), default_db_path(new))
    ]
