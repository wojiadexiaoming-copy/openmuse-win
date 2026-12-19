"""Video Pipeline Configuration Management for AlterEgo.

Handles video editing settings, AI director multimodal vision models,
TTS audio synthesis, fallback chains, and Vault hardware-encrypted key resolution.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

# Default configuration adhering strictly to museAI consequence-based video rules
DEFAULT_CONFIG: Dict[str, Any] = {
    "vision": {
        "provider": "gemini",
        "api_base": "",
        "api_key": "",
        "model": "gemini-flash-lite-latest",
        "fallback_models": [
            {
                "model": "gemini-1.5-flash",
                "api_base": "",
                "api_key": "",
            }
        ],
    },
    "tts": {
        "provider": "edge-tts",  # "edge-tts" | "fishaudio"
        "voice": "zh-CN-YunxiNeural",
        "rate": "+0%",
        "pitch": "+0Hz",
        "fishaudio_api_key": "",
        "fishaudio_ref_audio": "",
        "fallback_to_edge_tts": True,
    },
    "rules": {
        "alignment": "freeze",  # 铁律二：末尾定格补偿，绝不拉伸/变速实操画面
        "smart_trim": True,     # 开启智能静止废片裁剪
        "smart_trim_threshold": 0.8,
        "smart_trim_duration": 1.5,
        "progress_bar": True,   # 4K 章节绿幕进度条
        "progress_bar_type": "chapter",
        "progress_bar_position": "top",
        "post_audio": True,     # 播出级后处理：-14 LUFS 响度归一化 + 语音让路
        "target_lufs": -14.0,
        "aspect_ratio": "16:9", # 默认 16:9 横屏，支持 9:16 竖屏快剪
        "layout_style": "fit_blur",
    },
    "storage": {
        "output_root": "recordings/finished",
        "drafts_root": "recordings/jianying_drafts",
    },
}


def get_data_dir() -> Path:
    """Returns the data directory of AlterEgo."""
    env_data = os.environ.get("ALTEREGO_DATA")
    if env_data:
        return Path(env_data).resolve()
    # Fallback to repo root / data
    repo_root = Path(__file__).resolve().parent.parent
    return (repo_root / "data").resolve()


def load_pipeline_config() -> Dict[str, Any]:
    """Loads video pipeline configuration merged from:
    1. DEFAULT_CONFIG
    2. settings.json under data directory (video_pipeline key)
    3. Vault hardware-encrypted keys (Crypt32 / DPAPI)
    """
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))  # deep copy
    data_dir = get_data_dir()
    settings_file = data_dir / "settings.json"

    if settings_file.is_file():
        try:
            with open(settings_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict) and "video_pipeline" in data:
                    user_cfg = data["video_pipeline"]
                    _deep_merge(cfg, user_cfg)
        except Exception:
            pass

    # Resolve keys securely from Vault
    try:
        from vault.manager import Vault
        vault = Vault(data_dir / "vault.db")
        # 1. Vision Gemini API Key
        gemini_key = vault.get("video_pipeline_gemini_key")
        if gemini_key:
            cfg["vision"]["api_key"] = gemini_key
        elif not cfg["vision"].get("api_key"):
            cfg["vision"]["api_key"] = os.environ.get("GEMINI_API_KEY", "")

        # 2. Fish Audio API Key
        fish_key = vault.get("video_pipeline_fishaudio_key")
        if fish_key:
            cfg["tts"]["fishaudio_api_key"] = fish_key
        elif not cfg["tts"].get("fishaudio_api_key"):
            cfg["tts"]["fishaudio_api_key"] = os.environ.get("FISHAUDIO_API_KEY", "")
    except Exception:
        pass

    return cfg


def save_pipeline_config(new_cfg: Dict[str, Any]) -> bool:
    """Saves updated video pipeline config to settings.json and Vault."""
    data_dir = get_data_dir()
    data_dir.mkdir(parents=True, exist_ok=True)
    settings_file = data_dir / "settings.json"

    # Separate sensitive keys into Vault
    gemini_key = (new_cfg.get("vision", {}).get("api_key") or "").strip()
    fish_key = (new_cfg.get("tts", {}).get("fishaudio_api_key") or "").strip()

    try:
        from vault.manager import Vault
        vault = Vault(data_dir / "vault.db")
        if gemini_key:
            vault.set("video_pipeline_gemini_key", gemini_key)
        if fish_key:
            vault.set("video_pipeline_fishaudio_key", fish_key)
    except Exception:
        pass

    # Sanitize config before saving to settings.json (do not store plaintext keys if saved in Vault)
    save_copy = json.loads(json.dumps(new_cfg))
    if "vision" in save_copy and save_copy["vision"].get("api_key"):
        save_copy["vision"]["api_key"] = ""
    if "tts" in save_copy and save_copy["tts"].get("fishaudio_api_key"):
        save_copy["tts"]["fishaudio_api_key"] = ""

    existing: Dict[str, Any] = {}
    if settings_file.is_file():
        try:
            with open(settings_file, "r", encoding="utf-8") as f:
                existing = json.load(f)
        except Exception:
            existing = {}

    existing["video_pipeline"] = save_copy
    with open(settings_file, "w", encoding="utf-8") as f:
        json.dump(existing, f, ensure_ascii=False, indent=2)
    return True


def _deep_merge(target: dict, source: dict):
    for k, v in source.items():
        if isinstance(v, dict) and k in target and isinstance(target[k], dict):
            _deep_merge(target[k], v)
        else:
            target[k] = v
