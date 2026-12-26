"""Image metrics, grouping of similar shots and verdicts."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from karsija import faces, previews
from karsija.library import ANALYSIS_EDGE, SHARP_EDGE, capture_time, decode, downscale, exif_metadata

GRID = 8  # sharpness tiles per axis
REJECTED = {"similar", "blurry"}  # verdicts that suggest a reject
SHARP_SCALE = 10.0  # sharpness = this x energy; puts blurry shots near where the 1024 px measure had them
MIN_HIST = 0.9  # colour histogram correlation that lets a looser dHash match group

# Grouping and judging thresholds; the `settings` table overrides them
DEFAULT_SETTINGS: dict[str, float] = {
    "gap": 3.0,  # max seconds between consecutive shots of a group
    "hamming": 40,  # max dHash difference (0-256) of similar shots
    "abs_blur": 10.0,  # sharpness below this = blurry
    "rel_blur": 0.05,  # below this fraction of the event median = blurry
    "sim_keep": 0.0,  # keep a group member whose sharpness >= this x the best (0 = only the best)
}

VERDICT_FI = {"best": "Paras", "keep": "Pidä", "similar": "Samankaltainen", "blurry": "Epäterävä", "error": "Virhe"}

# Share of a sharp shot's sharpness kept by a blurred copy, measured at 1024 px without noise handling (before
# schema 8) and at SHARP_EDGE with it (now), on synthetic 6000 px scenes blurred by Gaussians of sigma 0.4-8 px.
# ``convert_share`` carries a stored ``rel_blur`` or ``sim_keep`` over to the new measure along it.
_SHARE_OLD = (0.0, 0.036, 0.070, 0.175, 0.302, 0.525, 0.674, 0.828, 0.909, 0.984, 1.0)
_SHARE_NEW = (0.0, 0.008, 0.013, 0.032, 0.067, 0.177, 0.310, 0.540, 0.722, 0.946, 1.0)


def convert_share(old: float) -> float:
    """A share of sharpness (``rel_blur``, ``sim_keep``) of the old 1024 px measure, as a share of the new one."""
    return round(float(np.interp(old, _SHARE_OLD, _SHARE_NEW)), 3)


# Exposure as a tie-breaker that is not only for exact ties: among the shots of a group at least EXPOSURE_CLOSE x as
# sharp as the sharpest, the least clipped one is best if it clips at least EXPOSURE_MARGIN (a fraction of the
# frame, highlights + shadows) less than the sharpest.
EXPOSURE_CLOSE = 0.85  # 0.95 of the 1024 px measure (convert_share): a blur of sigma ~0.5 px on a 6000 px frame
EXPOSURE_MARGIN = 0.02


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
@dataclass
class Shot:
    key: str  # path of the "primary" file (RAW if present)
    files: list[str]  # all files of this shot (RAW + JPEG sidecar)
    taken: float = 0.0  # unix time
    sharp: float = 0.0  # focus-region sharpness
    sharp_global: float = 0.0
    clip_hi: float = 0.0  # fraction of blown highlights
    clip_lo: float = 0.0  # fraction of crushed shadows
    dhash: str = ""
    hist: list[float] = field(default_factory=list)
    error: str = ""
    exif: dict[str, Any] = field(default_factory=dict)  # see library.exif_metadata
    faces: int = -1  # main faces found (see faces.detect); -1 = not looked for (no face model)
    face_sharp: float = 0.0  # mean sharpness of those faces
    own_rating: int | None = None  # the user's own rating in the shot's sidecars (see Store.refresh_xmp), not analysed
    # filled in by analysis
    group: int = -1
    verdict: str = ""  # best | keep | similar | blurry | error
    reason: str = ""
    face_rank: str = ""  # its group was ranked by face sharpness: "agreed" (same best as by frame) or "decided"


# --------------------------------------------------------------------------- #
# Metrics
# --------------------------------------------------------------------------- #
_DIR_KERNELS = [
    np.array([[0, 0, 0], [-1, 2, -1], [0, 0, 0]], np.float32),  # horizontal
    np.array([[0, -1, 0], [0, 2, 0], [0, -1, 0]], np.float32),  # vertical
    np.array([[-1, 0, 0], [0, 2, 0], [0, 0, -1]], np.float32),  # diagonal \
    np.array([[0, 0, -1], [0, 2, 0], [-1, 0, 0]], np.float32),  # diagonal /
]


def directional_energy(gray: np.ndarray) -> list[np.ndarray]:
    """Squared second derivative of the image in each of the four directions of ``_DIR_KERNELS``."""
    g32 = gray.astype(np.float32)
    return [cv2.filter2D(g32, -1, k) ** 2 for k in _DIR_KERNELS]


# Immerkaer's mask: the difference of two Laplacians, blind to edges and gradients along the axes. White noise of
# standard deviation sigma gives it an energy of 36 sigma^2 (the squares of its weights), and each of _DIR_KERNELS 6.
_NOISE_MASK = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], np.float32)
NOISE_BLOCK = 16  # px; noise is estimated from the smoothest blocks of this size
NOISE_SHARE = 10  # percentile of the block energies taken as noise
NOISE_BIAS = 1.25  # that percentile of pure white noise is 1/1.25 of its mean energy (measured)


def noise_floor(gray: np.ndarray) -> float:
    """Energy that noise adds to each of ``directional_energy``, estimated from the image itself.

    The image is cut into ``NOISE_BLOCK`` blocks and the energy of Immerkaer's mask measured in each: the smoothest
    blocks (sky, out-of-focus background, skin) hold little but noise, so a low percentile of the blocks' energies,
    corrected for being a low percentile, is the noise's (6/36 of it for a directional kernel). Blocks with clipped
    pixels are left out: clipping removes noise. A clean image with any smooth part gets a floor near 0; one with
    fine texture everywhere (foliage filling the frame) gets some of its texture counted as noise.
    """
    b = NOISE_BLOCK
    hb, wb = gray.shape[0] // b, gray.shape[1] // b
    if hb == 0 or wb == 0:
        return 0.0
    energy = cv2.filter2D(gray.astype(np.float32), -1, _NOISE_MASK, borderType=cv2.BORDER_REFLECT) ** 2
    blocks = energy[: hb * b, : wb * b].reshape(hb, b, wb, b).mean(axis=(1, 3))
    g = gray[: hb * b, : wb * b]
    clipped = ((g == 0) | (g == 255)).reshape(hb, b, wb, b).mean(axis=(1, 3))
    usable = blocks[clipped < 0.05]
    if usable.size == 0:
        return 0.0
    return float(np.percentile(usable, NOISE_SHARE)) * NOISE_BIAS * 6 / 36


def sharpness(
    gray: np.ndarray, dirs: list[np.ndarray] | None = None, floor: float | None = None
) -> tuple[float, float]:
    """
    Focus-region sharpness of ``gray`` (``analyse_file`` gives it the image scaled to ``SHARP_EDGE``).

    For each tile, second-derivative energy is measured in four directions and
    the *weakest* direction is used: camera shake / motion blur smears detail
    along one direction, so a shaken frame is soft in at least one direction
    even if edges across the motion still look crisp.

    The score is the mean of the sharpest ~10 % of tiles, so a shallow
    depth-of-field shot with a sharp subject scores high even though most of
    the frame is soft, while a missed-focus or shaken frame has no sharp tiles.

    The energy noise adds (``noise_floor``, or ``floor`` if given) is taken off each tile's, so a high-ISO shot
    does not score sharper than a clean one: at ``SHARP_EDGE`` noise is averaged away less than at 1024 px.
    """
    if dirs is None:
        dirs = directional_energy(gray)
    if floor is None:
        floor = noise_floor(gray)
    h, w = gray.shape
    th, tw = h // GRID, w // GRID
    scores = []
    for y in range(GRID):
        for x in range(GRID):
            sl = (slice(y * th, (y + 1) * th), slice(x * tw, (x + 1) * tw))
            # skip flat tiles (sky, blown-out areas) – they say nothing about focus
            if gray[sl].std() < 4:
                continue
            scores.append(_score(min(float(d[sl].mean()) for d in dirs), floor))
    global_score = _score(min(float(d.mean()) for d in dirs), floor)
    if not scores:
        return 0.0, global_score
    scores.sort(reverse=True)
    top = scores[: max(2, len(scores) // 10)]
    return float(np.mean(top)), global_score


def _score(energy: float, floor: float) -> float:
    """Sharpness of a region from its directional energy and the image's noise floor."""
    return SHARP_SCALE * max(0.0, energy - floor)


def face_sharpness(dirs: list[np.ndarray], boxes: list[faces.Box], floor: float = 0.0) -> float:
    """Mean sharpness of the faces, each measured over its box like a tile (weakest direction), 0 without faces.
    ``boxes`` are in pixels of the image ``dirs`` were measured on."""
    boxes = [(x, y, w, h) for x, y, w, h in boxes if w > 0 and h > 0]
    if not boxes:
        return 0.0
    return float(
        np.mean([_score(min(float(d[y : y + h, x : x + w].mean()) for d in dirs), floor) for x, y, w, h in boxes])
    )


def scale_boxes(boxes: list[faces.Box], factor: float, shape: tuple[int, ...]) -> list[faces.Box]:
    """Face boxes found on one image, in pixels of the same image scaled by ``factor`` (of size ``shape``)."""
    h, w = shape[:2]
    out = []
    for bx, by, bw, bh in boxes:
        x0, y0 = min(w, round(bx * factor)), min(h, round(by * factor))
        x1, y1 = min(w, round((bx + bw) * factor)), min(h, round((by + bh) * factor))
        out.append((x0, y0, x1 - x0, y1 - y0))
    return out


def dhash(gray: np.ndarray, size: int = 16) -> str:
    small = cv2.resize(gray, (size + 1, size), interpolation=cv2.INTER_AREA)
    diff = small[:, 1:] > small[:, :-1]
    bits = np.packbits(diff.flatten())
    return bits.tobytes().hex()


def hamming(a: str, b: str) -> int:
    return int(
        np.unpackbits(np.frombuffer(bytes.fromhex(a), np.uint8) ^ np.frombuffer(bytes.fromhex(b), np.uint8)).sum()
    )


def color_hist(bgr: np.ndarray) -> list[float]:
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 8], [0, 180, 0, 256])
    cv2.normalize(hist, hist)
    return hist.flatten().round(5).tolist()


def hist_similarity(a: list[float], b: list[float]) -> float:
    return float(cv2.compareHist(np.asarray(a, dtype=np.float32), np.asarray(b, dtype=np.float32), cv2.HISTCMP_CORREL))


def analyse_file(
    primary: str,
    files: list[str],
    preview: tuple[Path, str] | None = None,
    timings: dict[str, float] | None = None,
    legacy: bool = False,
) -> Shot:
    """Metrics of one shot. ``preview``: ``(cache dir, signature)``, also write its previews from the decoded image.
    ``timings``: gets the seconds face detection took, as ``faces``. ``legacy``: measure sharpness as before cache
    version 6, at ``ANALYSIS_EDGE`` without the noise floor, in its units (``karsija sharpness`` compares the two)."""
    shot = Shot(key=primary, files=files)
    try:
        # Prefer an out-of-camera JPEG for analysis if one exists (faster, full res)
        src = previews.source_file(primary, files)
        full, pil = decode(src)
        # grouping, clipping and faces at ANALYSIS_EDGE as before; sharpness at SHARP_EDGE, from the full image too
        # (turned grey first: half the resize work)
        bgr = downscale(full, ANALYSIS_EDGE)
        gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
        fine = gray if legacy else downscale(cv2.cvtColor(full, cv2.COLOR_BGR2GRAY), SHARP_EDGE)
        del full
        if preview is not None:
            try:
                previews.write_all(pil, *preview)
            except Exception:  # noqa: BLE001
                pass  # made on request instead; a full disk must not fail the analysis
        shot.taken = capture_time(src, pil)
        shot.exif = exif_metadata(pil)
        dirs = directional_energy(fine)
        floor = 0.0 if legacy else noise_floor(fine)
        shot.sharp, shot.sharp_global = sharpness(fine, dirs, floor)
        t0 = time.perf_counter()
        boxes = faces.detect(bgr)
        if boxes is not None:
            fine_boxes = scale_boxes(boxes, fine.shape[1] / bgr.shape[1], fine.shape)
            shot.faces, shot.face_sharp = len(boxes), face_sharpness(dirs, fine_boxes, floor)
        if legacy:
            shot.sharp, shot.sharp_global, shot.face_sharp = (
                v / SHARP_SCALE for v in (shot.sharp, shot.sharp_global, shot.face_sharp)
            )
        if timings is not None:
            timings["faces"] = time.perf_counter() - t0
        shot.clip_hi = float((gray >= 250).mean())
        shot.clip_lo = float((gray <= 5).mean())
        shot.dhash = dhash(gray)
        shot.hist = color_hist(bgr)
    except Exception as e:  # noqa: BLE001
        shot.error = f"{type(e).__name__}: {e}"
        try:
            shot.taken = Path(primary).stat().st_mtime
        except OSError:
            pass
    return shot


# --------------------------------------------------------------------------- #
# Decisions
# --------------------------------------------------------------------------- #
def group_shots(shots: list[Shot], max_gap: float, max_hamming: int, min_hist: float) -> None:
    """Chain consecutive shots of the same camera that are close in time AND look alike.

    Each camera (``exif["camera"]``) has its own chain, so the interleaved bursts of two cameras shooting the same
    moment form a group each. Shots without a camera in their EXIF share one chain. Group ids run from 1 in the
    capture-time order of each group's first shot.
    """
    ok = sorted((s for s in shots if not s.error), key=lambda s: s.taken)
    gid = 0
    prev_of: dict[str, Shot] = {}  # camera ("" = unknown) -> last shot of its chain
    for s in ok:
        camera = str(s.exif.get("camera") or "")
        prev = prev_of.get(camera)
        prev_of[camera] = s
        if prev is not None and (s.taken - prev.taken) <= max_gap:
            hd = hamming(s.dhash, prev.dhash)
            hs = hist_similarity(s.hist, prev.hist)
            if hd <= max_hamming or (hd <= max_hamming * 2 and hs >= min_hist):
                s.group = prev.group
                continue
        gid += 1
        s.group = gid


def group_and_judge(shots: list[Shot], settings: dict[str, float]) -> None:
    """Group and judge the shots of one event with the given thresholds (see DEFAULT_SETTINGS)."""
    s = {**DEFAULT_SETTINGS, **settings}
    group_shots(shots, s["gap"], int(s["hamming"]), MIN_HIST)
    judge(shots, s["abs_blur"], s["rel_blur"], s["sim_keep"])


def judge(shots: list[Shot], abs_blur: float, rel_blur: float, sim_keep: float) -> None:
    valid = [s for s in shots if not s.error]
    for s in shots:
        if s.error:
            s.verdict, s.reason = "error", s.error
    if not valid:
        return
    median = float(np.median([s.sharp for s in valid]))

    groups: dict[int, list[Shot]] = {}
    for s in valid:
        groups.setdefault(s.group, []).append(s)

    for members in groups.values():
        rank_by_face(members, abs_blur, rel_blur, median)
        best = members[0]
        by_face = bool(best.face_rank)
        score = (lambda s: s.face_sharp) if by_face else (lambda s: s.sharp)
        top = score(best) or 1.0
        best_blurry = is_blurry(best, abs_blur, rel_blur, median)
        # if a shot as blurry as the best is sharper than it, exposure picked the best (see rank_by_face)
        by_exposure = any(
            score(s) > score(best) for s in members if is_blurry(s, abs_blur, rel_blur, median) == best_blurry
        )
        for s in members:
            blurry = is_blurry(s, abs_blur, rel_blur, median)
            if s is best:
                if blurry:
                    s.verdict = "blurry"
                    s.reason = f"paras ryhmästään mutta epäterävä ({s.sharp:.0f}, kansion mediaani {median:.0f})"
                else:
                    s.verdict = "best" if len(members) > 1 else "keep"
                    s.reason = f"{len(members)} samankaltaista" if len(members) > 1 else ""
                    if best.face_rank == "decided":
                        s.reason += ", kasvot ratkaisivat"
                    elif by_face and not by_exposure:
                        s.reason += ", myös kasvot terävimmät"
                    if by_exposure:
                        s.reason += f", valotus ratkaisi (leikkautunut {clipped(s):.0%})"
            elif blurry:
                s.verdict = "blurry"
                s.reason = f"terävyys {s.sharp:.0f} (kansion mediaani {median:.0f})"
            elif sim_keep and score(s) >= sim_keep * score(best):
                # nearly as good as the best – keep for a human to decide
                s.verdict = "keep"
                if score(s) >= score(best) and clipped(s) > clipped(best):
                    what = "kasvot yhtä terävät tai terävämmät" if by_face else "yhtä terävä tai terävämpi"
                    s.reason = f"{what} mutta {worse_exposure(s, best, f'{score(s) / top:.0%}')}"
                else:
                    what = (
                        "kasvot lähes yhtä terävät kuin ryhmän parhaalla"
                        if by_face
                        else "lähes yhtä terävä kuin ryhmän paras"
                    )
                    s.reason = f"{what} ({score(s) / top:.0%})"
            else:
                s.verdict = "similar"
                if score(s) >= score(best) and clipped(s) > clipped(best):
                    # as sharp or sharper: the best won by exposure, never claim it is sharper
                    s.reason = worse_exposure(s, best, f"{score(s) / top:.0%} parhaasta")
                elif score(s) >= score(best):
                    what = "kasvot yhtä terävät kuin ryhmän parhaalla" if by_face else "yhtä terävä kuin ryhmän paras"
                    s.reason = f"{what} ({score(s) / top:.0%} parhaasta)"
                else:
                    what = "ryhmän parhaan kasvot ovat terävämmät" if by_face else "ryhmän paras on terävämpi"
                    s.reason = f"{what} ({score(s) / top:.0%} parhaasta)"

            if s.verdict in REJECTED and s.own_rating is not None and s.own_rating > 0:
                # stars given in another program: the user has already looked at it, so it is not a cull candidate
                s.reason = f"omat tähdet ({s.own_rating}) sivutiedostossa, ei ehdoteta hylättäväksi; {s.reason}"
                s.verdict = "keep"


def clipped(s: Shot) -> float:
    """Fraction of the frame clipped: blown highlights plus crushed shadows."""
    return s.clip_hi + s.clip_lo


def worse_exposure(s: Shot, best: Shot, share: str) -> str:
    """Reason text for a shot that lost to the best on exposure, not sharpness; ``share`` is its sharpness share."""
    return f"ryhmän parhaan valotus on parempi ({share}, leikkautunut {clipped(s):.0%}, parhaalla {clipped(best):.0%})"


def is_blurry(s: Shot, abs_blur: float, rel_blur: float, median: float) -> bool:
    """Blurry by the sharpness of the whole frame, faces or not (the thresholds are calibrated on it)."""
    return s.sharp < abs_blur or s.sharp < rel_blur * median


def rank_by_face(members: list[Shot], abs_blur: float, rel_blur: float, median: float) -> None:
    """Sort a group best first and set its ``face_rank``.

    Without faces the best is the sharpest frame, unless a nearly as sharp one is clearly better exposed (see
    ``prefer_exposure``). When every shot of a group of more than one has a face, the best is the one whose faces
    are sharpest (by the same exposure rule), among the shots that are not blurry if any is not: a portrait with a
    sharp background and a soft face no longer wins. ``face_rank`` tells whether the faces picked another best than
    the frame would have (``decided``) or the same one (``agreed``).
    """

    def order(metric: Callable[[Shot], float]) -> list[Shot]:
        ranked = sorted(
            members,
            key=lambda s: (not is_blurry(s, abs_blur, rel_blur, median), metric(s), -clipped(s)),
            reverse=True,
        )
        return prefer_exposure(ranked, metric, lambda s: is_blurry(s, abs_blur, rel_blur, median))

    by_frame = order(lambda s: s.sharp)
    rank = ""
    ranked = by_frame
    if len(members) > 1 and all(s.faces > 0 for s in members):
        ranked = order(lambda s: s.face_sharp)
        rank = "agreed" if ranked[0] is by_frame[0] else "decided"
    members[:] = ranked
    for s in members:
        s.face_rank = rank


def prefer_exposure(ranked: list[Shot], metric: Callable[[Shot], float], blurry: Callable[[Shot], bool]) -> list[Shot]:
    """Move the least clipped of the shots nearly as sharp as ``ranked[0]`` to the front if it is clearly less clipped.

    Only shots as blurry as the sharpest (normally: not blurry) and at least ``EXPOSURE_CLOSE`` x its ``metric``
    compete, and the winner must clip at least ``EXPOSURE_MARGIN`` of the frame less, so a clearly sharper shot still
    wins and a small difference in clipping does not override sharpness.
    """
    first = ranked[0]
    close = [s for s in ranked if blurry(s) == blurry(first) and metric(s) >= EXPOSURE_CLOSE * metric(first)]
    pick = min(close, key=clipped)  # ties keep the sharper, as ``close`` is in ranked order
    if clipped(pick) <= clipped(first) - EXPOSURE_MARGIN:
        return [pick, *(s for s in ranked if s is not pick)]
    return ranked
