# -*- coding: utf-8 -*-
"""测试设置中心行为扩展（录屏开关、截屏清理周期）与微信素材去重及 AES-128 加密格式校验。"""
from __future__ import annotations

import base64
import os
import shutil
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import io
import json
from types import SimpleNamespace

import pytest
from bottle import Bottle

from channels.weixin import WeixinChannel, WeixinClient
from ui.server import AgentServer


def test_send_image_uses_44_char_hex_base64_aes_key():
    """验证向微信 CDN 发送图片时，media.aes_key 采用 44 字符的 32 字符 hex 密钥 Base64 编码（对齐 openclaw-weixin），彻底防止微信端报'图片已过期'。"""
    client = WeixinClient()
    fake_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32

    sent_payloads = []

    def fake_post(endpoint, body, token, timeout_sec, base_url):
        if endpoint == "getuploadurl":
            return {
                "errcode": 0,
                "upload_full_url": "https://test.cdn.weixin.qq.com/upload",
            }
        elif endpoint == "sendmessage":
            sent_payloads.append(body)
            return {"errcode": 0, "errmsg": "ok"}
        return {"errcode": 0}

    with patch.object(client, "_post", side_effect=fake_post), \
         patch("httpx.Client.post") as mock_http_post:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.headers = {"x-encrypted-param": "test_encrypted_param_xyz"}
        mock_http_post.return_value = mock_resp

        res = client.send_image(
            token="test_token",
            to_user_id="user1@im.wechat",
            image_bytes=fake_png,
        )

        assert res.get("errcode") == 0
        assert len(sent_payloads) == 1

        msg = sent_payloads[0]["msg"]
        assert msg["to_user_id"] == "user1@im.wechat"
        item = msg["item_list"][0]
        assert item["type"] == 2
        img_item = item["image_item"]

        # 核心校验：media.aes_key 必须遵循 openclaw-weixin 规范，采用 44 字符长度（32 字符 hex 密钥的 Base64 编码 Buffer.from(hex).toString("base64")）
        media = img_item["media"]
        aes_key_b64 = media["aes_key"]
        assert len(aes_key_b64) == 44, f"media.aes_key 长度应为 44 字符，实际为 {len(aes_key_b64)}: {aes_key_b64}"
        decoded_hex_key = base64.b64decode(aes_key_b64).decode("ascii")
        assert len(decoded_hex_key) == 32, "Base64 解码后必须精确为 32 字符 hex 密钥"
        assert bytes.fromhex(decoded_hex_key) == bytes.fromhex(img_item["aeskey"])
        assert len(img_item["aeskey"]) == 32


def test_weixin_channel_image_deduplication(tmp_path):
    """验证微信接管发送现场截图后，该轮回复自动去重，且多张过程截屏仅保留最后一张最新截屏。"""
    creds_dir = tmp_path / "weixin"
    creds_dir.mkdir(parents=True)

    fake_orch = MagicMock()
    fake_orch.is_running = False

    channel = WeixinChannel(
        orch=fake_orch,
        data_dir=creds_dir,
    )

    user_id = "test_user_wx"
    # 创建 3 张测试图片：1张人工接管二维码/快照，2张任务过程截屏
    img_qr = tmp_path / "screenshot_qr.png"
    img_qr.write_bytes(b"qr_data")

    img_step1 = tmp_path / "screenshot_step1.png"
    img_step1.write_bytes(b"step1_data")
    os.utime(img_step1, (time.time() - 30, time.time() - 30))

    img_step2 = tmp_path / "screenshot_step2.png"
    img_step2.write_bytes(b"step2_data")
    os.utime(img_step2, (time.time() - 5, time.time() - 5))

    img_doc = tmp_path / "chart_result.png"
    img_doc.write_bytes(b"chart_data")

    # 1. 模拟接管通知发送了 img_qr
    channel._record_image_sent(user_id, img_qr)
    assert channel._is_image_recently_sent(user_id, img_qr) is True
    assert channel._is_image_recently_sent(user_id, img_step1) is False

    # 2. 模拟回合结束提取候选图片：包含已发送的 img_qr, 过程截屏1, 过程截屏2, 以及图表产物
    fake_orch.last_turn_tool_records = [
        {"result": f"已完成截屏：{img_qr} 以及 {img_step1}"},
        {"result": f"最新网页截图：{img_step2}"},
    ]
    reply = f"已生成分析图表 ![图表]({img_doc})"

    extracted = channel._extract_turn_images(fake_orch, reply, to_user=user_id)

    # 验证：
    # a. img_qr 刚刚已在接管通知中发送，必须被去重剔除！
    assert img_qr.resolve() not in extracted
    # b. img_step1 和 img_step2 均为截屏，必须只保留最新的一张（img_step2）！
    assert img_step1.resolve() not in extracted
    assert img_step2.resolve() in extracted
    # c. 非截屏的实际产物图表（img_doc）必须保留
    assert img_doc.resolve() in extracted


def _create_test_server(tmp_path, cfg):
    server = AgentServer.__new__(AgentServer)
    server.app = Bottle()
    server.api_token = "test-secret-token"
    server.orch = SimpleNamespace()
    server.vault = SimpleNamespace(scrub=lambda value: value)
    server.data_dir = tmp_path
    server.cfg = cfg
    config_file = tmp_path / "config.yaml"
    config_file.write_text("behavior:\n  approval_timeout_sec: 180\n", encoding="utf-8")
    server.config_path = config_file

    fake_worker = SimpleNamespace(auto_record=False)
    server.registry = SimpleNamespace(browser_worker=fake_worker)
    server.store = SimpleNamespace(mark_task_dismissed=lambda *a: True)
    server.approval = SimpleNamespace(risk_policies={}, timeout_sec=180)
    server.settings = SimpleNamespace(risk_policies={}, save=lambda: None)
    server.state_snapshot = {}
    server.event_bus = SimpleNamespace(broadcast=lambda e, d: None)

    server._setup_routes()
    return server, fake_worker, config_file


def _call_api(server, method, path, json_data=None):
    body = b""
    if json_data is not None:
        body = json.dumps(json_data).encode("utf-8")
    status = []
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "wsgi.input": io.BytesIO(body),
        "wsgi.errors": io.StringIO(),
        "CONTENT_LENGTH": str(len(body)),
        "CONTENT_TYPE": "application/json",
        "HTTP_AUTHORIZATION": f"Bearer {server.api_token}",
    }
    raw = b"".join(server.app(environ, lambda s, h, exc_info=None: status.append(s)))
    status_str = status[0] if status else "500"
    data = json.loads(raw.decode("utf-8")) if raw else {}
    return status_str, data


def test_ui_server_behavior_screen_recording_and_retention(tmp_path):
    """验证前端行为配置接口正确存取 enable_screen_recording 与 screenshot_retention_hours 并联动 Worker。"""
    cfg = {
        "behavior": {
            "approval_timeout_sec": 180,
            "enable_screen_recording": False,
            "screenshot_retention_hours": 24,
        },
        "tools": {
            "browser": {
                "auto_record": False,
            }
        }
    }

    server, fake_worker, config_file = _create_test_server(tmp_path, cfg)

    # 1. 测试 GET
    status, get_res = _call_api(server, "GET", "/api/settings/behavior")
    assert status.startswith("200")
    assert get_res["ok"] is True
    beh = get_res["behavior"]
    assert beh["enable_screen_recording"] is False
    assert beh["screenshot_retention_hours"] == 24

    # 2. 测试 POST 更新录屏开关与清理周期
    status, post_res = _call_api(server, "POST", "/api/settings/behavior", {
        "enable_screen_recording": True,
        "screenshot_retention_hours": 6,
    })
    assert status.startswith("200")
    assert post_res["ok"] is True
    assert post_res["behavior"]["enable_screen_recording"] is True
    assert post_res["behavior"]["screenshot_retention_hours"] == 6

    # 联动校验：运行时 BrowserWorker auto_record 应同步更新为 True
    assert fake_worker.auto_record is True
    assert cfg["tools"]["browser"]["auto_record"] is True

    # 持久化校验
    saved_text = config_file.read_text(encoding="utf-8")
    assert "enable_screen_recording: true" in saved_text.lower()
    assert "screenshot_retention_hours: 6" in saved_text


def test_screenshot_cleanup_endpoint(tmp_path):
    """验证 /api/cleanup/screenshots 接口统计与过期素材清理释放。"""
    screenshots_dir = tmp_path / "screenshots"
    screenshots_dir.mkdir(parents=True)
    uploads_dir = tmp_path / "data" / "uploads"
    uploads_dir.mkdir(parents=True)

    # 创建 1 个过期文件 (25 小时前) 和 1 个近期文件 (10 分钟前)
    now = time.time()
    old_file = screenshots_dir / "old_shot.png"
    old_file.write_bytes(b"X" * 1024 * 1024)  # 1 MB
    os.utime(old_file, (now - 25 * 3600, now - 25 * 3600))

    new_file = uploads_dir / "new_upload.jpg"
    new_file.write_bytes(b"Y" * 512 * 1024)  # 0.5 MB
    os.utime(new_file, (now - 600, now - 600))

    cfg = {
        "behavior": {
            "screenshot_retention_hours": 24,
        }
    }
    server, _, _ = _create_test_server(tmp_path, cfg)

    with patch("ui.server.REPO_ROOT", tmp_path):
        # 1. 测试 GET 统计
        status, stats = _call_api(server, "GET", "/api/cleanup/screenshots")
        assert status.startswith("200")
        assert stats["ok"] is True
        assert stats["total_count"] == 2
        assert stats["expired_count"] == 1
        assert stats["expired_size_mb"] >= 1.0

        # 2. 测试 POST 执行清理
        status, clean_res = _call_api(server, "POST", "/api/cleanup/screenshots", {})
        assert status.startswith("200")
        assert clean_res["ok"] is True
        assert clean_res["deleted_count"] == 1
        assert clean_res["remaining_count"] == 1
        assert not old_file.exists()
        assert new_file.exists()

