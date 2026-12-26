from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest
from conftest import BURST, EXIF_META, EXPECTED, Library

from karsija.analysis import (
    DEFAULT_SETTINGS,
    Shot,
    analyse_file,
    color_hist,
    convert_share,
    dhash,
    directional_energy,
    group_and_judge,
    group_shots,
    hamming,
    judge,
    noise_floor,
    scale_boxes,
    sharpness,
)
from karsija.library import ANALYSIS_EDGE, SHARP_EDGE, collect_shots, decode, downscale, load_image

DEFAULTS = {"abs_blur": 10.0, "rel_blur": 0.25, "sim_keep": 0.0}


@pytest.fixture(scope="session")
def analysed(library: Library) -> dict[str, Shot]:
    """Every shot of the synthetic event, keyed by the primary file name."""
    shots = [analyse_file(primary, files) for primary, files in collect_shots(library.event)]
    return {Path(s.key).name: s for s in shots}


def gray(library: Library, name: str) -> np.ndarray:
    bgr, _ = load_image(library.path(name))
    return cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)


def test_sharpness_ranking(library: Library) -> None:
    score = {n: sharpness(gray(library, n))[0] for n in ("sharp.jpg", "shallow_dof.jpg", "motion.jpg", "defocus.jpg")}
    assert score["sharp.jpg"] > score["shallow_dof.jpg"]
    assert score["shallow_dof.jpg"] > score["motion.jpg"]
    assert score["shallow_dof.jpg"] > score["defocus.jpg"]


def test_dhash_and_hamming(library: Library) -> None:
    a, b = dhash(gray(library, "burst_0.jpg")), dhash(gray(library, "burst_1.jpg"))
    assert len(a) == 64  # 16x16 bits
    assert hamming(a, a) == 0
    assert hamming(a, b) <= 40
    assert hamming(a, dhash(gray(library, "sharp.jpg"))) > 40


def test_analyse_file_records_errors(tmp_path: Path) -> None:
    bad = tmp_path / "broken.jpg"
    bad.write_bytes(b"not a jpeg")
    shot = analyse_file(str(bad), [str(bad)])
    assert shot.error.startswith("UnidentifiedImageError")
    assert shot.taken == bad.stat().st_mtime


def test_burst_forms_one_group(analysed: dict[str, Shot]) -> None:
    shots = list(analysed.values())
    group_shots(shots, 3.0, 40, 0.9)
    burst_groups = {analysed[n].group for n in BURST}
    assert len(burst_groups) == 1
    others = [s.group for n, s in analysed.items() if n not in BURST]
    assert len(set(others)) == len(others)
    assert burst_groups.isdisjoint(others)


def test_verdicts_on_synthetic_library(analysed: dict[str, Shot]) -> None:
    shots = list(analysed.values())
    group_shots(shots, 3.0, 40, 0.9)
    judge(shots, **DEFAULTS)
    for name, verdict in EXPECTED.items():
        assert analysed[name].verdict == verdict, (name, analysed[name].sharp)
    burst = sorted(analysed[n].verdict for n in BURST)
    assert burst == ["best", "similar", "similar", "similar", "similar"]


def test_group_and_judge_uses_defaults_and_overrides(analysed: dict[str, Shot]) -> None:
    shots = list(analysed.values())
    group_and_judge(shots, {})
    assert {n: analysed[n].verdict for n in EXPECTED} == EXPECTED
    group_and_judge(shots, {"gap": 0.1})  # burst frames are 0.3 s apart: no groups any more
    assert len({s.group for s in shots}) == len(shots)
    group_and_judge(shots, {"sim_keep": 0.5})
    assert "keep" in {analysed[n].verdict for n in BURST}


def test_analyse_file_reads_exif(analysed: dict[str, Shot]) -> None:
    assert analysed["sharp.jpg"].exif == {**EXIF_META, "datetime_original": "2025:06:01 12:00:00"}
    assert analysed["DSC_0100.NEF"].exif["camera"] == "NIKON Z 6"  # read from the JPEG of the pair


# --------------------------------------------------------------------------- #
# judge: every branch on hand-made shots
# --------------------------------------------------------------------------- #
def shot(name: str, sharp: float, group: int, error: str = "") -> Shot:
    return Shot(key=name, files=[name], sharp=sharp, group=group, error=error)


def verdicts(shots: list[Shot]) -> dict[str, str]:
    return {s.key: s.verdict for s in shots}


def test_judge_best_similar_keep() -> None:
    shots = [shot("a", 100, 1), shot("b", 90, 1), shot("c", 100, 2)]
    judge(shots, **DEFAULTS)
    assert verdicts(shots) == {"a": "best", "b": "similar", "c": "keep"}
    assert shots[0].reason == "2 samankaltaista"
    assert shots[1].reason == "ryhmän paras on terävämpi (90% parhaasta)"
    assert shots[2].reason == ""


def test_judge_sim_keep() -> None:
    shots = [shot("a", 100, 1), shot("b", 96, 1), shot("c", 80, 1)]
    judge(shots, **{**DEFAULTS, "sim_keep": 0.95})
    assert verdicts(shots) == {"a": "best", "b": "keep", "c": "similar"}
    assert shots[1].reason == "lähes yhtä terävä kuin ryhmän paras (96%)"


def test_judge_blurry() -> None:
    # median 100: "b" is below rel_blur * median, "d" below abs_blur, "c" is the blurry best of its group
    shots = [
        shot("a", 100, 1),
        shot("b", 20, 1),
        shot("c", 20, 2),
        shot("d", 5, 3),
        shot("e", 100, 4),
        shot("f", 100, 5),
        shot("g", 100, 6),
    ]
    judge(shots, **DEFAULTS)
    assert verdicts(shots) == {
        "a": "best",
        "b": "blurry",
        "c": "blurry",
        "d": "blurry",
        "e": "keep",
        "f": "keep",
        "g": "keep",
    }
    assert shots[1].reason == "terävyys 20 (kansion mediaani 100)"
    assert shots[2].reason == "paras ryhmästään mutta epäterävä (20, kansion mediaani 100)"


def test_judge_error() -> None:
    shots = [shot("a", 100, 1), shot("x", 0, -1, error="OSError: boom")]
    judge(shots, **DEFAULTS)
    assert verdicts(shots) == {"a": "keep", "x": "error"}
    assert shots[1].reason == "OSError: boom"


def test_judge_only_errors() -> None:
    shots = [shot("x", 0, -1, error="OSError: boom")]
    judge(shots, **DEFAULTS)
    assert verdicts(shots) == {"x": "error"}


# --------------------------------------------------------------------------- #
# Sharpness at SHARP_EDGE, noise taken off
# --------------------------------------------------------------------------- #
def fine_scene(w: int = 6000, h: int = 4000) -> np.ndarray:
    """A camera-sized frame with the spectrum of a natural image (1/f), hard-edged shapes and a smooth sky, slightly
    soft (lens, demosaicing) like a sharp photo."""
    rng = np.random.default_rng(7)
    fy, fx = np.fft.fftfreq(h)[:, None], np.fft.rfftfreq(w)[None, :]
    f = np.hypot(fx, fy)
    f[0, 0] = 1
    tex = np.fft.irfft2((rng.standard_normal(f.shape) + 1j * rng.standard_normal(f.shape)) / f, s=(h, w))
    img = ((tex - tex.mean()) / tex.std() * 30 + 128).astype(np.float32)
    for _ in range(300):
        x, y, s = int(rng.uniform(0, w)), int(rng.uniform(0, h)), int(rng.uniform(20, 400))
        cv2.rectangle(img, (x, y), (x + s, y + int(s * rng.uniform(0.3, 2))), float(rng.uniform(20, 235)), -1)
    img[: h // 6] = np.linspace(190, 215, h // 6, dtype=np.float32)[:, None]
    return cv2.GaussianBlur(img, (0, 0), 0.7)


def measured(full: np.ndarray, edge: int, noise: bool = True) -> float:
    """Sharpness of a full-size frame scaled to ``edge`` as ``analyse_file`` measures it; ``noise``: take noise off."""
    g = np.clip(downscale(full, edge), 0, 255).astype(np.uint8)
    return sharpness(g, floor=None if noise else 0.0)[0]


@pytest.fixture(scope="module")
def frames() -> dict[str, np.ndarray]:
    sharp = fine_scene()
    noise = np.random.default_rng(8).normal(0, 25, sharp.shape).astype(np.float32)
    blurred = cv2.GaussianBlur(sharp, (0, 0), 1.0)
    return {"sharp": sharp, "blurred": blurred, "sharp_noisy": sharp + noise, "blurred_noisy": blurred + noise}


def test_slight_blur_shows_at_sharp_edge(frames: dict[str, np.ndarray]) -> None:
    """A Gaussian blur of sigma 1 px on a 6000 px frame keeps most of the sharpness at 1024 px, not at SHARP_EDGE."""
    kept_old = measured(frames["blurred"], ANALYSIS_EDGE, noise=False) / measured(frames["sharp"], ANALYSIS_EDGE, False)
    kept = measured(frames["blurred"], SHARP_EDGE) / measured(frames["sharp"], SHARP_EDGE)
    assert kept_old > 0.75
    assert kept < 0.6


def test_noise_does_not_pass_for_sharpness(frames: dict[str, np.ndarray]) -> None:
    """Heavy noise (sd 25 at full size) would double the score at SHARP_EDGE; with the noise floor taken off it
    barely moves, and the blurred frame still scores clearly below the sharp one."""
    sharp, noisy = measured(frames["sharp"], SHARP_EDGE), measured(frames["sharp_noisy"], SHARP_EDGE)
    assert measured(frames["sharp_noisy"], SHARP_EDGE, noise=False) > 1.8 * measured(frames["sharp"], SHARP_EDGE, False)
    assert 0.8 < noisy / sharp < 1.25
    assert measured(frames["blurred_noisy"], SHARP_EDGE) < 0.75 * noisy


def test_noise_floor() -> None:
    rng = np.random.default_rng(9)
    flat = np.clip(128 + rng.normal(0, 10, (1000, 1500)), 0, 255).astype(np.uint8)
    assert noise_floor(flat) == pytest.approx(6 * 10**2, rel=0.1)  # white noise: 6 sigma^2 in each direction
    scene = fine_scene()
    clean = np.clip(downscale(scene, SHARP_EDGE), 0, 255).astype(np.uint8)
    energy = min(float(d.mean()) for d in directional_energy(clean))
    assert noise_floor(clean) < 0.01 * energy
    noise = rng.normal(0, 25, scene.shape).astype(np.float32)
    noisy = np.clip(downscale(scene + noise, SHARP_EDGE), 0, 255).astype(np.uint8)
    noise_energy = min(float(d.mean()) for d in directional_energy(downscale(noise, SHARP_EDGE)))
    assert noise_floor(noisy) == pytest.approx(noise_energy, rel=0.2)
    assert noise_floor(np.full((100, 100), 255, np.uint8)) == 0.0  # clipped: no noise to tell
    assert noise_floor(np.zeros((2, 2), np.uint8)) == 0.0


def test_analyse_file_groups_at_analysis_edge(tmp_path: Path) -> None:
    """Sharpness is measured at SHARP_EDGE, but dHash, histogram and clipping still at ANALYSIS_EDGE: grouping and
    the stored hashes do not change."""
    path = tmp_path / "big.jpg"
    frame = np.clip(fine_scene(3000, 2000), 0, 255).astype(np.uint8)
    cv2.imwrite(str(path), cv2.merge([frame, frame // 2, 255 - frame]))
    shot = analyse_file(str(path), [str(path)])
    bgr, _ = load_image(path)
    assert bgr.shape[:2] == (682, 1024)
    small = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    assert shot.dhash == dhash(small)
    assert shot.hist == color_hist(bgr)
    assert shot.clip_hi == float((small >= 250).mean())
    full, _ = decode(path)
    assert shot.sharp == pytest.approx(sharpness(downscale(cv2.cvtColor(full, cv2.COLOR_BGR2GRAY), SHARP_EDGE))[0])


def test_scale_boxes() -> None:
    assert scale_boxes([(10, 20, 30, 40), (1000, 600, 24, 82)], 2.0, (1365, 2048)) == [
        (20, 40, 60, 80),
        (2000, 1200, 48, 164),
    ]
    assert scale_boxes([(1010, 670, 14, 12)], 2.0, (1365, 2048)) == [(2020, 1340, 28, 24)]
    assert scale_boxes([(1020, 680, 10, 10)], 2.0, (1365, 2048)) == [(2040, 1360, 8, 5)]  # cut at the edge


def test_convert_share() -> None:
    assert convert_share(0.0) == 0.0 and convert_share(1.0) == 1.0
    assert convert_share(0.25) == pytest.approx(DEFAULT_SETTINGS["rel_blur"], abs=0.005)  # the old default
    olds = np.linspace(0, 1, 41)
    news = [convert_share(o) for o in olds]
    assert all(a <= b for a, b in zip(news, news[1:], strict=False))
    assert all(n <= o for n, o in zip(news, olds, strict=True))  # the new measure spreads shots further apart
