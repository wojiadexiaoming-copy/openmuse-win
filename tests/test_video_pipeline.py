"""Unit tests for AlterEgo Video Pipeline subsystem and settings endpoints."""
from __future__ import annotations

import json
import pytest
from pathlib import Path

from video_pipeline.config import load_pipeline_config, save_pipeline_config, DEFAULT_CONFIG
from video_pipeline.cutter.time_aligner import compute_segment_alignments
from video_pipeline.pipeline import VideoPipeline


def test_video_pipeline_default_config():
    cfg = load_pipeline_config()
    assert "vision" in cfg
    assert "tts" in cfg
    assert "rules" in cfg
    assert cfg["rules"]["alignment"] == "freeze"  # Rule 2 compliance
    assert cfg["rules"]["smart_trim"] is True
    assert cfg["rules"]["target_lufs"] == -14.0
    assert cfg["tts"]["provider"] in {"edge-tts", "fishaudio"}


def test_time_aligner_freeze_padding():
    segments = [
        {"start": 0.0, "end": 10.0, "text": "第1段台词", "mode": "avatar", "title": "步骤1"},
        {"start": 10.0, "end": 20.0, "text": "第2段台词很长很长", "mode": "freeze", "title": "步骤2"},
    ]
    # Audio durations: segment 1 is 8s (shorter), segment 2 is 14s (longer by 4s)
    audio_durations = [8.0, 14.0]

    alignments = compute_segment_alignments(segments, audio_durations)
    assert len(alignments) == 2

    # Segment 1: audio is 8s, physical video is 10s -> freeze padding should be 0.0
    assert alignments[0].freeze_padding_sec == 0.0
    assert alignments[0].mode == "avatar"

    # Segment 2: audio is 14s, physical video is 10s -> freeze padding must be 4.0s (Rule 2)
    assert alignments[1].freeze_padding_sec == 4.0
    assert alignments[1].mode == "freeze"


def test_pipeline_script_parser(tmp_path):
    script_content = """[0:00 - 0:12, mode=avatar, title="福利开场"]
各位小伙伴，今天给大家分享一个超棒的福利。

[0:12 - 0:25, mode=freeze, title="表单填写"]
点击进入控制台页面，找到输入框填写你的账号信息。

[0:25 - 0:38, mode=avatar, title="总结谢幕"]
领取成功之后就可以免费调用了，快去试试吧！
"""
    script_file = tmp_path / "script.txt"
    script_file.write_text(script_content, encoding="utf-8")

    pipeline = VideoPipeline()
    parsed = pipeline.parse_script_file(str(script_file))

    assert len(parsed) == 3
    assert parsed[0]["start"] == 0.0
    assert parsed[0]["end"] == 12.0
    assert parsed[0]["mode"] == "avatar"
    assert parsed[0]["title"] == "福利开场"
    assert "超棒的福利" in parsed[0]["text"]

    assert parsed[1]["start"] == 12.0
    assert parsed[1]["end"] == 25.0
    assert parsed[1]["mode"] == "freeze"
    assert parsed[1]["title"] == "表单填写"


def test_save_and_load_config_with_vault(tmp_path, monkeypatch):
    monkeypatch.setenv("ALTEREGO_DATA", str(tmp_path))

    test_cfg = {
        "vision": {
            "model": "gemini-2.0-flash",
            "api_base": "https://custom.worker.dev",
            "api_key": "AQ.TestKey12345678",
            "fallback_models": [
                {"model": "gemini-1.5-flash", "api_base": "", "api_key": ""},
                {"model": "qwen-vl-max", "api_base": "https://dashscope.aliyuncs.com", "api_key": ""}
            ]
        },
        "tts": {
            "provider": "fishaudio",
            "voice": "zh-CN-YunxiNeural",
            "fishaudio_api_key": "sk-fish-test-key",
            "fishaudio_ref_audio": "assets/sample.mp3",
            "fallback_to_edge_tts": True
        },
        "rules": {
            "smart_trim": True,
            "progress_bar": True,
            "post_audio": True
        }
    }

    ok = save_pipeline_config(test_cfg)
    assert ok is True

    loaded = load_pipeline_config()
    assert loaded["vision"]["model"] == "gemini-2.0-flash"
    assert loaded["vision"]["api_base"] == "https://custom.worker.dev"
    assert len(loaded["vision"]["fallback_models"]) == 2
    assert loaded["vision"]["fallback_models"][0]["model"] == "gemini-1.5-flash"
    assert loaded["tts"]["provider"] == "fishaudio"
    assert loaded["tts"]["fallback_to_edge_tts"] is True


def test_video_tools_registration_and_risk():
    from agent.risk import classify_tool_risk
    from tools.video_tools import VIDEO_TOOLS, video_analyze, video_compile, video_auto_produce

    assert len(VIDEO_TOOLS) == 3
    names = {t.name for t in VIDEO_TOOLS}
    assert names == {"video_analyze", "video_compile", "video_auto_produce"}

    # Ensure routine video operations are classified as L1 (no blocking popups)
    assert classify_tool_risk("video_analyze", {"video_path": "test.mp4", "project_name": "p1"}) == "L1"
    assert classify_tool_risk("video_compile", {"video_path": "test.mp4", "project_name": "p1"}) == "L1"
    assert classify_tool_risk("video_auto_produce", {"video_path": "test.mp4", "project_name": "p1"}) == "L1"

