# karsija

Photo culling helper. It walks a library of event folders, scores every photo for sharpness and exposure, groups
near-identical shots (bursts, repeats) inside each event, picks the best of each group and suggests which shots to
keep and which to reject. You review the suggestions in the browser (`karsija serve`), and only then are your
decisions carried out in the library: rejects move into a `_karsitut/` subfolder and ratings go into the XMP
sidecars. **Nothing is ever deleted**, and every apply in the browser (Toteuta) can be undone.

`karsija scan` does the same analysis in one batch and writes an HTML report instead (see [`scan`](#scan)).

## Install

Python 3.12 or newer and [uv](https://docs.astral.sh/uv/):

```sh
uv tool install .       # installs the `karsija` command
uv sync                 # or, in a development checkout; then run it as `uv run karsija …`
```

Dependencies: numpy, opencv-python-headless, pillow, pillow-heif, rawpy, fastapi and uvicorn, all installed by uv.

HEIC files are read with [pillow-heif](https://github.com/bigcat88/pillow_heif) (libheif), upright and with their
EXIF. A shot saved as both HEIC and JPEG is analysed and previewed from the JPEG.

RAW files are read with [rawpy](https://github.com/letmaik/rawpy) (LibRaw), a required dependency with wheels for
the common platforms; where it has none, the install fails. If rawpy is installed but cannot be imported (e.g. a
broken LibRaw), karsija still runs: a RAW+JPEG pair is analysed and previewed
from its JPEG, but a RAW without a JPEG cannot be analysed (it is judged *error* and never suggested for rejection)
and its preview fails with `RAW-kuvan esikatselu vaatii rawpy-paketin`.

## Library layout

```
~/Kuvat/                          ROOT
  2025/                           YYYY
    2025-06-14-juhannus/          YYYY-MM-DD[-name]: one event
      DSC_0001.NEF                a shot: files with the same stem (RAW + JPEG)
      DSC_0001.JPG
      DSC_0001.NEF.xmp            sidecars (darktable style name.ext.xmp, or name.xmp)
      _karsitut/                  rejects moved here by Toteuta
    2025-06-20/
```

Year folders are named with four digits, event folders start with `YYYY-MM-DD`; anything after that is the event's
name. Other folders are ignored, and only the files directly in an event folder count (so `_karsitut/` is not
reviewed again). Files with the same stem form one shot, with the RAW as its primary file; it is analysed and
previewed from its JPEG (or PNG, TIFF, WebP) if it has one, then its HEIC, else the RAW's embedded preview. Recognised
formats: JPEG, PNG, TIFF, WebP, HEIC and the RAW formats NEF, NRW, CR2, CR3, ARW, DNG, ORF, RW2, RAF, PEF and SRW.

## Usage

```sh
karsija serve ~/Kuvat                            # opens http://127.0.0.1:8765/ in the browser
karsija serve ~/Kuvat --port 9000 --no-browser
karsija serve ~/Kuvat --docs                     # also the API test page at /docs
karsija serve --help                             # --host, --allow-host, --workers, --db, --previews

karsija scan ~/Kuvat                             # batch analysis and HTML report, see below
karsija scan ~/Kuvat --only 2025-06 --report ~/karsinta
karsija scan --help                              # all options and thresholds

karsija faces ~/Kuvat --only 2025-06             # try face-aware judging, see below
karsija sharpness ~/Kuvat --only 2025-06         # compare the sharpness measure with the old one, see below

karsija cache prune                              # cache size and what a prune would remove
karsija cache prune --delete                     # remove the previews no current shot uses
```

In a development checkout, prefix these with `uv run` (`uv run karsija serve ~/Kuvat`); `python -m karsija` works
too.

The workflow: **serve** the library, **Analysoi** an event (or all of them), review it in **Tapahtuma** with the
keyboard, check the result in the **Loupe** and **Vertailu**, then **Toteuta** to carry out your decisions.

## Views

The UI is in Finnish. It needs no network: Preact and htm are vendored in `karsija/static/vendor/` (versions and
licences in its README), there is no build step, and the page's Content-Security-Policy lets it load nothing from
other sites. Stopping the server (Ctrl+C) waits at most two seconds for open pages to let go.

### Kirjasto

The page `serve` opens: the event folders by year, with each event's shot count, cull candidates (shots judged
blurry or similar) and how many shots are reviewed and unreviewed. Events the server has not analysed yet are
marked *Ei analysoitu*; the others show when they were last analysed. Analysis does not start on its own:
**Analysoi** analyses one event (**Analysoi uudelleen** once it has been analysed; unchanged shots come from the
cache, so a second run mostly regroups), **Analysoi kaikki** the whole library, and a progress bar follows it; the
counts update when it finishes. While **Analysoi kaikki** runs, the events show *mukana kirjaston analyysissä*
instead of their own button: they are part of that analysis and cannot be started on their own meanwhile.

The counts are those of the last analysis. Kirjasto also compares each analysed event's folder with the shots
stored for it and marks the event when they differ, for example **12 uutta kuvaa, 1 kuva puuttuu**: new shots (not
analysed yet, or back after being missing), changed ones (a file added to the shot, removed or modified since: its
size or modification time differs) and missing ones. Shots moved to the event's `_karsitut/` folder, by Toteuta or
by hand, do not count as missing; one moved back into the event folder by hand counts as new until the event is
analysed again. Then it is back in the grid with its earlier decision, so the next Toteuta moves a reject into
`_karsitut/` again: change the decision there to keep the shot (restoring it from [Karsitut](#karsitut) instead
clears the decision). A marked event's **Analysoi uudelleen** is highlighted, its *Tarkastamatta* shows 0 instead of
*valmis* (as it does for a moment while the check is still running), and the summary line says how many analysed
events have changed. The check lists each folder and its `_karsitut/` once and reads each
file's size and time (no file is opened), several folders at a time; the list is shown without waiting for it, so a
large library or a network drive only delays the marks. A library of 200 events and 100 000 shots (150 000 files)
on a local SSD takes about 0.9 seconds; on a network drive it depends on how fast the drive answers. The page checks
again when it is loaded and when an analysis ends.

If an analysis fails, its error stays on the event's row (or under **Analysoi kaikki**) until the event is analysed
again; the page forgets it on reload. An analysis cut short by stopping the server fails with *keskeytyi*. While
the server cannot be reached, a banner says so, and the page reconnects, shows the analyses that ended meanwhile
and reloads the counts by itself.

### Tapahtuma

An event's name opens **Tapahtuma** (`#/event/<id>`), the review grid. Similar shots (bursts, repeats) sit together in a
box, single shots without one. A card's colour is the automatic verdict (green best, grey keep, amber similar, red
blurry, purple error), with its suggestion (*→ pidä* / *→ hylkää*), the reason and the sharpness (in a group also as %
of the group's sharpest). Your own decision is a badge in the corner (✓ kept, ✕ rejected and dimmed) and the stars at
the bottom; without one, the suggestion stands. A rating or label given in another program (darktable, digiKam,
Lightroom) shows in the top left corner, apart from karsija's stars: *XMP ★★★★* in light blue, the label as a coloured
dot (see [Ratings from other programs](#ratings-from-other-programs)). **Vain ehdokkaat** shows only shots judged
similar or blurry, **Vain ryhmät** only groups of more than one shot, **Vain tarkastamattomat** only shots without a
decision, **Vain hylätyt** only shots you rejected and **Vain pidetyt** only shots you kept (stars count as a keep). The
filters also choose the shots the loupe and Vertailu step through, and the position there names the active ones. A shot
whose decision changes meanwhile stays until the filters change or the event reloads (e.g. when an analysis ends), so
the cursor does not jump away from it. A shot is either undecided, rejected or kept, so Vain tarkastamattomat, Vain
hylätyt and Vain pidetyt exclude each other: switching one on switches the others off, and the page says so. The other
filters combine freely, e.g. Vain ehdokkaat with Vain pidetyt for the candidates you kept. A click picks a shot, a
double-click opens it (like Enter). The whole event can be reviewed with the keyboard (see [Keyboard
shortcuts](#keyboard-shortcuts)).

Decisions show at once and are saved in the background, one at a time in the order they were made. A decision the
server refuses is taken back, and the error stays under the toolbar until closed (× or Esc); further failures are
counted there.
Ctrl+Z undoes the last decision stored on the server, even one made before the page was opened or in another event
(the page then says so).

**Hyväksy loput** (in the grid's toolbar) finishes an event in one step: it accepts the suggestion for every shot of
the event that has no decision yet, singles and groups alike, instead of a Space for each. It first shows how many
shots it would keep and reject (*Pidetään 12 kuvaa, hylätään 30 kuvaa.*) and stores nothing until confirmed with
**Hyväksy**. Decisions already made (stars too) stay as they are, and shots without an automatic verdict (not
analysed, or analysis failed) have no suggestion and stay undecided; the summary counts both. Shots hidden by the
filters are included, like with Space: when a filter is on, the summary says how many of the accepted shots it hides.
One Ctrl+Z undoes the whole accept.
It only stores decisions: no library file is touched until the event is applied with Toteuta, which still has to be
confirmed. While its dialog is open, the review keys do nothing and Esc closes it.

**P/X: seuraavaan** in the toolbar (in Tapahtuma, the loupe and Vertailu) makes P and X also move on to the next
shown shot, so each decision takes one key press; in Vertailu it moves to the group's next shot and stops at the
last one. Stars, 0 and U do not move: stars are often changed again right away. Ctrl+Z still goes back to the shot
it undoes. The setting is off at first and is remembered by the browser (its `localStorage`, per address, so the
same `--port` keeps it).

The toolbar also has **Asetukset** (see [Calibrating thresholds](#calibrating-thresholds)) and **Toteuta**. Under
the grid, **Karsitut** shows the shots an apply moved out of the event, from where single ones can be restored (see
[Karsitut](#karsitut)), and **Toteutukset** lists the event's applies (see [Safety model](#safety-model)).

### Loupe

Enter (or a double-click) opens the current shot in the **loupe** (`#/event/<id>/loupe/<shot>`): its 2560 px
preview, fitted to the window (never enlarged past one original pixel per screen pixel). Z or a click zooms in to
100 %: one pixel of the full-resolution image (the JPEG itself, or the RAW's embedded preview) per screen pixel, so
slight misfocus or shake shows. The zoom is around the pointer; beside the image, around its nearest edge, and with
Z while the pointer is off the image area, around the centre. Where 100 % would hardly enlarge the fitted image (a
HiDPI screen), it zooms to one original pixel per CSS pixel instead (200 % on a 2× screen); the corner label shows
which. Where even that would not enlarge it (the image already shows whole at full size), the image does not zoom.
Drag to pan, Z or a click again to fit.

The full-resolution image is loaded only once zoomed in, and let go when zooming out or moving to another shot;
until it has loaded, the 2560 px preview stands in, enlarged to the same place, labelled *ladataan täyttä
tarkkuutta…*. Its size comes from the file's headers beforehand, so the zoom does not jump when it arrives. An
original no larger than the 2560 px preview is not loaded at all: the preview already has every pixel of it. If it
cannot be loaded, the label says so and the preview stays. The zoom and the spot stay when moving to the next shot,
so a burst can be compared zoomed in; until the next full preview has loaded, its grid preview stands in at the same
place, labelled *ladataan…*. If the full preview cannot be made, the stage says so over the grid preview, which is
too small to judge sharpness from.

Beside the image: where the shot is among the shown ones (and which filters hide the others), your decision and
stars, under **Muu ohjelma** the rating and label given in another program (and a sidecar that could not be read,
with why), the automatic verdict with its suggestion and reason, the sharpness (in a group also as % of the group's
sharpest), blown highlights and crushed shadows (% of the pixels), the capture time, and the shutter speed,
aperture, ISO, focal length (and its 35 mm equivalent when the camera stores another), camera and lens when the
file's EXIF has them, and the shot's files (RAW and JPEG). Every key except Enter works in the loupe as in the grid,
the filters still apply, and the next and previous shots' previews load ahead. Esc (or Back) returns to the grid
where it was left, scrolled only as far as the current shot needs.

### Vertailu

C opens **Vertailu** (`#/event/<id>/compare/<group>`) for the current shot's group: its shown shots side by side, best
first (the one judged best, then by sharpness, shots that could not be analysed last), two or three in a row (three in a
2 × 2 grid on a window under 72rem), four in a 2 × 2 grid; on a narrow window one under another, and the page scrolls. A
larger group shows four at a time: ← → move the selection within the group, and the panes follow it only as far as they
need. Above the panes: which of the comparable groups this is, how many shots it shows (and how many a filter hides),
the active filters and, in a larger group, which four are shown. Under each pane: the automatic verdict and its
suggestion, your decision and stars (and another program's, *XMP ★…*), the sharpness with its % of the group's sharpest,
and the file name. A click selects a pane; P, X, 0–5 and U apply to the selected one, and Enter opens it in the loupe.

A click on the selected pane, or Z, zooms every pane in to the same spot: around the pointer when it is over a pane,
otherwise around the centre of the selected pane (or, if its image would not enlarge, of the first one whose image
would). One viewport drives them all, its centre as fractions of each image and its size as the length of the
image's long edge, so the same spot shows at the same size even where the previews differ in size, shape or
orientation. The zoom is 100 % of the pane zoomed in on: one pixel of its full-resolution image per screen pixel
(or 200 %, as in the loupe), and each pane's label shows its own; a pane whose image would not enlarge
stays fitted, labelled *sovitettu, ei suurennettavissa*. Each zoomed-in pane loads its own full-resolution image as
the loupe does, with its 2560 px preview standing in until then.
Drag any zoomed pane to pan them all; a click on the selected pane or Z fits them again. The zoom stays while ← →
move the selection; another group starts fitted. Previews load as in the loupe (the grid preview stands in, labelled
*ladataan…*), and the panes just outside the four shown and the next group's first four load ahead (their full
previews only, never their full-resolution images).

Memory: the browser holds a loaded image decoded, 4 bytes a pixel, so four zoomed-in panes of 24 MP shots take about
400 MB (four 45 MP shots about 720 MB), one in the loupe about 100 MB. That is freed as the images are let go:
zooming out, a pane leaving the four shown, or another group. Fitted, the panes hold only their previews (about
17 MB each).

Space accepts the group's suggestion and opens the next group with two or more shots shown (after the last one it
stays and says how many shots are still without a decision; Space skips single shots); ↑ ↓ move between such
groups. Esc (or Back) returns to the grid. A shot with no group, or a group a filter has cut to one shot, cannot be
compared: C says so in the grid, an address to such a group says so on the page, and Ctrl+Z in the compare view that
undoes a decision of such a shot shows it in the loupe.

## Keyboard shortcuts

The same keys work in Tapahtuma, the loupe and Vertailu; ? lists them on the page.

| Key | |
|---|---|
| ← → | previous / next shot (hold to run through them); in compare, within the group |
| ↑ ↓ | previous / next group; in compare, the previous / next group with two or more shots shown |
| P, X | keep, reject; with **P/X: seuraavaan** on, then the next shot (in compare, the group's next one) |
| 1–5, 0 | stars; 1–5 also keep the shot (a rejected one too), in the same step, so Ctrl+Z takes back both; 0 takes the stars off and leaves the decision |
| U | back to the suggestion: clears the decision and the stars |
| Space | accept the suggestion for the group's shots that have no decision yet (also those a filter hides) and go to the next group (in compare, the next group with two or more shots shown) |
| Ctrl+Z | undo the last decision (a Space, or a Hyväksy loput, counts as one); again to go further back |
| Enter, C | open the shot (in compare, the selected one) in the loupe, compare the group's shots |
| Z | in the loupe and compare: zoom in (100 % of the original; 200 % on a 2× screen when the original is small) around the pointer (or the centre; in compare, of the selected pane) / fit |
| Esc | back to the grid; in the grid, closes the message under the toolbar, then Asetukset |
| ? | all of these on the page |

Only ← → and ↑ ↓ repeat while held, so holding P or Space does not decide shot after shot (with **P/X: seuraavaan**
on, holding P decides one shot and moves on once). While the Toteuta or Hyväksy loput dialog is open, the review
keys do nothing. Hyväksy loput has no key of its own: it is the toolbar button (see [Tapahtuma](#tapahtuma)).

## Safety model

In `karsija serve`:

- **Nothing is deleted.** karsija moves files within the event folder and writes XMP sidecars and its apply log;
  restoring moves the files back and sets the sidecars the apply created aside in `~/.cache/karsija/undone/`.
- **Decisions live only in the server's database** until you apply them. Reviewing, analysing and changing the
  thresholds never touch the library; the server writes into it only when an event is applied (Toteuta) or
  restored (Palauta karsitut, or single shots from Karsitut).
- **Only reviewed shots are applied.** Shots without a decision of your own (keep or reject) are never touched,
  whatever their automatic verdict. Stars count as a keep, so a shot you gave stars is always applied.
- **Rejects go to `_karsitut/`** in the event folder, together with their RAW, JPEG and sidecars.
- **XMP is merged, not replaced**: only the rating and label are written, everything else in the sidecar stays.
- **Every apply is logged and can be reversed** with Palauta karsitut, or one shot at a time from Karsitut.
- **The server listens on loopback only** by default.

`karsija scan` never moves photos. Its `--write-xmp` is the one exception to the rules above: it writes the automatic
verdicts to the sidecars directly, without review. It is not logged and cannot be restored with Palauta karsitut, and
`--xmp-overwrite` replaces your own ratings and labels without keeping a copy. (`scan --move`, which moved rejects
without review or a log, has been removed; use Toteuta.) Nor does `scan` read ratings from other programs (see [Ratings
from other programs](#ratings-from-other-programs)): a shot you starred in darktable or Lightroom can still be rated as
a reject.

### Toteuta

**Toteuta** (in the grid's toolbar) carries out the event's decisions in the library. It first shows what it would
do (*siirretään N kuvaa, kirjoitetaan M XMP:tä, K tarkastamatta*) and does nothing until confirmed. While it is
open, the review keys do nothing and Esc closes it (except while the apply runs):

- Each shot you rejected moves into the event folder's `_karsitut/`, with its RAW, its JPEG and its sidecars of both
  styles (`name.xmp`, `name.ext.xmp`).
- Every shot with a decision (keep or reject) gets its rating and label in its XMP sidecars, merged as described in
  [XMP sidecars](#xmp-sidecars): a reject is -1 / Red, a keep your stars unchanged or else 3. Every keep without
  stars gets the same 3, whether it is the group's best or another shot you picked, so higher ratings stay yours to
  give; the best is told apart only by its Green label. A keep without stars leaves the sidecars of a shot that hold
  a rating or label of your own alone; the confirmation counts those shots.
- Shots without a decision are never touched, whatever their automatic verdict (stars always come with a keep).
- The apply's log goes into `_karsitut/` too, so the folder is made even when no shot is rejected.
- Nothing is overwritten. A file already in `_karsitut/` under the same name, a sidecar that is not valid XMP or is
  read-only, a file of the shot that has gone (analyse the event again), or a `_karsitut` that is a symlink or not
  a folder, is listed as a conflict with what to do. Toteuta cannot be confirmed until it is fixed; **Tarkista
  uudelleen** then checks the plan again. Nor can it while an analysis of the event is queued or running.
- **Näytä hylätyt kuvat** (shown when some shot would move) closes the dialog and switches the grid to Vain hylätyt
  alone, so the rejects can be looked through once more as images (and changed, e.g. with P) before Toteuta. Vain
  hylätyt off shows every shot again.
- If the files or decisions change between the confirmation and the click (another tab, another program), the
  server refuses with *suunnitelma on muuttunut* and nothing changes; check the plan again. If an apply fails part
  way (a full disk), the dialog says so, and the apply is in the history below, from where it can be restored.

The moved shots leave the grid and no longer count in the event's or Kirjasto's numbers. Ctrl+Z does not undo an
apply, nor any longer the decisions it carried out: the first Ctrl+Z after Toteuta only says so, the next one
undoes the latest decision still on the undo stack.

### Palauta karsitut

Under the grid, **Toteutukset** lists the event's applies; **Palauta karsitut** reverses one: the files move back,
the sidecars get their earlier content back, and the sidecars the apply created move into
`~/.cache/karsija/undone/<id>/` (`$XDG_CACHE_HOME/karsija/undone/` when that is set), with the apply's log. A
sidecar changed since the apply (e.g. in darktable) is copied there before its earlier content is written back.
Nothing is deleted; `_karsitut/` is removed only if the apply made it and it is empty again. A shot none of whose
moved files is found (deleted by hand) is left out of the grid. Only the newest apply of an event not yet restored
can be restored, so restore them newest first; to get single shots back, use [Karsitut](#karsitut). A file the apply was to write through a path that now leads out of
the library (a symlink put there since) stops the restore before it changes anything. Your decisions stay as they
were (though Ctrl+Z still cannot undo them), so the event can be applied again.

Every operation is logged before anything changes, in the server's database and in
`<event>/_karsitut/karsija-apply-<id>.json` (with each sidecar's earlier content), so an apply cut short by a crash
or a full disk can still be restored: restore checks each operation against the files rather than trusting the log.
A restore cut short can be run again.

### Karsitut

Under the grid, **Karsitut** (folded; it shows the count and their size on disk) lists the event's shots that an
apply moved into `_karsitut/`, each with its preview, its size on disk (RAW, JPEG and sidecars together) and a
checkbox. A preview that is not in the cache (e.g. removed by `cache prune`) is made from the moved file. **Palauta
valitut** restores the selected shots on their own, without undoing the rest of their apply:

- Each shot's RAW, JPEG and sidecars move back, and the sidecars get their content from before the apply, just as
  Palauta karsitut would do for them: a sidecar the apply created moves into `~/.cache/karsija/undone/<id>/`, and one
  changed since the apply is copied there before its earlier content is written back. Nothing is deleted.
- Nothing is overwritten. If a file of a shot is in the event folder again under the same name (or a moved file is
  found nowhere), the restore says which and changes nothing, for any of the selected shots. A shot with a moved
  file found nowhere is marked *puuttuu* and cannot be selected (Palauta karsitut brings back the files it finds).
- Sidecars set aside are named with their folder in the message (*Kansio: …*).
- The shot's reject decision is cleared: it is back in the grid without a decision (and with sidecars as before the
  apply), so the next Toteuta leaves it alone until you decide again. Ctrl+Z does not bring the reject back.
- It is logged: the operations restored are marked with the time in the server's database and in the apply's JSON
  log, and **Toteutukset** counts the shots restored this way (*1 kuva palautettu erikseen*).
- **Palauta karsitut** still reverses the rest of the apply afterwards; it leaves the shots restored on their own,
  and any change you have made to them since, alone. A restored shot that you reject and apply again belongs to the
  new apply.

### XMP sidecars

Toteuta and `scan --write-xmp` write the rating and label the same way:

- Only `xmp:Rating` and `xmp:Label` are written. Every existing `name.xmp` (digiKam, Lightroom) and `name.ext.xmp`
  (darktable, also for the JPEG of a RAW+JPEG pair) is updated in place, keeping all its other data (edit history,
  tags, face regions). `name.xmp` is created only when the photo has no sidecar of either kind.
- A photo whose sidecar already holds a rating or label of the user's own (anything karsija does not write itself:
  e.g. 4 stars, 5 stars without Green, or Purple) is left alone and counted as such. The 5 / Green that earlier
  versions wrote for the best of a group still counts as karsija's own and is replaced with the current values. With
  `scan`, `--xmp-overwrite` replaces the user's own values too. For keep, an existing label is removed only if it is
  one karsija writes (Green, Yellow, Red).
- Lightroom and Bridge show both fields; darktable and digiKam read the stars from `xmp:Rating`, but keep their
  colour labels elsewhere (`darktable:colorlabels`, `digiKam:ColorLabel`), so karsija's label does not show there.
  darktable reads sidecars only for new images unless "look for updated XMP files on startup" is enabled (or the
  sidecar is reloaded by hand); otherwise it later overwrites karsija's rating from its own database.
- A sidecar that already has the values is not rewritten. If a sidecar is not valid XMP, cannot be read or is
  read-only, none of that photo's sidecars is changed.
- The other data survives, but the file is re-serialised, so its layout can change (e.g. line breaks between
  attributes, where namespaces are declared, quote style).

### Ratings from other programs

The server's analysis also reads `xmp:Rating` and `xmp:Label` from each shot's sidecars (the same ones Toteuta
writes), so stars and labels given in darktable, digiKam or Lightroom show in the grid, the loupe and Vertailu,
apart from the stars given in karsija. They are only shown: karsija's own stars and decisions are not set from them.

- **A shot with stars of your own (1–5) is not suggested for rejection.** Were it judged blurry or similar, it is
  judged a keep instead, and its reason begins with *omat tähdet (N) sivutiedostossa, ei ehdoteta hylättäväksi*,
  followed by why it would have been a candidate. It no longer counts as a cull candidate, and accepting its group's
  suggestion keeps it. A rating of 0 (none) or -1 (rejected there) protects nothing.
- **Values karsija wrote itself are not yours**: a sidecar whose content is exactly what an apply not yet restored
  wrote into it, or one such an apply last wrote and another program has rewritten since, with the rating and label
  that apply would write (3, 1, -1 or the shot's stars in karsija; Green, Yellow, Red or none). Neither are the pairs
  only karsija's verdicts give, as `scan --write-xmp` writes them: 3 / Green, 1 / Yellow, -1 / Red, and 5 / Green,
  which earlier versions wrote for the best (a pair you gave by hand in exactly that combination is taken as
  karsija's too), nor a sidecar exactly as karsija creates one for a shot that had none. `scan --write-xmp` writes 3
  without a label for a keep: in a sidecar it created that is recognised, but merged into an existing sidecar
  (darktable, digiKam) it cannot be told apart from your own 3 stars, as `scan` keeps no record the server reads. It
  then shows as another program's rating and protects the shot.
- With several sidecars, the highest rating of them and the first label count. A rating that is not a number in
  -1..5 counts as none.
- **A changed sidecar is noticed at the next analysis** (Analysoi, Analysoi uudelleen, Analysoi kaikki) without
  analysing the image again: each sidecar is read only when its name, size or modification time differs from when
  it was last read. A settings change judges again with the values last read.
- **A sidecar that is not valid XMP, cannot be read or is larger than 16 MiB fails nothing**: it counts as having no
  values, and the loupe says which sidecar it is and why. The other sidecars of the shot are still read. Something
  other than a regular file at a sidecar's name (a FIFO, a device) is passed over.

### Network

The server binds `127.0.0.1` by default. Any `--host` that is not a loopback address (`localhost`, `127.0.0.0/8`,
`::1`) prints a warning: the server has no login, so anyone who can reach it can browse the library, record
decisions and apply them (move files). Writes from other web sites are refused, and requests must name the server in
their `Host` header, so a web page open in the browser cannot use the server either. The accepted names are
`localhost`, `127.0.0.1`, `[::1]` and the `--host` address; with `--host 0.0.0.0` or `::`, also this machine's host
name (`name` and `name.local`) and its addresses. Open the server by one of these, or add another name with
`--allow-host NAME` (repeatable). Any other name gets `400 tuntematon Host-otsake`, which lists the accepted names.

Only image files inside the library root (and previews made from them) are served; `..`, absolute paths and
symlinks that lead outside it are rejected. A shot's full-resolution image is served straight from the library only
when it is an upright JPEG, after checking again that it resolves inside the root. `--docs` is off by default because the `/docs` page loads Swagger UI
from cdn.jsdelivr.net.

## Calibrating thresholds

How shots are grouped and judged depends on five thresholds. **Asetukset** (in the grid's toolbar) shows them as
sliders, the same for every event, beside the event's sharpness as a histogram on a logarithmic axis.

First, how sharpness is measured: on a copy of the image scaled to 2048 px on its long edge, the frame is split into
8 × 8 tiles, flat tiles (sky, blown-out areas) are skipped, and each tile's sharpness is its second-derivative
energy in its *weakest* of four directions, so camera shake, which smears detail along one direction, scores low. A
shot's sharpness is the mean of its sharpest ~10 % of tiles: a shallow depth-of-field shot with a sharp subject
scores high, a missed focus has no sharp tiles. The number has no unit; it depends on the camera, the scene and the
image size, which is why the histogram helps.

Noise also has second-derivative energy, and at 2048 px less of it is averaged away than at a smaller size, so a
high-ISO shot would look sharper than it is. The energy the image's noise adds is estimated from the image itself,
from its smoothest 16 px blocks (sky, out-of-focus background, skin; blocks with clipped pixels are left out), and
taken off every tile's. A frame filled with fine texture everywhere (foliage, gravel) has no smooth blocks, so part
of its texture counts as noise and it scores somewhat lower than its detail would suggest. Grouping (dHash, colour
histogram), clipping and faces still use a copy scaled to 1024 px.

In a synthetic test (a 6000 px frame), a Gaussian blur of sigma 1 px keeps about 54 % of the sharp frame's score,
against 82 % when sharpness was measured at 1024 px, and heavy noise (standard deviation 25) moves the score by about
1 %, against doubling it at 2048 px without the noise estimate. Scores are therefore spread further apart than
before: a slightly soft shot of a burst falls further behind its sharpest, and the shares below (`rel_blur`,
`sim_keep`) are smaller numbers than they were.

Grouping (within an event, shots in capture-time order; a shot joins the group of the previous shot of the same
camera when both hold):

- **`gap`** (default 3 s, 0–3600): the most seconds between two consecutive shots of a group. Raise it if bursts
  with pauses split into several groups, lower it if separate moments are lumped together.
- **`hamming`** (default 40, 0–256): how different two consecutive shots may look, as differing bits of a 256-bit
  difference hash (dHash) of the image. Up to twice this is still allowed when the colour histograms are nearly the
  same. Raise it to group shots with more movement or reframing, lower it if shots of different subjects end up
  together.

Each camera, as named in the shots' EXIF, is chained on its own, so when two cameras shoot the same moment, their
interleaved bursts still form a group each. Shots without a camera in their EXIF are chained together, as if from
one camera. Two bodies of the same model count as one camera (no serial number is stored), so their interleaved
shots are compared with each other as before. Groups are numbered in the order of their first shot.

Judging:

- **`abs_blur`** (default 10, 0–1000000): a shot sharper than this is never blurry by this rule; anything below is.
  The solid line in the histogram.
- **`rel_blur`** (default 0.05, 0–1): a shot under this fraction of the event's median sharpness is blurry, so the
  limit follows the event (a dim indoor event has a lower median than a sunny one). The dashed line in the
  histogram, at `rel_blur` × the median; the faint dotted one is the median itself.
- **`sim_keep`** (default 0, 0–1): in a group, the sharpest shot is *best* (unless it is blurry) and the others
  *similar*, suggested for rejection. With `sim_keep` above 0, a shot at least this fraction of the best's
  sharpness is suggested to keep instead (e.g. 0.85 keeps shots that are about as sharp as the best: on the
  synthetic test, 0.85 is a blur of sigma 0.5 px on a 6000 px frame). 0 keeps only the best.

Exposure can pick the best too, from the clipping already measured (blown highlights plus crushed shadows, as a
share of the frame; nothing is analysed again): among the shots of a group at least 85 % as sharp as the sharpest,
the least clipped one is *best* if it clips at least 2 percentage points less than the sharpest. A clearly sharper
shot (the others under 85 % of it) still wins however much it clips, a small difference in clipping does not override
sharpness, and a blurry shot never wins on exposure over one that is not. When exposure decided, the best's reason
ends *valotus ratkaisi* with its clipping, and a sharper shot that lost says *ryhmän parhaan valotus on parempi*
with both shots' clipping, never that the best is sharper. These limits are fixed, not thresholds.

A shot is blurry when it is under either line, so the higher line decides. In the histogram the part of each bar
under it (the shots judged blurry) is red and the caption counts them; the lines move while the sliders do. A good
start: look at an event you know, and move `abs_blur` and `rel_blur` until the red part is the shots you would
throw away, then check a few in the loupe. If the event's histogram has two humps, the limit belongs in the valley
between them.

Nothing changes until **Käytä**, which stores the thresholds and groups and judges every analysed event again from
the stored metrics (no image is analysed again); the grid, its counts and Kirjasto's then show the new verdicts.
Your decisions stay as they are, also on shots whose group or verdict changes. **Peru muutokset** puts the sliders
back to the stored values, **Oletukset** to the defaults (a threshold at its default follows it, also if a later
version changes it). Esc or × closes the panel; a change not yet applied stays in it until the event view is left.

The server's thresholds are its own; `scan` takes the same five as flags (`--abs-blur`, `--rel-blur`, `--gap`,
`--hamming`, `--sim-keep`), which do not apply to the server.

### After upgrading to the 2048 px measure

Sharpness used to be measured at 1024 px without the noise estimate. A database from before (schema 7 or older)
keeps its old analyses until they are replaced: every shot is analysed again on its event's next **Analysoi** (or
`scan`), which takes as long as the first analysis did. Previews are named after the same signature, so they are
made again too; `karsija cache prune --delete` removes the old ones afterwards. Your decisions stay. The stored
thresholds are carried over once, when the database is upgraded to schema 8:

- `abs_blur` stays as it is. The new scores are scaled so that a blurry shot scores about what it did before (on the
  synthetic test, shots that scored 10–12 before score 10–11 now, and 23–30 score 22–39), so the threshold cuts at
  about the same blur.
- A stored `rel_blur` or `sim_keep` becomes the share of the new measure that cuts at about the same blur: 0.25 →
  0.053, 0.5 → 0.165, 0.9 → 0.702, 0.95 → 0.844. The conversion was measured on synthetic images; check it on an
  event you know (see above), the same way as when calibrating for the first time.
- `gap` and `hamming` stay: grouping is measured as before.

The upgrade also marks every event as not analysed: Kirjasto shows it as **Ei analysoitu** (with the number of shots
kept from the earlier analysis) and offers **Analysoi**. Its stored verdicts stay as they were until then, and a
change of thresholds (**Käytä**) does not judge its old scores again.

`karsija sharpness ROOT [--only TEXT]` compares the two measures on real photos: it analyses the events one shot at
a time with both, judges each event with each measure's default thresholds (`rel_blur` 0.25 before, 0.05 now), and
prints the shots whose blurry verdict changed and the groups whose best changed (file names and ISO, to look at in
the loupe which measure was right), how many shots each judged blurry below and at or above ISO 1600, and the
analysis time per shot of both. It writes nothing.

## Faces

Tile sharpness alone can prefer a portrait with a sharp background and a soft face. With a face model installed,
the analysis also looks for faces with OpenCV's YuNet detector (`cv2.FaceDetectorYN`), offline, on a copy of the
image scaled to 960 px on its long edge. Faces under 24 px there, and faces under a quarter of the largest face's
area (people far behind), are left out; a shot's *face sharpness* is the mean sharpness of the rest, each measured
over its box like a tile (at 2048 px, noise taken off).

In a group where **every** shot has a face, the best is the one with the sharpest faces, among the shots that are
not blurry; the exposure rule above, `sim_keep` and the *% of the best* in the reasons then compare face sharpness
too. Blurry is still judged by the whole frame (the thresholds above are calibrated on it), and a group where the
detector missed the face in even one shot is judged by the frame, as are single shots and events without faces:
exactly as without a model. When the faces picked another best than the frame would have, the grid's and Vertailu's
cards show ☺ before the verdict, the best's reason ends *kasvot ratkaisivat* and the others' reasons say *ryhmän
parhaan kasvot ovat terävämmät*; the loupe's **Kasvot** row shows the number of faces, their sharpness and whether
they decided.

The model is not bundled yet: put `face_detection_yunet_2023mar.onnx` in `karsija/models/` (see its
[README](karsija/models/README.md); MIT licence, about 230 kB) or point `$KARSIJA_FACE_MODEL` at it. Without it no
faces are looked for. Once it is there, shots analysed without it are analysed again on the next **Analysoi** (or
`scan`), so their faces get looked for. A model file that cannot be read (such as an LFS pointer) counts as none:
karsija says so once on stderr (*Kasvomallia … ei voi lukea*, in the server log or the terminal), `karsija faces`
exits 1 with that message, and shots are judged by the frame.

`karsija faces ROOT [--only TEXT]` is the prototype check for real photos: it analyses the events one shot at a
time, judges them with the default thresholds by the faces and as without them, and prints how many groups the
faces ranked, the groups whose best changed (file names, to look at in the loupe whether for the better) and the
analysis and face detection time per shot. It writes nothing.

## Where data lives

| What | Where |
|---|---|
| Server database (analyses, decisions, thresholds, apply history) | `~/.local/share/karsija/<hash>.sqlite` (`$XDG_DATA_HOME/karsija/`), or `serve --db FILE` |
| Preview cache | `~/.cache/karsija/previews/` (`$XDG_CACHE_HOME/karsija/previews/`), or `serve --previews DIR` |
| Libraries that use a preview folder (for `cache prune`) | `<preview folder>/libraries/<hash>.json` |
| Apply logs | `<event>/_karsitut/karsija-apply-<id>.json`, and in the server database |
| Restored applies (created sidecars, changed sidecars, logs) | `~/.cache/karsija/undone/<id>/` (`$XDG_CACHE_HOME/karsija/undone/`) |
| `scan` report and its database | the `--report` folder (default `./karsintaraportti`) |

`<hash>` is the first 16 hex digits of the SHA-256 of the resolved library root, so every library gets its own
database. It is separate from the `scan` command's `karsija.sqlite`, so the server's first analysis repeats the work
even if `scan` has already analysed the library. Upgrading karsija upgrades it too (now schema 9), after which an
older karsija can no longer open it. Events analysed before schema 3 count as analysed, at the end of the last
finished analysis job that covered them (with no time shown when there is none). Shots whose files have disappeared
are left out of the event; if they come back, their decisions are still there.

### Moving the library, renaming an event

The database stores paths relative to the library root, so decisions, thresholds, analyses and apply history follow
the library wherever it is (schema 6; the upgrade converts the absolute paths of an older database, and previews are made again once). Only the
default database's name depends on the root: after moving the library, or mounting it elsewhere, carry its database
over with the server stopped:

```bash
karsija relocate /old/path/to/library /new/path/to/library
```

This moves the old root's database to be the new root's. An empty database that `serve` already made for the new
root is replaced; one with analyses, thresholds or applies is not. The library's registration in the default preview folder
follows, so `cache prune` does not wait for the old root to come back. `serve --db FILE` uses any database directly, and
`serve` names the database of a library that is no longer there when it starts a new one.

A renamed (or moved) event folder keeps its shots, decisions and applies, so an apply made before the rename can
still be restored: when an event's folder is gone and a folder without shots holds at least half of its files (by
name, size and modification time, the reject folder included), the event moves there the next time the library is
listed or analysed. A copy does not take over the original's decisions, as the original is still in place; nor is
anything carried over when two folders match equally well (a folder renamed and copied).

Previews are made by the analysis as it goes (a missing one on the first request), one file per shot and size,
typically 0.5–1 MB per shot. A full-resolution image for 100 % zoom is cached only when a shot is zoomed in and its
file cannot be shown as it is (a turned JPEG, HEIC, PNG, TIFF, WebP or a RAW's embedded preview), 5–10 MB each for a
24 MP shot. A preview is made again when a file of the shot changes, and the old one stays until
`karsija cache prune` removes it (below); the folder can also be deleted at any time. `serve` warns at startup when
the preview folder cannot be written, or when it is inside the library.

### Pruning the preview cache

`karsija cache prune` shows the size of the preview cache and how many previews no current shot uses: those of
files that have changed since and of shots that are gone (including rejects moved into `_karsitut/`, which are
made again when Karsitut shows them or the apply is restored). It removes nothing unless given `--delete`. `--previews DIR` names the
folder, as for `serve`.

- **Libraries sharing the folder.** Every `serve` registers its library in `<preview folder>/libraries/`, and a
  prune keeps every preview a shot of any registered library uses, whether the shot is found in the event folders
  or in the library's server database. The output lists the libraries it counted. A library served only by a
  karsija older than this command is not registered yet: name it (`karsija cache prune ~/Kuvat ~/Arkisto`, which
  registers it on `--delete`) or start `serve` on it once.
- **Unavailable libraries.** If a registered library is not there, or has no `YYYY/YYYY-MM-DD*` folders (an
  unmounted disk often leaves an empty mount point), nothing is removed. Mount it, or if the library is gone for
  good, `--forget ROOT` drops its registration and its previews with it.
  A root named on the command line that is not a folder stops the prune with *Kansiota ei löydy*.
- **Unreadable event folders.** If an event folder of a library cannot be listed (no read permission), its shots
  are unknown, so nothing is removed and the folders are listed.
- **What is removed.** Only files at the top of the preview folder named as karsija names previews
  (`<32 hex digits>-grid.jpg`, `…-full.jpg`, `…-original.jpg`), and the temporary files of previews whose writing was interrupted
  over an hour ago. Subfolders, symlinks and other files are not touched. A prune refuses to run when the preview
  folder and a library are inside one another, or when the preview folder is in `undone/`.
- **While the server runs.** A prune can run at the same time: previews made in the minute before it started or
  later are kept, so one the server has just made for a changed file is not removed. A preview it removes that is
  needed after all is simply made again.

## `scan`

`karsija scan ROOT` analyses the library (or with `--only TEXT` the event folders whose path contains `TEXT`) and
writes a report. It does not use the server's database, thresholds or decisions: it acts on the automatic verdicts.
Everything goes into the `--report` folder (default `./karsintaraportti`):

- `index.html`: the review report, grouped by event and similar-shot group
- `tulokset.csv`: one row per shot (folder, file, verdict, group, sharpness, clipping, time, faces, face
  sharpness, whether faces ranked its group, reason)
- `thumbs/`: report thumbnails
- `karsija.sqlite`: the state database. It caches analyses, so a shot is analysed again only
  when one of its files changes (path, size or modification time), or once a face model is installed if it was
  analysed without one (see [Faces](#faces)). It also stores the EXIF
  capture data of every shot (time, exposure, aperture, ISO, focal length, camera, lens).
  Shots analysed by a version from before the 2048 px measure are analysed again (see
  [After upgrading](#after-upgrading-to-the-2048-px-measure)).
  The first run with this version upgrades the database (schema 9); older versions of karsija can
  no longer open it after that.

`scan` does not move photos: review them in the browser (`karsija serve`) and move the rejects with Toteuta, which
logs the moves so that Palauta karsitut can put them back. (`--move` has been removed; giving it stops `scan` with a
message pointing here.)

An optional action on the automatic verdicts (nothing is deleted here either):

- `--write-xmp` writes the verdict to the XMP sidecars as described in [XMP sidecars](#xmp-sidecars): best = 3 /
  Green, keep = 3, similar = 1 / Yellow, blurry = -1 / Red. Shots that could not be analysed are left alone. If a
  write fails, the photo's sidecars already written are put back where possible; the error names any that could not
  be. Either way the photo is reported and `scan` exits with status 1. The writes are not logged and cannot be
  restored with Palauta karsitut.

The first run after upgrading imports the analyses from the old script's `cache.sqlite`; after that the old file can
be deleted. Their sharpness was measured the old way, so those shots are analysed again all the same.

> Before the package, the tool was a single script run as `python karsija.py ROOT`.
> The same flags now go after `karsija scan ROOT`.

## JSON API

The server can also be used through its JSON API. With `--docs`, the API is listed and can be tried out at
`/docs`. Send every POST/PUT/PATCH with `Content-Type: application/json`, even without a body (e.g.
`curl -X POST localhost:8765/api/decisions/undo -H 'Content-Type: application/json'`).

### Analysis

```sh
curl -X POST localhost:8765/api/analyse -H 'Content-Type: application/json' -d '{"scope": "all"}'
curl localhost:8765/api/library                  # events with shot counts and analysed_at; an event id also works as "scope"
curl localhost:8765/api/library/changes          # new, changed and missing shots of the analysed events
```

`/api/library/changes` returns `{"events": {"<id>": {"new": n, "changed": n, "missing": n}}, "seconds": s}`:
only the analysed events whose folder differs from their stored shots, as the next analysis would find them (see
[Kirjasto](#kirjasto)), and how long the check took. An event whose folder cannot be read is left out.

`analysed_at` (in `/api/library` and in `event` of `/api/events/{id}`) is when the last server analysis that
covered the event finished, in Unix seconds: `null` if none has, `0` if one has but its time is not known (events
analysed before schema 3). Only a job that finishes sets it; a failed one leaves the old value.

Progress is pushed over server-sent events (`/api/events/stream`) and can be polled at `/api/jobs/{id}`. A shot
is analysed only once as long as its files do not change (or, once a face model is installed, once more if it
was analysed without one; see [Faces](#faces)). An analysis that is still running when the server stops
shows as failed after a restart; start it again. Asking for an analysis while one with the same scope is still
queued or running returns that job (200) instead of starting another.

### Settings

The server groups and judges with its own thresholds, by default those of `scan` (`GET /api/settings`).
`PUT /api/settings` with at least one of `{"abs_blur": 0–1000000, "rel_blur": 0–1, "gap": 0–3600 (seconds),
"hamming": 0–256 (an integer), "sim_keep": 0–1}` changes them (a field left out keeps its value; `null`, or the
default's own value, puts back the default) and groups and judges every analysed event again from the stored
metrics, without analysing any image. An empty body, an unknown field or a value out of range is refused with `422`
and changes nothing. Decisions stay as they are, also on shots whose group or verdict changes, and so does the undo
stack. It returns the `settings` in effect and how many `events` were judged again. `/api/events/{id}` also has
`default_settings`, `sharpness` (for the histogram: the sharpness of each shot of the event that is in place and was
analysed without error, in ascending order) and `median_sharp`, their median as the judging takes it (of an even
count, the mean of the middle two): `rel_blur` × `median_sharp` is the relative blur limit.

### Shots and decisions

Every shot also has `xmp_rating` (-1..5, or `null`) and `xmp_label` (`""` when none), the rating and label of
the user's own in its sidecars (see [Ratings from other programs](#ratings-from-other-programs)), and `xmp_error`,
the sidecars that could not be read and why (`""` when none).

`GET /api/shots/{id}` returns one shot with its `exif`, which the shots of `/api/events/{id}` leave out:
`datetime_original`, `exposure_time` (seconds), `f_number`, `iso`, `focal_length` and `focal_length_35mm` (mm),
`camera` and `lens`, each only when the file has it.

- `PATCH /api/shots/{id}` with `{"user_verdict": "keep" | "reject" | null, "rating": 0-5 | null}`. Either field
  can be left out; it then keeps its value. `null` clears it. At least one field is required. A rating of 1-5
  without `user_verdict` also sets it to `keep` (one batch, undone as one). A shot with 1-5 stars always has a
  decision: a change that would leave it with stars but no `user_verdict` is refused with `422`.
- `POST /api/groups/{event_id}/{group_id}/accept` applies the suggested keep/reject to the shots of the group that
  have no decision yet. Shots already decided, and shots without an automatic verdict (not analysed, or analysis
  failed), are left alone.
- `POST /api/events/{id}/accept`, optionally with `{"ids": [shot ids]}`, applies the suggested keep/reject to the
  shots of the event that have no decision yet (Hyväksy loput), as one batch; with `ids`, only to those of them (the
  UI sends the shots its summary counted, so a shot decided meanwhile is left alone). Shots already decided, and
  shots without an automatic verdict (not analysed, or analysis failed), are left alone; nothing in the library is
  touched. Returns `batch` (null when nothing was left to decide) and the changed `shots`. `404` for an unknown event.
- `POST /api/decisions/undo` undoes the latest decision (a group or event accept counts as one); call it again to
  go further back

### Apply and restore

Decisions are stored in the server's database until the event is applied (`scan --write-xmp` does not
use them). Toteuta and its history; paths are relative to the library root unless said otherwise:

- `GET /api/events/{id}/apply-plan`: a dry run. `event_id`, `reject_dir` (the event's `_karsitut`), `move` (the
  rejects: `{shot_id, files}` each), `xmp_create` and `xmp_update` (sidecars), `user_values` (one sidecar of each
  shot whose sidecars are left alone), `unreviewed` (shots without a decision), `conflicts` (`path` and `reason`),
  `analysing` (an analysis of the event is queued or running, so an apply would be refused now) and
  `confirm_token`. `404` for an unknown event.
- `POST /api/events/{id}/apply` with `{"confirm_token": "…"}` carries out that plan and returns `{"apply": …}`,
  shaped as in `/applies`. `409` when the plan has changed since the token was given, has conflicts or nothing to
  do, or an analysis of the event is queued or running; nothing is changed then. `500` when an operation failed part
  way; the apply is then `failed` and can be restored. `404` for an unknown event.
- `GET /api/events/{id}/applies`: the event's applies, newest first: `id`, `event_id`, `status` (`running`, `done`,
  `failed`, `undone`), `error` (why it failed or why its restore stopped), `started`, `finished` and `undone_at`
  (Unix seconds), `shots_moved`, `files_moved`, `xmp_created`, `xmp_updated` (as planned), `ops` and `done`
  (operations planned and done), `shots_restored` (shots restored on their own from Karsitut) and `log` (its JSON
  log; once restored, an absolute path in the undone folder). An
  apply still running when the server stopped is `failed` after a restart, with `error` saying so, and can be
  restored. `404` for an unknown event.
- `POST /api/applies/{id}/restore` reverses one. `409` when it is restored already, a newer apply of the event is
  not, a moved file is back in its place while its copy is still in `_karsitut/`, or a path now leads out of the
  library; nothing is changed then. `404` for an unknown apply. `500` when it stops part way (the reason is in the
  apply's `error`); run it again. Returns the `apply`, `missing` (moved files found nowhere), and as absolute paths:
  `created` (the sidecars the apply created), `changed` (copies of sidecars changed since the apply), `log` (where
  the log went; `null` if it could not be moved) and `undone_dir` (the apply's folder in the undone folder). The
  operations of shots restored on their own are left alone.
- `GET /api/events/{id}/moved`: Karsitut, the event's shots moved by an apply not restored, oldest first, each as in
  `/api/events/{id}` (with its `preview` URLs, which serve the moved files) and with `apply_id`, `moved_files`
  (`path` where each file is now and its `size` in bytes, `null` when it is found nowhere), `size` (their total) and
  `missing`, and `size`, the total of all of them. `404` for an unknown event.
- `POST /api/events/{id}/moved/restore` with `{"shot_ids": [12, 15]}` restores those shots on their own (see
  [Karsitut](#karsitut)) and returns `restored` (their ids) and, as absolute paths, `created` and `changed` as for a
  restore. `409` when a shot is not a moved shot of the event, a file of it is back in its place under the same name,
  a moved file is found nowhere or a path now leads out of the library; nothing is changed then. `404` for an unknown
  shot, `422` for an empty list. `500` when it stops part way (with the reason); the shots restored until then
  stay restored, so run it again for the rest.

```sh
TOKEN=$(curl -s localhost:8765/api/events/1/apply-plan | python3 -c 'import json,sys; print(json.load(sys.stdin)["confirm_token"])')
curl -X POST localhost:8765/api/events/1/apply -H 'Content-Type: application/json' -d "{\"confirm_token\": \"$TOKEN\"}"
curl -X POST localhost:8765/api/applies/1/restore -H 'Content-Type: application/json'
curl localhost:8765/api/events/1/moved
curl -X POST localhost:8765/api/events/1/moved/restore -H 'Content-Type: application/json' -d '{"shot_ids": [12]}'
```

### Previews

`GET /api/shots/{id}/preview?size=grid` (long edge 400 px, the default) or `size=full` (2560 px) returns an upright
JPEG, never larger than the image it is made from. A RAW+JPEG pair is previewed from the JPEG, a RAW alone from its
embedded preview (or a half-size conversion when it has none), which is often smaller than 2560 px, so `full` can
be smaller too. Nearly all of a shot's cache space is the full size (see [Where data lives](#where-data-lives)).

`size=original` returns the full-resolution image the previews are made from, for 100 % zoom: an upright JPEG is
sent as it is from the library; anything else (a JPEG with an EXIF rotation, HEIC, PNG, TIFF, WebP, a RAW's
embedded preview) is decoded at full size, turned upright and cached on the first request, at most two at a time
(a 24 MP one peaks at about 190 MB of server memory while it is made). The analysis never makes it. For a RAW, it
is the embedded preview, not the sensor's full resolution; a RAW without one gets the same half-size conversion
the previews are made from.
`GET /api/shots/{id}/original` gives its size as served, `{"w": 6048, "h": 4024}`, read from the file's headers
without decoding it, or `null` for a RAW without an embedded preview.

Every shot in the JSON has a `preview` field with the URL of each size, e.g.
`{"grid": "/api/shots/12/preview?size=grid&v=…", "full": "…", "original": "…"}`, and an `original_size` field with
the URL of its size. Their `v` names the current version of the shot's files: the browser may keep that response
for a year, and a changed file gets a new URL after the next analysis.
Any other URL (no `v`, or an old one) is answered with `Cache-Control: no-cache`, so the browser asks again each
time and gets `304 Not Modified` by the `ETag` while the files are unchanged.

Errors: a missing shot or file gives `404`, a file that resolves outside the library `403`. A broken file or a
format that cannot be read gives `422 kuvaa ei voi lukea: tiedosto on rikki tai sen muotoa ei tueta` (a bad `size`
is also `422`, but with FastAPI's list of validation errors as `detail` instead of a string). `500` means the
server cannot make the preview: `RAW-kuvan esikatselu vaatii rawpy-paketin`, `kuvaa ei voi lukea: ei
lukuoikeutta tiedostoon`, or `esikatselua ei voi tallentaa välimuistiin: …` when the preview folder cannot be
written.

```sh
curl -o grid.jpg 'localhost:8765/api/shots/1/preview?size=grid'
curl -o full.jpg 'localhost:8765/api/shots/1/preview?size=full'
curl -o original.jpg 'localhost:8765/api/shots/1/preview?size=original'
curl localhost:8765/api/shots/1/original
```

## Development

```sh
uv sync --locked
uv run pytest
uv run ruff check
uv run ruff format --check   # `uv run ruff format` fixes it
uv run mypy karsija
```

The tests generate a synthetic library; no real photos or network are needed.
CI (`.github/workflows/ci.yml`) runs these on every pull request and push to `main`, on Python 3.12 and 3.13, with
Node 22 so the `tests/js/` UI tests also run. It also runs `node --check` on `karsija/static/`, builds the wheel and
checks that the wheel includes the static files.
The UI's logic is tested in `tests/js/` with Node's own test runner (`node --test tests/js/`); pytest runs those
tests too when `node` is installed and skips them otherwise.
