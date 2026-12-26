"""`karsija faces ROOT`: try face-aware judging on real photos without changing anything.

Every shot is analysed once, one at a time so the times are comparable. Each event is then judged twice with the
default thresholds: by the faces, and as without a face model. The report lists the groups whose best changed, so a
human can look whether for the better, and the analysis time per shot. Nothing is written: no database, no previews.
"""

from __future__ import annotations

import statistics
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path

from karsija.analysis import DEFAULT_SETTINGS, Shot, analyse_file, group_and_judge
from karsija.library import collect_shots


@dataclass
class Change:
    event: str
    group: int
    frame_best: str  # file name of the best by the sharpness of the frame
    face_best: str  # by the faces


@dataclass
class Trial:
    shots: int = 0
    errors: int = 0
    with_faces: int = 0
    groups: int = 0  # groups of more than one shot with a sharp best
    face_groups: int = 0  # of those, ranked by faces
    changes: list[Change] = field(default_factory=list)
    seconds: list[float] = field(default_factory=list)  # analysis time per shot
    face_seconds: list[float] = field(default_factory=list)  # of which face detection


def best_by_group(shots: list[Shot]) -> dict[int, Shot]:
    """The best of each group of more than one shot that has a sharp one (in a group of blurry shots, all of them are
    rejected whichever is the best)."""
    return {s.group: s for s in shots if s.verdict == "best"}


def judge_event(event: str, shots: list[Shot], trial: Trial, settings: dict[str, float]) -> None:
    """Judge with and without faces and record where the best changed."""
    group_and_judge(shots, settings)
    by_face = best_by_group(shots)
    without = [replace(s, faces=-1, face_sharp=0.0) for s in shots]
    group_and_judge(without, settings)
    by_frame = best_by_group(without)
    trial.groups += len(by_face)
    trial.face_groups += sum(1 for s in by_face.values() if s.face_rank)
    for g, s in sorted(by_face.items()):
        frame_best = by_frame.get(g)
        if frame_best is not None and s.key != frame_best.key:
            trial.changes.append(Change(event, g, Path(frame_best.key).name, Path(s.key).name))


def run(root: Path, events: list[Path], progress: Callable[[int, int], None] | None = None) -> Trial:
    trial = Trial()
    todo = [(ev, primary, files) for ev in events for primary, files in collect_shots(ev)]
    results: dict[Path, list[Shot]] = {ev: [] for ev in events}
    for i, (ev, primary, files) in enumerate(todo, 1):
        timings: dict[str, float] = {}
        t0 = time.perf_counter()
        shot = analyse_file(primary, files, timings=timings)
        if not shot.error:
            trial.seconds.append(time.perf_counter() - t0)
            trial.face_seconds.append(timings.get("faces", 0.0))
        results[ev].append(shot)
        if progress:
            progress(i, len(todo))
    for ev, shots in results.items():
        trial.shots += len(shots)
        trial.errors += sum(1 for s in shots if s.error)
        trial.with_faces += sum(1 for s in shots if s.faces > 0)
        judge_event(ev.relative_to(root).as_posix(), shots, trial, DEFAULT_SETTINGS)
    return trial


def ms(values: list[float]) -> str:
    if not values:
        return "–"
    return f"mediaani {statistics.median(values) * 1000:.0f} ms, keskiarvo {statistics.mean(values) * 1000:.0f} ms"


def report(trial: Trial) -> str:
    lines = [
        f"Kuvia {trial.shots} ({trial.errors} virheellistä), kasvoja {trial.with_faces} kuvassa",
        f"Ryhmiä, joissa paras on terävä, {trial.groups}, joista kasvojen mukaan järjestettiin {trial.face_groups}",
        f"Kasvot vaihtoivat ryhmän parhaan {len(trial.changes)} ryhmässä"
        + (f" ({len(trial.changes) / trial.groups:.0%} ryhmistä)" if trial.groups else ""),
    ]
    for c in trial.changes:
        lines.append(f"  {c.event} ryhmä {c.group}: {c.frame_best} → {c.face_best}")
    lines.append(f"Analyysiaika kuvaa kohden: {ms(trial.seconds)}")
    lines.append(f"  josta kasvojen tunnistus: {ms(trial.face_seconds)}")
    return "\n".join(lines)
