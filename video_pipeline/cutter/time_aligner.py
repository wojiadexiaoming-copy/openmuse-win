"""Time Aligner implementing the Four Iron Rules of Tutorial Editing:
Rule 1: Physical Anchoring: start/end timestamps correspond to real actions.
Rule 2: Freeze Padding: excess narration duration is padded via end-frame freeze,
never stretching or altering video physical playback speed.
Rule 3: Continuous Timeline: sequential action progression.
Rule 4: Granular Display Mode: mode=avatar (intro/outro) vs mode=freeze (content).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import List, Optional

logger = logging.getLogger("alterego.video_pipeline.cutter")


@dataclass
class SegmentAlignment:
    segment_idx: int
    title: str
    start_sec: float
    end_sec: float
    narration_text: str
    audio_duration: float
    video_physical_duration: float
    freeze_padding_sec: float
    mode: str = "freeze"  # "freeze" | "avatar"


def compute_segment_alignments(
    parsed_segments: List[dict],
    segment_audio_durations: List[float],
) -> List[SegmentAlignment]:
    """Computes exact freeze padding for every segment according to Rule 2."""
    alignments: List[SegmentAlignment] = []

    for i, seg in enumerate(parsed_segments):
        start = float(seg.get("start", 0.0))
        end = float(seg.get("end", 0.0))
        phys_dur = max(0.1, end - start)
        audio_dur = segment_audio_durations[i] if i < len(segment_audio_durations) else phys_dur

        # If audio is longer than physical action, pad with freeze frame at the end
        freeze_sec = max(0.0, audio_dur - phys_dur)

        mode = str(seg.get("mode", "freeze")).lower()
        if mode not in {"avatar", "freeze"}:
            mode = "freeze"

        alignments.append(
            SegmentAlignment(
                segment_idx=i,
                title=seg.get("title", f"第{i+1}步"),
                start_sec=start,
                end_sec=end,
                narration_text=seg.get("text", ""),
                audio_duration=audio_dur,
                video_physical_duration=phys_dur,
                freeze_padding_sec=freeze_sec,
                mode=mode,
            )
        )

    return alignments
