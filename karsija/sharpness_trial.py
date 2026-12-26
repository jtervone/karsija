"""`karsija sharpness ROOT`: compare the sharpness measure with the one before cache version 6 on real photos.

Every shot is analysed twice, one at a time so the times are comparable: as before (1024 px, no noise floor) and as
now (``SHARP_EDGE``, noise floor taken off). Each event is judged with each measure's default thresholds; the report
lists the shots whose blurry verdict changed and the groups whose best changed, with their ISO, so a human can look
in the loupe which is right, and the analysis time per shot of both. Nothing is written: no database, no previews.
"""

from __future__ import annotations

import statistics
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from karsija.analysis import DEFAULT_SETTINGS, VERDICT_FI, Shot, analyse_file, group_and_judge
from karsija.library import collect_shots

LEGACY_SETTINGS = {**DEFAULT_SETTINGS, "rel_blur": 0.25}  # the defaults of the old measure
HIGH_ISO = 1600  # shots at this ISO and above are counted apart


@dataclass
class Change:
    event: str
    name: str  # file name of the shot (or of the new best)
    iso: int | None
    old: str  # the old verdict, or the old best's file name
    new: str
    old_sharp: float = 0.0
    new_sharp: float = 0.0


@dataclass
class Trial:
    shots: int = 0
    errors: int = 0
    high_iso: int = 0
    blurry_old: list[int] = field(default_factory=lambda: [0, 0])  # [below HIGH_ISO, at or above]
    blurry_new: list[int] = field(default_factory=lambda: [0, 0])
    groups: int = 0  # groups of more than one shot
    verdicts: list[Change] = field(default_factory=list)  # shots that became blurry or stopped being
    bests: list[Change] = field(default_factory=list)  # groups whose best changed
    old_seconds: list[float] = field(default_factory=list)  # analysis time per shot
    new_seconds: list[float] = field(default_factory=list)


def iso_of(shot: Shot) -> int | None:
    try:
        return int(shot.exif["iso"])
    except (KeyError, TypeError, ValueError):
        return None


def is_high(shot: Shot) -> bool:
    iso = iso_of(shot)
    return iso is not None and iso >= HIGH_ISO


def judge_event(event: str, old: list[Shot], new: list[Shot], trial: Trial) -> None:
    """Judge both measures' shots of an event (in the same order) and record what changed."""
    group_and_judge(old, LEGACY_SETTINGS)
    group_and_judge(new, DEFAULT_SETTINGS)
    old_best = {s.group: s for s in old if s.verdict == "best"}
    new_best = {s.group: s for s in new if s.verdict == "best"}
    trial.groups += sum(1 for size in Counter(s.group for s in new if not s.error).values() if size > 1)
    for o, n in zip(old, new, strict=True):
        if n.error:
            continue
        high = is_high(n)
        trial.blurry_old[high] += o.verdict == "blurry"
        trial.blurry_new[high] += n.verdict == "blurry"
        if (o.verdict == "blurry") != (n.verdict == "blurry"):
            trial.verdicts.append(Change(event, Path(n.key).name, iso_of(n), o.verdict, n.verdict, o.sharp, n.sharp))
    for g, best in sorted(new_best.items()):
        before = old_best.get(g)  # the same grouping: dHash, histogram and time are measured as before
        if before is not None and before.key != best.key:
            name = Path(best.key).name
            trial.bests.append(Change(event, name, iso_of(best), Path(before.key).name, name))


def run(root: Path, events: list[Path], progress: Callable[[int, int], None] | None = None) -> Trial:
    trial = Trial()
    todo = [(ev, primary, files) for ev in events for primary, files in collect_shots(ev)]
    results: dict[Path, tuple[list[Shot], list[Shot]]] = {ev: ([], []) for ev in events}
    for i, (ev, primary, files) in enumerate(todo, 1):
        for f in files:  # read once untimed, so neither measure pays for a cold disk
            try:
                Path(f).read_bytes()
            except OSError:
                pass
        t0 = time.perf_counter()
        old = analyse_file(primary, files, legacy=True)
        t1 = time.perf_counter()
        new = analyse_file(primary, files)
        t2 = time.perf_counter()
        if not new.error:
            trial.old_seconds.append(t1 - t0)
            trial.new_seconds.append(t2 - t1)
        results[ev][0].append(old)
        results[ev][1].append(new)
        if progress:
            progress(i, len(todo))
    for ev, (old_shots, new_shots) in results.items():
        trial.shots += len(new_shots)
        trial.errors += sum(1 for s in new_shots if s.error)
        trial.high_iso += sum(1 for s in new_shots if not s.error and is_high(s))
        judge_event(ev.relative_to(root).as_posix(), old_shots, new_shots, trial)
    return trial


def ms(values: list[float]) -> str:
    if not values:
        return "–"
    return f"mediaani {statistics.median(values) * 1000:.0f} ms, keskiarvo {statistics.mean(values) * 1000:.0f} ms"


def iso_text(iso: int | None) -> str:
    return f"ISO {iso}" if iso is not None else "ISO ?"


def report(trial: Trial) -> str:
    lo, hi = HIGH_ISO, trial.high_iso
    lines = [
        f"Kuvia {trial.shots} ({trial.errors} virheellistä), joista ISO {lo} tai yli {hi}",
        f"Epäteräviä ennen {sum(trial.blurry_old)}, nyt {sum(trial.blurry_new)} "
        f"(alle ISO {lo}: {trial.blurry_old[0]} → {trial.blurry_new[0]}, "
        f"ISO {lo} tai yli: {trial.blurry_old[1]} → {trial.blurry_new[1]})",
        f"Epäterävyys muuttui {len(trial.verdicts)} kuvassa",
    ]
    for c in trial.verdicts:
        sharp = f"terävyys {c.old_sharp:.1f} → {c.new_sharp:.1f}"
        old, new = VERDICT_FI.get(c.old, c.old), VERDICT_FI.get(c.new, c.new)
        lines.append(f"  {c.event}/{c.name} ({iso_text(c.iso)}): {old} → {new}, {sharp}")
    lines.append(f"Ryhmän paras vaihtui {len(trial.bests)} ryhmässä {trial.groups}:sta")
    for c in trial.bests:
        lines.append(f"  {c.event}: {c.old} → {c.new} ({iso_text(c.iso)})")
    lines.append(f"Analyysiaika kuvaa kohden ennen (1024 px): {ms(trial.old_seconds)}")
    lines.append(f"  nyt: {ms(trial.new_seconds)}")
    return "\n".join(lines)
