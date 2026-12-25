"""Preview cache: JPEG previews of a shot in two sizes, upright, outside the library, and its full-resolution image.

``<cache dir>/<first 32 hex of sha256(signature)>-<size>.jpg``. The signature (``Store.signature``) changes with
the path, size or mtime of any file of the shot, so a changed file gets a new preview; old ones are left behind.
A shot is previewed from the same file the analysis reads (``library.source_file``): its JPEG when it has one
(RAW+JPEG pair), then its HEIC, otherwise the RAW's embedded preview.

The full-resolution image (``ORIGINAL``, for zooming in to 100 %) is made only on request, never by the analysis: a
JPEG that is already upright is served as it is from the library, anything else (a turned JPEG, HEIC, PNG, TIFF,
WebP, a RAW's embedded preview) is decoded at full size, turned upright and cached as ``<hash>-original.jpg``.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import tempfile
import threading
import weakref
from collections.abc import Iterator
from pathlib import Path

from PIL import Image

from karsija.library import RawpyMissing, image_size, open_image, source_file

SIZES = {"grid": 400, "full": 2560}  # long edge in pixels
ORIGINAL = "original"  # the full-resolution image: never scaled down, made only on request
QUALITY = {"grid": 80, "full": 88, ORIGINAL: 92}
AS_IS = {".jpg", ".jpeg"}  # served as they are from the library when upright
BIG_DECODES = 2  # full-resolution images decoded at the same time (a turned 24 MP JPEG peaks at ~190 MB)

# EXIF orientation -> transpose that makes the image upright (as PIL.ImageOps.exif_transpose)
_TRANSPOSE = {
    2: Image.Transpose.FLIP_LEFT_RIGHT,
    3: Image.Transpose.ROTATE_180,
    4: Image.Transpose.FLIP_TOP_BOTTOM,
    5: Image.Transpose.TRANSPOSE,
    6: Image.Transpose.ROTATE_270,
    7: Image.Transpose.TRANSVERSE,
    8: Image.Transpose.ROTATE_90,
}


class UnreadableImage(Exception):
    """The source file is there but cannot be decoded (broken, or a format Pillow does not read)."""


class NoAccess(Exception):
    """The source file is there but may not be read (permissions)."""


def default_cache_dir() -> Path:
    """``$XDG_CACHE_HOME/karsija/previews``, by default ``~/.cache/karsija/previews``."""
    base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "karsija" / "previews"


def preview_path(cache_dir: Path, sig: str, size: str) -> Path:
    return cache_dir / f"{etag(sig)}-{size}.jpg"


def etag(sig: str) -> str:
    return hashlib.sha256(sig.encode()).hexdigest()[:32]


def orientation(pil: Image.Image) -> int:
    try:
        return int(pil.getexif().get(0x0112, 1))
    except Exception:
        return 1


def render(pil: Image.Image, size: str, turn: int | None = None) -> Image.Image:
    """Upright RGB image with its long edge at most ``SIZES[size]`` (``ORIGINAL``: at full size); may be ``pil``
    itself when nothing changes.

    ``turn``: the EXIF orientation to undo, by default the one ``pil`` carries (pass 1 for an image already upright).
    """
    edge = SIZES.get(size)
    turn = orientation(pil) if turn is None else turn
    scale = edge / max(pil.size) if edge else 1
    out = pil.convert("RGB") if pil.mode != "RGB" else pil
    if scale < 1:
        out = out.resize(
            (max(1, round(pil.width * scale)), max(1, round(pil.height * scale))),
            Image.Resampling.LANCZOS,
            reducing_gap=3.0,
        )
    if turn in _TRANSPOSE:
        out = out.transpose(_TRANSPOSE[turn])
    return out


def save(img: Image.Image, dest: Path, size: str) -> None:
    """Write atomically: a reader (or another process making the same preview) never sees half a file."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{dest.stem}-", suffix=".tmp", dir=dest.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            img.save(f, "JPEG", quality=QUALITY[size], optimize=True)
        os.replace(tmp, dest)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def write_all(pil: Image.Image, cache_dir: Path, sig: str) -> None:
    """Every size from an image that is already decoded (the analysis worker's). The full-resolution image is
    resampled once: each smaller size is made from the one before it."""
    sizes = sorted(SIZES, key=SIZES.__getitem__, reverse=True)
    if all(preview_path(cache_dir, sig, size).exists() for size in sizes):
        return  # analysed again (a failed job, a new pool): nothing to resample
    img, turn = pil, None
    for size in sizes:
        img, turn = render(img, size, turn), 1
        dest = preview_path(cache_dir, sig, size)
        if not dest.exists():
            save(img, dest, size)


def make(primary: str, files: list[str], cache_dir: Path, sig: str, size: str) -> Path:
    """Decode the shot and write one size of its preview."""
    with _reading():
        img = render(open_image(source_file(primary, files), draft=SIZES.get(size)), size)
    dest = preview_path(cache_dir, sig, size)
    save(img, dest, size)
    return dest


@contextlib.contextmanager
def _reading() -> Iterator[None]:
    """Errors of reading the source file as this module's: missing file and rawpy as they are."""
    try:
        yield
    except (FileNotFoundError, RawpyMissing):
        raise
    except PermissionError as e:
        raise NoAccess(str(e)) from e
    except Exception as e:  # noqa: BLE001
        raise UnreadableImage(f"{type(e).__name__}: {e}") from e


def as_is(primary: str, files: list[str]) -> Path | None:
    """The shot's source file when it can be shown as its full-resolution image unchanged: a JPEG that is upright
    (EXIF orientation 1 or none). Reads the header only."""
    src = source_file(primary, files)
    if src.suffix.lower() not in AS_IS:
        return None
    with _reading(), Image.open(src) as img:
        return src if img.format == "JPEG" and orientation(img) == 1 else None


def original_size(primary: str, files: list[str]) -> tuple[int, int] | None:
    """Size ``(width, height)`` of the shot's full-resolution image as served (upright), from the headers only.
    None when it cannot be told without decoding (a RAW without an embedded preview)."""
    with _reading():
        return image_size(source_file(primary, files))


class PreviewCache:
    """Previews on request; concurrent requests for the same missing preview make it once. At most ``BIG_DECODES``
    full-resolution images are decoded at a time."""

    def __init__(self, cache_dir: Path):
        self.cache_dir = cache_dir
        self._locks: weakref.WeakValueDictionary[Path, threading.Lock] = weakref.WeakValueDictionary()
        self._guard = threading.Lock()
        self._big = threading.BoundedSemaphore(BIG_DECODES)

    def get(self, primary: str, files: list[str], sig: str, size: str) -> Path:
        """Path of the preview of ``size`` (``SIZES`` or ``ORIGINAL``). For ``ORIGINAL`` it may be the source file
        itself, inside the library (see ``as_is``)."""
        if size == ORIGINAL and (src := as_is(primary, files)) is not None:
            return src
        dest = preview_path(self.cache_dir, sig, size)
        if dest.exists():
            return dest
        with self._guard:
            lock = self._locks.get(dest)
            if lock is None:
                lock = self._locks[dest] = threading.Lock()
        with lock:
            if dest.exists():  # made by the request that held the lock
                return dest
            if size != ORIGINAL:
                return make(primary, files, self.cache_dir, sig, size)
            with self._big:
                return make(primary, files, self.cache_dir, sig, size)
