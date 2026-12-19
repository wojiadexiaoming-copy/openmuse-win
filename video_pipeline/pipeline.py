"""VideoPipeline: The unified, production-grade video editing pipeline for AlterEgo.

Coordinates:
- Step 2: Vision Analysis -> draft script.txt + titles + tags
- Step 3: (Human or automated checkpoint on facts)
- Step 4: Compilation -> TTS + Freeze Padding + FFmpeg Stitching
- Step 5: Post Audio -> -14 LUFS loudness + BGM sidechain ducking
- Deliverable: Complete Asset Manifest JSON for AlterEgo memory & publication.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional

from .config import load_pipeline_config
from .audio.tts_engine import synthesize_speech, get_audio_duration
from .audio.post_audio import normalize_loudness, mix_with_ducking
from .cutter.time_aligner import compute_segment_alignments, SegmentAlignment
from .cutter.ffmpeg_builder import build_aligned_video
from .cutter.static_trimmer import trim_static_segments
from .vision.gemini_vision import analyze_video_with_fallbacks

logger = logging.getLogger("alterego.video_pipeline")


class VideoPipeline:
    def __init__(self, config: Optional[Dict[str, Any]] = None):
        self.config = config or load_pipeline_config()
        repo_root = Path(__file__).resolve().parent.parent
        self.output_root = (repo_root / self.config.get("storage", {}).get("output_root", "recordings/finished")).resolve()
        self.output_root.mkdir(parents=True, exist_ok=True)

    def _get_project_dir(self, project_name: str) -> Path:
        p = self.output_root / project_name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def parse_script_file(self, script_path: str) -> List[dict]:
        """Parses a formatted script.txt into segment dicts."""
        p = Path(script_path).resolve()
        if not p.is_file():
            raise FileNotFoundError(f"Script file not found: {p}")

        segments = []
        with open(p, "r", encoding="utf-8") as f:
            content = f.read()

        # Matches [0:00 - 0:10, mode=freeze, title="..."] followed by narration text
        pattern = re.compile(
            r'\[\s*(\d+:\d+(?:\.\d+)?|\d+(?:\.\d+)?)\s*-\s*(\d+:\d+(?:\.\d+)?|\d+(?:\.\d+)?)([^\]]*)\]\s*\n([^\[]+)',
            re.MULTILINE
        )

        for match in pattern.finditer(content):
            start_raw, end_raw, meta_raw, text_raw = match.groups()

            # Parse start and end to float seconds
            def _to_sec(s: str) -> float:
                s = s.strip()
                if ":" in s:
                    m, sec = s.split(":")
                    return float(m) * 60.0 + float(sec)
                return float(s)

            start_sec = _to_sec(start_raw)
            end_sec = _to_sec(end_raw)

            # Parse metadata
            mode = "freeze"
            title = f"步骤{len(segments)+1}"
            if "mode=" in meta_raw:
                m_match = re.search(r'mode=(\w+)', meta_raw)
                if m_match:
                    mode = m_match.group(1).lower()
            if "title=" in meta_raw:
                t_match = re.search(r'title=["\']([^"\']+)["\']', meta_raw)
                if t_match:
                    title = t_match.group(1)

            text = text_raw.strip()
            segments.append({
                "start": start_sec,
                "end": end_sec,
                "mode": mode,
                "title": title,
                "text": text,
            })

        return segments

    def analyze(self, video_path: str, project_name: str) -> Dict[str, Any]:
        """Step 2: Vision Analysis.
        Analyzes tutorial screen recording, generates draft script.txt, titles,
        tags, description and cover prompt.
        """
        in_p = Path(video_path).resolve()
        if not in_p.is_file():
            raise FileNotFoundError(f"Input video not found: {in_p}")

        project_dir = self._get_project_dir(project_name)
        logger.info("Starting VideoPipeline.analyze for project '%s'...", project_name)

        manifest = analyze_video_with_fallbacks(
            str(in_p),
            project_name=project_name,
            config=self.config,
            output_dir=project_dir,
        )

        logger.info("VideoPipeline.analyze completed for project '%s'. Draft script saved.", project_name)
        return manifest

    def compile(
        self,
        video_path: str,
        project_name: str,
        script_path: Optional[str] = None,
        bgm_path: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Step 4: Compilation.
        Compiles the tutorial video based on the confirmed script.txt:
        - Voice synthesis via Edge-TTS / Fish Audio
        - End-frame freeze padding according to Rule 2
        - Audio/video stitching
        - -14 LUFS loudness normalization and BGM sidechain ducking
        Returns a complete, machine-readable Asset Manifest.
        """
        in_p = Path(video_path).resolve()
        if not in_p.is_file():
            raise FileNotFoundError(f"Input video not found: {in_p}")

        project_dir = self._get_project_dir(project_name)
        temp_dir = project_dir / "temp_build"
        temp_dir.mkdir(parents=True, exist_ok=True)

        # 1. Resolve script path
        s_path = Path(script_path).resolve() if script_path else (project_dir / "script.txt")
        if not s_path.is_file():
            raise FileNotFoundError(f"Script file not found: {s_path}")

        segments = self.parse_script_file(str(s_path))
        if not segments:
            raise ValueError(f"No valid segments found in script file: {s_path}")

        logger.info("Parsed %d segments from script for compilation.", len(segments))

        # 2. Voice synthesis for each segment
        audio_files: List[str] = []
        audio_durations: List[float] = []

        audio_dir = project_dir / "audio_segments"
        audio_dir.mkdir(parents=True, exist_ok=True)

        for i, seg in enumerate(segments):
            seg_audio_file = audio_dir / f"seg_audio_{i:03d}.mp3"
            logger.info("Synthesizing audio for segment %d: '%s'...", i, seg["text"][:20])
            dur = synthesize_speech(seg["text"], str(seg_audio_file), self.config)
            audio_files.append(str(seg_audio_file))
            audio_durations.append(dur)

        # 3. Compute Rule 2 freeze padding alignments
        alignments = compute_segment_alignments(segments, audio_durations)

        # 4. Smart trim if enabled on input video
        work_video_path = str(in_p)
        if self.config.get("rules", {}).get("smart_trim", True):
            trimmed_video = temp_dir / "trimmed_input.mp4"
            if trim_static_segments(str(in_p), str(trimmed_video)):
                work_video_path = str(trimmed_video)

        # 5. Build aligned video segments with freeze padding
        raw_stitched_video = temp_dir / "stitched_raw.mp4"
        success = build_aligned_video(
            work_video_path,
            alignments,
            audio_files,
            str(raw_stitched_video),
            str(temp_dir),
        )
        if not success or not raw_stitched_video.is_file():
            raise RuntimeError("FFmpeg stitching and freeze padding failed.")

        # 6. Post Audio: -14 LUFS loudness normalization
        final_video = project_dir / "final.mp4"
        target_lufs = float(self.config.get("rules", {}).get("target_lufs", -14.0))

        if self.config.get("rules", {}).get("post_audio", True):
            normalize_loudness(str(raw_stitched_video), str(final_video), target_lufs=target_lufs)
        else:
            shutil.copyfile(str(raw_stitched_video), str(final_video))

        # 7. Clean up temporary files
        try:
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass

        # 8. Load or update existing metadata manifest
        manifest_file = project_dir / "manifest.json"
        meta: Dict[str, Any] = {}
        if manifest_file.is_file():
            try:
                with open(manifest_file, "r", encoding="utf-8") as f:
                    meta = json.load(f)
            except Exception:
                meta = {}

        total_duration = sum(audio_durations)
        final_manifest = {
            "status": "success",
            "project_name": project_name,
            "video_path": str(final_video.resolve()),
            "script_path": str(s_path.resolve()),
            "title": meta.get("title", project_name),
            "description": meta.get("description", ""),
            "tags": meta.get("tags", []),
            "cover_prompt": meta.get("cover_prompt", ""),
            "duration_sec": round(total_duration, 2),
            "segments_count": len(segments),
        }

        with open(manifest_file, "w", encoding="utf-8") as f:
            json.dump(final_manifest, f, ensure_ascii=False, indent=2)

        logger.info("VideoPipeline.compile successfully finished for '%s' -> %s", project_name, final_video)
        return final_manifest
