"""Multimodal Vision Director for AlterEgo Video Pipeline.

Analyzes tutorial screen recordings with Google Gemini (and compatible multimodal APIs)
with automatic multi-model fallback chain support (e.g. flash-lite -> 1.5-flash -> 2.0-flash).
Outputs structured segment scripts, titles, descriptions, tags, and cover prompts.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("alterego.video_pipeline.vision")

TUTORIAL_SYSTEM_PROMPT = """你是一个专业的自媒体实操教程 AI 剪辑导演。
你的任务是观看用户提供的软件实操录屏，精准切分步骤，并撰写专业、口语化、接地气的旁白解说词。

【四大剪辑铁律】：
1. 时间戳物理锚定：[start_time - end_time] 必须是视频中某项操作（滚动、悬停、点击、菜单展开）真实发生的物理时间段，绝不可虚构。
2. 动作原速保留：鼠标点击、表单输入等关键动作必须 100% 原速保留，绝不可删剪或变速。
3. 区分展示模式：片头引入和片尾总结使用 mode=avatar（形象卡槽），中间实操细节步骤使用 mode=freeze（保持页面定格等待）。
4. 事实严谨：只说画面中确凿发生的事实，不夸大、不瞎编非画面内的信息。

【输出格式要求】：
请严格以纯 JSON 格式输出，不要包含 markdown 格式标记外的内容：
{
  "title": "一句话吸引人的自媒体视频标题（20字以内）",
  "description": "面向 B站/YouTube/Telegram 发布的完整图文解说文案与要点汇总",
  "tags": ["AI", "实操教程", "标签3", "标签4"],
  "cover_prompt": "适合 AI 绘画生成 16:9 高清科技感封面的英文 Prompt",
  "segments": [
    {
      "start": "0:00",
      "end": "0:10",
      "title": "第一步标题",
      "mode": "avatar",
      "text": "第一段口语化解说词..."
    },
    {
      "start": "0:10",
      "end": "0:25",
      "title": "第二步标题",
      "mode": "freeze",
      "text": "第二段口语化解说词..."
    }
  ]
}
"""


def _parse_time_to_seconds(t_str: str) -> float:
    """Parses 'MM:SS' or 'HH:MM:SS' or seconds float into seconds float."""
    t = str(t_str).strip()
    try:
        if ":" in t:
            parts = [float(p) for p in t.split(":")]
            if len(parts) == 2:
                return parts[0] * 60.0 + parts[1]
            elif len(parts) == 3:
                return parts[0] * 3600.0 + parts[1] * 60.0 + parts[2]
        return float(t)
    except Exception:
        return 0.0


def _call_gemini_vision(
    video_path: str,
    model_name: str,
    api_key: str,
    api_base: str = "",
) -> str:
    """Calls Gemini API with the video file."""
    import google.generativeai as genai

    if not api_key:
        raise ValueError("Gemini API Key is missing")

    client_options = {}
    if api_base and api_base.strip():
        client_options["api_endpoint"] = api_base.strip()

    genai.configure(api_key=api_key, client_options=client_options if client_options else None)

    logger.info("Uploading video to Gemini File API: %s ...", video_path)
    video_file = genai.upload_file(path=video_path)

    # Wait for processing
    while video_file.state.name == "PROCESSING":
        logger.info("Gemini is processing video file...")
        time.sleep(3)
        video_file = genai.get_file(video_file.name)

    if video_file.state.name == "FAILED":
        raise RuntimeError(f"Gemini video processing failed: {video_file.error}")

    logger.info("Video processed successfully. Querying model: %s ...", model_name)
    model = genai.GenerativeModel(
        model_name=model_name,
        system_instruction=TUTORIAL_SYSTEM_PROMPT,
        generation_config={"response_mime_type": "application/json"}
    )
    response = model.generate_content([video_file, "请完整观看这段录屏，严格按 JSON 规范给出分段、解说词、标题与文案。"])
    return response.text


def analyze_video_with_fallbacks(
    video_path: str,
    project_name: str,
    config: Dict[str, Any],
    output_dir: Path,
) -> Dict[str, Any]:
    """Analyzes tutorial screen recording with primary vision model and fallback chain."""
    vision_cfg = config.get("vision", {})
    primary_model = vision_cfg.get("model", "gemini-flash-lite-latest")
    primary_key = vision_cfg.get("api_key", "").strip()
    primary_base = vision_cfg.get("api_base", "").strip()

    fallback_models = vision_cfg.get("fallback_models", [])

    # Assemble candidate chain
    candidates = [{"model": primary_model, "api_key": primary_key, "api_base": primary_base}]
    for fb in fallback_models:
        if isinstance(fb, dict) and fb.get("model"):
            candidates.append({
                "model": fb.get("model"),
                "api_key": fb.get("api_key") or primary_key,
                "api_base": fb.get("api_base") or primary_base,
            })

    last_error: Optional[Exception] = None
    response_text: str = ""

    for idx, cand in enumerate(candidates):
        m_name = cand["model"]
        m_key = cand["api_key"]
        m_base = cand["api_base"]
        try:
            logger.info("Vision attempt [%d/%d] using model: %s", idx + 1, len(candidates), m_name)
            response_text = _call_gemini_vision(video_path, m_name, m_key, m_base)
            if response_text:
                logger.info("Vision analysis succeeded with model: %s", m_name)
                break
        except Exception as exc:
            logger.warning("Vision model %s failed: %s", m_name, exc)
            last_error = exc

    if not response_text:
        raise RuntimeError(f"All vision models failed. Last error: {last_error}")

    # Parse JSON result
    try:
        clean_json = response_text.strip()
        if clean_json.startswith("```json"):
            clean_json = clean_json[7:]
        if clean_json.endswith("```"):
            clean_json = clean_json[:-3]
        parsed = json.loads(clean_json.strip())
    except Exception as exc:
        logger.error("Failed to parse vision model JSON response: %s", exc)
        raise RuntimeError(f"Vision response JSON decode error: {exc}\nRaw: {response_text[:300]}")

    # Write formatted script.txt to output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    script_path = output_dir / "script.txt"

    segments = parsed.get("segments", [])
    script_lines = []
    normalized_segments = []

    for idx, seg in enumerate(segments):
        start_sec = _parse_time_to_seconds(seg.get("start", 0))
        end_sec = _parse_time_to_seconds(seg.get("end", 0))
        title = seg.get("title", f"步骤{idx+1}")
        mode = seg.get("mode", "freeze")
        text = seg.get("text", "").strip()

        start_fmt = f"{int(start_sec//60)}:{int(start_sec%60):02d}"
        end_fmt = f"{int(end_sec//60)}:{int(end_sec%60):02d}"

        script_lines.append(f'[{start_fmt} - {end_fmt}, mode={mode}, title="{title}"]')
        script_lines.append(text)
        script_lines.append("")

        normalized_segments.append({
            "index": idx,
            "start": start_sec,
            "end": end_sec,
            "title": title,
            "mode": mode,
            "text": text,
        })

    with open(script_path, "w", encoding="utf-8") as f:
        f.write("\n".join(script_lines))

    result_manifest = {
        "status": "success",
        "project_name": project_name,
        "title": parsed.get("title", project_name),
        "description": parsed.get("description", ""),
        "tags": parsed.get("tags", []),
        "cover_prompt": parsed.get("cover_prompt", ""),
        "script_path": str(script_path.resolve()),
        "segments": normalized_segments,
    }

    # Save manifest.json
    manifest_path = output_dir / "manifest.json"
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(result_manifest, f, ensure_ascii=False, indent=2)

    return result_manifest
