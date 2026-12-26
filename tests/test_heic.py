"""HEIC shots: read through pillow-heif, upright and with their EXIF; a JPEG of the same shot is preferred."""

from __future__ import annotations

import io
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import pytest
from conftest import T0, save_jpeg, texture
from fastapi.testclient import TestClient
from PIL import Image

from karsija import previews
from karsija.analysis import Shot, analyse_file
from karsija.library import collect_shots, load_image, read_exif, source_file
from karsija.previews import PreviewCache
from karsija.server import create_app
from karsija.store import Store

EVENT = Path("2025") / "2025-06-02-heic"


def save_heic(path: Path, taken: datetime, orientation: int = 6) -> None:
    """1200x800 as stored, top half white; EXIF orientation 6 (shown rotated 90 degrees clockwise), as a phone saves
    a portrait shot. pillow-heif stores the turn as the HEIF's own rotation."""
    img = np.zeros((800, 1200, 3), np.uint8)
    img[:400] = 255
    exif = Image.Exif()
    exif[0x0112] = orientation
    exif[271], exif[272] = "Apple", "iPhone 15"
    exif.get_ifd(0x8769)[36867] = taken.strftime("%Y:%m:%d %H:%M:%S")
    Image.fromarray(img).save(path, "HEIF", quality=90, exif=exif.tobytes())


def assert_upright(img: Image.Image) -> None:
    """The test image shown upright: portrait, the white half on the right."""
    w, h = img.size
    assert h > w
    px = np.asarray(img.convert("L"), np.float32)
    assert px[:, : w // 2 - 4].mean() < 30 and px[:, w // 2 + 4 :].mean() > 225


def test_source_file_prefers_jpeg_over_heic() -> None:
    assert source_file("/a/IMG.HEIC", ["/a/IMG.HEIC", "/a/IMG.JPG"]) == Path("/a/IMG.JPG")
    assert source_file("/a/IMG.NEF", ["/a/IMG.HEIC", "/a/IMG.NEF"]) == Path("/a/IMG.HEIC")
    assert source_file("/a/IMG.NEF", ["/a/IMG.HEIC", "/a/IMG.JPG", "/a/IMG.NEF"]) == Path("/a/IMG.JPG")
    assert source_file("/a/IMG.heic", ["/a/IMG.heic"]) == Path("/a/IMG.heic")
    assert source_file("/a/IMG.NEF", ["/a/IMG.NEF"]) == Path("/a/IMG.NEF")


def test_heic_is_read_upright_with_its_exif(tmp_path: Path) -> None:
    src = tmp_path / "IMG_0001.HEIC"
    save_heic(src, T0)
    bgr, pil = load_image(src)
    assert bgr.shape[:2] == (1024, 682)  # portrait, scaled to ANALYSIS_EDGE
    assert pil is not None
    assert read_exif(str(src), [str(src)])["camera"] == "Apple iPhone 15"

    shot = analyse_file(str(src), [str(src)])
    assert shot.error == ""
    assert shot.taken == T0.timestamp() and shot.exif["camera"] == "Apple iPhone 15"

    dest = PreviewCache(tmp_path / "cache").get(str(src), [str(src)], "sig", "full")
    with Image.open(dest) as img:
        assert img.getexif().get(0x0112, 1) == 1  # not turned twice by a viewer
        assert_upright(img)


def test_heic_and_jpeg_pair_uses_the_jpeg(tmp_path: Path) -> None:
    heic, jpg = tmp_path / "IMG_0002.HEIC", tmp_path / "IMG_0002.JPG"
    save_heic(heic, T0)
    save_jpeg(jpg, texture(1), T0)  # 800x600 landscape, a Nikon in its EXIF
    ((primary, files),) = collect_shots(tmp_path)
    assert files == [str(heic), str(jpg)]
    shot = analyse_file(primary, files)
    assert shot.error == "" and shot.exif["camera"] == "NIKON Z 6"
    dest = PreviewCache(tmp_path / "cache").get(primary, files, "sig", "grid")
    with Image.open(dest) as img:
        assert img.size == (400, 300)


def test_server_analyses_heic_and_retries_old_errors(tmp_path: Path) -> None:
    """Through the spawned analysis workers. A HEIC shot stored as an error (before HEIC could be read) is analysed
    again by the next run."""
    root = tmp_path / "lib"
    (root / EVENT).mkdir(parents=True)
    heic = root / EVENT / "IMG_0001.HEIC"
    save_heic(heic, T0)
    save_heic(root / EVENT / "IMG_0002.HEIC", T0)
    save_jpeg(root / EVENT / "IMG_0002.JPG", texture(1), T0)

    db = tmp_path / "karsija.sqlite"
    store = Store(db)
    event_id = store.event_id(EVENT.as_posix())
    old = Shot(key=str(heic), files=[str(heic)], error="UnidentifiedImageError: cannot identify image file")
    store.put(event_id, old, Store.signature(old.files))
    store.commit()
    store.close()

    app = create_app(root, db, workers=1, preview_dir=tmp_path / "previews")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        job_id = client.post("/api/analyse", json={"scope": "all"}).json()["job_id"]
        deadline = time.time() + 120
        while (job := client.get(f"/api/jobs/{job_id}").json())["status"] not in ("done", "failed"):
            assert time.time() < deadline, "analysis did not finish"
            time.sleep(0.1)
        assert job["status"] == "done", job["error"]
        assert job["total"] == 2

        data = client.get(f"/api/events/{event_id}").json()
        shots = {Path(s["name"]).stem: s for g in data["groups"] for s in g["shots"]}
        assert set(shots) == {"IMG_0001", "IMG_0002"}
        for s in shots.values():
            assert s["auto_verdict"] != "error", s
        resp = client.get(f"/api/shots/{shots['IMG_0001']['id']}/preview", params={"size": "full"})
        assert resp.status_code == 200
        assert_upright(Image.open(io.BytesIO(resp.content)))


@pytest.mark.parametrize("name", ["IMG.heic", "IMG.HEIC"])
def test_heic_extension_is_recognised(tmp_path: Path, name: str) -> None:
    save_heic(tmp_path / name, T0)
    assert collect_shots(tmp_path) == [(str(tmp_path / name), [str(tmp_path / name)])]


def test_heic_original_is_upright_at_full_size(tmp_path: Path) -> None:
    src = tmp_path / "IMG_0005.HEIC"
    save_heic(src, T0)
    assert previews.original_size(str(src), [str(src)]) == (800, 1200)
    dest = PreviewCache(tmp_path / "cache").get(str(src), [str(src)], "sig", previews.ORIGINAL)
    assert dest.parent == tmp_path / "cache"  # decoded and cached, never the HEIC itself
    with Image.open(dest) as img:
        assert img.size == (800, 1200) and img.getexif().get(0x0112, 1) == 1
        assert_upright(img)
