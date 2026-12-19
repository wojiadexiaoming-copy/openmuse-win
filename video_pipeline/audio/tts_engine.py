"""Audio TTS Synthesis Engine for AlterEgo Video Pipeline.

Supports Edge-TTS (high quality, multi-voice, free) and Fish Audio voice cloning,
with seamless automatic fallback from voice cloning to Edge-TTS.
"""
from __future__ import annotations

import asyncio
import logging
import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

logger = logging.getLogger("alterego.video_pipeline.tts")

DEFAULT_VOICES = [
    {"id": "zh-CN-YunxiNeural", "name": "云希 (热门自媒体/实操解说男声)", "gender": "Male"},
    {"id": "zh-CN-XiaoxiaoNeural", "name": "晓晓 (亲和自然/教程女声)", "gender": "Female"},
    {"id": "zh-CN-YunjianNeural", "name": "云健 (沉稳影视/纪录片男声)", "gender": "Male"},
    {"id": "zh-CN-YunyangNeural", "name": "云扬 (专业新闻/播音男声)", "gender": "Male"},
    {"id": "zh-CN-XiaoyiNeural", "name": "晓伊 (年轻活力/短视频女声)", "gender": "Female"},
    {"id": "en-US-GuyNeural", "name": "Guy (English Male)", "gender": "Male"},
    {"id": "en-US-AriaNeural", "name": "Aria (English Female)", "gender": "Female"},
]


def get_audio_duration(file_path: str) -> float:
    """Gets audio duration in seconds using ffprobe or wave/eyed3 fallback."""
    p = Path(file_path)
    if not p.is_file():
        return 0.0

    try:
        import imageio_ffmpeg as gp
        ffmpeg_exe = gp.get_ffmpeg_exe()
        ffprobe_exe = str(Path(ffmpeg_exe).parent / "ffprobe.exe")
        if not os.path.exists(ffprobe_exe):
            ffprobe_exe = "ffprobe"

        cmd = [
            ffprobe_exe, "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            str(p)
        ]
        res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True)
        return float(res.stdout.strip())
    except Exception:
        pass

    # Fallback to mutagen / wave / estimation (approx 4 chars per second)
    try:
        import wave
        with wave.open(str(p), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return float(frames) / float(rate)
    except Exception:
        pass
    return 1.0


async def _edge_tts_synthesize(text: str, voice: str, rate: str, pitch: str, output_path: str) -> None:
    import edge_tts
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate, pitch=pitch)
    await communicate.save(output_path)


def synthesize_speech(text: str, output_path: str, config: Optional[Dict[str, Any]] = None) -> float:
    """Synthesizes text to speech with automatic fallback.
    Returns: duration of the generated audio in seconds.
    """
    if not text or not text.strip():
        raise ValueError("Synthesis text cannot be empty")

    cfg = config or {}
    tts_cfg = cfg.get("tts", {})
    provider = tts_cfg.get("provider", "edge-tts")
    voice = tts_cfg.get("voice", "zh-CN-YunxiNeural")
    rate = tts_cfg.get("rate", "+0%")
    pitch = tts_cfg.get("pitch", "+0Hz")
    fish_key = tts_cfg.get("fishaudio_api_key", "").strip()
    fish_ref = tts_cfg.get("fishaudio_ref_audio", "").strip()
    fallback_enabled = tts_cfg.get("fallback_to_edge_tts", True)

    out_p = Path(output_path).resolve()
    out_p.parent.mkdir(parents=True, exist_ok=True)

    # 1. Try Fish Audio voice cloning if selected and key is present
    if provider == "fishaudio" and fish_key:
        try:
            logger.info("Attempting Fish Audio voice cloning for: %s", text[:30])
            from fish_audio_sdk import Session, TTSRequest
            session = Session(apikey=fish_key)
            req = TTSRequest(text=text)
            if fish_ref and os.path.exists(fish_ref):
                with open(fish_ref, "rb") as rf:
                    req.reference_audio = rf.read()
            with open(out_p, "wb") as f:
                for chunk in session.tts(req):
                    f.write(chunk)
            dur = get_audio_duration(str(out_p))
            if dur > 0.1:
                return dur
        except Exception as exc:
            logger.warning("Fish Audio synthesis failed: %s", exc)
            if not fallback_enabled:
                raise RuntimeError(f"Fish Audio voice cloning failed: {exc}")
            logger.info("Falling back to Edge-TTS (voice=%s)...", voice)

    # 2. Edge-TTS (Default or Fallback)
    try:
        asyncio.run(_edge_tts_synthesize(text, voice, rate, pitch, str(out_p)))
    except Exception as exc:
        # Retry with a clean event loop if already running
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                future = asyncio.run_coroutine_threadsafe(
                    _edge_tts_synthesize(text, voice, rate, pitch, str(out_p)), loop
                )
                future.result(timeout=30)
            else:
                loop.run_until_complete(_edge_tts_synthesize(text, voice, rate, pitch, str(out_p)))
        except Exception as e2:
            logger.error("Edge-TTS synthesis error: %s", e2)
            raise RuntimeError(f"Edge-TTS synthesis failed: {e2}")

    return get_audio_duration(str(out_p))
