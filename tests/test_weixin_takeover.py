"""测试微信通道人工接管协同功能（channels/weixin.py + agent/takeover.py）：
1. 产生接管请求时，主动向手机微信推送接管原因、目标应用、网页 URL 及现场截图
2. 用户在手机微信回复「完成」「好了」「搞定」「扫完了」等指令时，自动解除接管并恢复 Agent 自动化
3. 用户在手机微信回复「取消」「中止」时，中止当前接管任务
4. 接管已在电脑端完成时，微信端提示已处理，绝不当作新指令派发
5. 电脑端接管完成时，实时同步提醒到微信用户
"""
import threading
import pytest
from pathlib import Path
from unittest.mock import MagicMock, patch

from channels.weixin import WeixinClient, WeixinChannel
from agent.takeover import TakeoverManager, TakeoverRequest


@pytest.fixture(autouse=True)
def no_background_network(monkeypatch):
    """防止测试启动真实长轮询网络连接"""
    monkeypatch.setattr(WeixinChannel, "start_message_loop", lambda self: None)


@pytest.fixture
def mock_creds(tmp_path):
    creds = {
        "bot_token": "mock_token_123",
        "ilink_bot_id": "mock_bot_888",
        "ilink_user_id": "wx_user_shm",
        "baseurl": "https://ilinkai.weixin.qq.com",
    }
    return creds


def test_notify_takeover_with_screenshot(tmp_path, mock_creds):
    """测试触发人工接管时向微信推送文本与截图。"""
    takeover_mgr = TakeoverManager()
    ch = WeixinChannel(data_dir=tmp_path, takeover_mgr=takeover_mgr)
    ch.save_credentials(mock_creds)

    # 创建虚拟截图文件
    shot_file = tmp_path / "takeover_screen.jpg"
    shot_file.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 50)

    data = {
        "task_id": "takeover_abc123",
        "target": "Chrome",
        "reason": "腾讯云控制台需要微信扫码登录",
        "page_url": "https://cloud.tencent.com/login",
        "screenshot_path": str(shot_file),
    }

    with patch.object(ch.client, "send_image") as mock_send_img, \
         patch.object(ch.client, "send_message") as mock_send_msg:
        mock_send_img.return_value = {"ret": 0}
        mock_send_msg.return_value = {"ret": 0}

        res = ch.notify_takeover(data)
        assert res == "sent"

        # 验证截图优先被推送
        mock_send_img.assert_called_once()
        img_args = mock_send_img.call_args[1]
        assert img_args["to_user_id"] == "wx_user_shm"
        assert str(img_args["image_path"]) == str(shot_file)

        # 验证通知文案包含指引与关键要素
        mock_send_msg.assert_called_once()
        msg_text = mock_send_msg.call_args[1]["text"]
        assert "需要人工协助接管" in msg_text
        assert "腾讯云控制台需要微信扫码登录" in msg_text
        assert "https://cloud.tencent.com/login" in msg_text
        assert "【完成】或「好了」" in msg_text
        assert "识别图中二维码" in msg_text

        # 验证微信用户的活跃接管映射已登记
        assert ch._active_takeover_for_user["wx_user_shm"] == "takeover_abc123"


def test_resolve_takeover_via_weixin_completed(tmp_path, mock_creds):
    """测试微信用户回复「好了」「完成」「搞定」时，顺利解除接管状态。"""
    takeover_mgr = TakeoverManager()
    ch = WeixinChannel(data_dir=tmp_path, takeover_mgr=takeover_mgr)
    ch.save_credentials(mock_creds)

    # 注册一个 active 的接管请求
    req = takeover_mgr.request_takeover(
        task_id="takeover_test_task",
        reason="等待扫码",
        target="Chrome",
        page_url="https://cloud.tencent.com/login",
    )
    ch._active_takeover_for_user["wx_user_shm"] = "takeover_test_task"

    # 用户在微信回复「好了」
    inbound_msg = {
        "from_user_id": "wx_user_shm",
        "context_token": "ctx_token_999",
        "item_list": [{"type": 1, "text_item": {"text": "好了"}}],
    }

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}
        ch._handle_inbound_message(inbound_msg, "mock_token_123", "mock_bot_888", "https://ilinkai.weixin.qq.com")

        # 验证 TakeoverManager 状态被置为 completed
        status = takeover_mgr.get_status("takeover_test_task")
        assert status["status"] == "completed"

        # 验证微信收到了恢复执行的答复
        mock_send.assert_called_once()
        assert "已确认人工接管完成" in mock_send.call_args[1]["text"]
        assert "正在电脑端恢复自动化执行" in mock_send.call_args[1]["text"]

        # 验证活跃映射已被消费
        assert "wx_user_shm" not in ch._active_takeover_for_user


def test_resolve_takeover_via_weixin_cancelled(tmp_path, mock_creds):
    """测试微信用户回复「取消」时，正常取消接管任务。"""
    takeover_mgr = TakeoverManager()
    ch = WeixinChannel(data_dir=tmp_path, takeover_mgr=takeover_mgr)
    ch.save_credentials(mock_creds)

    req = takeover_mgr.request_takeover(
        task_id="takeover_cancel_task",
        reason="测试接管取消",
        target="Chrome",
    )
    ch._active_takeover_for_user["wx_user_shm"] = "takeover_cancel_task"

    inbound_msg = {
        "from_user_id": "wx_user_shm",
        "context_token": "ctx_token_999",
        "item_list": [{"type": 1, "text_item": {"text": "取消接管"}}],
    }

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}
        ch._handle_inbound_message(inbound_msg, "mock_token_123", "mock_bot_888", "https://ilinkai.weixin.qq.com")

        # 验证 TakeoverManager 状态被置为 cancelled
        status = takeover_mgr.get_status("takeover_cancel_task")
        assert status["status"] == "cancelled"

        # 验证微信收到了取消确认
        mock_send.assert_called_once()
        assert "已取消人工接管" in mock_send.call_args[1]["text"]


def test_resolve_stale_takeover_handled(tmp_path, mock_creds):
    """测试当接管已在电脑端处理过时，微信回复不会被当做新 Agent 任务执行。"""
    takeover_mgr = TakeoverManager()
    ch = WeixinChannel(data_dir=tmp_path, takeover_mgr=takeover_mgr)
    ch.save_credentials(mock_creds)

    takeover_mgr.request_takeover(
        task_id="takeover_stale_task",
        reason="测试已完成接管",
        target="Chrome",
    )
    # 在电脑端已经点击了完成
    takeover_mgr.resolve("takeover_stale_task", outcome="completed", summary="电脑端完成")

    ch._active_takeover_for_user["wx_user_shm"] = "takeover_stale_task"

    inbound_msg = {
        "from_user_id": "wx_user_shm",
        "context_token": "ctx_token_999",
        "item_list": [{"type": 1, "text_item": {"text": "完成"}}],
    }

    mock_orch = MagicMock()
    ch.orch = mock_orch

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}
        ch._handle_inbound_message(inbound_msg, "mock_token_123", "mock_bot_888", "https://ilinkai.weixin.qq.com")

        # 绝不派发给 Orchestrator
        mock_orch.handle.assert_not_called()

        # 提示用户已在电脑端处理
        mock_send.assert_called_once()
        assert "已在电脑端处理" in mock_send.call_args[1]["text"]


def test_desktop_takeover_resolution_syncs_to_weixin(tmp_path, mock_creds):
    """测试电脑端完成接管时，及时将同步信息告知等待中的微信用户。"""
    takeover_mgr = TakeoverManager()
    ch = WeixinChannel(data_dir=tmp_path, takeover_mgr=takeover_mgr)
    ch.save_credentials(mock_creds)

    ch._active_takeover_for_user["wx_user_shm"] = "takeover_task_desktop"
    ch._active_takeovers["takeover_task_desktop"] = {"task_id": "takeover_task_desktop"}

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}
        ch.on_takeover_resolved({"task_id": "takeover_task_desktop", "status": "completed"})

        mock_send.assert_called_once()
        msg_text = mock_send.call_args[1]["text"]
        assert "已在电脑端完成" in msg_text
        assert "wx_user_shm" not in ch._active_takeover_for_user
