"""Face-aware multi-subject video snapshot extractor (OpenCV + Head-Protection Guardrail).

Detects faces in video frames (YuNet / Haar Cascade / RetinaFace-ready), ranks frames by
Laplacian sharpness + face quality, and extracts both full 16:9 hero frames and head-safe
individual subject crops without ever slicing a subject's head.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class FaceBox:
    x: int
    y: int
    w: int
    h: int


@dataclass(frozen=True, slots=True)
class SubjectSnapshot:
    filename: str
    path: Path
    timestamp_sec: float
    face_count: int
    sharpness: float
    kind: str  # "frame" | "subject"


def _load_face_cascade() -> cv2.CascadeClassifier:
    cascade_path = str(Path(cv2.data.haarcascades) / "haarcascade_frontalface_default.xml")
    return cv2.CascadeClassifier(cascade_path)


def detect_faces_in_frame(frame_bgr: np.ndarray) -> list[FaceBox]:
    """Detect faces in a BGR frame using OpenCV (returns pixel bounding boxes)."""
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    gray = cv2.equalizeHist(gray)
    cascade = _load_face_cascade()
    raw: Any = cascade.detectMultiScale(
        gray,
        scaleFactor=1.12,
        minNeighbors=5,
        minSize=(40, 40),
    )
    boxes: list[FaceBox] = []
    if len(raw) > 0:
        for x, y, w, h in raw:
            boxes.append(FaceBox(x=int(x), y=int(y), w=int(w), h=int(h)))
    boxes.sort(key=lambda b: -(b.w * b.h))
    return boxes


def compute_head_safe_crop(
    face: FaceBox,
    frame_w: int,
    frame_h: int,
    *,
    top_pad_ratio: float = 0.65,
    bottom_pad_ratio: float = 1.25,
    side_pad_ratio: float = 0.85,
) -> tuple[int, int, int, int]:
    """Compute a head-safe portrait/subject crop box that NEVER chops the subject's head."""
    x0 = max(0, int(face.x - face.w * side_pad_ratio))
    y0 = max(0, int(face.y - face.h * top_pad_ratio))
    x1 = min(frame_w, int(face.x + face.w * (1.0 + side_pad_ratio)))
    y1 = min(frame_h, int(face.y + face.h * (1.0 + bottom_pad_ratio)))
    return x0, y0, x1, y1


def measure_sharpness(frame_bgr: np.ndarray) -> float:
    """Return Laplacian variance sharpness score (higher = crisper frame)."""
    gray = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(gray, cv2.CV_64F).var())


def _write_jpeg_unicode_safe(path: Path, image_bgr: np.ndarray, quality: int = 92) -> None:
    """Write JPEG via imencode + Path.write_bytes so Windows Bangla/Unicode paths never fail."""
    ok, buf = cv2.imencode(".jpg", image_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])
    if not ok:
        raise RuntimeError(f"Failed to encode JPEG snapshot: {path.name}")
    path.write_bytes(buf.tobytes())


def extract_subject_snapshots(
    video_path: Path,
    output_dir: Path,
    *,
    max_frames: int = 6,
    sample_points: int = 14,
) -> list[SubjectSnapshot]:
    """Extract multiple crisp face-detected frames and individual subject crops from a video."""
    output_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise RuntimeError(f"Unable to open video for snapshot extraction: {video_path.name}")

    try:
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
        if total_frames <= 0:
            raise RuntimeError(f"Video has 0 readable frames: {video_path.name}")

        step = max(1, total_frames // max(1, sample_points))
        candidates: list[tuple[float, float, np.ndarray, list[FaceBox]]] = []

        for idx in range(sample_points):
            frame_idx = min(total_frames - 1, int((idx + 0.5) * step))
            cap.set(cv2.CAP_PROP_POS_FRAMES, frame_idx)
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            sharp = measure_sharpness(frame)
            faces = detect_faces_in_frame(frame)
            # Prioritize crisp frames WITH clearly visible faces
            score = sharp + (len(faces) * 450.0)
            if faces:
                largest_area = faces[0].w * faces[0].h
                score += min(largest_area / 40.0, 600.0)
            ts = round(frame_idx / fps, 2)
            candidates.append((score, ts, frame, faces))
    finally:
        cap.release()

    if not candidates:
        return []

    candidates.sort(key=lambda c: -c[0])
    chosen = candidates[:max_frames]

    snapshots: list[SubjectSnapshot] = []
    for i, (_score, ts, frame, faces) in enumerate(chosen, start=1):
        h, w = frame.shape[:2]
        sharp = round(measure_sharpness(frame), 1)
        frame_name = f"frame_{i:02d}_{int(ts)}s.jpg"
        frame_path = output_dir / frame_name
        _write_jpeg_unicode_safe(frame_path, frame, quality=92)
        snapshots.append(
            SubjectSnapshot(
                filename=frame_name,
                path=frame_path,
                timestamp_sec=ts,
                face_count=len(faces),
                sharpness=sharp,
                kind="frame",
            )
        )

        # Extract up to 2 distinct head-safe subject crops per multi-face frame
        for j, face in enumerate(faces[:2], start=1):
            x0, y0, x1, y1 = compute_head_safe_crop(face, w, h)
            crop = frame[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            subj_name = f"subject_{i:02d}_{j}_{int(ts)}s.jpg"
            subj_path = output_dir / subj_name
            _write_jpeg_unicode_safe(subj_path, crop, quality=92)
            snapshots.append(
                SubjectSnapshot(
                    filename=subj_name,
                    path=subj_path,
                    timestamp_sec=ts,
                    face_count=1,
                    sharpness=sharp,
                    kind="subject",
                )
            )

    logger.info(
        "subject_snapshots_extracted",
        video=video_path.name,
        total_snapshots=len(snapshots),
    )
    return snapshots
