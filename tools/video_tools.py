"""Video Pipeline Tools for AlterEgo Agent.

Enables AlterEgo to automatically transform raw desktop/browser screen recordings
into professional, broadcast-quality tutorial videos with:
1. Gemini Multimodal Vision analysis & draft script.txt generation (Rule 1/3)
2. Edge-TTS / Fish Audio voiceover synthesis with auto-fallback (Rule 4)
3. End-frame freeze padding keeping 1.0x video speed (Rule 2)
4. -14 LUFS loudness normalization and BGM sidechain ducking (Rule 5)
5. Structured Asset Manifest output (final.mp4, script.txt, title, tags, cover prompt)
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from agent.tools_registry import ToolDefinition
from video_pipeline.pipeline import VideoPipeline

logger = logging.getLogger("alterego.tools.video")


def _resolve_video_path(path_str: str) -> Path:
    p = Path(path_str)
    if not p.is_absolute():
        repo_root = Path(__file__).resolve().parent.parent
        # Try relative to repo root first
        candidate = (repo_root / p).resolve()
        if candidate.is_file():
            return candidate
        # Try recordings folder
        candidate2 = (repo_root / "recordings" / p).resolve()
        if candidate2.is_file():
            return candidate2
    return p.resolve()


def video_analyze(
    video_path: str,
    project_name: str,
) -> str:
    """使用多模态视觉模型深入分析录屏文件，生成分段旁白台词（script.txt）、爆款标题建议、标签与封面提示词。

    Args:
        video_path: 录屏视频源文件路径（如 recordings/session_xxx.mp4 或绝对路径）
        project_name: 剪辑项目英文/拼音唯一名称（如 tokenhub_tutorial）

    Returns:
        JSON 格式分析成果清单，包含生成的 script.txt 路径、候选标题与标签等元数据。
    """
    try:
        vp = VideoPipeline()
        resolved_video = _resolve_video_path(video_path)
        if not resolved_video.is_file():
            return json.dumps({
                "status": "error",
                "error": f"录屏视频源文件不存在: {video_path} (解析路径: {resolved_video})",
            }, ensure_ascii=False)

        manifest = vp.analyze(str(resolved_video), project_name=project_name)
        return json.dumps({
            "status": "success",
            "message": f"视频多模态视觉分析完成，已生成草稿脚本: {manifest.get('script_path')}",
            "manifest": manifest,
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.exception("video_analyze failed: %s", e)
        return json.dumps({
            "status": "error",
            "error": str(e),
        }, ensure_ascii=False)


def video_compile(
    video_path: str,
    project_name: str,
    script_path: Optional[str] = None,
    bgm_path: Optional[str] = None,
) -> str:
    """依据分段脚本（script.txt）将录屏合成发布就绪的高清成品视频。

    执行步骤：
    1. 自动调用 Edge-TTS 或 Fish Audio 配音引擎合成旁白语音
    2. 严格执行铁律2（视频物理 1.0x 恒速，音频多余时长用末帧画面定格补齐）
    3. OpenCV 静止画面智能剪裁与音画对齐
    4. -14 LUFS 广播级响度标准化与背景音乐侧链闪避
    5. 生成最终成品 MP4 与完整的物料元数据清单

    Args:
        video_path: 录屏视频源文件路径
        project_name: 项目名称
        script_path: 可选的定制或人工核对过的 script.txt 绝对路径（默认使用项目目录下的 script.txt）
        bgm_path: 可选的背景音乐音频路径

    Returns:
        JSON 格式的物料清单，包含 final_video_path、封面图提示词、标题、简介与标签。
    """
    try:
        vp = VideoPipeline()
        resolved_video = _resolve_video_path(video_path)
        if not resolved_video.is_file():
            return json.dumps({
                "status": "error",
                "error": f"录屏视频源文件不存在: {video_path}",
            }, ensure_ascii=False)

        manifest = vp.compile(
            video_path=str(resolved_video),
            project_name=project_name,
            script_path=script_path,
            bgm_path=bgm_path,
        )
        return json.dumps({
            "status": "success",
            "message": f"视频剪辑合成完毕！成品视频路径: {manifest.get('final_video_path')}",
            "manifest": manifest,
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.exception("video_compile failed: %s", e)
        return json.dumps({
            "status": "error",
            "error": str(e),
        }, ensure_ascii=False)


def video_auto_produce(
    video_path: str,
    project_name: str,
    bgm_path: Optional[str] = None,
) -> str:
    """全自动一键流水线：录屏传入 -> 多模态拆解草稿 -> 配音与定格对齐合成 -> 广播级标准化 -> 输出物料清单。

    Args:
        video_path: 录屏视频文件路径
        project_name: 项目名称
        bgm_path: 可选的背景音乐文件路径

    Returns:
        完整物料清单 JSON（包含最终视频路径、标题、正文描述、标签、封面提示词）。
    """
    try:
        vp = VideoPipeline()
        resolved_video = _resolve_video_path(video_path)
        if not resolved_video.is_file():
            return json.dumps({
                "status": "error",
                "error": f"录屏视频源文件不存在: {video_path}",
            }, ensure_ascii=False)

        # 1. Analyze
        logger.info("[AutoProduce] Running step 1: analyze...")
        analyze_manifest = vp.analyze(str(resolved_video), project_name=project_name)

        # 2. Compile
        logger.info("[AutoProduce] Running step 2: compile...")
        compile_manifest = vp.compile(
            video_path=str(resolved_video),
            project_name=project_name,
            script_path=analyze_manifest.get("script_path"),
            bgm_path=bgm_path,
        )

        return json.dumps({
            "status": "success",
            "message": "一键流水线生产完成，物料全部就绪！",
            "manifest": compile_manifest,
        }, ensure_ascii=False, indent=2)
    except Exception as e:
        logger.exception("video_auto_produce failed: %s", e)
        return json.dumps({
            "status": "error",
            "error": str(e),
        }, ensure_ascii=False)


VIDEO_ANALYZE_TOOL = ToolDefinition(
    name="video_analyze",
    description="使用多模态视觉模型分析录屏视频，拆解步骤并自动生成旁白脚本(script.txt)、建议标题、标签和封面提示词。",
    parameters={
        "type": "object",
        "properties": {
            "video_path": {"type": "string", "description": "录屏视频文件路径（支持相对路径如 recordings/xxx.mp4 或绝对路径）"},
            "project_name": {"type": "string", "description": "剪辑项目唯一英文/拼音标识（如 tokenhub_tutorial）"},
        },
        "required": ["video_path", "project_name"],
    },
    func=video_analyze,
    parallel_safe=False,
    is_readonly=False,
    cacheable=False,
)

VIDEO_COMPILE_TOOL = ToolDefinition(
    name="video_compile",
    description="基于旁白脚本(script.txt)将录屏合成为成品MP4：自动语音合成、铁律2定格补帧(1.0x恒速)、-14 LUFS响度标准化与物料清单生成。",
    parameters={
        "type": "object",
        "properties": {
            "video_path": {"type": "string", "description": "录屏视频文件路径"},
            "project_name": {"type": "string", "description": "剪辑项目唯一英文/拼音标识"},
            "script_path": {"type": "string", "description": "可选的自定义 script.txt 路径（默认使用项目目录下的 script.txt）"},
            "bgm_path": {"type": "string", "description": "可选的背景音乐文件路径"},
        },
        "required": ["video_path", "project_name"],
    },
    func=video_compile,
    parallel_safe=False,
    is_readonly=False,
    cacheable=False,
)

VIDEO_AUTO_PRODUCE_TOOL = ToolDefinition(
    name="video_auto_produce",
    description="一键端到端智能剪辑流水线：录屏源视频直接全自动分析、配音、定格对齐、响度标准化并输出可发布的完整物料清单。",
    parameters={
        "type": "object",
        "properties": {
            "video_path": {"type": "string", "description": "录屏源文件路径"},
            "project_name": {"type": "string", "description": "剪辑项目唯一英文/拼音标识"},
            "bgm_path": {"type": "string", "description": "可选的背景音乐文件路径"},
        },
        "required": ["video_path", "project_name"],
    },
    func=video_auto_produce,
    parallel_safe=False,
    is_readonly=False,
    cacheable=False,
)

VIDEO_TOOLS = [VIDEO_ANALYZE_TOOL, VIDEO_COMPILE_TOOL, VIDEO_AUTO_PRODUCE_TOOL]
