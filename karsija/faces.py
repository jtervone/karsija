"""Face detection with OpenCV's YuNet (``cv2.FaceDetectorYN``), for face-aware sharpness.

The model is a small ONNX file read from ``karsija/models/`` (see its README), or from the path in
``$KARSIJA_FACE_MODEL``. Without it no faces are looked for, and shots are judged by the sharpness of the whole frame
as before. Detection runs offline, on a copy of the image scaled to ``DETECT_SIZE`` on its long edge.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

import cv2
import numpy as np

MODEL_NAME = "face_detection_yunet_2023mar.onnx"
MODEL_PATH = Path(__file__).parent / "models" / MODEL_NAME
MODEL_ENV = "KARSIJA_FACE_MODEL"

DETECT_SIZE = 960  # long edge (px) of the image the detector sees
SCORE = 0.8  # minimum detection confidence
NMS = 0.3
TOP_K = 50
MIN_FACE = 24  # px at the detection size: smaller faces tell nothing about focus
MAIN_SHARE = 0.25  # a face counts when its area is at least this share of the largest face's

Box = tuple[int, int, int, int]  # x, y, w, h in pixels of the analysed image

_local = threading.local()


def model_path() -> Path | None:
    """The model file in use, or None when there is none (faces are not looked for)."""
    env = os.environ.get(MODEL_ENV)
    path = Path(env).expanduser() if env else MODEL_PATH
    return path if path.is_file() else None


def available() -> bool:
    return model_path() is not None


def _detector(path: Path) -> cv2.FaceDetectorYN:
    """One detector per thread and model file (a detector keeps its input size between calls)."""
    cached = getattr(_local, "detector", None)
    if cached is None or cached[0] != path:
        detector = cv2.FaceDetectorYN.create(str(path), "", (320, 320), SCORE, NMS, TOP_K)
        _local.detector = cached = (path, detector)
    return cached[1]


def main_faces(boxes: list[Box]) -> list[Box]:
    """The faces that matter: at least ``MAIN_SHARE`` of the largest one's area (drops faces far behind)."""
    if not boxes:
        return []
    largest = max(w * h for _x, _y, w, h in boxes)
    return [b for b in boxes if b[2] * b[3] >= MAIN_SHARE * largest]


def detect(bgr: np.ndarray) -> list[Box] | None:
    """The main faces of an image as boxes in its own pixels; None when there is no model."""
    path = model_path()
    if path is None:
        return None
    h, w = bgr.shape[:2]
    scale = min(1.0, DETECT_SIZE / max(h, w))
    small = bgr if scale == 1.0 else cv2.resize(bgr, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
    detector = _detector(path)
    detector.setInputSize((small.shape[1], small.shape[0]))
    _, found = detector.detect(small)
    boxes: list[Box] = []
    for row in found if found is not None else []:
        fx, fy, fw, fh = (float(v) for v in row[:4])
        if min(fw, fh) < MIN_FACE:
            continue
        x0, y0 = max(0, int(fx / scale)), max(0, int(fy / scale))
        x1, y1 = min(w, int((fx + fw) / scale)), min(h, int((fy + fh) / scale))
        if x1 > x0 and y1 > y0:
            boxes.append((x0, y0, x1 - x0, y1 - y0))
    return main_faces(boxes)
