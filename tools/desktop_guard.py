"""桌面视觉控制层与人机接管输入防线（Desktop Visual Control Layer & Human Takeover Overlay）。

对标 Edge / Copilot Actions 与浏览器 input_guard.py 的系统级实现：
1. 视觉层（全屏流光四周边框 + 置顶控制胶囊横幅）：
   - AGENT_ACTIVE（AI 运行态）：屏幕四周顺时针蓝紫霓虹流光（#0066FF ↔ #38BDF8 ↔ #7C3AED）循环律动，
     顶部置顶悬浮交互横幅：[AlterEgo 正在控制电脑 · 鼠标甩至角落可紧急停止] + [👉 申请人工接管] + [✕ 停止]；
   - HUMAN_TAKEOVER（人工接管态）：屏幕四周瞬切暖琥珀橙流光（#F59E0B ↔ #D97706），
     顶部横幅切换为：[您已接管电脑 · 可直接操作鼠标键盘] + [✓ 完成接管，继续任务] + [✕ 停止任务]；
   - REQUEST_CONTROL（请求控制电脑态）：顶部横幅提示：[AlterEgo 请求控制电脑以执行操作] + [允许本次控制] + [拒绝]；
   - IDLE（空闲态）：自动化动作结束或静默延时后，流光与横幅平滑隐去。
2. 物理层与交互层（Win32 穿透与无阻点击）：
   - 4 条流光边框窗体设置 WS_EX_TRANSPARENT | WS_EX_LAYERED，彻底避免拦截屏幕边缘（如窗口关闭按钮、任务栏）的物理点击；
   - 顶部胶囊横幅支持独立点击、悬浮反馈与按键回调；
   - 与 check_focus_contention() 深度联动：物理用户一旦动鼠标，瞬切接管态并提供一键恢复通道。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import logging
import os
import queue
import sys
import threading
import time
from typing import Callable, Literal

logger = logging.getLogger("alterego.desktop.guard")

ControlMode = Literal["IDLE", "REQUEST_CONTROL", "AGENT_ACTIVE", "HUMAN_TAKEOVER"]

# 流光调色板
PALETTE_AGENT = [
    "#0066FF", "#1D4ED8", "#2563EB", "#38BDF8", "#06B6D4",
    "#6366F1", "#8B5CF6", "#7C3AED", "#4F46E5", "#0284C7"
]
PALETTE_HUMAN = [
    "#F59E0B", "#D97706", "#B45309", "#FBBF24", "#F59E0B",
    "#EA580C", "#FB923C", "#D97706"
]

GWL_EXSTYLE = -20
WS_EX_TRANSPARENT = 0x00000020
WS_EX_LAYERED = 0x00080000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008

THICKNESS = 6  # 流光边框厚度 (像素)


def _init_dpi():
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass


def _make_click_through(hwnd: int):
    """设置窗口穿透（鼠标点击直接穿透到下层窗口），仅用于边框。"""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            style | WS_EX_TRANSPARENT | WS_EX_LAYERED | WS_EX_TOOLWINDOW | WS_EX_TOPMOST,
        )
    except Exception as e:
        logger.debug("make_click_through error: %s", e)


def _make_topmost_toolwindow(hwnd: int):
    """设置置顶但不出现在任务栏与 Alt+Tab。"""
    if sys.platform != "win32" or not hwnd:
        return
    try:
        style = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd,
            GWL_EXSTYLE,
            (style | WS_EX_TOOLWINDOW | WS_EX_TOPMOST | WS_EX_LAYERED) & ~WS_EX_TRANSPARENT,
        )
    except Exception as e:
        logger.debug("make_topmost_toolwindow error: %s", e)


class DesktopGuardUI:
    """Tkinter 全屏流光边框与顶部悬浮交互胶囊管理器（运行在专属 GUI 守护线程）。"""

    def __init__(self, guard: DesktopGuard):
        self.guard = guard
        self.root = None
        self.edges: dict[str, Any] = {}
        self.canvases: dict[str, Any] = {}
        self.banner = None
        self.banner_canvas = None
        self.screen_w = 1920
        self.screen_h = 1080
        self.offset = 0
        self.pulse_phase = 0
        self.is_running = False
        self._buttons = {}

    def start(self):
        import tkinter as tk

        _init_dpi()
        self.root = tk.Tk()
        self.root.withdraw()

        if sys.platform == "win32":
            try:
                sw = ctypes.windll.user32.GetSystemMetrics(0)
                sh = ctypes.windll.user32.GetSystemMetrics(1)
                if sw > 0 and sh > 0:
                    self.screen_w = sw
                    self.screen_h = sh
            except Exception:
                pass

        self._create_edge_windows()
        self._create_banner_window()

        self.is_running = True
        self.root.after(35, self._tick_animation)
        self.root.after(50, self._process_events)
        self.root.mainloop()

    def _create_edge_windows(self):
        import tkinter as tk

        w = self.screen_w
        h = self.screen_h
        t = THICKNESS

        configs = {
            "top": (0, 0, w, t),
            "right": (w - t, 0, t, h),
            "bottom": (0, h - t, w, t),
            "left": (0, 0, t, h),
        }

        for name, (x, y, width, height) in configs.items():
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.geometry(f"{width}x{height}+{x}+{y}")
            win.attributes("-topmost", True)
            win.withdraw()

            canvas = tk.Canvas(
                win, width=width, height=height, bg="#000000", highlightthickness=0
            )
            canvas.pack(fill="both", expand=True)

            self.edges[name] = win
            self.canvases[name] = canvas

            win.update_idletasks()
            try:
                raw_frame = win.wm_frame()
                hwnd = int(raw_frame, 16) if isinstance(raw_frame, str) else int(raw_frame)
                _make_click_through(hwnd)
            except Exception:
                pass

    def _create_banner_window(self):
        import tkinter as tk

        bw = 550
        bh = 46
        bx = max(0, (self.screen_w - bw) // 2)
        by = 12

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.geometry(f"{bw}x{bh}+{bx}+{by}")
        win.attributes("-topmost", True)
        if sys.platform == "win32":
            win.attributes("-transparentcolor", "#010203")
        win.withdraw()

        canvas = tk.Canvas(
            win, width=bw, height=bh, bg="#010203", highlightthickness=0
        )
        canvas.pack(fill="both", expand=True)

        self.banner = win
        self.banner_canvas = canvas

        win.update_idletasks()
        try:
            raw_frame = win.wm_frame()
            hwnd = int(raw_frame, 16) if isinstance(raw_frame, str) else int(raw_frame)
            _make_topmost_toolwindow(hwnd)
        except Exception:
            pass

    def _draw_rounded_rect(self, canvas, x1, y1, x2, y2, r=12, **kwargs):
        points = [
            x1 + r, y1,
            x2 - r, y1,
            x2, y1,
            x2, y1 + r,
            x2, y2 - r,
            x2, y2,
            x2 - r, y2,
            x1 + r, y2,
            x1, y2,
            x1, y2 - r,
            x1, y1 + r,
            x1, y1,
        ]
        return canvas.create_polygon(points, smooth=True, **kwargs)

    def _tick_animation(self):
        if not self.is_running:
            return

        mode = self.guard.mode
        if mode != "IDLE":
            palette = PALETTE_HUMAN if mode == "HUMAN_TAKEOVER" else PALETTE_AGENT
            self._update_flowing_edges(palette)
            self._update_banner(mode)

        self.offset = (self.offset + 1) % 1000
        self.pulse_phase = (self.pulse_phase + 1) % 40
        self.root.after(35, self._tick_animation)

    def _update_flowing_edges(self, palette: list[str]):
        w = self.screen_w
        h = self.screen_h
        t = THICKNESS
        n_pal = len(palette)

        # 1. 顶部：从左向右
        cv_top = self.canvases["top"]
        cv_top.delete("all")
        seg_w = 40
        n_top = max(10, w // seg_w)
        for i in range(n_top):
            x1 = i * (w / n_top)
            x2 = (i + 1) * (w / n_top)
            col = palette[(i + self.offset) % n_pal]
            cv_top.create_rectangle(x1, 0, x2, t, fill=col, outline="")

        # 2. 右侧：从上向下
        cv_right = self.canvases["right"]
        cv_right.delete("all")
        seg_h = 40
        n_right = max(10, h // seg_h)
        for i in range(n_right):
            y1 = i * (h / n_right)
            y2 = (i + 1) * (h / n_right)
            col = palette[(n_top + i + self.offset) % n_pal]
            cv_right.create_rectangle(0, y1, t, y2, fill=col, outline="")

        # 3. 底部：从右向左
        cv_bottom = self.canvases["bottom"]
        cv_bottom.delete("all")
        n_bottom = n_top
        for i in range(n_bottom):
            x2 = w - i * (w / n_bottom)
            x1 = w - (i + 1) * (w / n_bottom)
            col = palette[(n_top + n_right + i + self.offset) % n_pal]
            cv_bottom.create_rectangle(x1, 0, x2, t, fill=col, outline="")

        # 4. 左侧：从下向上
        cv_left = self.canvases["left"]
        cv_left.delete("all")
        n_left = n_right
        for i in range(n_left):
            y2 = h - i * (h / n_left)
            y1 = h - (i + 1) * (h / n_left)
            col = palette[(n_top + n_right + n_bottom + i + self.offset) % n_pal]
            cv_left.create_rectangle(0, y1, t, y2, fill=col, outline="")

    def _update_banner(self, mode: ControlMode):
        cv = self.banner_canvas
        cv.delete("all")
        self._buttons.clear()

        bw = 550
        bh = 46

        # 外框胶囊背景
        self._draw_rounded_rect(
            cv, 2, 2, bw - 2, bh - 2, r=22, fill="#18181B", outline="#3F3F46", width=1.5
        )

        # 呼吸状态灯
        dot_color = "#F59E0B" if mode == "HUMAN_TAKEOVER" else "#38BDF8"
        dot_r = 4.0 + 1.2 * abs(20 - self.pulse_phase) / 20.0
        cv.create_oval(
            22 - dot_r, 23 - dot_r, 22 + dot_r, 23 + dot_r, fill=dot_color, outline=""
        )

        # 文本与按钮按状态排版
        if mode == "AGENT_ACTIVE":
            cv.create_text(
                36,
                23,
                text="AlterEgo 正在控制电脑 · 鼠标甩至角落可紧急停止",
                anchor="w",
                fill="#F4F4F5",
                font=("Segoe UI", 9, "normal"),
            )
            # 按钮 1: 申请人工接管
            self._render_button(cv, "btn_takeover", 366, 8, 474, 38, "👉 申请接管", "#F59E0B", "#D97706", self._on_btn_takeover)
            # 按钮 2: 停止
            self._render_button(cv, "btn_stop", 484, 8, 536, 38, "✕ 停止", "#EF4444", "#DC2626", self._on_btn_halt)

        elif mode == "HUMAN_TAKEOVER":
            cv.create_text(
                36,
                23,
                text="您已接管电脑 · 可直接操作鼠标键盘",
                anchor="w",
                fill="#FEF3C7",
                font=("Segoe UI", 9, "bold"),
            )
            # 按钮 1: 完成接管
            self._render_button(cv, "btn_resume", 340, 8, 474, 38, "✓ 完成，继续", "#10B981", "#059669", self._on_btn_resume)
            # 按钮 2: 停止任务
            self._render_button(cv, "btn_stop_task", 484, 8, 536, 38, "✕ 停止", "#EF4444", "#DC2626", self._on_btn_halt)

        elif mode == "REQUEST_CONTROL":
            cv.create_text(
                36,
                23,
                text="AlterEgo 请求控制电脑以执行自动化操作",
                anchor="w",
                fill="#E0E7FF",
                font=("Segoe UI", 9, "normal"),
            )
            # 按钮 1: 允许控制
            self._render_button(cv, "btn_allow", 360, 8, 474, 38, "允许本次控制", "#10B981", "#059669", self._on_btn_allow)
            # 按钮 2: 拒绝
            self._render_button(cv, "btn_deny", 484, 8, 536, 38, "拒绝", "#EF4444", "#DC2626", self._on_btn_deny)

    def _render_button(
        self,
        cv,
        btn_id: str,
        x1: int,
        y1: int,
        x2: int,
        y2: int,
        text: str,
        bg: str,
        hover_bg: str,
        on_click: Callable,
    ):
        rect_item = self._draw_rounded_rect(cv, x1, y1, x2, y2, r=14, fill=bg, outline="")
        text_item = cv.create_text(
            (x1 + x2) // 2,
            (y1 + y2) // 2,
            text=text,
            fill="#FFFFFF",
            font=("Segoe UI", 9, "bold"),
        )

        def _hover_in(_):
            cv.itemconfig(rect_item, fill=hover_bg)

        def _hover_out(_):
            cv.itemconfig(rect_item, fill=bg)

        def _click(_):
            try:
                on_click()
            except Exception as e:
                logger.debug("Button click handler error: %s", e)

        for item in (rect_item, text_item):
            cv.tag_bind(item, "<Enter>", _hover_in)
            cv.tag_bind(item, "<Leave>", _hover_out)
            cv.tag_bind(item, "<Button-1>", _click)

        self._buttons[btn_id] = {"rect": rect_item, "text": text_item}

    def _on_btn_takeover(self):
        self.guard.enter_takeover(reason="用户点击顶栏申请接管")

    def _on_btn_resume(self):
        self.guard.finish_takeover()

    def _on_btn_halt(self):
        self.guard.halt(reason="用户点击顶栏停止")

    def _on_btn_allow(self):
        self.guard.grant_control(allowed=True)

    def _on_btn_deny(self):
        self.guard.grant_control(allowed=False)

    def _process_events(self):
        if not self.is_running:
            return
        while True:
            try:
                action, payload = self.guard.event_q.get_nowait()
                if action == "SHOW":
                    for win in self.edges.values():
                        win.deiconify()
                    self.banner.deiconify()
                elif action == "HIDE":
                    for win in self.edges.values():
                        win.withdraw()
                    self.banner.withdraw()
            except queue.Empty:
                break
            except Exception:
                break

        self.root.after(50, self._process_events)


class DesktopGuard:
    """系统级桌面自动化控制守卫与流光边框控制器。"""

    def __init__(self):
        self.mode: ControlMode = "IDLE"
        self.event_q: queue.Queue = queue.Queue()
        self.is_halted_flag = False
        self.halt_reason = ""
        self.control_allowed = False
        self._takeover_event = threading.Event()
        self._takeover_outcome = "completed"
        self._control_perm_event = threading.Event()
        self._last_active_time = 0.0
        self._idle_timer = None
        self._lock = threading.RLock()
        self._ui_thread = None
        self._disabled = False

        if os.environ.get("ALTEREGO_HEADLESS") == "1" or os.environ.get("PYTEST_CURRENT_TEST"):
            self._disabled = True
            self.control_allowed = True
        else:
            self._ensure_ui_thread()

    def _ensure_ui_thread(self):
        if self._disabled:
            return
        with self._lock:
            if self._ui_thread is None or not self._ui_thread.is_alive():
                self.ui = DesktopGuardUI(self)
                self._ui_thread = threading.Thread(
                    target=self.ui.start, daemon=True, name="DesktopGuardUI"
                )
                self._ui_thread.start()

    def set_mode(self, mode: ControlMode):
        with self._lock:
            old_mode = self.mode
            self.mode = mode
            if not self._disabled:
                if mode != "IDLE":
                    self.event_q.put(("SHOW", None))
                else:
                    self.event_q.put(("HIDE", None))
            logger.info("DesktopGuard mode changed: %s -> %s", old_mode, mode)

    def acquire_control(self, action_name: str = "", reason: str = "") -> bool:
        """进入运行态：唤起全屏蓝紫霓虹流光与控制胶囊。"""
        with self._lock:
            if self._idle_timer:
                self._idle_timer.cancel()
                self._idle_timer = None
            self._last_active_time = time.time()
            self.is_halted_flag = False
            self.control_allowed = True
            self.set_mode("AGENT_ACTIVE")
            return True

    def enter_takeover(self, reason: str = ""):
        """进入接管态：瞬切琥珀橙流光，弹出接管控制胶囊。"""
        with self._lock:
            self._takeover_event.clear()
            self._takeover_outcome = "pending"
            self.set_mode("HUMAN_TAKEOVER")

    def finish_takeover(self):
        """用户点击【完成接管，继续任务】：切回 AGENT_ACTIVE，解除等待锁。"""
        with self._lock:
            self._takeover_outcome = "completed"
            self._takeover_event.set()
            self.set_mode("AGENT_ACTIVE")

    def halt(self, reason: str = "user_halted"):
        """用户点击【停止】：触发熔断退出。"""
        with self._lock:
            self.is_halted_flag = True
            self.halt_reason = reason
            self._takeover_outcome = "halted"
            self._takeover_event.set()
            self.set_mode("IDLE")
            try:
                from .desktop_runtime import current_state
                current_state().halt(reason)
            except Exception:
                pass

    def wait_for_takeover(self, timeout_sec: float = 300.0) -> str:
        """等待用户在横幅中决策或完成接管。"""
        if self._disabled:
            return "completed"
        ok = self._takeover_event.wait(timeout=timeout_sec)
        if not ok:
            with self._lock:
                self.set_mode("IDLE")
                return "timeout"
        return self._takeover_outcome

    def grant_control(self, allowed: bool):
        with self._lock:
            self.control_allowed = allowed
            self._control_perm_event.set()
            if allowed:
                self.set_mode("AGENT_ACTIVE")
            else:
                self.halt("user_denied_control")

    def release_control(self, delay_sec: float = 3.5):
        """动作完成后计划空闲隐退（带有呼吸缓冲，避免连续点击时闪烁）。"""
        with self._lock:
            if self._idle_timer:
                self._idle_timer.cancel()

            def _deferred_idle():
                with self._lock:
                    if self.mode == "AGENT_ACTIVE":
                        self.set_mode("IDLE")

            self._idle_timer = threading.Timer(delay_sec, _deferred_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def is_takeover(self) -> bool:
        return self.mode == "HUMAN_TAKEOVER"

    def is_halted(self) -> bool:
        return self.is_halted_flag


_instance: DesktopGuard | None = None
_instance_lock = threading.Lock()


def get_desktop_guard() -> DesktopGuard:
    global _instance
    with _instance_lock:
        if _instance is None:
            _instance = DesktopGuard()
        return _instance


def main():
    """本地独立调试预览命令：python -m tools.desktop_guard"""
    print("正在启动 AlterEgo 桌面流光边框与控制横幅调试预览...")
    guard = get_desktop_guard()
    guard.acquire_control("demo", "测试全屏流光")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        guard.set_mode("IDLE")
        print("已退出")


if __name__ == "__main__":
    main()
