"""Window split layout calculator for desktop multi-window coordination."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import sys
from typing import TypedDict


class WindowRect(TypedDict):
    x: int
    y: int
    width: int
    height: int


class SplitLayout(TypedDict):
    browser: WindowRect
    ui: WindowRect
    work_area: dict[str, int]
    browser_ratio: float


def _init_dpi_awareness():
    """在 Windows 上启用 Per-Monitor DPI 感知，避免非标缩放（如 125%/150% 云桌面）下获取虚拟化坐标导致窗口与边缘脱节。"""
    if sys.platform == "win32":
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except Exception:
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(2)
            except Exception:
                pass


def get_work_area(hwnd: int | None = None) -> dict[str, int]:
    """获取可用工作区（已扣除任务栏）。

    优先获取窗口所在显示器（支持多显示器与云桌面非标分辨率），支持传入 hwnd。
    """
    _init_dpi_awareness()
    if sys.platform == "win32":
        # 1. 若传入 hwnd，优先使用 MonitorFromWindow 精确匹配该窗口所在显示器
        if hwnd:
            try:
                class MONITORINFO(ctypes.Structure):
                    _fields_ = [
                        ("cbSize", wintypes.DWORD),
                        ("rcMonitor", wintypes.RECT),
                        ("rcWork", wintypes.RECT),
                        ("dwFlags", wintypes.DWORD),
                    ]

                mi = MONITORINFO()
                mi.cbSize = ctypes.sizeof(MONITORINFO)
                hmon = ctypes.windll.user32.MonitorFromWindow(wintypes.HWND(hwnd), 2)  # MONITOR_DEFAULTTONEAREST
                if hmon and ctypes.windll.user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                    if mi.rcWork.right > mi.rcWork.left and mi.rcWork.bottom > mi.rcWork.top:
                        return {
                            "left": int(mi.rcWork.left),
                            "top": int(mi.rcWork.top),
                            "right": int(mi.rcWork.right),
                            "bottom": int(mi.rcWork.bottom),
                        }
            except Exception:
                pass

        # 2. 调用 SystemParametersInfoW 获取工作区
        try:
            class RECT(ctypes.Structure):
                _fields_ = [
                    ("left", wintypes.LONG),
                    ("top", wintypes.LONG),
                    ("right", wintypes.LONG),
                    ("bottom", wintypes.LONG),
                ]

            rect = RECT()
            # SPI_GETWORKAREA = 0x0030
            ok = ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
            if ok and (rect.right > rect.left) and (rect.bottom > rect.top):
                return {
                    "left": int(rect.left),
                    "top": int(rect.top),
                    "right": int(rect.right),
                    "bottom": int(rect.bottom),
                }
        except Exception:
            pass

        # 3. 动态获取当前主屏实际分辨率回退（针对极简云桌面虚拟驱动）
        try:
            sw = ctypes.windll.user32.GetSystemMetrics(0)  # SM_CXSCREEN
            sh = ctypes.windll.user32.GetSystemMetrics(1)  # SM_CYSCREEN
            if sw > 0 and sh > 0:
                # 预留标准任务栏估算高度 40px
                return {"left": 0, "top": 0, "right": int(sw), "bottom": max(480, int(sh) - 40)}
        except Exception:
            pass

    # 非 Windows 或获取失败时的默认安全回退
    return {"left": 0, "top": 0, "right": 1920, "bottom": 1040}


def get_split_layout(browser_ratio: float = 0.80, work_area: dict[str, int] | None = None, hwnd: int | None = None) -> SplitLayout:
    """计算左侧浏览器与右侧 AlterEgo UI 窗口的并排坐标与尺寸。

    参数:
        browser_ratio: 浏览器占据屏幕宽度的比例 (默认 0.80，即 80%)
        work_area: 可选自定义工作区，默认自动获取系统工作区
        hwnd: 可选窗口句柄，用于定位多显示器

    返回:
        SplitLayout 字典，包含 browser、ui 的 (x, y, width, height) 及工作区信息
    """
    if work_area is None:
        work_area = get_work_area(hwnd=hwnd)

    left = int(work_area.get("left", 0))
    top = int(work_area.get("top", 0))
    right = int(work_area.get("right", 1920))
    bottom = int(work_area.get("bottom", 1040))

    total_width = max(640, right - left)
    total_height = max(480, bottom - top)

    # 边界保护：比例限制在 0.40 ~ 0.85 之间
    ratio = max(0.40, min(0.85, float(browser_ratio)))

    browser_width = int(total_width * ratio)
    ui_width = total_width - browser_width

    browser_rect: WindowRect = {
        "x": left,
        "y": top,
        "width": browser_width,
        "height": total_height,
    }

    # 确保右侧窗口严格吸附最右侧边框，且纵向 100% 贴紧底部（扣除任务栏后拉满）
    ui_rect: WindowRect = {
        "x": left + browser_width,
        "y": top,
        "width": ui_width,
        "height": total_height,
    }

    return {
        "browser": browser_rect,
        "ui": ui_rect,
        "work_area": {"left": left, "top": top, "right": right, "bottom": bottom},
        "browser_ratio": ratio,
    }


def dock_to_right(win, browser_ratio: float = 0.80) -> dict[str, int]:
    """将 AlterEgo 窗口自动吸附到当前显示器右侧边缘，并垂直撑满工作区（贴紧底部任务栏）。"""
    _init_dpi_awareness()
    hwnd = None
    if win is not None:
        if hasattr(win, "native"):
            native = getattr(win, "native", None)
            try:
                if hasattr(native, "Handle"):
                    hwnd = int(native.Handle)
            except Exception:
                pass

    if not hwnd and sys.platform == "win32":
        try:
            hwnd = ctypes.windll.user32.FindWindowW(None, "AlterEgo")
        except Exception:
            pass

    if not hwnd and sys.platform == "win32":
        try:
            found = [0]
            def _enum_cb(h, lparam):
                length = ctypes.windll.user32.GetWindowTextLengthW(h)
                if length > 0:
                    buff = ctypes.create_unicode_buffer(length + 1)
                    ctypes.windll.user32.GetWindowTextW(h, buff, length + 1)
                    if "AlterEgo" in buff.value:
                        lparam[0] = h
                        return False
                return True
            cb_type = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, ctypes.py_object)
            ctypes.windll.user32.EnumWindows(cb_type(_enum_cb), ctypes.py_object(found))
            if found[0]:
                hwnd = found[0]
        except Exception:
            pass

    work_area = get_work_area(hwnd=hwnd)
    layout = get_split_layout(browser_ratio=browser_ratio, work_area=work_area, hwnd=hwnd)
    ui_geo = layout["ui"]

    # 1. 优先调用 pywebview 原生方法
    try:
        if hasattr(win, "restore"):
            win.restore()
        if hasattr(win, "move"):
            win.move(int(ui_geo["x"]), int(ui_geo["y"]))
        if hasattr(win, "resize"):
            win.resize(int(ui_geo["width"]), int(ui_geo["height"]))
    except Exception:
        pass

    # 2. Windows 平台通过 SetWindowPos 进行精准贴合校准，消除边框计算死角
    if sys.platform == "win32" and hwnd:
        try:
            # SWP_NOZORDER (0x0004) | SWP_SHOWWINDOW (0x0040)
            ctypes.windll.user32.SetWindowPos(
                wintypes.HWND(hwnd), 0,
                int(ui_geo["x"]), int(ui_geo["y"]),
                int(ui_geo["width"]), int(ui_geo["height"]),
                0x0004 | 0x0040
            )
        except Exception:
            pass

    return ui_geo
