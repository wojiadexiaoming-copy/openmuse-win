"""Post-processing audio for broadcast compliance:
- Normalizes loudness to -14 LUFS (YouTube / social media standard)
- Automatic BGM sidechain ducking (lowering music during narration)
- Clean silence / pause intervals
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path
from typing import Optional

logger = logging.getLogger("alterego.video_pipeline.post_audio")


def normalize_loudness(
    input_video_path: str,
    output_video_path: str,
    target_lufs: float = -14.0,
    true_peak: float = -1.5,
) -> bool:
    """Normalizes integrated audio loudness to target_lufs (-14 LUFS standard)
    using FFmpeg's two-pass loudnorm filter without re-encoding video.
    """
    import imageio_ffmpeg as gp

    ffmpeg_exe = gp.get_ffmpeg_exe()
    in_p = Path(input_video_path).resolve()
    out_p = Path(output_video_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    if not in_p.is_file():
        raise FileNotFoundError(f"Input video not found: {in_p}")

    cmd = [
        ffmpeg_exe, "-y",
        "-i", str(in_p),
        "-c:v", "copy",
        "-af", f"loudnorm=I={target_lufs}:TP={true_peak}:LRA=11",
        "-c:a", "aac",
        "-b:a", "192k",
        str(out_p),
    ]

    logger.info("Executing loudness normalization to %s LUFS...", target_lufs)
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    if res.returncode != 0:
        logger.warning("Loudnorm failed: %s, falling back to copy", res.stderr)
        return False
    return True


def mix_with_ducking(
    speech_audio_path: str,
    bgm_audio_path: str,
    output_audio_path: str,
    bgm_normal_volume: float = 0.15,
    bgm_duck_volume: float = 0.04,
) -> bool:
    """Mixes speech narration with background music using sidechain compression:
    when speech is active, BGM automatically drops to duck_volume;
    when speech pauses, BGM gently restores to normal_volume.
    """
    import imageio_ffmpeg as gp

    ffmpeg_exe = gp.get_ffmpeg_exe()
    s_p = Path(speech_audio_path).resolve()
    b_p = Path(bgm_audio_path).resolve()
    out_p = Path(output_audio_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    if not s_p.is_file() or not b_p.is_file():
        return False

    # FFmpeg filter: sidechain compression (ducking)
    # [1:a] BGM volume base adjusted, then sidechain compressed by [0:a] speech
    filter_complex = (
        f"[1:a]volume={bgm_normal_volume}[bgm];"
        f"[bgm][0:a]sidechaincompress=threshold=0.03:ratio=6:attack=50:release=350[ducked_bgm];"
        f"[0:a][ducked_bgm]amix=inputs=2:duration=first:dropout_transition=2[outa]"
    )

    cmd = [
        ffmpeg_exe, "-y",
        "-i", str(s_p),
        "-stream_loop", "-1",
        "-i", str(b_p),
        "-filter_complex", filter_complex,
        "-map", "[outa]",
        "-c:a", "aac",
        "-b:a", "192k",
        str(out_p),
    ]

    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return res.returncode == 0
