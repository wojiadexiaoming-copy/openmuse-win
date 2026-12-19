import os
import sys
import time
import pytest
from unittest.mock import MagicMock, patch

from tools.desktop import check_focus_contention, _record_agent_input, _check_safe_desktop_environment
from tools.shell_exec import validate_command, ALLOWED
from agent.tracing import Tracer
from agent.models import Message

def test_py_in_shell_exec_whitelist():
    assert "py" in ALLOWED
    assert validate_command('py -c "print(1)"') is None
    assert validate_command('py "myscript.py"') is None

def test_focus_contention_skip_env(monkeypatch):
    monkeypatch.setenv("ALTEREGO_SKIP_CONTENTION", "1")
    res = check_focus_contention(1.0)
    assert res["contention"] is False
    assert res["idle_sec"] == 999.0

def test_focus_contention_agent_input_suppression(monkeypatch):
    # Simulate recent agent input at (100, 200)
    _record_agent_input((100, 200))
    
    # Mock ctypes GetLastInputInfo to return 50ms ago (< threshold)
    class FakeLII:
        cbSize = 8
        dwTime = 100000

    def fake_get_last_input(byref):
        byref._obj.dwTime = 100000
        return 1

    with patch("ctypes.windll.user32.GetLastInputInfo", side_effect=fake_get_last_input):
        with patch("ctypes.windll.kernel32.GetTickCount64", return_value=100050):
            # Mouse position unchanged (100, 200)
            fake_pos = MagicMock(x=100, y=200)
            with patch("tools.desktop.pyautogui.position", return_value=fake_pos):
                res = check_focus_contention(0.5)
                # Should NOT trigger contention because Agent just acted and cursor didn't move!
                assert res["contention"] is False

def test_tracer_closeout_active_spans(tmp_path):
    db_file = str(tmp_path / "spans.db")
    tracer = Tracer(db_file)
    span = tracer.start("turn", "turn_1")
    assert span.status == "running"
    
    # Verify span is in DB as running
    cur = tracer.db.execute("SELECT status, ended_at FROM spans WHERE span_id = ?", (span.span_id,)).fetchone()
    assert cur[0] == "running"
    assert cur[1] is None
    
    # Close out
    tracer.closeout_active_spans("terminated")
    cur = tracer.db.execute("SELECT status, ended_at FROM spans WHERE span_id = ?", (span.span_id,)).fetchone()
    assert cur[0] == "terminated"
    assert cur[1] is not None

def test_web_container_keyboard_focus_editable():
    from tools.desktop_accessibility import _read_focus
    backend = MagicMock()
    backend.foreground.return_value = 12345
    window = MagicMock()
    window.handle = 12345
    window.element.CurrentProcessId = 100
    window.element.CurrentAutomationId = "win"
    window.element.CurrentName = "Feishu"
    window.element.CurrentClassName = "Chrome_WidgetWin_1"
    window.element.CurrentIsPassword = False
    window.rectangle = MagicMock(left=0, top=0, right=800, bottom=600)
    backend.windows.return_value = [window]

    # Focused element is a Document (Electron/CEF container) with keyboard focus
    focused = MagicMock()
    focused.handle = 0
    focused.element.CurrentProcessId = 100
    focused.element.CurrentAutomationId = "chat"
    focused.element.CurrentName = "messenger-chat"
    focused.element.CurrentClassName = "RenderWidgetHostHWND"
    focused.element.CurrentIsEnabled = True
    focused.element.CurrentIsKeyboardFocusable = True
    focused.element.CurrentHasKeyboardFocus = True
    focused.element.CurrentIsPassword = False
    focused.control_type = "Document"
    focused.rectangle = MagicMock(left=100, top=100, right=500, bottom=400)

    backend.focused.return_value = focused
    backend.parent.return_value = window
    backend.pattern.return_value = None
    backend.native_caret.return_value = None

    with patch("tools.desktop_accessibility._select_window", return_value=(window, None)):
        res = _read_focus(backend, hwnd=12345)
        assert res["ok"] is True
        focus = res["focus"]
        assert focus["has_keyboard_focus"] is True
        assert focus["editable"] is True
        assert "web_container_keyboard_focus" in focus["evidence"]

def test_focus_contention_stationary_cursor_after_long_delay(monkeypatch):
    """即使距离上次操作已过去 20 秒，只要光标停留在 Agent 上次交互点未动，即判定为无冲突。"""
    monkeypatch.setenv("TEST_CONTENTION_LOGIC", "1")
    monkeypatch.delenv("ALTEREGO_SKIP_CONTENTION", raising=False)
    monkeypatch.delenv("OPENMUSE_SKIP_CONTENTION", raising=False)
    import tools.desktop as dt
    dt._record_agent_input((500, 600))
    dt._last_agent_input_time = time.time() - 20.0

    class FakeLII:
        cbSize = 8
        dwTime = 100000

    def fake_get_last_input(byref):
        byref._obj.dwTime = 100000
        return 1

    with patch("ctypes.windll.user32.GetLastInputInfo", side_effect=fake_get_last_input):
        with patch("ctypes.windll.kernel32.GetTickCount64", return_value=100100):
            fake_pos = MagicMock(x=500, y=600)
            with patch("tools.desktop.pyautogui.position", return_value=fake_pos):
                res = check_focus_contention(0.5)
                assert res["contention"] is False
                assert res["idle_sec"] == 999.0


def test_focus_contention_moved_cursor_triggers(monkeypatch):
    """当光标发生显著位移 (>25px) 且输入空闲极短时，正确触发人机争用判定。"""
    monkeypatch.setenv("TEST_CONTENTION_LOGIC", "1")
    monkeypatch.delenv("ALTEREGO_SKIP_CONTENTION", raising=False)
    monkeypatch.delenv("OPENMUSE_SKIP_CONTENTION", raising=False)
    import tools.desktop as dt
    dt._record_agent_input((500, 600))
    dt._last_agent_input_time = time.time() - 20.0

    def fake_get_last_input(byref):
        byref._obj.dwTime = 100000
        return 1

    with patch("ctypes.windll.user32.GetLastInputInfo", side_effect=fake_get_last_input):
        with patch("ctypes.windll.kernel32.GetTickCount64", return_value=100100):
            fake_pos = MagicMock(x=700, y=800)  # 位移 200px
            with patch("tools.desktop.pyautogui.position", return_value=fake_pos):
                res = check_focus_contention(0.5)
                assert res["contention"] is True
                assert res["idle_sec"] == 0.1


def test_check_safe_desktop_environment_stationary_cursor_passes(monkeypatch):
    """在安全环境检测重试循环中，若鼠标坐标静止 (无真人操控)，二次校验应放行。"""
    monkeypatch.setenv("TEST_CONTENTION_LOGIC", "1")
    monkeypatch.delenv("ALTEREGO_SKIP_CONTENTION", raising=False)
    monkeypatch.delenv("OPENMUSE_SKIP_CONTENTION", raising=False)
    with patch("tools.desktop.is_secure_desktop", return_value=False):
        with patch("tools.desktop.check_focus_contention", return_value={"contention": True, "idle_sec": 0.1}):
            fake_pos = MagicMock(x=500, y=500)
            with patch("tools.desktop.pyautogui.position", return_value=fake_pos):
                with patch("time.sleep", return_value=None):
                    res = _check_safe_desktop_environment("desktop_click")
                    assert res is None  # 放行，不阻断


def test_check_safe_desktop_environment_moved_cursor_stops(monkeypatch):
    """若检测到争用且光标在重试期间发生了显著移动，必须阻断并请求用户接管。"""
    monkeypatch.setenv("TEST_CONTENTION_LOGIC", "1")
    monkeypatch.delenv("ALTEREGO_SKIP_CONTENTION", raising=False)
    monkeypatch.delenv("OPENMUSE_SKIP_CONTENTION", raising=False)
    with patch("tools.desktop.is_secure_desktop", return_value=False):
        with patch("tools.desktop.check_focus_contention", return_value={"contention": True, "idle_sec": 0.1}):
            positions = [MagicMock(x=500, y=500), MagicMock(x=800, y=800)]
            with patch("tools.desktop.pyautogui.position", side_effect=lambda: positions.pop(0) if positions else MagicMock(x=800, y=800)):
                with patch("time.sleep", return_value=None):
                    res = _check_safe_desktop_environment("desktop_click")
                    assert res is not None
                    assert res.metadata.get("tool_control", {}).get("requires_user") is True
                    assert res.metadata.get("tool_control", {}).get("reason") == "focus_contention"
