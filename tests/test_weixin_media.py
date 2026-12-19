"""Unit tests for WeChat bidirectional multimedia (image/material) capabilities."""

import base64
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from cryptography.hazmat.backends import default_backend
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from agent.models import ImagePart, Message
from channels.weixin import WeixinClient, WeixinChannel


def _aes_encrypt(plaintext: bytes, key: bytes) -> bytes:
    pad_len = 16 - (len(plaintext) % 16)
    padded = plaintext + bytes([pad_len] * pad_len)
    cipher = Cipher(algorithms.AES(key), modes.ECB(), backend=default_backend())
    enc = cipher.encryptor()
    return enc.update(padded) + enc.finalize()


class TestWeixinMedia:
    def test_download_and_decrypt_image_hex_and_b64(self):
        client = WeixinClient()
        aes_key = os.urandom(16)
        raw_data = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"fake-jpeg-binary-payload"
        ciphertext = _aes_encrypt(raw_data, aes_key)

        # 1. Test with 32-char hex aes_key
        with patch("httpx.Client") as mock_client_cls:
            mock_resp = MagicMock()
            mock_resp.content = ciphertext
            mock_resp.raise_for_status = MagicMock()
            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value.get.return_value = mock_resp
            mock_client_cls.return_value = mock_ctx

            decrypted = client.download_and_decrypt_image(
                encrypt_query_param="test_param_123",
                aes_key_str=aes_key.hex(),
            )
            assert decrypted == raw_data

        # 2. Test with 24-char base64 aes_key
        b64_key = base64.b64decode(base64.b64encode(aes_key)).decode("latin1")
        b64_str = base64.b64encode(aes_key).decode("utf-8")
        with patch("httpx.Client") as mock_client_cls:
            mock_resp = MagicMock()
            mock_resp.content = ciphertext
            mock_resp.raise_for_status = MagicMock()
            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value.get.return_value = mock_resp
            mock_client_cls.return_value = mock_ctx

            decrypted = client.download_and_decrypt_image(
                encrypt_query_param="https://novac2c.cdn.weixin.qq.com/download?encrypted_query_param=test",
                aes_key_str=b64_str,
            )
            assert decrypted == raw_data

        # 3. Test with 44-char base64-of-hex aes_key (openclaw-weixin official protocol format)
        b64_hex_str = base64.b64encode(aes_key.hex().encode("ascii")).decode("ascii")
        with patch("httpx.Client") as mock_client_cls:
            mock_resp = MagicMock()
            mock_resp.content = ciphertext
            mock_resp.raise_for_status = MagicMock()
            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value.get.return_value = mock_resp
            mock_client_cls.return_value = mock_ctx

            decrypted = client.download_and_decrypt_image(
                encrypt_query_param="https://novac2c.cdn.weixin.qq.com/download?encrypted_query_param=test_hex",
                aes_key_str=b64_hex_str,
            )
            assert decrypted == raw_data

    def test_download_and_decrypt_invalid_inputs(self):
        client = WeixinClient()
        assert client.download_and_decrypt_image("", "key") == b""
        assert client.download_and_decrypt_image("param", "") == b""
        assert client.download_and_decrypt_image("param", "invalid-key") == b""

        # Test download failure
        with patch("httpx.Client") as mock_client_cls:
            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value.get.side_effect = Exception("network down")
            mock_client_cls.return_value = mock_ctx
            assert client.download_and_decrypt_image("param", os.urandom(16).hex()) == b""

    def test_extract_turn_images(self, tmp_path):
        img1 = tmp_path / "img1.png"
        img1.write_bytes(b"png1")
        img2 = tmp_path / "img2.jpg"
        img2.write_bytes(b"jpg2")

        fake_orch = MagicMock()
        fake_orch.last_turn_tool_records = [
            {"tool": "browser_screenshot", "result": f"Screenshot taken at {img1.as_posix()}"}
        ]
        fake_orch.history = [
            Message(role="tool", content=f"Output: {img2.as_posix()} generated successfully")
        ]

        reply = f"Here is your screenshot: ![{img1.name}]({img1.as_posix()}) and also check {img2.as_posix()}"

        extracted = WeixinChannel._extract_turn_images(fake_orch, reply)
        assert len(extracted) == 2
        resolved_paths = [p.resolve() for p in extracted]
        assert img1.resolve() in resolved_paths
        assert img2.resolve() in resolved_paths

    def test_inbound_image_processed_and_passed_to_agent(self, tmp_path):
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()

        fake_orch = MagicMock()
        fake_orch.turn_lock = MagicMock()
        fake_orch.handle.return_value = "已收到并分析了图片"

        channel = WeixinChannel(data_dir=data_dir, orch=fake_orch)
        channel.save_credentials({
            "bot_token": "token123",
            "ilink_bot_id": "bot_xyz",
            "ilink_user_id": "user_abc",
            "baseurl": "https://ilinkai.weixin.qq.com",
        })

        # Mock download_and_decrypt_image
        raw_img = b"\xff\xd8\xff\xe0" + b"image_data_here"
        channel.client.download_and_decrypt_image = MagicMock(return_value=raw_img)
        channel.client.send_message = MagicMock(return_value={"ret": 0})
        channel.client.send_image = MagicMock(return_value={"ret": 0})

        inbound_msg = {
            "from_user_id": "user_abc",
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "media": {
                            "encrypt_query_param": "param123",
                            "aes_key": "aabbccddeeff00112233445566778899",
                        }
                    },
                },
                {
                    "type": 1,
                    "text_item": {
                        "text": "帮我看看这个页面",
                    },
                },
            ],
            "context_token": "ctx123",
        }

        # Dispatch
        channel._handle_inbound_message(inbound_msg, "token123", "bot_xyz", "https://ilinkai.weixin.qq.com")

        # Wait briefly for worker thread to complete
        for _ in range(50):
            if fake_orch.handle.called:
                break
            time.sleep(0.05)

        assert fake_orch.handle.called
        call_arg = fake_orch.handle.call_args[0][0]
        assert isinstance(call_arg, Message)
        assert call_arg.content == "帮我看看这个页面"
        assert len(call_arg.images) == 1
        assert call_arg.images[0].data == raw_img

    def test_inbound_image_only_default_prompt(self, tmp_path):
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()

        fake_orch = MagicMock()
        fake_orch.turn_lock = MagicMock()
        fake_orch.handle.return_value = "已分析图片"

        channel = WeixinChannel(data_dir=data_dir, orch=fake_orch)
        channel.save_credentials({
            "bot_token": "token123",
            "ilink_bot_id": "bot_xyz",
            "ilink_user_id": "user_abc",
            "baseurl": "https://ilinkai.weixin.qq.com",
        })

        raw_img = b"\xff\xd8\xff\xe0" + b"image_only"
        channel.client.download_and_decrypt_image = MagicMock(return_value=raw_img)
        channel.client.send_message = MagicMock(return_value={"ret": 0})

        inbound_msg = {
            "from_user_id": "user_abc",
            "item_list": [
                {
                    "type": 2,
                    "image_item": {
                        "media": {
                            "encrypt_query_param": "param123",
                            "aes_key": "aabbccddeeff00112233445566778899",
                        }
                    },
                }
            ],
            "context_token": "ctx123",
        }

        channel._handle_inbound_message(inbound_msg, "token123", "bot_xyz", "https://ilinkai.weixin.qq.com")
        for _ in range(50):
            if fake_orch.handle.called:
                break
            time.sleep(0.05)

        assert fake_orch.handle.called
        call_arg = fake_orch.handle.call_args[0][0]
        assert isinstance(call_arg, Message)
        assert "请查看我发送的这张图片/素材" in call_arg.content
        assert len(call_arg.images) == 1

    def test_dispatch_sends_turn_images_to_weixin(self, tmp_path):
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()

        # Create screenshot file on disk
        img_p = tmp_path / "screenshot_qr.png"
        img_p.write_bytes(b"fake_qr_png")

        fake_orch = MagicMock()
        fake_orch.turn_lock = MagicMock()
        fake_orch.last_turn_tool_records = [
            {"tool": "browser_screenshot", "result": f"Saved screenshot to {img_p.as_posix()}"}
        ]
        fake_orch.handle.return_value = "已打开腾讯云控制台并截取了二维码"

        channel = WeixinChannel(data_dir=data_dir, orch=fake_orch)
        channel.save_credentials({
            "bot_token": "token123",
            "ilink_bot_id": "bot_xyz",
            "ilink_user_id": "user_abc",
            "baseurl": "https://ilinkai.weixin.qq.com",
        })
        channel.client.send_image = MagicMock(return_value={"ret": 0})
        channel.client.send_message = MagicMock(return_value={"ret": 0})

        channel._dispatch_agent_task(
            user_text="帮我看看是否需要登录",
            token="token123",
            to_user="user_abc",
            from_user="bot_xyz",
            base_url="https://api.weixin.qq.com",
            context_token="ctx_123",
        )
        time.sleep(0.4)

        # Verify send_image was called for the screenshot
        channel.client.send_image.assert_called_once()
        img_arg = channel.client.send_image.call_args[1]["image_path"]
        assert img_arg.resolve() == img_p.resolve()

        # Verify send_message was called with the reply text
        channel.client.send_message.assert_called()
        assert "已打开腾讯云控制台" in channel.client.send_message.call_args[1]["text"]

    def test_notify_takeover_recent_screenshot_fallback(self, tmp_path):
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()

        # Create a recent screenshot in screenshots/ directory
        screenshots_dir = Path("screenshots")
        screenshots_dir.mkdir(exist_ok=True)
        recent_shot = screenshots_dir / f"test_takeover_recent_{int(time.time())}.png"
        recent_shot.write_bytes(b"recent_screen")

        try:
            fake_orch = MagicMock()
            channel = WeixinChannel(data_dir=data_dir, orch=fake_orch)
            channel.save_credentials({
                "bot_token": "token123",
                "ilink_bot_id": "bot_xyz",
                "ilink_user_id": "user_abc",
                "baseurl": "https://ilinkai.weixin.qq.com",
            })
            channel.client.send_image = MagicMock(return_value={"ret": 0})
            channel.client.send_message = MagicMock(return_value={"ret": 0})

            # Data has NO screenshot_path
            takeover_data = {
                "task_id": "t123",
                "target": "Chrome",
                "reason": "需要微信扫码登录",
            }

            status = channel.notify_takeover(takeover_data)
            assert status == "sent"
            # Verify recent screenshot was picked up and sent
            channel.client.send_image.assert_called_once()
            called_path = channel.client.send_image.call_args[1]["image_path"]
            assert called_path.name == recent_shot.name
        finally:
            if recent_shot.exists():
                recent_shot.unlink()

    def test_send_image_cdn_protocol_payload(self):
        """测试向微信发送图片时的完整 CDN 上传与消息体元数据（mid_size、aeskey、c2c路由）。"""
        client = WeixinClient()
        fake_img = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"test-image-payload-12345"

        posted_requests = []

        def mock_post(endpoint, body, token, timeout_sec, base_url):
            posted_requests.append((endpoint, body))
            if endpoint == "getuploadurl":
                return {
                    "ret": 0,
                    "upload_param": "token_up_9988",
                }
            elif endpoint == "sendmessage":
                return {"ret": 0}
            return {}

        client._post = MagicMock(side_effect=mock_post)

        with patch("httpx.Client") as mock_http_cls:
            mock_upload_resp = MagicMock()
            mock_upload_resp.status_code = 200
            mock_upload_resp.headers = {"x-encrypted-param": "token_down_7766"}
            mock_upload_resp.raise_for_status = MagicMock()

            mock_ctx = MagicMock()
            mock_ctx.__enter__.return_value.post.return_value = mock_upload_resp
            mock_http_cls.return_value = mock_ctx

            res = client.send_image(
                token="test_tok",
                to_user_id="user_target",
                image_bytes=fake_img,
            )
            assert res == {"ret": 0}

            # 1. 验证 CDN 上传请求 URL 格式
            upload_call = mock_ctx.__enter__.return_value.post.call_args
            upload_url = upload_call[0][0]
            assert "novac2c.cdn.weixin.qq.com/c2c/upload" in upload_url
            assert "encrypted_query_param=token_up_9988" in upload_url
            assert "filekey=" in upload_url

            # 2. 验证 sendmessage 中的消息体结构（必须包含 mid_size 和一级 aeskey）
            send_calls = [req for req in posted_requests if req[0] == "sendmessage"]
            assert len(send_calls) == 1
            body = send_calls[0][1]
            img_item = body["msg"]["item_list"][0]["image_item"]

            assert img_item["media"]["encrypt_query_param"] == "token_down_7766"
            assert img_item["media"]["encrypt_type"] == 1
            assert len(img_item["media"]["aes_key"]) == 44  # Base64 of 32-character hex key (Buffer.from(hex).toString("base64"))
            assert base64.b64decode(img_item["media"]["aes_key"]).decode("ascii") == img_item["aeskey"]
            assert len(img_item["aeskey"]) == 32  # Hex
            assert img_item["mid_size"] > len(fake_img)  # Ciphertext with PKCS#7 padding

    def test_send_image_getuploadurl_session_timeout(self):
        """测试当 getuploadurl 返回 errcode=-14 session timeout 时正确拦截，不触发 CDN 上传。"""
        client = WeixinClient()
        client._post = MagicMock(return_value={"errcode": -14, "errmsg": "session timeout"})

        with patch("httpx.Client") as mock_http_cls:
            res = client.send_image(
                token="expired_tok",
                to_user_id="user_target",
                image_bytes=b"fake_image_content",
            )
            assert res.get("ret") == -14
            assert "session timeout" in res.get("errmsg", "")
            # 确认没有调用 httpx 上传 CDN
            mock_http_cls.assert_not_called()

    def test_notify_takeover_image_failure_fallback_hint(self, tmp_path):
        """测试当图片上传未就绪（如 token 超时）时，接管通知文本明确提示在电脑端扫码，不误导用户。"""
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()
        channel = WeixinChannel(data_dir=data_dir, orch=MagicMock())
        channel.save_credentials({
            "bot_token": "token123",
            "ilink_bot_id": "bot_xyz",
            "ilink_user_id": "user_abc",
            "baseurl": "https://ilinkai.weixin.qq.com",
        })
        # 模拟图片发送失败（session timeout）
        channel.client.send_image = MagicMock(return_value={"ret": -14, "errmsg": "session timeout"})
        channel.client.send_message = MagicMock(return_value={"ret": 0})

        takeover_data = {
            "task_id": "t999",
            "target": "Chrome",
            "reason": "腾讯云登录页已展示微信登录二维码",
            "screenshot_path": str(tmp_path / "qr.png"),
        }
        (tmp_path / "qr.png").write_bytes(b"dummy_qr")

        status = channel.notify_takeover(takeover_data)
        assert status == "sent"

        # 验证发送的文字提示中不再包含“已在上方发送现场截图”，而是提示在电脑端屏幕扫码
        sent_text = channel.client.send_message.call_args[1]["text"]
        assert "（已在上方发送现场截图" not in sent_text
        assert "电脑端屏幕上扫码登录" in sent_text

    def test_inbound_message_deduplication(self, tmp_path):
        """测试入站消息去重：相同 msg_id 或瞬时重复消息不会被执行两次。"""
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()
        fake_orch = MagicMock()
        channel = WeixinChannel(data_dir=data_dir, orch=fake_orch)
        channel._dispatch_agent_task = MagicMock()

        msg = {
            "msg_id": "msg_duplicate_001",
            "from_user_id": "user_123",
            "item_list": [
                {"type": 1, "text_item": {"text": "打开腾讯云控制台"}}
            ]
        }

        # 第一次收到消息，正常处理
        channel._handle_inbound_message(msg, "tok", "bot", "http://base")
        assert channel._dispatch_agent_task.call_count == 1

        # 第二次收到相同 msg_id 的重发消息，自动去重丢弃
        channel._handle_inbound_message(msg, "tok", "bot", "http://base")
        assert channel._dispatch_agent_task.call_count == 1

    def test_takeover_screenshot_recursive_search_in_downloads_and_subdirs(self, tmp_path):
        """测试 notify_takeover 能递归在 downloads/ 与 screenshots 日期子目录中找到最新截屏。"""
        data_dir = tmp_path / "wx_data"
        data_dir.mkdir()
        channel = WeixinChannel(data_dir=data_dir, orch=MagicMock())
        channel.save_credentials({
            "bot_token": "token123",
            "ilink_bot_id": "bot_xyz",
            "ilink_user_id": "user_abc",
        })

        # 模拟 downloads 目录下的截图
        downloads_dir = Path("downloads")
        downloads_dir.mkdir(exist_ok=True)
        test_shot = downloads_dir / "takeover_test_123.jpg"
        test_shot.write_bytes(b"\xff\xd8\xff\xe0" + b"fake_screenshot_content")

        sent_files = []
        def mock_send_image(**kwargs):
            sent_files.append(kwargs.get("image_path"))
            return {"ret": 0}

        channel.client.send_image = MagicMock(side_effect=mock_send_image)
        channel.client.send_message = MagicMock(return_value={"ret": 0})

        try:
            status = channel.notify_takeover({
                "task_id": "t_recurse",
                "target": "Chrome",
                "reason": "需要微信扫码",
                "screenshot_path": "",  # 未显式指定路径，触发智能目录检索
            })
            assert status == "sent"
            assert len(sent_files) == 1
            assert sent_files[0] is not None
            assert sent_files[0].exists()
        finally:
            if test_shot.exists():
                test_shot.unlink()


