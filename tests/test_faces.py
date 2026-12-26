"""Face-aware sharpness: the detector wrapper, face sharpness of a shot, ranking a group by its faces, storage."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from conftest import Library

from karsija import faces
from karsija.analysis import Shot, analyse_file, directional_energy, face_sharpness, judge, sharpness
from karsija.store import SCHEMA, SCHEMA_VERSION, Store

DEFAULTS = {"abs_blur": 10.0, "rel_blur": 0.25, "sim_keep": 0.0}


# --------------------------------------------------------------------------- #
# Detector
# --------------------------------------------------------------------------- #
def test_no_model_no_faces(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(faces.MODEL_ENV, str(tmp_path / "missing.onnx"))
    assert faces.model_path() is None and not faces.available()
    assert faces.detect(np.zeros((100, 100, 3), np.uint8)) is None


def test_model_from_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    model = tmp_path / "yunet.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setenv(faces.MODEL_ENV, str(model))
    monkeypatch.setattr(faces, "_detector", lambda path: object())
    assert faces.model_path() == model and faces.available() and faces.problem() is None


def test_missing_model_names_the_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv(faces.MODEL_ENV, str(tmp_path / "typo.onnx"))
    assert faces.problem() == f"Kasvomallia ei ole: {tmp_path / 'typo.onnx'} ({faces.MODEL_ENV})"


def test_unreadable_model_is_no_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    """A Git LFS pointer saved as the model: OpenCV cannot parse it. Faces are not looked for, the shots are still
    analysed and judged by the frame, and the problem is told once."""
    from karsija.cli import main

    model = tmp_path / "pointer.onnx"
    model.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 232589\n")
    monkeypatch.setenv(faces.MODEL_ENV, str(model))
    assert not faces.available()
    problem = faces.problem()
    assert problem is not None and problem.startswith(f"Kasvomallia {model} ({faces.MODEL_ENV}) ei voi lukea: ")
    assert capsys.readouterr().err.count("kasvoja ei etsitä") == 1
    path = str(library.path("sharp.jpg"))
    shot = analyse_file(path, [path])
    assert shot.error == "" and shot.sharp > 0 and shot.faces == -1
    assert main(["faces", str(library.root)]) == 1
    assert capsys.readouterr().err.strip() == problem


def test_faces_command_tells_unreadable_model_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, library: Library, capsys: pytest.CaptureFixture[str]
) -> None:
    """`karsija faces` as the first to meet a broken model prints its problem once, not also the stderr warning."""
    from karsija.cli import main

    model = tmp_path / "fresh-pointer.onnx"
    model.write_text("version https://git-lfs.github.com/spec/v1\noid sha256:00\nsize 232589\n")
    monkeypatch.setenv(faces.MODEL_ENV, str(model))
    assert main(["faces", str(library.root)]) == 1
    err = capsys.readouterr().err
    assert err.count("ei voi lukea") == 1 and err.strip() == faces.problem()
    assert capsys.readouterr().err == ""  # already known: not told again


def test_main_faces_drops_small_faces_behind() -> None:
    assert faces.main_faces([]) == []
    big, near, far = (0, 0, 100, 100), (200, 0, 60, 60), (400, 0, 40, 40)
    assert faces.main_faces([far, big, near]) == [big, near]  # 60² ≥ 25 % of 100², 40² is not


class FakeDetector:
    def __init__(self, found: np.ndarray | None):
        self.found, self.size = found, None

    def setInputSize(self, size: tuple[int, int]) -> None:  # noqa: N802 (OpenCV's name)
        self.size = size

    def detect(self, img: np.ndarray) -> tuple[int, np.ndarray | None]:
        assert (img.shape[1], img.shape[0]) == self.size
        return 1, self.found


def fake_model(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, found: np.ndarray | None) -> FakeDetector:
    model = tmp_path / "yunet.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setenv(faces.MODEL_ENV, str(model))
    detector = FakeDetector(found)
    monkeypatch.setattr(faces, "_detector", lambda path: detector)
    return detector


def row(x: float, y: float, w: float, h: float) -> list[float]:
    return [x, y, w, h, *([0.0] * 10), 0.95]  # box, five landmarks, score


def test_detect_scales_boxes_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # 1920 x 1440 is detected at 960 x 720: boxes come back doubled, clipped to the image; tiny faces are dropped
    found = np.array([row(100, 50, 40, 40), row(900, 700, 100, 100), row(10, 10, 10, 10)], np.float32)
    detector = fake_model(monkeypatch, tmp_path, found)
    boxes = faces.detect(np.zeros((1440, 1920, 3), np.uint8))
    assert detector.size == (960, 720)
    assert boxes == [(200, 100, 80, 80), (1800, 1400, 120, 40)]


def test_detect_small_image_as_is(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    detector = fake_model(monkeypatch, tmp_path, None)
    assert faces.detect(np.zeros((300, 400, 3), np.uint8)) == []
    assert detector.size == (400, 300)


# --------------------------------------------------------------------------- #
# Face sharpness of a shot
# --------------------------------------------------------------------------- #
def test_face_sharpness_measures_the_box(library: Library) -> None:
    import cv2

    from karsija.library import load_image

    bgr, _ = load_image(library.path("shallow_dof.jpg"))  # sharp in the middle, soft around
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    dirs = directional_energy(gray)
    h, w = gray.shape
    centre, corner = (w // 2 - 50, h // 2 - 50, 100, 100), (0, 0, 100, 100)
    assert face_sharpness(dirs, [centre]) > 2 * face_sharpness(dirs, [corner])
    assert face_sharpness(dirs, [centre, corner]) == pytest.approx(
        (face_sharpness(dirs, [centre]) + face_sharpness(dirs, [corner])) / 2
    )
    assert face_sharpness(dirs, []) == 0.0
    assert sharpness(gray, dirs) == sharpness(gray)


def test_analyse_file_without_model_looks_for_no_faces(library: Library) -> None:
    shot = analyse_file(str(library.path("sharp.jpg")), [str(library.path("sharp.jpg"))])
    assert (shot.faces, shot.face_sharp) == (-1, 0.0)


def test_analyse_file_with_faces(monkeypatch: pytest.MonkeyPatch, library: Library) -> None:
    path = str(library.path("shallow_dof.jpg"))
    monkeypatch.setattr(faces, "detect", lambda bgr: [(350, 250, 100, 100)])
    timings: dict[str, float] = {}
    shot = analyse_file(path, [path], timings=timings)
    assert shot.faces == 1 and shot.face_sharp > 0
    assert timings["faces"] >= 0
    monkeypatch.setattr(faces, "detect", lambda bgr: [])
    assert (analyse_file(path, [path]).faces, analyse_file(path, [path]).face_sharp) == (0, 0.0)


# --------------------------------------------------------------------------- #
# Ranking a group by its faces
# --------------------------------------------------------------------------- #
def shot(name: str, sharp: float, face: float | None, group: int = 1) -> Shot:
    """``face`` None: no face found; the shot was still looked at."""
    return Shot(key=name, files=[name], sharp=sharp, group=group, faces=0 if face is None else 1, face_sharp=face or 0)


def by_key(shots: list[Shot], attr: str) -> dict[str, Any]:
    return {s.key: getattr(s, attr) for s in shots}


def test_sharp_background_soft_face_loses() -> None:
    shots = [shot("background", 200, 20), shot("face", 150, 60)]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"background": "similar", "face": "best"}
    assert by_key(shots, "face_rank") == {"background": "decided", "face": "decided"}
    assert shots[1].reason == "2 samankaltaista, kasvot ratkaisivat"
    assert shots[0].reason == "ryhmän parhaan kasvot ovat terävämmät (33% parhaasta)"


def test_faces_agree() -> None:
    shots = [shot("a", 200, 60), shot("b", 150, 20)]
    judge(shots, **{**DEFAULTS, "sim_keep": 0.3})
    assert by_key(shots, "verdict") == {"a": "best", "b": "keep"}
    assert by_key(shots, "face_rank") == {"a": "agreed", "b": "agreed"}
    assert shots[0].reason == "2 samankaltaista, myös kasvot terävimmät"
    assert shots[1].reason == "kasvot lähes yhtä terävät kuin ryhmän parhaalla (33%)"


def test_a_shot_without_a_face_ranks_by_frame() -> None:
    """The detector missed the face in one shot: the group is judged by the frame, as without faces."""
    shots = [shot("a", 200, 20), shot("b", 150, None), shot("c", 100, 90)]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"a": "best", "b": "similar", "c": "similar"}
    assert set(by_key(shots, "face_rank").values()) == {""}
    assert shots[0].reason == "3 samankaltaista"


def test_not_looked_for_is_judged_as_before() -> None:
    shots = [Shot(key=k, files=[k], sharp=v, group=1) for k, v in (("a", 100.0), ("b", 90.0))]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"a": "best", "b": "similar"}
    assert shots[1].reason == "ryhmän paras on terävämpi (90% parhaasta)"
    assert by_key(shots, "face_rank") == {"a": "", "b": ""}


def test_single_shot_with_a_face() -> None:
    shots = [shot("a", 100, 10, group=1), shot("b", 100, 50, group=2)]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"a": "keep", "b": "keep"}
    assert by_key(shots, "face_rank") == {"a": "", "b": ""}
    assert shots[0].reason == ""


def test_sharp_face_in_a_blurry_frame_does_not_win() -> None:
    # median 100: "soft" (20) is blurry by the frame, so the face cannot make it the best and lose "ok" as similar
    shots = [shot("ok", 100, 30), shot("soft", 20, 80), shot("x", 100, None, group=2), shot("y", 100, None, group=3)]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"ok": "best", "soft": "blurry", "x": "keep", "y": "keep"}
    assert shots[0].face_rank == "agreed"


def test_all_blurry_ranked_by_face() -> None:
    shots = [shot("a", 8, 5), shot("b", 6, 9)]
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"a": "blurry", "b": "blurry"}
    assert shots[1].reason.startswith("paras ryhmästään mutta epäterävä")
    assert shots[1].face_rank == "decided"


def test_faces_with_no_detail_do_not_divide_by_zero() -> None:
    shots = [shot("a", 100, 0.0), shot("b", 100, 0.0)]
    shots[0].faces = shots[1].faces = 1
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"a": "best", "b": "similar"}


# --------------------------------------------------------------------------- #
# Storage
# --------------------------------------------------------------------------- #
def stored(tmp_path: Path, faces_found: int) -> tuple[Store, Shot, str]:
    store = Store(tmp_path / "karsija.sqlite")
    path = tmp_path / "a.jpg"
    path.write_bytes(b"jpeg")
    s = Shot(key=str(path), files=[str(path)], sharp=42.0, faces=faces_found, face_sharp=7.5 if faces_found else 0)
    sig = Store.signature(s.files)
    store.put(store.event_id("2025/2025-06-01-test"), s, sig)
    return store, s, sig


def test_store_keeps_faces(tmp_path: Path) -> None:
    store, s, sig = stored(tmp_path, 2)
    assert store.get(s.key, sig) == s
    s.verdict, s.face_rank, s.group = "best", "decided", 1
    store.save_verdicts([s])
    assert store.db.execute("SELECT faces, face_sharp, face_rank FROM shots").fetchone() == (2, 7.5, "decided")
    store.mark_missing(1, set())
    assert store.db.execute("SELECT face_rank FROM shots").fetchone() == ("",)


def test_shot_analysed_without_model_is_analysed_again_with_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store, s, sig = stored(tmp_path, -1)
    assert store.get(s.key, sig) == s
    monkeypatch.setattr(faces, "available", lambda: True)
    assert store.get(s.key, sig) is None
    store.put(1, Shot(key=s.key, files=s.files, faces=0), sig)  # looked at, no faces: a hit again
    assert store.get(s.key, sig) is not None


def test_upgrade_to_schema_5(tmp_path: Path) -> None:
    path = tmp_path / "karsija.sqlite"
    v4 = SCHEMA
    for col in ("faces", "face_sharp", "face_rank"):
        start = v4.index(f"    {col} ")
        v4 = v4[:start] + v4[v4.index("\n", start) + 1 :]
    db = sqlite3.connect(path)
    db.executescript(v4 + "PRAGMA user_version = 4;")
    db.execute("INSERT INTO events (rel_path, year, name) VALUES ('2025/2025-06-01-test', 2025, '2025-06-01-test')")
    db.execute("INSERT INTO shots (event_id, key, files, sig, sharp) VALUES (1, '/a.jpg', '[]', 's', 5)")
    db.commit()
    db.close()
    store = Store(path)
    assert store.db.execute("PRAGMA user_version").fetchone() == (SCHEMA_VERSION,)
    assert store.db.execute("SELECT sharp, faces, face_sharp, face_rank FROM shots").fetchone() == (5, -1, 0, "")


# --------------------------------------------------------------------------- #
# karsija faces: the prototype report
# --------------------------------------------------------------------------- #
def test_faces_command_needs_the_model(library: Library, capsys: pytest.CaptureFixture[str]) -> None:
    from karsija.cli import main

    assert main(["faces", str(library.root)]) == 1
    err = capsys.readouterr().err
    assert "Kasvomallia ei ole: " in err and err.strip().endswith(f"({faces.MODEL_ENV})")  # the path the tests set


def test_faces_command_reports_changes(
    monkeypatch: pytest.MonkeyPatch, library: Library, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A "face" in the top-left corner of each burst frame: the burst's best by the face differs from the sharpest
    frame when the corner is sharpest in another frame."""
    from karsija.cli import main

    model = tmp_path / "yunet.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setenv(faces.MODEL_ENV, str(model))
    monkeypatch.setattr(faces, "_detector", lambda path: object())
    monkeypatch.setattr(faces, "detect", lambda bgr: [(0, 0, 40, 40)])
    assert main(["faces", str(library.root)]) == 0
    out = capsys.readouterr().out
    assert "Kuvia 10 (0 virheellistä), kasvoja 10 kuvassa" in out
    assert "Ryhmiä, joissa paras on terävä, 1, joista kasvojen mukaan järjestettiin 1" in out
    assert "Analyysiaika kuvaa kohden: mediaani" in out and "josta kasvojen tunnistus: mediaani" in out


def test_trial_counts_a_changed_best() -> None:
    from karsija import face_trial

    trial = face_trial.Trial()
    shots = [
        shot("bg.jpg", 200, 20),
        shot("face.jpg", 150, 60),
        shot("third.jpg", 100, 10),
    ]  # one group: same time and look
    face_trial.judge_event("2025/2025-06-01-test", shots, trial, {})
    assert (trial.groups, trial.face_groups) == (1, 1)
    assert trial.changes == [face_trial.Change("2025/2025-06-01-test", 1, "bg.jpg", "face.jpg")]
    text = face_trial.report(trial)
    assert "Kasvot vaihtoivat ryhmän parhaan 1 ryhmässä (100% ryhmistä)" in text
    assert "2025/2025-06-01-test ryhmä 1: bg.jpg → face.jpg" in text
    assert "Analyysiaika kuvaa kohden: –" in text


def test_faces_rank_with_the_exposure_rule() -> None:
    shots = [shot("blown", 150, 60), shot("good", 150, 58)]
    shots[0].clip_hi = 0.5
    judge(shots, **DEFAULTS)
    assert by_key(shots, "verdict") == {"blown": "similar", "good": "best"}
    assert shots[1].reason == "2 samankaltaista, valotus ratkaisi (leikkautunut 0%)"
    assert shots[0].reason.startswith("ryhmän parhaan valotus on parempi")
