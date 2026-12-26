"""`karsija sharpness`: the old and the new sharpness measure side by side."""

from __future__ import annotations

from pathlib import Path

import pytest
from conftest import Library

from karsija import sharpness_trial
from karsija.analysis import SHARP_SCALE, Shot, analyse_file
from karsija.cli import main


def shot(name: str, sharp: float, iso: int, dhash: str = "00" * 32) -> Shot:
    """Shots of one burst: the same time and look, so they group together."""
    return Shot(key=f"/lib/{name}", files=[f"/lib/{name}"], sharp=sharp, dhash=dhash, hist=[1.0], exif={"iso": iso})


def test_legacy_analysis_is_the_old_measure(library: Library) -> None:
    """The fixture's images are smaller than both edges: the old measure is the new one without the noise floor, in
    the old units; everything but sharpness is the same."""
    path = library.path("sharp.jpg")
    old, new = analyse_file(path, [path], legacy=True), analyse_file(path, [path])
    assert (old.dhash, old.hist, old.clip_hi, old.taken) == (new.dhash, new.hist, new.clip_hi, new.taken)
    assert old.sharp * SHARP_SCALE >= new.sharp > 0.5 * old.sharp * SHARP_SCALE


def test_judge_event_records_changes() -> None:
    old = [shot("a.jpg", 300, 100), shot("b.jpg", 320, 3200), shot("c.jpg", 90, 100)]
    new = [shot("a.jpg", 2000, 100), shot("b.jpg", 1500, 3200), shot("c.jpg", 60, 100)]
    trial = sharpness_trial.Trial()
    sharpness_trial.judge_event("2025/2025-06-01-test", old, new, trial)
    # old: b (noise) is the best, c above 0.25 x median 300 is not blurry; new: a is, c under 0.05 x median 1500 is
    assert [s.verdict for s in old] == ["similar", "best", "similar"]
    assert [s.verdict for s in new] == ["best", "similar", "blurry"]
    assert trial.groups == 1
    assert trial.bests == [sharpness_trial.Change("2025/2025-06-01-test", "a.jpg", 100, "b.jpg", "a.jpg")]
    assert trial.verdicts == [sharpness_trial.Change("2025/2025-06-01-test", "c.jpg", 100, "similar", "blurry", 90, 60)]
    assert (trial.blurry_old, trial.blurry_new) == ([0, 0], [1, 0])
    text = sharpness_trial.report(trial)
    assert "Epäteräviä ennen 0, nyt 1 (alle ISO 1600: 0 → 1, ISO 1600 tai yli: 0 → 0)" in text
    assert "  2025/2025-06-01-test/c.jpg (ISO 100): Samankaltainen → Epäterävä, terävyys 90.0 → 60.0" in text
    assert "Ryhmän paras vaihtui 1 ryhmässä 1:sta" in text
    assert "  2025/2025-06-01-test: b.jpg → a.jpg (ISO 100)" in text
    assert "Analyysiaika kuvaa kohden ennen (1024 px): –" in text


def test_sharpness_command(library: Library, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sharpness", str(library.root)]) == 0
    out = capsys.readouterr().out
    assert "Kuvia 10 (0 virheellistä), joista ISO 1600 tai yli 0" in out  # the fixture's shots are ISO 400
    assert "Analyysiaika kuvaa kohden ennen (1024 px): mediaani" in out and "  nyt: mediaani" in out


def test_sharpness_command_needs_events(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["sharpness", str(tmp_path)]) == 1
    assert "Ei YYYY/YYYY-MM-DD* -kansioita." in capsys.readouterr().err
