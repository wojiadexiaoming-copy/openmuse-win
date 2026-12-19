"""屏幕录屏与桌面测试 DSL（spec §20）单元测试。"""
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from jobs.desktop_test import desktop_ai_test, execute_dsl_step
from tools.recorder import ScreenRecorder
from tools.browser.multitab_recorder import MultiTabBrowserController, SmartZoomDirector


def test_screen_recorder_mock(tmp_path):
    rec = ScreenRecorder(recordings_dir=tmp_path, force_backend="mock")
    vpath = rec.start("demo_run")
    assert rec.is_recording is True
    assert Path(vpath).exists()
    assert vpath.endswith(".mp4")

    st = rec.status()
    assert st["is_recording"] is True
    assert st["name"].startswith("demo_run_")
    assert st["backend"] == "mock"
    assert st["mode"] == "fullscreen_desktop"

    out = rec.stop()
    assert rec.is_recording is False
    assert out == vpath
    assert Path(out).exists()


def test_screen_recorder_logging_and_metadata(tmp_path):
    """测试专用排查日志 recorder.log 与元数据 meta.json 的完整落盘与结构验证。"""
    rec = ScreenRecorder(recordings_dir=tmp_path, force_backend="mock")
    vpath = rec.start("audit_test")
    assert rec.log_file.exists()

    out = rec.stop()
    log_content = rec.log_file.read_text(encoding="utf-8")

    # 验证日志包含结构化时间戳与事件
    assert "启动全屏录制任务: audit_test" in log_content
    assert "停止全屏录制任务: audit_test" in log_content
    assert "最终产物落盘" in log_content
    assert "[ScreenRecorder]" in log_content

    # 验证元数据 meta.json
    meta_path = Path(out).with_suffix(".meta.json")
    assert meta_path.exists()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["mode"] == "fullscreen_desktop"
    assert meta["backend"] == "mock"
    assert "duration_sec" in meta
    assert "size_bytes" in meta
    assert meta["log_file"] == str(rec.log_file)


def test_multitab_browser_controller_unified_recording(tmp_path):
    """测试浏览器多标签控制器统一调用物理全屏录像，并附带运镜元数据与排查日志。"""
    mock_context = MagicMock()
    mock_page = MagicMock()
    director = SmartZoomDirector()
    rec = ScreenRecorder(recordings_dir=tmp_path, force_backend="mock")

    controller = MultiTabBrowserController(
        context=mock_context,
        output_mp4=str(tmp_path / "browser_unified.mp4"),
        director=director,
        recorder=rec,
    )

    started = controller.start_recording(mock_page)
    assert started is True
    assert controller._recording is True

    # 模拟网页操作产生运镜动作
    director.record_action("click", 150, 300, "点击登录按钮")

    stopped = controller.stop_recording()
    assert stopped is not None
    assert Path(stopped).exists()
    assert controller._recording is False

    # 验证运镜元数据 actions_meta.json
    meta_path = Path(stopped).with_suffix(".meta.json")
    assert meta_path.exists()
    assert "点击登录按钮" in meta_path.read_text(encoding="utf-8")

    # 验证运行日志记录了物理全屏启动与停止
    log_content = rec.log_file.read_text(encoding="utf-8")
    assert "启动全屏录制任务" in log_content
    assert "停止全屏录制任务" in log_content


def test_dsl_step_execution(monkeypatch):
    # 测试基础 DSL 动作执行
    res_wait = execute_dsl_step({"action": "wait", "seconds": 0.01})
    assert res_wait["success"] is True

    res_unknown = execute_dsl_step({"action": "invalid_cmd"})
    assert res_unknown["success"] is False
    assert "未知" in res_unknown["detail"]


def test_desktop_ai_test_workflow(tmp_path, monkeypatch):
    # Mock 实际操作系统点击与打字，以支持在无屏/各种环境下测试完整管线
    monkeypatch.setattr("jobs.desktop_test.desktop_open_app", lambda args: "已启动应用")
    monkeypatch.setattr("jobs.desktop_test.desktop_type", lambda args: "已输入文本")
    monkeypatch.setattr("jobs.desktop_test.desktop_hotkey", lambda args: "已发送快捷键")
    monkeypatch.setattr("jobs.desktop_test.desktop_screenshot", lambda args: "downloads/test.jpg")

    script = [
        {"action": "launch", "app": "记事本"},
        {"action": "type", "text": "Hello AlterEgo"},
        {"action": "press", "key": "enter"},
        {"action": "screenshot", "label": "关键帧"},
    ]

    rec = ScreenRecorder(recordings_dir=tmp_path, force_backend="mock")
    res = desktop_ai_test(
        app_name="记事本",
        test_script=script,
        recordings_dir=tmp_path,
        recorder=rec,
    )

    assert res["status"] == "success"
    assert res["app_name"] == "记事本"
    assert res["steps_executed"] == 4
    assert Path(res["video_path"]).exists()
