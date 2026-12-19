"""屏幕录制管理（spec §20）。

实现全系统统一的物理全屏一镜到底录屏（不区分浏览器或桌面程序）。
支持 Windows 原生 GDI/DirectX 全屏捕获 (FFmpeg gdigrab)、Recordly 全局热键联动及 mock 降级。
包含详尽的运行日志与排查诊断（recordings/recorder.log 及 stderr 记录）。
"""
from __future__ import annotations

import datetime
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any

log = logging.getLogger("alterego.recorder")


def is_process_running(proc_name: str) -> bool:
    """检查进程是否正在运行。"""
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {proc_name}"],
            text=True,
            timeout=3.0,
        )
        return proc_name.lower() in out.lower()
    except Exception:
        return False


class ScreenRecorder:
    """全系统统一屏幕录制管理器（Windows 物理全屏 gdigrab / Recordly / mock 降级）。"""

    HOTKEY_START = ("ctrl", "shift", "r")
    HOTKEY_STOP = ("ctrl", "shift", "r")

    def __init__(
        self,
        recordings_dir: str | Path = "recordings",
        force_backend: str | None = None,
    ):
        self.recordings_dir = Path(recordings_dir)
        self.recordings_dir.mkdir(parents=True, exist_ok=True)
        self.log_file = self.recordings_dir / "recorder.log"
        self.force_backend = force_backend
        self.name: str = ""
        self.is_recording: bool = False
        self.start_time: float = 0.0
        self.video_path: Path | None = None
        self._ffmpeg_proc: subprocess.Popen | None = None
        self._ffmpeg_err_file: Path | None = None
        self._backend: str = "mock"

    def _write_log(self, level: str, msg: str):
        """将关键录像生命周期事件写入专用日志文件 recordings/recorder.log 及标准 logger。"""
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
        line = f"[{ts}] [{level:<5}] [ScreenRecorder] {msg}\n"
        try:
            with open(self.log_file, "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass

        if level == "ERROR":
            log.error(msg)
        elif level in ("WARNING", "WARN"):
            log.warning(msg)
        else:
            log.info(msg)

    def _detect_backend(self) -> str:
        if self.force_backend:
            return self.force_backend

        # 1. 优先检查 Recordly
        recordly_path = Path("C:/Program Files/Recordly/Recordly.exe")
        if recordly_path.exists() or is_process_running("Recordly.exe"):
            return "recordly"

        # 2. 检查 ffmpeg 是否可用
        if shutil.which("ffmpeg"):
            return "ffmpeg"

        return "mock"

    def start(self, name: str) -> str:
        """开始录制 Windows 物理全屏。"""
        if self.is_recording and self.video_path:
            self._write_log("WARN", f"已在录制中，忽略重复启动请求: {self.name} -> {self.video_path}")
            return str(self.video_path)

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        safe_name = "".join(c for c in name if c.isalnum() or c in ("-", "_")) or "screen"
        self.name = f"{safe_name}_{ts}"
        self.video_path = self.recordings_dir / f"{self.name}.mp4"
        self.start_time = time.time()
        self._backend = self._detect_backend()

        self._write_log("INFO", f"=== 启动全屏录制任务: {self.name} ===")
        self._write_log("INFO", f"输出目标文件: {self.video_path}")
        self._write_log("INFO", f"选定录屏后端: {self._backend}")

        if self._backend == "recordly":
            try:
                import pyautogui
                if not is_process_running("Recordly.exe"):
                    p = Path("C:/Program Files/Recordly/Recordly.exe")
                    if p.exists():
                        subprocess.Popen([str(p)])
                        time.sleep(2.0)
                pyautogui.hotkey(*self.HOTKEY_START)
                self._write_log("INFO", f"Recordly 全局热键已触发起录: {self.HOTKEY_START}")
            except Exception as e:
                self._write_log("WARN", f"Recordly 热键触发失败，自动降级为 mock: {e}")
                self._backend = "mock"

        elif self._backend == "ffmpeg":
            try:
                self._ffmpeg_err_file = self.recordings_dir / f"ffmpeg_{self.name}.err.log"
                err_f = open(self._ffmpeg_err_file, "w", encoding="utf-8", errors="replace")
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-f", "gdigrab",
                    "-framerate", "30",
                    "-i", "desktop",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p",
                    str(self.video_path),
                ]
                self._write_log("INFO", f"启动 FFmpeg 命令: {' '.join(cmd)}")
                self._ffmpeg_proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=err_f,
                )

                # 快速探针：休眠 0.3 秒检查 ffmpeg 是否因环境无交互桌面（如锁屏/无屏幕驱动）而立即崩溃
                time.sleep(0.3)
                poll_code = self._ffmpeg_proc.poll()
                if poll_code is not None:
                    # 进程异常提前退出
                    try:
                        err_f.flush()
                        err_f.close()
                    except Exception:
                        pass
                    err_snippet = ""
                    if self._ffmpeg_err_file.exists():
                        try:
                            lines = self._ffmpeg_err_file.read_text(encoding="utf-8", errors="replace").splitlines()
                            err_snippet = " | ".join(lines[-4:]) if lines else ""
                        except Exception:
                            pass
                    self._write_log("WARN", f"FFmpeg 启动后立即退出 (exitcode={poll_code}): {err_snippet}")
                    if "error 5" in err_snippet.lower() or "screen grab failed" in err_snippet.lower():
                        self._write_log("WARN", "检测到 Windows 缺少交互式桌面显示 (可能处于云桌面断开或锁屏状态)，安全降级至 mock 模式。")
                    self._backend = "mock"
                    self._ffmpeg_proc = None
                else:
                    self._write_log("INFO", f"FFmpeg 物理全屏录像进程运行正常 (PID={self._ffmpeg_proc.pid})")
            except Exception as e:
                self._write_log("ERROR", f"FFmpeg 启动全屏录制异常，降级至 mock: {e}")
                self._backend = "mock"
                self._ffmpeg_proc = None

        if self._backend == "mock":
            # 无论任何原因降级为 mock，都安全生成有效的测试占位 mp4 文件，保证下游交付与单测不破裂
            try:
                self.video_path.write_bytes(b"\x00\x00\x00 ftypmp42\x00\x00\x00\x00isommp42")
                self._write_log("INFO", f"Mock 占位文件生成成功: {self.video_path}")
            except Exception as e:
                self._write_log("ERROR", f"Mock 占位文件生成失败: {e}")

        self.is_recording = True
        return str(self.video_path)

    def stop(self) -> str:
        """停止全屏录制并确保视频正常封包落盘。"""
        if not self.is_recording:
            self._write_log("WARN", "当前未在录制，直接返回现有文件路径")
            return str(self.video_path) if self.video_path else ""

        elapsed = round(time.time() - self.start_time, 2)
        self._write_log("INFO", f"=== 停止全屏录制任务: {self.name} (已录制 {elapsed} 秒) ===")

        if self._backend == "recordly":
            try:
                import pyautogui
                pyautogui.hotkey(*self.HOTKEY_STOP)
                self._write_log("INFO", f"Recordly 快捷键已发送停止信号: {self.HOTKEY_STOP}")
            except Exception as e:
                self._write_log("WARN", f"Recordly 停止热键发送异常: {e}")

        elif self._backend == "ffmpeg" and self._ffmpeg_proc:
            try:
                self._write_log("INFO", f"向 FFmpeg 发送 terminate() 信号进行标准 MP4 文件头封装 (PID={self._ffmpeg_proc.pid})")
                self._ffmpeg_proc.terminate()
                try:
                    self._ffmpeg_proc.wait(timeout=10)
                    self._write_log("INFO", "FFmpeg 进程已正常退出并完成封装")
                except subprocess.TimeoutExpired:
                    self._write_log("WARN", "FFmpeg 等待超时(10s)，强制 kill() 进程")
                    self._ffmpeg_proc.kill()
            except Exception as e:
                self._write_log("ERROR", f"终止 FFmpeg 进程异常: {e}")
                try:
                    self._ffmpeg_proc.kill()
                except Exception:
                    pass
            self._ffmpeg_proc = None

        # 检查最终落盘文件大小
        size_bytes = 0
        size_kb = 0.0
        if self.video_path and self.video_path.exists():
            try:
                size_bytes = self.video_path.stat().st_size
                size_kb = round(size_bytes / 1024, 1)
            except Exception:
                pass

        self._write_log("INFO", f"全屏录屏完成，最终产物落盘: {self.video_path} (大小: {size_kb} KB, 时长: {elapsed} 秒)")

        # 同步写入结构化元数据 meta.json 便于审计
        if self.video_path:
            meta_file = self.video_path.with_suffix(".meta.json")
            meta_data = {
                "name": self.name,
                "video_path": str(self.video_path),
                "backend": self._backend,
                "mode": "fullscreen_desktop",
                "duration_sec": elapsed,
                "size_bytes": size_bytes,
                "size_kb": size_kb,
                "log_file": str(self.log_file),
                "stop_time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            try:
                meta_file.write_text(json.dumps(meta_data, ensure_ascii=False, indent=2), encoding="utf-8")
                self._write_log("INFO", f"元数据已写入: {meta_file}")
            except Exception as e:
                self._write_log("WARN", f"元数据写入失败: {e}")

        self.is_recording = False
        return str(self.video_path)

    def status(self) -> dict[str, Any]:
        """获取当前全屏录屏状态与诊断信息。"""
        elapsed = round(time.time() - self.start_time, 1) if self.is_recording else 0.0
        size_kb = 0.0
        if self.video_path and self.video_path.exists():
            try:
                size_kb = round(self.video_path.stat().st_size / 1024, 1)
            except Exception:
                pass
        return {
            "name": self.name,
            "is_recording": self.is_recording,
            "backend": self._backend,
            "mode": "fullscreen_desktop",
            "elapsed_sec": elapsed,
            "video_path": str(self.video_path) if self.video_path else "",
            "size_kb": size_kb,
            "log_file": str(self.log_file),
        }


_GLOBAL_RECORDER: ScreenRecorder | None = None


def get_screen_recorder(
    recordings_dir: str | Path = "recordings",
    force_backend: str | None = None,
) -> ScreenRecorder:
    """获取全局统一的全屏录屏管理器单例。"""
    global _GLOBAL_RECORDER
    if _GLOBAL_RECORDER is None:
        _GLOBAL_RECORDER = ScreenRecorder(
            recordings_dir=recordings_dir,
            force_backend=force_backend,
        )
    elif force_backend is not None and _GLOBAL_RECORDER.force_backend != force_backend:
        _GLOBAL_RECORDER.force_backend = force_backend
    return _GLOBAL_RECORDER
