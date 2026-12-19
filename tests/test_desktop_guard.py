"""Tests for DesktopGuard (Edge-style full screen glowing flow border and takeover banner)."""
import time
import pytest

from tools.desktop_guard import DesktopGuard, get_desktop_guard


def test_desktop_guard_initial_state():
    guard = DesktopGuard()
    assert guard.mode == "IDLE"
    assert guard.is_takeover() is False
    assert guard.is_halted() is False


def test_desktop_guard_acquire_and_release():
    guard = DesktopGuard()
    guard.acquire_control("desktop_click", "点击测试")
    assert guard.mode == "AGENT_ACTIVE"
    assert guard.is_takeover() is False

    # Immediate release should schedule idle
    guard.release_control(delay_sec=0.1)
    time.sleep(0.15)
    assert guard.mode == "IDLE"


def test_desktop_guard_takeover_flow():
    guard = DesktopGuard()
    guard.acquire_control("desktop_type", "输入测试")
    assert guard.mode == "AGENT_ACTIVE"

    guard.enter_takeover(reason="用户主动接管")
    assert guard.mode == "HUMAN_TAKEOVER"
    assert guard.is_takeover() is True

    # User finishes takeover
    guard.finish_takeover()
    assert guard.mode == "AGENT_ACTIVE"
    assert guard.is_takeover() is False


def test_desktop_guard_halt_flow():
    guard = DesktopGuard()
    guard.acquire_control("desktop_drag", "拖拽测试")
    guard.halt(reason="用户点击停止")
    assert guard.mode == "IDLE"
    assert guard.is_halted() is True
    assert guard.halt_reason == "用户点击停止"


def test_singleton_get_desktop_guard():
    g1 = get_desktop_guard()
    g2 = get_desktop_guard()
    assert g1 is g2
