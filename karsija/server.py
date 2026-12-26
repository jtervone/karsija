"""Review server: JSON API under ``/api``, background analysis, progress over SSE, static UI from the package.

All library file access goes through ``library.safe_path``: no library file outside the library root is read or
served. Previews are served from the preview cache (``previews.py``), outside the library; a shot's full-resolution
image is either a cached one or its upright JPEG, served from inside the library root.
"""

from __future__ import annotations

import asyncio
import concurrent.futures as cf
import json
import multiprocessing
import queue
import sqlite3
import statistics
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Iterator, Sequence
from concurrent.futures.process import BrokenProcessPool
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Annotated, Any, Literal, NamedTuple

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from karsija import apply as applies
from karsija import previews
from karsija.analysis import DEFAULT_SETTINGS, Shot, analyse_file, group_and_judge
from karsija.library import (
    JPEG_EXT,
    RAW_EXT,
    RawpyMissing,
    UnsafePath,
    collect_shots,
    find_event_dirs,
    inside_root,
    safe_path,
)
from karsija.store import UNSET, Store, folder_changes

STATIC_DIR = Path(__file__).parent / "static"
KEEPALIVE = 15.0  # seconds between SSE comments on an idle stream
CHANGES_THREADS = 8  # event folders read at once by /api/library/changes
PREVIEW_MAX_AGE = 365 * 24 * 3600  # seconds a browser may keep a preview of a versioned URL without asking again
SUGGESTION = {"best": "keep", "keep": "keep", "similar": "reject", "blurry": "reject"}  # auto verdict -> decision

UI_CSP = (
    "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)
_SHOT_COLS = (
    "id, event_id, key, files, sig, taken, sharp, sharp_global, clip_hi, clip_lo, error, group_id, "
    "auto_verdict, reason, faces, face_sharp, face_rank, user_verdict, rating, decided_at, state, "
    "xmp_rating, xmp_label, xmp_error"
)


# --------------------------------------------------------------------------- #
# Progress events
# --------------------------------------------------------------------------- #
class Broker:
    """Fan-out of server-sent events to every connected client. ``publish`` may be called from any thread."""

    def __init__(self) -> None:
        self._subs: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str]]] = set()
        self._lock = threading.Lock()

    def publish(self, event: str, data: Any) -> None:
        msg = sse(event, data)
        with self._lock:
            subs = list(self._subs)
        for loop, q in subs:
            try:
                loop.call_soon_threadsafe(q.put_nowait, msg)
            except RuntimeError:  # the client's loop is gone
                pass

    async def stream(
        self, is_disconnected: Callable[[], Awaitable[bool]], initial: Callable[[], Sequence[str]] = tuple
    ) -> AsyncIterator[str]:
        """SSE body: the messages of ``initial()``, then every published event, with keep-alive comments when idle.

        ``initial`` runs after the subscription is in place, so an event published meanwhile is not lost (at worst
        the client gets it twice).
        """
        sub = (asyncio.get_running_loop(), asyncio.Queue[str]())
        with self._lock:
            self._subs.add(sub)
        try:
            for msg in await asyncio.to_thread(initial):
                yield msg
            while not await is_disconnected():
                try:
                    yield await asyncio.wait_for(sub[1].get(), KEEPALIVE)
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            with self._lock:
                self._subs.discard(sub)


def sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


# --------------------------------------------------------------------------- #
# Background analysis
# --------------------------------------------------------------------------- #
def sync_events(store: Store, root: Path) -> list[tuple[int, Path]]:
    """Register the event folders on disk; returns ``(event_id, folder)``. Folders that resolve outside the root
    (symlinks) are skipped. A renamed folder gets the shots of its old name first (``Store.relink_renamed``)."""
    found = []
    for ev in find_event_dirs(root):
        rel = ev.relative_to(root).as_posix()
        try:
            found.append((rel, safe_path(root, rel)))
        except UnsafePath:
            continue
    store.relink_renamed([rel for rel, _ in found])
    return [(store.event_id(rel), path) for rel, path in found]


def rejudge(store: Store, settings: dict[str, float]) -> int:
    """Group and judge again every analysed event from its stored metrics, no image analysis. User decisions are
    not touched. Returns the number of events."""
    event_ids = store.analysed_events()
    for event_id in event_ids:
        shots = store.event_shots(event_id)
        group_and_judge(shots, settings)
        store.save_verdicts(shots)
    return len(event_ids)


class PreviewSource(NamedTuple):
    key: str
    files: list[str]
    sig: str
    headers: dict[str, str]


def etag_matches(if_none_match: str, etag: str) -> bool:
    """``If-None-Match`` names ``etag`` (weak or strong) or is ``*``."""
    tags = [t.strip() for t in if_none_match.split(",")]
    return "*" in tags or etag in (t.removeprefix("W/") for t in tags)


def job_error(e: Exception) -> str:
    """Message of a failed job: plain Finnish for the expected failures, the exception otherwise."""
    if isinstance(e, BrokenProcessPool):
        return "analyysiprosessi kaatui; yritä uudelleen"
    if isinstance(e, UnsafePath):
        return "tapahtuman kansio ei ole kirjastossa"
    if isinstance(e, LookupError):
        return str(e.args[0]) if e.args else "ei löydy"
    return f"{type(e).__name__}: {e}"


class JobRunner:
    """Runs analysis jobs one at a time in a thread; the image work goes to a process pool, which also writes the
    previews of the shots it analyses into ``preview_dir``."""

    def __init__(self, root: Path, db_path: Path, workers: int, broker: Broker, preview_dir: Path):
        self.root, self.db_path, self.workers, self.broker = root, db_path, workers, broker
        self.preview_dir = preview_dir
        self._queue: queue.Queue[tuple[int, str] | None] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._pool: cf.ProcessPoolExecutor | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="karsija-jobs", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._queue.put(None)
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
        if self._thread is not None:
            self._thread.join(timeout=5)

    def submit(self, job_id: int, scope: str) -> None:
        self._queue.put((job_id, scope))

    def _loop(self) -> None:
        while (item := self._queue.get()) is not None:
            self.run(*item)

    def _publish(self, store: Store, job_id: int, **values: Any) -> None:
        store.update_job(job_id, **values)
        store.commit()
        self.broker.publish("job", store.job(job_id))

    def run(self, job_id: int, scope: str) -> None:
        store = Store(self.db_path, self.root)
        futs: dict[cf.Future[Shot], tuple[int, str]] = {}
        try:
            self._publish(store, job_id, status="running", started=time.time())
            events = sync_events(store, self.root)  # also when the scope is an event: it may have been renamed
            store.commit()  # never hold the write lock across the scan: decisions must get through
            if scope != "all":
                row = store.db.execute("SELECT rel_path FROM events WHERE id = ?", (int(scope),)).fetchone()
                if row is None:
                    raise LookupError("tapahtumaa ei ole")
                events = [(int(scope), safe_path(self.root, row[0]))]

            todo: list[tuple[int, str, list[str], str]] = []
            on_disk: dict[int, set[str]] = {}
            for event_id, folder in events:
                on_disk[event_id] = set()
                if not folder.is_dir():
                    continue
                for primary, files in collect_shots(folder):
                    if not inside_root(self.root, files):
                        continue
                    on_disk[event_id].add(primary)
                    sig = Store.signature(files, self.root)
                    if store.get(primary, sig) is None:  # cache hit by signature skips the work
                        todo.append((event_id, primary, files, sig))
                    elif store.db.in_transaction:
                        store.commit()  # get() stored the EXIF of an old row
                store.mark_missing(event_id, on_disk[event_id])
                store.commit()
            self._publish(store, job_id, total=len(todo))

            if todo:
                pool = self._get_pool()
                futs.update(
                    {pool.submit(analyse_file, p, f, (self.preview_dir, sig)): (eid, sig) for eid, p, f, sig in todo}
                )
                for done, fut in enumerate(cf.as_completed(futs), 1):
                    eid, sig = futs[fut]
                    store.put(eid, fut.result(), sig)
                    self._publish(store, job_id, done=done)

            # the ratings given in other programs, read again only from sidecars changed since (no image analysis)
            for keys in on_disk.values():
                store.refresh_xmp(keys)
                store.commit()

            store.begin_write()  # a settings change waits, or has already re-judged: no stale verdicts
            settings = store.settings()
            for event_id, keys in on_disk.items():
                shots = store.event_shots(event_id, keys)
                group_and_judge(shots, settings)
                store.save_verdicts(shots)
            finished = time.time()
            store.mark_analysed(on_disk, finished)
            self._publish(store, job_id, status="done", finished=finished)
        except Exception as e:  # noqa: BLE001
            for f in futs:
                f.cancel()
            if isinstance(e, BrokenProcessPool) and self._pool is not None:
                # a worker died (killed, crashed in a native library): the pool is unusable, start a new one next time
                self._pool.shutdown(wait=False, cancel_futures=True)
                self._pool = None
            store.db.rollback()
            self._publish(store, job_id, status="failed", error=job_error(e), finished=time.time())
        finally:
            store.close()

    def _get_pool(self) -> cf.ProcessPoolExecutor:
        if self._pool is None:
            # spawn: the server process has threads, forking it is unsafe
            self._pool = cf.ProcessPoolExecutor(self.workers, mp_context=multiprocessing.get_context("spawn"))
        return self._pool


# --------------------------------------------------------------------------- #
# Request bodies
# --------------------------------------------------------------------------- #
class AnalyseRequest(BaseModel):
    scope: Literal["all"] | int = "all"


class ApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirm_token: str


class RestoreShotsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shot_ids: list[int] = Field(min_length=1, max_length=10000)


class SettingsRequest(BaseModel):
    """Thresholds to change; a field left out keeps its value, ``null`` (or the default value) puts back its
    default."""

    model_config = ConfigDict(extra="forbid")
    abs_blur: float | None = Field(default=None, ge=0, le=1e6, allow_inf_nan=False)
    rel_blur: float | None = Field(default=None, ge=0, le=1)
    gap: float | None = Field(default=None, ge=0, le=3600)
    hamming: int | None = Field(default=None, ge=0, le=256)
    sim_keep: float | None = Field(default=None, ge=0, le=1)


class AcceptRequest(BaseModel):
    """``ids``: accept only these shots of the event (those the confirmation counted); left out, every shot."""

    model_config = ConfigDict(extra="forbid")
    ids: list[int] | None = Field(default=None, max_length=100_000)


class DecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    user_verdict: Literal["keep", "reject"] | None = None
    rating: int | None = Field(default=None, ge=0, le=5)


# --------------------------------------------------------------------------- #
# Request guard
# --------------------------------------------------------------------------- #
LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def host_name(host: str) -> str:
    """``Host`` header without the port: ``127.0.0.1:8765`` -> ``127.0.0.1``, ``[::1]:8765`` -> ``[::1]``."""
    host = host.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1]
    return host.split(":")[0]


class RequestGuard:
    """Keeps other web sites out, although the browser can reach the server.

    - ``Host`` must be one of ``allowed_hosts``: a DNS-rebinding page (``Host: attacker.example``) cannot read
      the library.
    - Writes (POST, PUT, PATCH, DELETE): an ``Origin`` header, when present, must be the server's own, and the
      request must be ``Content-Type: application/json``, which a cross-site form or ``no-cors`` fetch cannot send
      without a CORS preflight (the server allows no cross-origin requests). A write without a body may leave the
      content type out when it comes from the server's own origin (Swagger UI at ``/docs`` does so for
      ``.../accept`` and ``.../undo``): browsers always send ``Origin`` with a POST from another site.
    """

    def __init__(self, app: ASGIApp, allowed_hosts: Collection[str]):
        self.app = app
        self.allowed_hosts = {h.lower() for h in allowed_hosts}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        host = headers.get("host", "")
        response: Response | None = None
        if host_name(host) not in self.allowed_hosts:
            name = host_name(host)
            response = JSONResponse(
                {
                    "detail": f'tuntematon Host-otsake "{name}"; käytä osoitetta '
                    f"{' tai '.join(sorted(self.allowed_hosts))} tai käynnistä "
                    f"palvelin valitsimella --allow-host {name or 'NIMI'}"
                },
                400,
            )
        elif scope["method"] in WRITE_METHODS:
            origin = headers.get("origin")
            own = origin is not None and origin.lower() == f"{scope['scheme']}://{host}".lower()
            bodyless = headers.get("content-length", "0") == "0" and "transfer-encoding" not in headers
            if origin is not None and not own:
                response = JSONResponse({"detail": "pyyntö toiselta sivustolta"}, 403)
            elif headers.get("content-type", "").split(";")[0].strip().lower() != "application/json" and not (
                own and bodyless
            ):
                response = JSONResponse({"detail": "vaatii Content-Type: application/json"}, 415)
        if response is not None:
            await response(scope, receive, send)
        else:
            await self.app(scope, receive, send)


class UIFiles(StaticFiles):
    """The browser UI. Its policy lets the page load nothing from other origins, so it works offline and a
    mistake cannot leak library data to another site. ``no-cache``: after an upgrade the browser revalidates the
    modules (by ``ETag``) instead of mixing old and new ones."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        response.headers["Content-Security-Policy"] = UI_CSP
        response.headers["Cache-Control"] = "no-cache"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response


# --------------------------------------------------------------------------- #
# App
# --------------------------------------------------------------------------- #
def get_store(request: Request) -> Iterator[Store]:
    """One connection per request, committed when the handler succeeds and before the response is sent (the
    dependency has function scope), so a failed commit is a 500, not a success that was not stored."""
    store = Store(request.app.state.db_path, request.app.state.root)
    try:
        yield store
        store.commit()
    finally:
        store.close()


Db = Annotated[Store, Depends(get_store, scope="function")]


def create_app(
    root: Path,
    db_path: Path,
    workers: int = 2,
    on_ready: Callable[[], None] | None = None,
    allowed_hosts: Collection[str] = LOOPBACK_HOSTS,
    docs: bool = False,
    preview_dir: Path | None = None,
    undone_dir: Path | None = None,
) -> FastAPI:
    """``allowed_hosts``: accepted ``Host`` header names, see ``RequestGuard``.

    ``preview_dir``: preview cache, by default ``previews.default_cache_dir()``. ``undone_dir``: where restoring an
    apply puts what it takes out of the library, by default ``apply.default_undone_dir()``.

    ``docs`` turns on Swagger UI at ``/docs``. It loads its scripts from cdn.jsdelivr.net into the server's origin,
    so it is off unless asked for. ReDoc is always off.
    """
    root = root.resolve()
    preview_cache = previews.PreviewCache(preview_dir or previews.default_cache_dir())
    broker = Broker()
    runner = JobRunner(root, db_path, workers, broker, preview_cache.cache_dir)
    undone = undone_dir or applies.default_undone_dir()
    apply_lock = threading.Lock()  # one apply or restore at a time: each plans from the files as they are

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = Store(db_path, root)
        store.fail_unfinished_jobs()
        applies.fail_interrupted(store)
        store.commit()
        store.close()
        runner.start()
        if on_ready:
            on_ready()
        yield
        runner.stop()

    app = FastAPI(title="karsija", lifespan=lifespan, docs_url="/docs" if docs else None, redoc_url=None)
    app.add_middleware(RequestGuard, allowed_hosts=allowed_hosts)
    app.state.root, app.state.db_path, app.state.runner, app.state.broker = root, db_path, runner, broker
    app.state.previews = preview_cache

    @contextmanager
    def preview_errors() -> Iterator[None]:
        """Errors of reading a shot's image or caching its preview as HTTP errors."""
        try:
            yield
        except FileNotFoundError:
            raise HTTPException(404, "tiedostoa ei ole") from None
        except RawpyMissing:
            raise HTTPException(500, "RAW-kuvan esikatselu vaatii rawpy-paketin") from None
        except previews.NoAccess:
            raise HTTPException(500, "kuvaa ei voi lukea: ei lukuoikeutta tiedostoon") from None
        except previews.UnreadableImage:
            raise HTTPException(422, "kuvaa ei voi lukea: tiedosto on rikki tai sen muotoa ei tueta") from None
        except OSError as e:
            raise HTTPException(500, f"esikatselua ei voi tallentaa välimuistiin: {e.strerror or e}") from None

    def rel(path: str) -> str:
        if not Path(path).is_absolute():
            return Path(path).as_posix()  # stored relative to the root
        try:
            return Path(path).relative_to(root).as_posix()
        except ValueError:
            return Path(path).name

    def shot_json(row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        key = d.pop("key")
        d["name"], d["path"] = Path(key).name, rel(key)
        d["files"] = [rel(f) for f in json.loads(d["files"])]
        # versioned preview URLs: a changed file gets new ones, so the browser may cache them for long
        version = previews.etag(d.pop("sig"))
        sizes = [*previews.SIZES, previews.ORIGINAL]
        d["preview"] = {size: f"/api/shots/{d['id']}/preview?size={size}&v={version}" for size in sizes}
        d["original_size"] = f"/api/shots/{d['id']}/original?v={version}"
        if "exif" in d:
            d["exif"] = json.loads(d["exif"]) if d["exif"] else {}
        return d

    def query(store: Store, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        cur = store.db.cursor()
        cur.row_factory = sqlite3.Row
        return cur.execute(sql, params).fetchall()

    def shots_by_id(store: Store, ids: list[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        rows = query(
            store, f"SELECT {_SHOT_COLS} FROM shots WHERE id IN ({', '.join('?' * len(ids))}) ORDER BY id", tuple(ids)
        )
        return [shot_json(r) for r in rows]

    def event_summaries(store: Store, ids: list[int]) -> list[dict[str, Any]]:
        if not ids:
            return []
        rows = query(
            store,
            f"""
            SELECT e.id, e.rel_path, e.year, e.name, e.analysed_at,
                   COUNT(s.id) AS shots,
                   COALESCE(SUM(s.auto_verdict IN ('blurry', 'similar')), 0) AS candidates,
                   COALESCE(SUM(s.user_verdict IS NOT NULL), 0) AS reviewed
            FROM events e LEFT JOIN shots s ON s.event_id = e.id AND s.state = 'present'
            WHERE e.id IN ({", ".join("?" * len(ids))})
            GROUP BY e.id ORDER BY e.rel_path DESC""",
            tuple(ids),
        )
        return [{**dict(r), "unreviewed": r["shots"] - r["reviewed"]} for r in rows]

    # ----------------------------------------------------------------------- #
    @app.get("/api/library")
    def library(store: Db) -> dict[str, Any]:
        # registers new event folders as a side effect, so the list matches the disk without running an analysis
        events = event_summaries(store, [eid for eid, _ in sync_events(store, root)])
        years: dict[int, list[dict[str, Any]]] = {}
        for ev in events:
            years.setdefault(ev["year"], []).append(ev)
        return {"root": str(root), "years": [{"year": y, "events": evs} for y, evs in years.items()]}

    @app.get("/api/library/changes")
    def library_changes(store: Db) -> dict[str, Any]:
        """New, changed and missing shots of the analysed events since their last analysis (``folder_changes``):
        ``events`` maps an event id to its counts, events without changes left out. Separate from ``/api/library``,
        so the list does not wait for every folder to be read (on a network drive that can take a while).
        ``seconds``: how long the check took. Events whose folder cannot be read are left out."""
        started = time.monotonic()
        folders: dict[int, str] = {}
        stored: dict[int, dict[str, tuple[str, str]]] = {}
        for eid, rel_path, key, sig, state in store.db.execute(
            "SELECT e.id, e.rel_path, s.key, s.sig, s.state FROM events e LEFT JOIN shots s ON s.event_id = e.id "
            "WHERE e.analysed_at IS NOT NULL"
        ):
            folders[eid] = rel_path
            shots = stored.setdefault(eid, {})
            if key is not None:
                shots[key] = (sig, state)

        def check(eid: int) -> tuple[int, dict[str, int] | None]:
            try:
                return eid, folder_changes(root, safe_path(root, folders[eid]), stored[eid])
            except (OSError, UnsafePath):
                return eid, None  # gone (renamed: /api/library relinks it) or unreadable

        # threads: the time goes to waiting for the file system, which a network drive answers in parallel
        with cf.ThreadPoolExecutor(CHANGES_THREADS) as pool:
            found = dict(pool.map(check, folders))
        events = {str(eid): c for eid, c in found.items() if c is not None and any(c.values())}
        return {"events": events, "seconds": round(time.monotonic() - started, 3)}

    @app.post("/api/analyse", status_code=202)
    def analyse(body: AnalyseRequest, store: Db, response: Response) -> dict[str, Any]:
        """Start an analysis (202). If one with the same scope is already queued or running, return it (200)."""
        if (
            body.scope != "all"
            and store.db.execute("SELECT 1 FROM events WHERE id = ?", (body.scope,)).fetchone() is None
        ):
            raise HTTPException(404, "tapahtumaa ei ole")
        pending = store.db.execute(
            "SELECT id FROM jobs WHERE kind = 'analyse' AND scope = ? AND status IN ('queued', 'running') "
            "ORDER BY id LIMIT 1",
            (str(body.scope),),
        ).fetchone()
        if pending:
            response.status_code = 200
            return {"job_id": pending[0], "job": store.job(pending[0])}
        job_id = store.create_job("analyse", str(body.scope))
        store.commit()
        runner.submit(job_id, str(body.scope))
        return {"job_id": job_id, "job": store.job(job_id)}

    @app.get("/api/jobs/{job_id}")
    def job(job_id: int, store: Db) -> dict[str, Any]:
        found = store.job(job_id)
        if found is None:
            raise HTTPException(404, "työtä ei ole")
        return found

    # declared before /api/events/{event_id}
    @app.get("/api/events/stream")
    async def events_stream(request: Request) -> StreamingResponse:
        def initial() -> list[str]:
            """Queued and running jobs, so a new client sees progress at once."""
            store = Store(db_path)
            try:
                ids = [r[0] for r in store.db.execute("SELECT id FROM jobs WHERE status IN ('queued', 'running')")]
                return [sse("job", store.job(i)) for i in ids]
            finally:
                store.close()

        return StreamingResponse(
            broker.stream(request.is_disconnected, initial),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/events/{event_id}")
    def event(event_id: int, store: Db) -> dict[str, Any]:
        summary = event_summaries(store, [event_id])
        if not summary:
            raise HTTPException(404, "tapahtumaa ei ole")
        rows = query(
            store,
            f"SELECT {_SHOT_COLS} FROM shots WHERE event_id = ? AND state = 'present' ORDER BY taken, key",
            (event_id,),
        )
        groups: dict[int | None, list[dict[str, Any]]] = {}
        for r in rows:
            groups.setdefault(r["group_id"], []).append(shot_json(r))
        sharp = sorted(r["sharp"] for r in rows if not r["error"])
        return {
            "event": summary[0],
            "settings": store.settings(),
            "default_settings": DEFAULT_SETTINGS,
            "median_sharp": statistics.median(sharp) if sharp else None,  # as judge() takes it
            "sharpness": sharp,  # histogram data
            "groups": [{"group_id": gid, "shots": shots} for gid, shots in groups.items()],
        }

    def analysing(store: Store, event_id: int) -> bool:
        """An analysis covering the event is queued or running: an apply must wait for it."""
        return (
            store.db.execute(
                "SELECT 1 FROM jobs WHERE status IN ('queued', 'running') AND scope IN ('all', ?)", (str(event_id),)
            ).fetchone()
            is not None
        )

    @app.get("/api/events/{event_id}/apply-plan")
    def apply_plan(event_id: int, store: Db) -> dict[str, Any]:
        """Dry run of Toteuta: the rejected shots to move, the sidecars to create and update (reviewed shots only),
        how many shots have no decision, and the conflicts. Its ``confirm_token`` confirms exactly this plan.
        ``analysing``: an analysis of the event is queued or running, so the apply would be refused for now."""
        try:
            data = applies.plan_json(applies.build_plan(store, root, event_id), root)
        except LookupError as e:
            raise HTTPException(404, str(e)) from None
        data["analysing"] = analysing(store, event_id)
        return data

    @app.post("/api/events/{event_id}/apply")
    def apply_event(event_id: int, body: ApplyRequest, store: Db) -> dict[str, Any]:
        """Toteuta: carry out the plan the ``confirm_token`` of ``apply-plan`` confirms. ``409`` when the plan has
        changed since, has conflicts or nothing to do, or an analysis of the event is queued or running; nothing is
        changed then. ``500`` when an operation fails part way: the apply is ``failed`` and can be restored."""
        with apply_lock:
            try:
                plan = applies.build_plan(store, root, event_id)
            except LookupError as e:
                raise HTTPException(404, str(e)) from None
            if analysing(store, event_id):
                raise HTTPException(409, "tapahtuman analyysi on kesken; toteuta, kun se on valmis")
            if body.confirm_token != plan.token:
                raise HTTPException(409, "suunnitelma on muuttunut vahvistuksen jälkeen; tarkista se uudelleen")
            try:
                apply_id = applies.apply(store, root, plan)
            except applies.ApplyConflict as e:
                raise HTTPException(409, str(e)) from None
            except applies.ApplyFailed as e:
                raise HTTPException(500, f"toteutus keskeytyi ({e}); palauta se toteutushistoriasta") from None
            return {"apply": applies.apply_info(store, root, apply_id)}

    @app.get("/api/events/{event_id}/applies")
    def event_applies(event_id: int, store: Db) -> dict[str, Any]:
        if store.db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
            raise HTTPException(404, "tapahtumaa ei ole")
        return {"applies": applies.event_applies(store, root, event_id)}

    @app.post("/api/applies/{apply_id}/restore")
    def restore_apply(apply_id: int, store: Db) -> dict[str, Any]:
        """Palauta karsitut: reverse an apply. Nothing is deleted; see ``apply.restore``."""
        with apply_lock:
            try:
                result = applies.restore(store, root, apply_id, undone)
            except LookupError as e:
                raise HTTPException(404, str(e)) from None
            except applies.ApplyConflict as e:
                raise HTTPException(409, str(e)) from None
            except applies.ApplyFailed as e:
                raise HTTPException(500, str(e)) from None
            return {"apply": applies.apply_info(store, root, apply_id), **result}

    @app.get("/api/events/{event_id}/moved")
    def moved_shots(event_id: int, store: Db) -> dict[str, Any]:
        """Karsitut: the event's shots moved into its reject folder by an apply in effect, oldest first, each as in
        ``/api/events/{id}`` (with previews) and with ``apply_id``, ``moved_files`` (``path`` where each file is now,
        ``size`` in bytes or null when it is found nowhere), ``size`` (their total) and ``missing``."""
        if store.db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
            raise HTTPException(404, "tapahtumaa ei ole")
        info = {m["shot_id"]: m for m in applies.moved_shots(store, root, event_id)}
        rows = shots_by_id(store, list(info))
        rows.sort(key=lambda s: (s["taken"], s["path"]))
        out = []
        for shot in rows:
            m = info[shot["id"]]
            out.append(
                {
                    **shot,
                    "apply_id": m["apply_id"],
                    "moved_files": m["files"],
                    "size": m["size"],
                    "missing": m["missing"],
                }
            )
        return {"shots": out, "size": sum(s["size"] for s in out)}

    @app.post("/api/events/{event_id}/moved/restore")
    def restore_moved(event_id: int, body: RestoreShotsRequest, store: Db) -> dict[str, Any]:
        """Restore moved shots of the event one by one (``shot_ids``), leaving the rest of their applies restorable;
        see ``apply.restore_shots``. ``409``, with nothing changed, when a shot is not a moved one of the event, a
        name is in use or a moved file is found nowhere. ``500`` when it stops part way; run it again."""
        with apply_lock:
            ids = list(dict.fromkeys(body.shot_ids))
            found = {
                r[0]: (r[1], Path(r[2]).name)
                for r in store.db.execute(
                    f"SELECT id, event_id, key FROM shots WHERE id IN ({', '.join('?' * len(ids))})", tuple(ids)
                )
            }
            if missing := [i for i in ids if i not in found]:
                raise HTTPException(404, f"kuvaa ei ole: {', '.join(map(str, missing))}")
            if other := [found[i][1] for i in ids if found[i][0] != event_id]:
                raise HTTPException(409, f"kuva ei kuulu tapahtumaan: {', '.join(other)}")
            try:
                result = applies.restore_shots(store, root, ids, undone)
            except LookupError as e:
                raise HTTPException(404, str(e)) from None
            except applies.ApplyConflict as e:
                raise HTTPException(409, str(e)) from None
            except applies.ApplyFailed as e:
                raise HTTPException(500, str(e)) from None
            return result

    @app.get("/api/shots/{shot_id}")
    def shot(shot_id: int, store: Db) -> dict[str, Any]:
        rows = query(store, f"SELECT {_SHOT_COLS}, exif, dhash FROM shots WHERE id = ?", (shot_id,))
        if not rows:
            raise HTTPException(404, "kuvaa ei ole")
        return shot_json(rows[0])

    def preview_source(store: Store, shot_id: int, request: Request, tag: str, v: str | None) -> PreviewSource:
        """The shot's files, signature and response headers for a versioned preview resource ``tag``. Raises the
        ``304`` when the browser's copy (``If-None-Match``) is current."""
        row = store.db.execute("SELECT key, files, state FROM shots WHERE id = ?", (shot_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "kuvaa ei ole")
        key, files = store.to_abs(row[0]), [store.to_abs(f) for f in json.loads(row[1])]
        # a rejected shot is read from the reject folder, under the signature (and previews) of its own paths
        moved = (applies.moved_files(store, shot_id) if row[2] == "moved" else None) or {}
        at_key, at = moved.get(key, key), [moved.get(f, f) for f in files]
        if not inside_root(root, [key, *files, at_key, *at]):
            raise HTTPException(403, "polku ei ole kirjastossa")
        try:
            sig = Store.signature(files, root, at)
        except OSError:
            raise HTTPException(404, "tiedostoa ei ole") from None
        version = previews.etag(sig)
        headers = {
            "ETag": f'"{version}-{tag}"',
            "Cache-Control": f"private, max-age={PREVIEW_MAX_AGE}, immutable" if v == version else "private, no-cache",
            "Cross-Origin-Resource-Policy": "same-origin",  # other sites cannot embed (and probe) previews
            "X-Content-Type-Options": "nosniff",
        }
        if etag_matches(request.headers.get("if-none-match", ""), headers["ETag"]):
            raise HTTPException(304, headers=headers)
        return PreviewSource(at_key, at, sig, headers)

    @app.get("/api/shots/{shot_id}/preview")
    def preview(
        shot_id: int,
        store: Db,
        request: Request,
        size: Literal["grid", "full", "original"] = "grid",
        v: str | None = None,
    ) -> Response:
        """Upright JPEG of the shot, long edge 400 px (``grid``) or 2560 px (``full``), or at full resolution
        (``original``: the JPEG itself or the RAW's embedded preview, for 100 % zoom; see ``/original`` for its size).
        Made on first request if the analysis has not made it yet (``original`` never is). The ``ETag`` changes
        whenever a file of the shot changes.

        Use the URLs of the shot's ``preview`` field: their ``v`` names the version, and a response whose ``v`` is
        the current one may be cached for a year. Without ``v`` (or with an old one) the browser revalidates every
        time (``no-cache``, then ``304`` by ``ETag``).
        """
        src = preview_source(store, shot_id, request, size, v)
        with preview_errors():
            path = preview_cache.get(src.key, src.files, src.sig, size)
        if not path.is_relative_to(preview_cache.cache_dir):
            try:  # the shot's own JPEG (previews.as_is): once more, it must stay inside the library root
                path = safe_path(root, path.relative_to(root).as_posix())
            except (UnsafePath, ValueError):
                raise HTTPException(403, "polku ei ole kirjastossa") from None
        return FileResponse(path, media_type="image/jpeg", headers=src.headers)

    @app.get("/api/shots/{shot_id}/original")
    def original(shot_id: int, store: Db, request: Request, v: str | None = None) -> Response:
        """Size ``{"w", "h"}`` of the shot's full-resolution image (``preview?size=original``) as it is served,
        upright, read from the file's headers: the UI lays out 100 % zoom by it before loading the image. ``null``
        when it cannot be told without decoding (a RAW without an embedded preview). ``v`` as for ``preview``."""
        src = preview_source(store, shot_id, request, "size", v)
        with preview_errors():
            size = previews.original_size(src.key, src.files)
        body = {"w": size[0], "h": size[1]} if size else None
        return JSONResponse(body, headers=src.headers)

    @app.patch("/api/shots/{shot_id}")
    def decide(shot_id: int, body: DecisionRequest, store: Db) -> dict[str, Any]:
        if not body.model_fields_set:
            raise HTTPException(422, "anna user_verdict tai rating")
        store.begin_write()
        prev = store.db.execute("SELECT user_verdict, rating FROM shots WHERE id = ?", (shot_id,)).fetchone()
        if prev is None:
            raise HTTPException(404, "kuvaa ei ole")
        prev_verdict, prev_rating = prev
        fields = body.model_fields_set
        verdict = body.user_verdict if "user_verdict" in fields else UNSET
        rating = body.rating if "rating" in fields else UNSET
        if verdict is UNSET and "rating" in fields and body.rating:
            verdict = "keep"  # 1-5 stars keep the shot, in the same batch, so one undo takes back both
        new_verdict = prev_verdict if verdict is UNSET else verdict
        new_rating = prev_rating if rating is UNSET else rating
        if new_verdict is None and new_rating:
            raise HTTPException(422, "tähdet vaativat päätöksen: anna myös user_verdict tai poista tähdet")
        batch = store.decide([(shot_id, verdict, rating)])
        return {"batch": batch, "shots": shots_by_id(store, [shot_id])}

    @app.post("/api/groups/{event_id}/{group_id}/accept")
    def accept_group(event_id: int, group_id: int, store: Db) -> dict[str, Any]:
        """Accept the suggested keep/reject for the shots of the group that have no decision yet.

        Shots already decided keep their decision. ``batch`` is null when nothing was left to decide.
        """
        rows = store.db.execute(
            "SELECT id, auto_verdict, user_verdict FROM shots "
            "WHERE event_id = ? AND group_id = ? AND state = 'present'",
            (event_id, group_id),
        ).fetchall()
        if not rows:
            raise HTTPException(404, "ryhmää ei ole")
        changes = [(sid, SUGGESTION[v], UNSET) for sid, v, decided in rows if v in SUGGESTION and decided is None]
        if not changes:
            return {"batch": None, "shots": []}
        batch = store.decide(changes)
        return {"batch": batch, "shots": shots_by_id(store, [c[0] for c in changes])}

    @app.post("/api/events/{event_id}/accept")
    def accept_event(event_id: int, store: Db, body: AcceptRequest | None = None) -> dict[str, Any]:
        """Accept the suggested keep/reject for every shot of the event that has no decision yet (Hyväksy loput),
        as one undoable batch; with ``ids``, only for those of them.

        Shots already decided keep their decision, and shots that could not be analysed (no suggestion) stay
        undecided. Nothing in the library is touched. ``batch`` is null when nothing was left to decide.
        """
        store.begin_write()  # what is read here is what gets decided
        if store.db.execute("SELECT 1 FROM events WHERE id = ?", (event_id,)).fetchone() is None:
            raise HTTPException(404, "tapahtumaa ei ole")
        rows = store.db.execute(
            "SELECT id, auto_verdict FROM shots "
            "WHERE event_id = ? AND state = 'present' AND user_verdict IS NULL ORDER BY id",
            (event_id,),
        ).fetchall()
        wanted = None if body is None or body.ids is None else set(body.ids)
        changes = [
            (sid, SUGGESTION[v], UNSET) for sid, v in rows if v in SUGGESTION and (wanted is None or sid in wanted)
        ]
        if not changes:
            return {"batch": None, "shots": []}
        batch = store.decide(changes)
        return {"batch": batch, "shots": shots_by_id(store, [c[0] for c in changes])}

    @app.post("/api/decisions/undo")
    def undo(store: Db) -> dict[str, Any]:
        batch, ids = store.undo()
        return {"batch": batch, "shots": shots_by_id(store, ids)}

    @app.get("/api/settings")
    def settings(store: Db) -> dict[str, float]:
        return store.settings()

    @app.put("/api/settings")
    def put_settings(body: SettingsRequest, store: Db) -> dict[str, Any]:
        """Store thresholds and re-group and re-judge every analysed event from its stored metrics (no image
        analysis). User decisions stay as they are, also on shots whose group or verdict changed. Returns the
        ``settings`` in effect and how many ``events`` were judged again."""
        if not body.model_fields_set:
            raise HTTPException(422, "anna ainakin yksi asetus")
        with apply_lock:  # an apply's plan must not change between its check and its run
            store.begin_write()
            # a value equal to its default follows the default, also if a later version changes it
            store.set_settings(
                {
                    k: None if getattr(body, k) == DEFAULT_SETTINGS[k] else getattr(body, k)
                    for k in body.model_fields_set
                }
            )
            settings = store.settings()
            events = rejudge(store, settings)
            store.commit()
        return {"settings": settings, "events": events}

    @app.get("/api/files/{path:path}")
    def file(path: str) -> FileResponse:
        """An original image file of the library."""
        try:
            p = safe_path(root, path)
        except UnsafePath:
            raise HTTPException(403, "polku ei ole kirjastossa") from None
        if p.suffix.lower() not in JPEG_EXT | RAW_EXT or not p.is_file():
            raise HTTPException(404, "tiedostoa ei ole")
        media_type = "application/octet-stream" if p.suffix.lower() in RAW_EXT else None
        return FileResponse(
            p,
            media_type=media_type,
            filename=p.name,
            content_disposition_type="inline",
            headers={"X-Content-Type-Options": "nosniff"},
        )

    app.mount("/", UIFiles(directory=STATIC_DIR, html=True), name="static")
    return app
