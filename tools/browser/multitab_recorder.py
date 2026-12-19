"""多标签切换连续录屏与智能运镜追踪控制器（Spec §15.7 / §20）。

落地文档规范：
1. docs/多标签切换 + 跨 Tab 连续录屏.txt
2. docs/智能自动缩放与运镜.txt
3. docs/建议作为 §15.7 浏览器视觉遮罩与硬件输入锁联动方案.txt

功能：
1. MultiTabBrowserController:
   - Context 级别自动注入蓝紫流光遮罩与虚拟鼠标层；
   - 监听新标签页打开与切换事件，镜头与输入锁无缝续接；
   - 统一收敛接入 ScreenRecorder，进行物理全屏一镜到底连续录屏（不区分浏览器与桌面程序，单一 MP4 输出）。
2. SmartZoomDirector:
   - 记录 AI 操作的关键坐标与时间戳（点击、输入、切标签）；
   - 生成 actions_meta.json 运镜元数据，驱动平滑推拉运镜（Pan & Zoom）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any, Optional

from .input_guard import INJECT_OVERLAY_JS
from tools.recorder import ScreenRecorder, get_screen_recorder

logger = logging.getLogger("alterego.browser.multitab_recorder")


class SmartZoomDirector:
    """收集 AI 操作轨迹与视口焦点，生成智能运镜脚本（Smart Zoom & Motion Metadata）。"""

    def __init__(self, start_time: Optional[float] = None):
        self.start_time = start_time or time.time()
        self.events: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def record_action(
        self,
        action_type: str,
        x: int = 0,
        y: int = 0,
        target_desc: str = "",
        zoom_level: float = 1.6,
    ):
        """记录一次关键交互动作与位置。"""
        elapsed = max(0.0, time.time() - self.start_time)
        with self._lock:
            self.events.append({
                "timestamp": round(elapsed, 2),
                "type": action_type,
                "x": int(x),
                "y": int(y),
                "zoom_level": float(zoom_level),
                "description": target_desc[:80] if target_desc else action_type,
            })

    def save_meta(self, path: str | Path) -> str:
        """保存运镜元数据到本地 json 文件。"""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            data = list(self.events)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        return str(p)


class MultiTabBrowserController:
    """多标签页（Multi-Tab）自动追踪与物理全屏一镜到底连续录屏控制器。"""

    def __init__(
        self,
        context: Any,
        output_mp4: str = "",
        fps: int = 25,
        director: Optional[SmartZoomDirector] = None,
        recorder: Optional[ScreenRecorder] = None,
    ):
        self.context = context
        self.fps = fps
        self.output_mp4 = output_mp4 or self._default_video_path()
        self.director = director or SmartZoomDirector()

        rec_dir = Path(self.output_mp4).parent
        self.screen_recorder = recorder or get_screen_recorder(recordings_dir=rec_dir)

        self.active_page: Any = None
        self.mode = "AGENT_ACTIVE"
        self._recording = False
        self._current_cdp: Any = None
        self._lock = threading.Lock()

        # 核心 1：在 Context 级别注入初始化脚本
        # 无论打开多少个 target="_blank" 新标签页，新页面一出生即挂载流光遮罩与虚拟鼠标
        try:
            self.context.add_init_script(f"""
                window.addEventListener('DOMContentLoaded', () => {{
                    try {{
                        if (window.__alterego_mode && window.__alterego_mode !== 'IDLE') {{
                            ({INJECT_OVERLAY_JS})({{ mode: window.__alterego_mode, reason: '' }});
                        }} else {{
                            ({INJECT_OVERLAY_JS})({{ mode: 'AGENT_ACTIVE', reason: '' }});
                        }}
                    }} catch (e) {{}}
                }});
            """)
        except Exception as e:
            logger.debug("Failed to add context init script: %s", e)

        # 核心 2：监听新标签页打开事件
        try:
            self.context.on("page", self._on_new_tab_opened)
        except Exception as e:
            logger.debug("Failed to attach context page listener: %s", e)

    @staticmethod
    def _default_video_path() -> str:
        ts = int(time.time())
        target_dir = Path("recordings")
        target_dir.mkdir(parents=True, exist_ok=True)
        return str(target_dir / f"session_{ts}.mp4")

    def _on_new_tab_opened(self, new_page: Any):
        """当 AI 点击链接弹出新标签页时自动触发。"""
        try:
            logger.info("[multitab] 检测到新标签页打开，自动同步遮罩与运镜焦点")
            self.director.record_action("switch_tab", 0, 0, "弹出新标签页")
            new_page.wait_for_load_state("domcontentloaded", timeout=4000)
        except Exception:
            pass
        self.switch_to_tab(new_page)

    def start_recording(self, first_page: Any) -> bool:
        """启动统一的物理全屏录像引擎，并挂载首个标签页遮罩。"""
        Path(self.output_mp4).parent.mkdir(parents=True, exist_ok=True)
        base_name = Path(self.output_mp4).stem
        actual_path = self.screen_recorder.start(base_name)
        if actual_path:
            self.output_mp4 = actual_path
        self._recording = self.screen_recorder.is_recording
        self.switch_to_tab(first_page)
        logger.info(f"[multitab] 物理全屏连续录屏已启动: {self.output_mp4} (后端: {self.screen_recorder._backend})")
        return self._recording

    def switch_to_tab(self, target_page: Any):
        """将焦点与画面流切换至指定标签页。"""
        if not target_page:
            return
        with self._lock:
            self.active_page = target_page
            try:
                target_page.bring_to_front()
            except Exception:
                pass

            # 建立新 Tab 的 CDP 会话并同步遮罩与输入锁
            try:
                cdp = self.context.new_cdp_session(target_page)
                self._current_cdp = cdp
                cdp.send("Emulation.setIgnoreInputEvents", {"ignore": False})
            except Exception:
                cdp = None
                self._current_cdp = None

            try:
                target_page.evaluate(INJECT_OVERLAY_JS, {"mode": self.mode, "reason": ""})
            except Exception:
                pass

    def stop_recording(self) -> Optional[str]:
        """停止物理全屏录制，输出标准 MP4 视频与智能运镜元数据 actions_meta.json。"""
        with self._lock:
            self._recording = False
            if self._current_cdp:
                try:
                    self._current_cdp.send("Page.stopScreencast")
                except Exception:
                    pass
                self._current_cdp = None

            actual_path = self.screen_recorder.stop()
            if actual_path:
                self.output_mp4 = actual_path

        meta_path = Path(self.output_mp4).with_suffix(".meta.json")
        try:
            self.director.save_meta(meta_path)
        except Exception:
            pass

        logger.info(f"[multitab] 全屏录屏结束，产物落盘: {self.output_mp4} (元数据: {meta_path})")
        return self.output_mp4 if os.path.exists(self.output_mp4) else None
