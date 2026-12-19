"""FFmpeg Builder: Cuts video segments, applies freeze padding to end frames,
and concatenates them into a unified, synchronized video.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import List

from .time_aligner import SegmentAlignment

logger = logging.getLogger("alterego.video_pipeline.cutter")


def build_aligned_video(
    input_video_path: str,
    alignments: List[SegmentAlignment],
    audio_paths: List[str],
    output_video_path: str,
    temp_dir: str,
) -> bool:
    """Renders aligned video segments with Rule 2 (freeze padding on end frames)
    and concatenates them together.
    """
    import imageio_ffmpeg as gp

    ffmpeg_exe = gp.get_ffmpeg_exe()
    in_p = Path(input_video_path).resolve()
    out_p = Path(output_video_path).resolve()
    tmp_p = Path(temp_dir).resolve()
    tmp_p.mkdir(parents=True, exist_ok=True)
    out_p.parent.mkdir(parents=True, exist_ok=True)

    if not in_p.is_file():
        raise FileNotFoundError(f"Input video not found: {in_p}")

    segment_files: List[str] = []

    for i, align in enumerate(alignments):
        seg_video = tmp_p / f"seg_video_{i:03d}.mp4"
        seg_audio = Path(audio_paths[i]).resolve() if i < len(audio_paths) else None

        # 1. Cut video segment from start to end
        # If freeze_padding_sec > 0, append freeze frames using tpad filter
        filter_str = "null"
        if align.freeze_padding_sec > 0.05:
            filter_str = f"tpad=stop_mode=clone:stop_duration={align.freeze_padding_sec:.2f}"

        cmd = [
            ffmpeg_exe, "-y",
            "-ss", f"{align.start_sec:.3f}",
            "-to", f"{align.end_sec:.3f}",
            "-i", str(in_p),
            "-vf", filter_str,
            "-c:v", "libx264",
            "-preset", "veryfast",
            "-crf", "18",
            "-an",  # strip original audio
            str(seg_video),
        ]

        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res.returncode != 0:
            logger.error("FFmpeg cut segment %d failed: %s", i, res.stderr)
            return False

        # 2. Combine segment video with its narration audio
        combined_seg = tmp_p / f"seg_combined_{i:03d}.mp4"
        if seg_audio and seg_audio.is_file():
            cmd_mux = [
                ffmpeg_exe, "-y",
                "-i", str(seg_video),
                "-i", str(seg_audio),
                "-c:v", "copy",
                "-c:a", "aac",
                "-shortest",
                str(combined_seg),
            ]
        else:
            cmd_mux = [
                ffmpeg_exe, "-y",
                "-i", str(seg_video),
                "-c:v", "copy",
                str(combined_seg),
            ]

        res_mux = subprocess.run(cmd_mux, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        if res_mux.returncode != 0:
            logger.error("FFmpeg mux segment %d failed: %s", i, res_mux.stderr)
            return False

        segment_files.append(str(combined_seg))

    # 3. Concatenate all segments via concat demuxer
    concat_list_file = tmp_p / "concat_list.txt"
    with open(concat_list_file, "w", encoding="utf-8") as f:
        for sf in segment_files:
            # Escape path for ffmpeg concat
            safe_path = sf.replace("\\", "/")
            f.write(f"file '{safe_path}'\n")

    cmd_concat = [
        ffmpeg_exe, "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list_file),
        "-c", "copy",
        str(out_p),
    ]

    res_concat = subprocess.run(cmd_concat, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res_concat.returncode != 0:
        logger.error("FFmpeg concat failed: %s", res_concat.stderr)
        return False

    return True
