"""微信通道临期自动拉取二维码、手机端长按续期与自愈机制测试。"""
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from channels.weixin import FIXED_BASE_URL, WeixinChannel


@pytest.fixture(autouse=True)
def disable_real_loop(monkeypatch):
    """防止测试启动真实长轮询网络连接。"""
    monkeypatch.setattr(WeixinChannel, "start_message_loop", lambda self: None)


def _mock_channel(tmp_path, connected_at=None, remaining_hours=10.0, ttl_hours=72.0, warn_hours=12.0):
    data_dir = tmp_path / "data" / "weixin"
    data_dir.mkdir(parents=True, exist_ok=True)

    ttl_sec = ttl_hours * 3600
    warn_sec = warn_hours * 3600
    if connected_at is None:
        connected_at = time.time() - (ttl_sec - remaining_hours * 3600)

    creds = {
        "bot_token": "token-test-123",
        "ilink_bot_id": "bot-test",
        "ilink_user_id": "user-wx-test",
        "baseurl": FIXED_BASE_URL,
        "connected_at": connected_at,
    }

    ch = WeixinChannel(
        data_dir=data_dir,
        token_ttl_sec=ttl_sec,
        token_warn_sec=warn_sec,
    )
    ch.save_credentials(creds)
    return ch


def test_trigger_auto_renewal_fetches_qr_and_sends_to_wechat(tmp_path):
    ch = _mock_channel(tmp_path, remaining_hours=5.0)

    ch.client.fetch_qrcode = MagicMock(return_value={
        "qrcode": "qr-new-999",
        "qrcode_img_content": "https://ilinkai.weixin.qq.com/qr/fake-url",
    })
    ch.client.send_image = MagicMock(return_value={"ret": 0})
    ch.client.send_message = MagicMock(return_value={"ret": 0})

    res = ch.trigger_auto_renewal(reason="test_call")

    assert res["status"] == "waiting_scan"
    assert res["qrcode"] == "qr-new-999"
    assert Path(res["qr_image_path"]).exists()

    ch.client.send_image.assert_called_once()
    assert ch.client.send_image.call_args.kwargs["to_user_id"] == "user-wx-test"
    assert Path(ch.client.send_image.call_args.kwargs["image_path"]).exists()

    ch.client.send_message.assert_called_once()
    msg_text = ch.client.send_message.call_args.kwargs["text"]
    assert "微信授权临期续约指引" in msg_text
    assert "识别图中二维码" in msg_text


def test_check_auto_renewal_debounces_per_cycle(tmp_path):
    ch = _mock_channel(tmp_path, remaining_hours=5.0, warn_hours=12.0)

    triggered_count = 0
    def fake_renewal(**kwargs):
        nonlocal triggered_count
        triggered_count += 1
        return {"status": "waiting_scan"}

    ch.trigger_auto_renewal = fake_renewal

    # 首次触发：在临期范围内，应该调用 trigger_auto_renewal
    ch._check_auto_renewal()
    time.sleep(0.05)
    assert triggered_count == 1

    # 同一周期重复调用：应该防抖跳过，不再重复发送骚扰用户
    ch._check_auto_renewal()
    time.sleep(0.05)
    assert triggered_count == 1


def test_inbound_keyword_renews_on_demand(tmp_path):
    ch = _mock_channel(tmp_path)
    renewal_called = []

    def fake_trigger(**kwargs):
        renewal_called.append(kwargs)
        return {"status": "waiting_scan"}

    ch.trigger_auto_renewal = fake_trigger

    # 用户在微信发送“续期”
    msg = {
        "message_id": "msg-renew-01",
        "from_user_id": "user-wx-test",
        "context_token": "ctx-999",
        "item_list": [{"type": 1, "text_item": {"text": "续期"}}],
    }

    ch._handle_inbound_message(msg, "token-test-123", "bot-test", FIXED_BASE_URL)
    time.sleep(0.1)

    assert len(renewal_called) == 1
    assert renewal_called[0].get("reason") == "user_requested"
    assert renewal_called[0].get("user_id") == "user-wx-test"


def test_poll_login_worker_confirmed_renewal_flow(tmp_path):
    ch = _mock_channel(tmp_path, remaining_hours=1.0)
    original_connected_at = ch.credentials["connected_at"]

    ch.client.poll_qrcode_status = MagicMock(return_value={
        "status": "confirmed",
        "bot_token": "token-brand-new",
        "ilink_bot_id": "bot-test",
        "ilink_user_id": "user-wx-test",
        "baseurl": FIXED_BASE_URL,
    })
    ch.client.send_message = MagicMock(return_value={"ret": 0})
    ch.active_qr = {"qrcode": "qr-test-abc"}

    # 模拟 worker 执行单次确认
    with patch("time.sleep", side_effect=StopIteration):
        try:
            ch._poll_login_worker("qr-test-abc")
        except StopIteration:
            pass

    # 验证新凭证与有效期已顺延
    assert ch.credentials["bot_token"] == "token-brand-new"
    assert ch.credentials["connected_at"] > original_connected_at
    assert ch.active_qr is None
    assert ch._auto_renewal_sent_for is None

    # 验证发送的是续期成功确认消息，而非初次绑定的欢迎卡
    ch.client.send_message.assert_called_once()
    sent_text = ch.client.send_message.call_args.kwargs["text"]
    assert "微信通道已成功无感续期" in sent_text
    assert "顺延 72 小时" in sent_text
