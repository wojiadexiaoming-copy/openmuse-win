"""Smart Trim: frame-difference static segment detection and removal."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Any

logger = logging.getLogger("alterego.video_pipeline.cutter")


def trim_static_segments(
    input_video_path: str,
    output_video_path: str,
    min_duration: float = 1.5,
    threshold: float = 0.8,
) -> bool:
    """Detects long static/unmoving screen sections using OpenCV frame-difference
    and removes excess idle waiting frames.
    """
    try:
        import cv2
    except ImportError:
        logger.warning("OpenCV (cv2) not installed; skipping smart trim.")
        return False

    in_p = Path(input_video_path).resolve()
    out_p = Path(output_video_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    if not in_p.is_file():
        return False

    cap = cv2.VideoCapture(str(in_p))
    if not cap.isOpened():
        return False

    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    min_static_frames = int(min_duration * fps)
    max_keep_frames = int(0.5 * fps)

    fourcc = cv2.VideoWriter_fourcc(*'mp4v')
    out = cv2.VideoWriter(str(out_p), fourcc, fps, (width, height))

    prev_gray = None
    static_count = 0
    trimmed_frames = 0

    while True:
        ret, frame = cap.read()
        if not ret:
            break

        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        if prev_gray is None:
            prev_gray = gray
            out.write(frame)
            continue

        diff = cv2.absdiff(prev_gray, gray)
        mean_diff = diff.mean()
        prev_gray = gray

        if mean_diff < threshold:
            static_count += 1
            if static_count > min_static_frames:
                # Excess static frame: trim it
                trimmed_frames += 1
                continue
        else:
            static_count = 0

        out.write(frame)

    cap.release()
    out.release()
    logger.info("Smart trim completed: trimmed %d static frames.", trimmed_frames)
    return True
