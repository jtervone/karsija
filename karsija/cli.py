"""Command line interface: `karsija scan ROOT`, `karsija serve ROOT`, `karsija faces ROOT`,
`karsija cache prune [ROOT ...]`."""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import errno
import html
import ipaddress
import os
import re
import socket
import sqlite3
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import cv2

from karsija import cache, face_trial, faces, sharpness_trial
from karsija.actions import REJECT_DIR, UserValuesKept, XmpError, XmpWriteError, move_rejects, xmp_set, xmp_values
from karsija.analysis import DEFAULT_SETTINGS, Shot, analyse_file, group_shots, judge
from karsija.library import collect_shots, find_event_dirs, load_image, source_file
from karsija.previews import default_cache_dir
from karsija.store import Store, default_db_path, stored_root


# --------------------------------------------------------------------------- #
# Outputs
# --------------------------------------------------------------------------- #
def make_thumb(shot: Shot, out_dir: Path) -> str:
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", shot.key.strip("/")) + ".jpg"
    dest = out_dir / name
    if not dest.exists():
        try:
            bgr, _ = load_image(source_file(shot.key, shot.files))
            h, w = bgr.shape[:2]
            s = 360 / max(h, w)
            bgr = cv2.resize(bgr, (int(w * s), int(h * s)), interpolation=cv2.INTER_AREA)
            cv2.imwrite(str(dest), bgr, [cv2.IMWRITE_JPEG_QUALITY, 80])
        except Exception:
            return ""
    return f"thumbs/{name}"


VERDICT_FI = {"best": "Paras", "keep": "Pidä", "similar": "Samankaltainen", "blurry": "Epäterävä", "error": "Virhe"}


def write_report(report_dir: Path, results: dict[Path, list[Shot]], root: Path, workers: int) -> Path:
    thumbs = report_dir / "thumbs"
    thumbs.mkdir(parents=True, exist_ok=True)

    all_shots = [s for shots in results.values() for s in shots]
    with cf.ThreadPoolExecutor(workers) as ex:
        thumb_of = dict(
            zip((s.key for s in all_shots), ex.map(lambda s: make_thumb(s, thumbs), all_shots), strict=True)
        )

    totals = {k: 0 for k in VERDICT_FI}
    for s in all_shots:
        totals[s.verdict] = totals.get(s.verdict, 0) + 1

    parts = [
        f"""<!DOCTYPE html><html lang="fi"><head><meta charset="utf-8">
<title>Karsintaraportti</title><style>
body{{font-family:system-ui,sans-serif;background:#16181c;color:#ddd;margin:0;padding:1.5rem}}
h1{{margin-top:0}} h2{{border-bottom:1px solid #333;padding-bottom:.3rem;margin-top:2.5rem}}
.summary span{{margin-right:1.2rem}}
.filters label{{margin-right:1rem;cursor:pointer}}
.group{{display:flex;flex-wrap:wrap;gap:.6rem;padding:.6rem;margin:.6rem 0;border-radius:8px;background:#1e2126}}
.group.multi{{background:#23272e;outline:1px solid #3a4150}}
.card{{width:200px;font-size:.75rem;border-radius:6px;overflow:hidden;background:#111;border:3px solid transparent}}
.card img{{width:100%;height:150px;object-fit:contain;background:#000;display:block;cursor:zoom-in}}
.card .meta{{padding:.35rem .45rem}} .card .name{{word-break:break-all;color:#aaa}}
.best{{border-color:#3fb950}} .keep{{border-color:#4a5160}} .similar{{border-color:#d29922;opacity:.7}}
.blurry{{border-color:#f85149;opacity:.6}} .error{{border-color:#a371f7}}
.badge{{font-weight:600}} .best .badge{{color:#3fb950}} .similar .badge{{color:#d29922}}
.blurry .badge{{color:#f85149}} .error .badge{{color:#a371f7}}
body.hide-keep .card.keep, body.hide-best .card.best{{display:none}}
</style></head><body>
<h1>Karsintaraportti</h1>
<p>{html.escape(str(root))} – {datetime.now():%Y-%m-%d %H:%M}</p>
<p class="summary">"""
        + "".join(f"<span>{VERDICT_FI[k]}: <b>{v}</b></span>" for k, v in totals.items() if v)
        + """</p>
<p class="filters">
<label><input type="checkbox" onchange="document.body.classList.toggle('hide-keep',this.checked)"> piilota "Pidä"</label>
<label><input type="checkbox" onchange="document.body.classList.toggle('hide-best',this.checked)"> piilota "Paras"</label>
</p>"""
    ]

    for ev, shots in results.items():
        flagged = sum(s.verdict in ("blurry", "similar") for s in shots)
        parts.append(
            f"<h2>{html.escape(str(ev.relative_to(root)))} "
            f"<small>({len(shots)} kuvaa, {flagged} karsintaehdokasta)</small></h2>"
        )
        groups: dict[int, list[Shot]] = {}
        for s in sorted(shots, key=lambda s: s.taken):
            groups.setdefault(s.group, []).append(s)
        for _gid, members in groups.items():
            multi = " multi" if len(members) > 1 else ""
            parts.append(f'<div class="group{multi}">')
            for s in members:
                t = thumb_of.get(s.key, "")
                full = source_file(s.key, s.files).as_uri()
                img = f'<a href="{full}" target="_blank"><img src="{t}" loading="lazy"></a>' if t else ""
                parts.append(
                    f'<div class="card {s.verdict}">{img}<div class="meta">'
                    f'<span class="badge">{VERDICT_FI.get(s.verdict, s.verdict)}</span> '
                    f"· terävyys {s.sharp:.0f}<br>"
                    f'<span class="name">{html.escape(Path(s.key).name)}</span><br>'
                    f"{html.escape(s.reason)}</div></div>"
                )
            parts.append("</div>")
    parts.append("</body></html>")
    out = report_dir / "index.html"
    out.write_text("\n".join(parts), encoding="utf-8")
    return out


def write_csv(report_dir: Path, results: dict[Path, list[Shot]]) -> Path:
    out = report_dir / "tulokset.csv"
    with out.open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(
            [
                "kansio",
                "tiedosto",
                "tuomio",
                "ryhmä",
                "terävyys",
                "terävyys_koko_kuva",
                "puhki_%",
                "musta_%",
                "aika",
                "kasvot",
                "kasvojen_terävyys",
                "kasvot_järjestivät",
                "syy",
            ]
        )
        for ev, shots in results.items():
            for s in sorted(shots, key=lambda s: s.taken):
                w.writerow(
                    [
                        ev.name,
                        Path(s.key).name,
                        s.verdict,
                        s.group,
                        f"{s.sharp:.1f}",
                        f"{s.sharp_global:.1f}",
                        f"{s.clip_hi * 100:.2f}",
                        f"{s.clip_lo * 100:.2f}",
                        datetime.fromtimestamp(s.taken).isoformat(timespec="seconds") if s.taken else "",
                        s.faces if s.faces >= 0 else "",
                        f"{s.face_sharp:.1f}" if s.faces > 0 else "",
                        s.face_rank,
                        s.reason,
                    ]
                )
    return out


# --------------------------------------------------------------------------- #
# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
SHUTDOWN_GRACE = 2  # seconds the server waits for open requests when stopped
MOVE_KINDS = {"blurry", "similar"}
SCAN_EPILOG = (
    "Mitään ei poisteta. --write-xmp kirjoittaa tuomion XMP-sivutiedostoihin arvioksi ja väritunnisteeksi "
    "(xmp:Rating, xmp:Label): Paras 5 / Green, Pidä 3, Samankaltainen 1 / Yellow, Epäterävä -1 / Red; "
    "analysoimatta jääneisiin ei kosketa. Olemassa olevissa sivutiedostoissa muut tiedot säilyvät. Kuva, jonka "
    "sivutiedostossa on oma arvio tai väritunniste (muu kuin karsijan kirjoittama), jätetään ennalleen; "
    "--xmp-overwrite korvaa nekin. Pidä-tuomio poistaa vain karsijan omat väritunnisteet. nimi.xmp luodaan "
    "vain, jos kuvalla ei ole yhtään sivutiedostoa. "
    f"--move siirtää karsitut tapahtumakansion {REJECT_DIR}-alikansioon, josta ne voi siirtää takaisin käsin "
    "(siirtoa ei kirjata, joten Palauta karsitut ei palauta sitä)."
)


SERVE_EPILOG = (
    "Palvelin kirjoittaa kirjastoon vain, kun tapahtuma toteutetaan (Toteuta) tai palautetaan "
    "(Palauta karsitut). Päätökset ja analyysit tallentuvat tietokantaan, "
    "oletuksena kirjaston ulkopuolelle (ks. --db), ja esikatselukuvat välimuistiin (ks. --previews; "
    "tavallisesti 0,5–1 Mt kuvaa kohden; vanhat poistaa karsija cache prune, ja kansion voi poistaa milloin vain). "
    "Tietokanta seuraa kirjastoa: polut ovat kirjaston juuren suhteen, ja uudelleen nimetty tapahtumakansio tunnistetaan tiedostoistaan. "
    "Siirretyn kirjaston tietokannan saa käyttöön komennolla karsija relocate tai valitsimella --db."
)

RELOCATE_EPILOG = (
    "Siirtää vanhan kirjaston oletustietokannan (päätökset, kynnysarvot, toteutushistoria ja analyysit) uuden "
    "kirjaston oletustietokannaksi. Pysäytä palvelin ensin. Jos uudella kirjastolla on jo tietokanta, se korvataan "
    "vain, kun siinä ei ole analyysejä, asetuksia eikä toteutuksia. Tietokannan voi myös antaa palvelimelle "
    "suoraan: karsija serve UUSI --db TIEDOSTO."
)


PRUNE_EPILOG = (
    "Oletuksena mitään ei poisteta: komento näyttää, montako esikatselua poistettaisiin ja kuinka paljon tilaa "
    "vapautuisi; --delete poistaa ne. Säilytetään jokaisen kirjaston esikatselut, jonka palvelin (karsija serve) "
    "on käynnistetty tällä esikatselukansiolla, sekä komennolle annettujen kirjastojen. Poistettavia ovat vain "
    "kansion päätasolla olevat karsijan nimeämät esikatselutiedostot; kirjastoon, undone-kansioon tai muihin "
    "tiedostoihin ei kosketa. Komennon voi ajaa palvelimen ollessa käynnissä. Jos jokin kirjasto ei ole "
    "saatavilla (esim. irrotettu levy), mitään ei poisteta."
)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="karsija", description="Kuvien karsinta-apu.")
    sub = ap.add_subparsers(dest="command", required=True)

    sc = sub.add_parser(
        "scan",
        help="analysoi kirjasto ja kirjoita raportti",
        description="Etsi epäterävät kuvat ja valitse samankaltaisista paras.",
        epilog=SCAN_EPILOG,
    )
    sc.add_argument("root", type=Path, help="kuvakirjaston juuri (sisältää YYYY-kansiot)")
    sc.add_argument(
        "--only", default="", help="käsittele vain kansiot joiden polku sisältää tämän (esim. 2025 tai 2025-06)"
    )
    sc.add_argument(
        "--report", type=Path, default=Path("karsintaraportti"), help="raporttikansio (myös karsija.sqlite-tietokanta)"
    )
    sc.add_argument(
        "--workers",
        type=int,
        default=os.cpu_count() or 4,
        help="rinnakkaisten analyysiprosessien määrä (oletus: CPU-ytimien määrä)",
    )
    sc.add_argument("--gap", type=float, default=3.0, help="max sekunnit peräkkäisten kuvien välillä samassa ryhmässä")
    sc.add_argument("--hamming", type=int, default=40, help="max dHash-ero (0-256) samankaltaisille")
    sc.add_argument("--abs-blur", type=float, default=10.0, help="tätä pienempi terävyys = epäterävä")
    sc.add_argument(
        "--rel-blur",
        type=float,
        default=DEFAULT_SETTINGS["rel_blur"],
        help="alle tämä osuus kansion mediaanista = epäterävä",
    )
    sc.add_argument(
        "--sim-keep",
        type=float,
        default=0.0,
        help="pidä ryhmän jäsen myös, jos terävyys ≥ tämä × paras (esim. 0.95). Oletus: vain paras pidetään",
    )
    sc.add_argument(
        "--write-xmp",
        action="store_true",
        help="kirjoita arvio XMP-sivutiedostoihin (omat arviot ja väritunnisteet säilyvät; ks. alla)",
    )
    sc.add_argument(
        "--xmp-overwrite", action="store_true", help="--write-xmp korvaa myös omat arviot ja väritunnisteet"
    )
    sc.add_argument("--move", default="", help="siirrä _karsitut-alikansioon: blurry,similar")
    sc.set_defaults(func=scan)

    sv = sub.add_parser(
        "serve",
        help="käynnistä selainkäyttöliittymän palvelin",
        description="Käynnistä karsijan palvelin ja avaa se selaimessa.",
        epilog=SERVE_EPILOG,
    )
    sv.add_argument("root", type=Path, help="kuvakirjaston juuri (sisältää YYYY-kansiot)")
    sv.add_argument("--host", default="127.0.0.1", help="osoite jota kuunnellaan (oletus: vain tämä kone)")
    sv.add_argument("--port", type=int, default=8765, help="portti (oletus: 8765)")
    sv.add_argument("--no-browser", action="store_true", help="älä avaa selainta")
    sv.add_argument(
        "--workers",
        type=int,
        default=os.cpu_count() or 4,
        help="rinnakkaisten analyysiprosessien määrä (oletus: CPU-ytimien määrä)",
    )
    sv.add_argument(
        "--db",
        type=Path,
        default=None,
        help="tietokanta (oletus: $XDG_DATA_HOME/karsija/<juuren tiiviste>.sqlite, "
        "ilman muuttujaa ~/.local/share/karsija/...)",
    )
    sv.add_argument(
        "--previews",
        type=Path,
        default=None,
        metavar="KANSIO",
        help="esikatselukuvien välimuisti (oletus: $XDG_CACHE_HOME/karsija/previews, "
        "ilman muuttujaa ~/.cache/karsija/previews)",
    )
    sv.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NIMI",
        help="hyväksy myös tämä palvelimen nimi selaimen osoitteessa (esim. kone.local); voi antaa useasti",
    )
    sv.add_argument(
        "--docs",
        action="store_true",
        help="rajapinnan kokeilusivu osoitteeseen /docs (lataa Swagger UI:n cdn.jsdelivr.net:stä)",
    )
    sv.set_defaults(func=serve)

    rl = sub.add_parser(
        "relocate",
        help="ota siirretyn kirjaston tietokanta käyttöön uudessa paikassa",
        description="Ota siirretyn tai toisaalle liitetyn kirjaston tietokanta käyttöön uudessa paikassa.",
        epilog=RELOCATE_EPILOG,
    )
    rl.add_argument(
        "old", type=Path, metavar="VANHA", help="kirjaston juuri ennen siirtoa (sitä ei tarvitse enää olla)"
    )
    rl.add_argument("new", type=Path, metavar="UUSI", help="kirjaston juuri nyt")
    rl.set_defaults(func=relocate)

    fc = sub.add_parser(
        "faces",
        help="kokeile kasvojen terävyyttä parhaan valinnassa",
        description="Analysoi kuvat kasvojentunnistuksen kanssa ja kerro, kuinka usein kasvot vaihtavat ryhmän "
        "parhaan ja kauanko analyysi kestää kuvaa kohden. Mitään ei kirjoiteta.",
        epilog=f"Kasvomalli luetaan tiedostosta {faces.MODEL_PATH} tai muuttujan {faces.MODEL_ENV} polusta.",
    )
    fc.add_argument("root", type=Path, help="kuvakirjaston juuri (sisältää YYYY-kansiot)")
    fc.add_argument("--only", default="", help="käsittele vain kansiot joiden polku sisältää tämän")
    fc.set_defaults(func=faces_trial)

    sh = sub.add_parser(
        "sharpness",
        help="vertaa terävyyden mittausta entiseen",
        description="Analysoi kuvat sekä entisellä (1024 px) että nykyisellä terävyyden mittauksella ja kerro, "
        "minkä kuvien epäterävyys ja minkä ryhmien paras vaihtuivat ja kauanko analyysi kestää kuvaa kohden. "
        "Mitään ei kirjoiteta.",
    )
    sh.add_argument("root", type=Path, help="kuvakirjaston juuri (sisältää YYYY-kansiot)")
    sh.add_argument("--only", default="", help="käsittele vain kansiot joiden polku sisältää tämän")
    sh.set_defaults(func=sharpness_compare)

    ca = sub.add_parser("cache", help="esikatselukuvien välimuisti", description="Esikatselukuvien välimuisti.")
    ca_sub = ca.add_subparsers(dest="cache_command", required=True)
    pr = ca_sub.add_parser(
        "prune",
        help="poista esikatselut, joita mikään nykyinen kuva ei käytä",
        description="Näytä välimuistin koko ja poista esikatselut, joita mikään nykyinen kuva ei käytä.",
        epilog=PRUNE_EPILOG,
    )
    pr.add_argument(
        "root",
        type=Path,
        nargs="*",
        help="kirjastot, joiden esikatselut säilytetään (palvelimen käyttämät kirjastot tiedetään ilmankin)",
    )
    pr.add_argument(
        "--previews",
        type=Path,
        default=None,
        metavar="KANSIO",
        help="esikatselukuvien välimuisti (oletus: $XDG_CACHE_HOME/karsija/previews, "
        "ilman muuttujaa ~/.cache/karsija/previews)",
    )
    pr.add_argument("--delete", action="store_true", help="poista käyttämättömät (ilman tätä vain näytetään)")
    pr.add_argument(
        "--forget",
        type=Path,
        action="append",
        default=[],
        metavar="JUURI",
        help="unohda kirjasto, jota ei enää ole (sen esikatselut poistetaan); voi antaa useasti",
    )
    pr.set_defaults(func=cache_prune)
    return ap


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if (
        argv
        and not argv[0].startswith("-")
        and argv[0] not in ("scan", "serve", "faces", "sharpness", "cache", "relocate")
        and Path(argv[0]).expanduser().is_dir()
    ):
        # the old script took the library root as its first argument
        print(f"Käytä: karsija scan {argv[0]} ...", file=sys.stderr)
        return 2
    args = build_parser().parse_args(argv)
    return int(args.func(args))


def faces_trial(args: argparse.Namespace) -> int:
    problem = faces.problem(warn=False)  # printed here, not twice
    if problem:
        print(
            problem if os.environ.get(faces.MODEL_ENV) else f"{problem} (tai aseta {faces.MODEL_ENV})", file=sys.stderr
        )
        return 1
    root = args.root.expanduser().resolve()
    events = [e for e in find_event_dirs(root) if args.only in str(e.relative_to(root))] if root.is_dir() else []
    if not events:
        print("Ei YYYY/YYYY-MM-DD* -kansioita.", file=sys.stderr)
        return 1

    def progress(i: int, n: int) -> None:
        print(f"\r  {i}/{n}", end="" if i < n else "\n", flush=True)

    print(face_trial.report(face_trial.run(root, events, progress)))
    return 0


def sharpness_compare(args: argparse.Namespace) -> int:
    root = args.root.expanduser().resolve()
    events = [e for e in find_event_dirs(root) if args.only in str(e.relative_to(root))] if root.is_dir() else []
    if not events:
        print("Ei YYYY/YYYY-MM-DD* -kansioita.", file=sys.stderr)
        return 1

    def progress(i: int, n: int) -> None:
        print(f"\r  {i}/{n}", end="" if i < n else "\n", flush=True)

    print(sharpness_trial.report(sharpness_trial.run(root, events, progress)))
    return 0


def write_xmp(shot: Shot, overwrite: bool = False) -> str:
    """Rating and label of a scanned shot into its sidecars.

    ``created`` (a new sidecar), ``updated``, ``unchanged`` (the values were there already), ``user``
    (a rating or label of the user's own kept, unless ``overwrite``), ``skip`` (nothing to write) or ``error``.
    """
    values = xmp_values(shot.verdict)
    if values is None:
        return "skip"
    try:
        old = xmp_set(shot.key, *values, files=shot.files, keep_user_values=not overwrite)
    except UserValuesKept:
        return "user"
    except XmpError as e:
        print(
            f"XMP-sivutiedosto ei kelpaa, kuvan sivutiedostoihin ei koskettu: {e}. "
            "Korjaa tai siirrä sivutiedosto pois ja aja uudelleen.",
            file=sys.stderr,
        )
        return "error"
    except XmpWriteError as e:
        msg = f"XMP-kirjoitus epäonnistui: {e}"
        if e.restored:
            msg += f". Jo kirjoitetut palautettiin: {', '.join(map(str, e.restored))}"
        if e.unrestored:
            msg += f". PALAUTUS EPÄONNISTUI, näissä on karsijan arvio: {', '.join(map(str, e.unrestored))}"
        print(msg, file=sys.stderr)
        return "error"
    except OSError as e:
        print(f"XMP-sivutiedostoon ei voi kirjoittaa, kuvan sivutiedostoihin ei koskettu: {e}", file=sys.stderr)
        return "error"
    if not old:
        return "unchanged"
    return "created" if None in old.values() else "updated"


def scan(args: argparse.Namespace) -> int:
    root = args.root.expanduser().resolve()
    if not root.is_dir():
        print(f"Kansiota ei löydy: {root}", file=sys.stderr)
        return 1
    move_kinds = {k.strip() for k in args.move.split(",") if k.strip()}
    if move_kinds - MOVE_KINDS:
        print("--move hyväksyy vain arvot blurry,similar", file=sys.stderr)
        return 1
    if args.xmp_overwrite and not args.write_xmp:
        print("--xmp-overwrite toimii vain yhdessä --write-xmp:n kanssa", file=sys.stderr)
        return 1
    events = [e for e in find_event_dirs(root) if args.only in str(e.relative_to(root))]
    if not events:
        print("Ei YYYY/YYYY-MM-DD* -kansioita.", file=sys.stderr)
        return 1

    args.report.mkdir(parents=True, exist_ok=True)
    db_path, legacy_path = args.report / "karsija.sqlite", args.report / "cache.sqlite"
    new_db = not db_path.exists()
    store = Store(db_path, root)
    try:
        store.relink_renamed([e.relative_to(root).as_posix() for e in find_event_dirs(root)])
        store.commit()
        if new_db and legacy_path.exists():
            imported = store.import_legacy_cache(legacy_path, root)
            store.commit()
            print(f"Tuotiin {imported} analyysiä vanhasta välimuistista ({legacy_path.name}); tiedoston voi poistaa.")
        results = analyse_events(store, root, events, args.workers)

        xmp_stats = {"updated": 0, "created": 0, "unchanged": 0, "user": 0, "skip": 0, "error": 0}
        moved = 0
        for shots in results.values():
            group_shots(shots, args.gap, args.hamming, 0.9)
            judge(shots, args.abs_blur, args.rel_blur, args.sim_keep)
            store.save_verdicts(shots)
            if args.write_xmp:
                for s in shots:
                    xmp_stats[write_xmp(s, args.xmp_overwrite)] += 1
            if move_kinds:
                moved_keys = [s.key for s in shots if move_rejects(s, move_kinds)]
                store.mark_moved(moved_keys)
                moved += len(moved_keys)
    finally:
        store.commit()
        store.close()

    csv_path = write_csv(args.report, results)
    html_path = write_report(args.report, results, root, args.workers)

    counts: dict[str, int] = {}
    for shots in results.values():
        for s in shots:
            counts[s.verdict] = counts.get(s.verdict, 0) + 1
    print("Tulokset: " + ", ".join(f"{VERDICT_FI.get(k, k)} {v}" for k, v in counts.items()))
    if args.write_xmp:
        print(f"XMP: {xmp_summary(xmp_stats)}")
    if move_kinds:
        print(f"Siirretty {moved} kuvaa {REJECT_DIR}-alikansioihin")
    print(f"Raportti: {html_path.resolve()}\nCSV:      {csv_path.resolve()}")
    return 1 if args.write_xmp and xmp_stats["error"] else 0


XMP_STATS_FI = {
    "updated": "päivitetty",
    "created": "uusi sivutiedosto",
    "unchanged": "jo ajan tasalla",
    "user": "oma arvio säilytetty (ks. --xmp-overwrite)",
    "skip": "ei analysoitu",
    "error": "epäonnistui (ks. virheet yllä)",
}


def xmp_summary(stats: dict[str, int]) -> str:
    """``N kuvaa: päivitetty 3, uusi sivutiedosto 2`` – the counts that are not zero, all in photos."""
    parts = [f"{XMP_STATS_FI[k]} {n}" for k, n in stats.items() if n]
    return f"{sum(stats.values())} kuvaa" + (": " + ", ".join(parts) if parts else "")


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def bracket(host: str) -> str:
    """IPv6 addresses appear in brackets in a Host header."""
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def own_host_names() -> list[str]:
    """Names and addresses this machine is reached by, for a server listening on every address."""
    names = [socket.gethostname(), socket.getfqdn()]
    names += [f"{n}.local" for n in names[:1] if "." not in n]  # mDNS
    try:
        names += [str(a[4][0]) for a in socket.getaddrinfo(socket.gethostname(), None)]
    except OSError:
        pass
    for family, probe in ((socket.AF_INET, "192.0.2.1"), (socket.AF_INET6, "2001:db8::1")):
        try:  # the address of the default route; connect() on UDP sends nothing
            with socket.socket(family, socket.SOCK_DGRAM) as s:
                s.connect((probe, 9))
                names.append(str(s.getsockname()[0]))
        except OSError:
            pass
    return [bracket(n.split("%")[0]) for n in names if n]


def bind_error(host: str, port: int) -> str:
    """Why the server could not listen on host:port, or "" if it can. Checked before uvicorn starts, which would
    otherwise fail with its own English log line after the address has been printed."""
    try:
        family = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)[0][0]
        with socket.create_server((host, port), family=family):
            pass
    except OSError as e:
        if e.errno == errno.EADDRINUSE:
            return f"Portti {port} on jo käytössä; valitse toinen --port."
        return f"Osoitteessa {host}:{port} ei voi kuunnella: {e.strerror or e}"
    return ""


def cache_error(folder: Path) -> str:
    """Why files cannot be written into ``folder`` (created if missing), or ``""``."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=folder):
            pass
    except OSError as e:
        return e.strerror or str(e)
    return ""


def serve(args: argparse.Namespace) -> int:
    import threading
    import webbrowser

    import uvicorn

    from karsija.server import LOOPBACK_HOSTS, create_app

    root = args.root.expanduser().resolve()
    if not root.is_dir():
        print(f"Kansiota ei löydy: {root}", file=sys.stderr)
        return 1
    if not find_event_dirs(root):
        print("VAROITUS: kansiossa ei ole YYYY/YYYY-MM-DD* -kansioita; anna kirjaston juuri.", file=sys.stderr)
    db_path = (args.db.expanduser() if args.db else default_db_path(root)).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if not args.db and not db_path.exists():
        for old, path in moved_libraries(db_path.parent):
            print(
                f"HUOM: kirjastoa {old} ei enää ole, mutta sen tietokanta on tallessa ({path}). Jos kirjasto on "
                f"siirretty tänne, ota päätökset käyttöön: karsija relocate {old} {root}",
                file=sys.stderr,
            )
    try:
        store = Store(db_path, root)  # upgrades the database and records its root
    except (sqlite3.Error, RuntimeError) as e:
        print(f"Tietokantaa {db_path} ei voi avata: {e}", file=sys.stderr)
        return 1
    if store.previous_root and store.previous_root != str(root):
        print(f"Tietokanta oli kirjaston {store.previous_root}; se on nyt käytössä kirjastolle {root}.", flush=True)
    store.close()
    preview_dir = (args.previews.expanduser() if args.previews else default_cache_dir()).resolve()
    if preview_dir.is_relative_to(root):
        print(
            f"VAROITUS: esikatselukansio {preview_dir} on kirjaston sisällä; palvelin kirjoittaa sinne.",
            file=sys.stderr,
        )
    if error := cache_error(preview_dir):
        print(
            f"VAROITUS: esikatselukansioon {preview_dir} ei voi kirjoittaa ({error}); esikatseluja ei voi "
            "tehdä. Valitse toinen kansio valitsimella --previews.",
            file=sys.stderr,
        )
    elif not preview_dir.is_relative_to(root):  # `cache prune` keeps the previews of the libraries registered
        cache.register_library(preview_dir, root, db_path)
    if not is_loopback(args.host):
        print(
            f"VAROITUS: palvelin kuuntelee osoitteessa {args.host}. Kuka tahansa verkossa voi selata kirjastoa "
            "ja tehdä päätöksiä; palvelimessa ei ole kirjautumista. Käytä vain luotetussa verkossa.",
            file=sys.stderr,
        )
    if error := bind_error(args.host, args.port):
        print(error, file=sys.stderr)
        return 1
    host = f"[{args.host}]" if ":" in args.host else args.host
    any_address = args.host in ("0.0.0.0", "::")
    url = f"http://{'127.0.0.1' if any_address else host}:{args.port}/"
    print(
        f"Kirjasto:     {root}\nTietokanta:   {db_path}\nEsikatselut:  {preview_dir}\nOsoite:       {url}"
        + ("  (kuuntelee kaikissa verkko-osoitteissa)" if any_address else ""),
        flush=True,
    )

    def ready() -> None:
        if not args.no_browser:
            threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()

    # requests must name this server in their Host header (DNS rebinding)
    allowed_hosts = [
        *LOOPBACK_HOSTS,
        *(own_host_names() if any_address else [host]),
        *(bracket(h) for h in args.allow_host),
    ]
    app = create_app(
        root,
        db_path,
        workers=max(1, args.workers),
        on_ready=ready,
        allowed_hosts=list(dict.fromkeys(h.lower() for h in allowed_hosts)),
        docs=args.docs,
        preview_dir=preview_dir,
    )
    # an open page keeps its progress stream (SSE) open for good: without a time limit, Ctrl+C would wait for it
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning", timeout_graceful_shutdown=SHUTDOWN_GRACE)
    return 0


def cache_prune(args: argparse.Namespace) -> int:
    from karsija.apply import default_undone_dir

    started = time.time()
    preview_dir = (args.previews.expanduser() if args.previews else default_cache_dir()).resolve()
    named = [p.expanduser().resolve() for p in args.root]
    for root in named:
        if not root.is_dir():
            print(f"Kansiota ei löydy: {root}", file=sys.stderr)
            return 1
    if not preview_dir.is_dir():
        print(f"Esikatselukansiota {preview_dir} ei ole; ei poistettavaa.")
        return 0
    forget = {p.expanduser().resolve() for p in args.forget}
    libraries: dict[Path, cache.Library] = {}
    for lib in cache.registered_libraries(preview_dir):
        libraries[lib.root] = lib
    for root in named:
        if root not in libraries:
            libraries[root] = cache.Library(root=root, db=default_db_path(root))
    unknown = forget - libraries.keys()
    if unknown:
        print(f"Kirjastoa ei ole rekisteröity: {', '.join(map(str, sorted(unknown)))}", file=sys.stderr)
        return 1
    if forget & set(named):
        print("Samaa kirjastoa ei voi sekä antaa että unohtaa (--forget).", file=sys.stderr)
        return 1
    keep = [lib for root, lib in sorted(libraries.items()) if root not in forget]
    if not keep:
        print(
            f"Ei tiedetä, mitkä kirjastot käyttävät esikatselukansiota {preview_dir}, joten mitään ei poisteta. "
            "Anna kirjastojen juuret: karsija cache prune ~/Kuvat ...",
            file=sys.stderr,
        )
        return 1

    undone = default_undone_dir().resolve()
    if preview_dir.is_relative_to(undone):
        print(f"Esikatselukansio {preview_dir} on palautuskansiossa {undone}; mitään ei poisteta.", file=sys.stderr)
        return 1
    for lib in keep:
        if preview_dir.is_relative_to(lib.root) or lib.root.is_relative_to(preview_dir):
            print(
                f"Esikatselukansio {preview_dir} ja kirjasto {lib.root} ovat sisäkkäin; mitään ei poisteta. "
                "Siirrä esikatselut kirjaston ulkopuolelle (serve --previews).",
                file=sys.stderr,
            )
            return 1
    missing = [lib.root for lib in keep if not cache.available(lib.root)]
    if missing:
        print(
            "Nämä kirjastot eivät ole saatavilla (kansiota tai sen YYYY/YYYY-MM-DD* -kansioita ei löydy), joten "
            "mitään ei poisteta:\n"
            + "".join(f"  {r}\n" for r in missing)
            # a root named on the command line can't be forgotten (and one not registered needs no forgetting)
            + (
                "Liitä levy tai, jos kirjastoa ei enää ole, anna --forget JUURI."
                if any(r not in named for r in missing)
                else "Tarkista, että annoit kirjaston juuren."
            ),
            file=sys.stderr,
        )
        return 1

    used: set[str] = set()
    counts: list[tuple[Path, int]] = []
    unreadable: list[Path] = []
    for lib in keep:
        etags, shots, failed = cache.used_etags(lib)
        used |= etags
        counts.append((lib.root, shots))
        unreadable += failed
    if unreadable:
        # their shots would count as gone and their previews as unused
        print(
            "Näitä tapahtumakansioita ei voi lukea, joten mitään ei poisteta:\n"
            + "".join(f"  {ev}\n" for ev in unreadable)
            + "Anna lukuoikeus kansioihin ja aja prune uudelleen.",
            file=sys.stderr,
        )
        return 1

    print(f"Esikatselukansio: {preview_dir}\nKirjastot:")
    for root, shots in counts:
        print(f"  {root} ({shots} kuvaa)")
    for root in sorted(forget):
        print(f"  {root} (unohdetaan)")

    found = cache.scan_cache(preview_dir, used, started)
    total = found.used_bytes + found.unused_bytes
    print(
        f"Välimuistissa {human_count(found.used_count + len(found.unused))} ({cache.human_size(total)}): "
        f"käytössä {human_count(found.used_count)} ({cache.human_size(found.used_bytes)}), "
        f"käyttämättä {human_count(len(found.unused))} ({cache.human_size(found.unused_bytes)})."
    )
    if not args.delete:
        if found.unused or forget:
            print("Mitään ei poistettu. Poista käyttämättömät valitsimella --delete.")
        return 0

    count, size, errors = cache.remove(found.unused)
    for lib in libraries.values():
        if lib.root in forget and lib.registration is not None:
            lib.registration.unlink(missing_ok=True)
        elif lib.root in named:
            cache.register_library(preview_dir, lib.root, lib.db or default_db_path(lib.root))
    print(
        f"Poistettu {human_count(count)} ({cache.human_size(size)}). Välimuistin koko nyt {cache.human_size(total - size)}."
    )
    for e in errors:
        print(f"Ei voitu poistaa: {e}", file=sys.stderr)
    return 1 if errors else 0


def human_count(n: int) -> str:
    return f"{n} esikatselu" if n == 1 else f"{n} esikatselua"


def analyse_events(store: Store, root: Path, events: list[Path], workers: int) -> dict[Path, list[Shot]]:
    """Analyse every shot of the events, reusing stored results for unchanged files."""
    jobs: list[tuple[Path, int, str, list[str], str]] = []
    results: dict[Path, list[Shot]] = {}
    for ev in events:
        results[ev] = []
        event_id = store.event_id(ev.relative_to(root).as_posix())
        for primary, files in collect_shots(ev):
            sig = Store.signature(files, root)
            hit = store.get(primary, sig)
            if hit:
                results[ev].append(hit)
            else:
                jobs.append((ev, event_id, primary, files, sig))

    cached = sum(len(v) for v in results.values())
    print(f"{len(events)} kansiota, {cached + len(jobs)} kuvaa ({cached} välimuistista, {len(jobs)} analysoitavana)")

    t0 = time.time()
    with cf.ProcessPoolExecutor(workers) as ex:
        futs = {ex.submit(analyse_file, p, f): (ev, eid, sig) for ev, eid, p, f, sig in jobs}
        for i, fut in enumerate(cf.as_completed(futs), 1):
            ev, eid, sig = futs[fut]
            shot = fut.result()
            results[ev].append(shot)
            if not shot.error:
                store.put(eid, shot, sig)
            if i % 50 == 0 or i == len(jobs):
                store.commit()
                rate = i / max(time.time() - t0, 1e-6)
                print(f"\r  {i}/{len(jobs)}  ({rate:.1f} kuvaa/s)", end="", flush=True)
    if jobs:
        print()
    return results


def moved_libraries(db_dir: Path) -> list[tuple[str, Path]]:
    """``(root, database)`` of the default databases in ``db_dir`` whose library root no longer exists."""
    out = []
    for path in sorted(db_dir.glob("*.sqlite")):
        root = stored_root(path)
        if root and not Path(root).exists():
            out.append((root, path))
    return out


def relocate(args: argparse.Namespace) -> int:
    """Move the default database of a library's old root to be the default database of its new root."""
    old = args.old.expanduser().resolve()
    new = args.new.expanduser().resolve()
    if not new.is_dir():
        print(f"Kansiota ei löydy: {new}", file=sys.stderr)
        return 1
    src, dst = default_db_path(old), default_db_path(new)
    if src == dst:
        print(f"Kirjastot ovat sama kansio; tietokanta {src} on jo käytössä.")
        return 0
    if not src.exists():
        print(f"Kirjaston {old} tietokantaa ei löydy ({src}).", file=sys.stderr)
        return 1
    if dst.exists():
        try:
            target = Store(dst)
            try:
                used = target.db.execute(
                    "SELECT (SELECT COUNT(*) FROM shots) + (SELECT COUNT(*) FROM settings) "
                    "+ (SELECT COUNT(*) FROM applies)"
                ).fetchone()[0]
            finally:
                target.close()
        except (sqlite3.Error, RuntimeError) as e:
            print(f"Kirjaston {new} tietokantaa {dst} ei voi avata: {e}", file=sys.stderr)
            return 1
        if used:
            print(
                f"Kirjastolla {new} on jo oma tietokanta, jossa on analyysejä, asetuksia tai toteutuksia ({dst}). "
                "Siirrä tai poista se ensin, jos haluat korvata sen.",
                file=sys.stderr,
            )
            return 1
    try:
        store = Store(src, new)  # upgrades it (paths relative to the root) and records the new root
        try:
            busy = store.db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            store.close()
    except (sqlite3.Error, RuntimeError) as e:
        print(f"Tietokantaa {src} ei voi avata: {e}", file=sys.stderr)
        return 1
    if busy:
        print(f"Tietokanta {src} on käytössä; pysäytä palvelin ensin.", file=sys.stderr)
        return 1
    for suffix in ("", "-wal", "-shm"):  # the empty database of the new root
        Path(f"{dst}{suffix}").unlink(missing_ok=True)
    for suffix in ("", "-wal", "-shm"):
        if os.path.exists(f"{src}{suffix}"):
            os.rename(f"{src}{suffix}", f"{dst}{suffix}")
    # the default preview folder's registration follows, or `cache prune` would wait for the old root to come back
    preview_dir = default_cache_dir().resolve()
    for lib in cache.registered_libraries(preview_dir):
        if lib.root == old and lib.registration is not None:
            lib.registration.unlink(missing_ok=True)
            cache.register_library(preview_dir, new, dst)
    print(f"Kirjaston {old} päätökset, kynnysarvot ja toteutushistoria ovat nyt kirjastolla {new} ({dst}).")
    return 0
