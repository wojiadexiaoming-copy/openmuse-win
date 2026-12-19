"""AlterEgo 微信通道模块（对接 Tencent/openclaw-weixin 公开协议）。

架构与协议说明（基于腾讯 iLink Bot 协议）：
1. 登录协议：
   - 获取二维码：POST https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3
   - 轮询状态：GET https://ilinkai.weixin.qq.com/ilink/bot/get_qrcode_status?qrcode={qrcode}
   - 确认登录后返回：bot_token, ilink_bot_id, baseurl, ilink_user_id
2. 消息长轮询协议：
   - 同步消息：POST {baseurl}/ilink/bot/getupdates
3. 发送消息协议：
   - 发送消息：POST {baseurl}/ilink/bot/sendmessage
4. 协同价值：
   - 用户在手机微信中对话与审批，电脑端无需触碰键鼠，彻底杜绝坐标冲突与误触。
"""
from __future__ import annotations

import base64
import json
import logging
import random
import threading
import time
from pathlib import Path
from typing import Any, Callable

import httpx

logger = logging.getLogger("alterego.channels.weixin")

FIXED_BASE_URL = "https://ilinkai.weixin.qq.com"

# bot_token 有效期（秒）：72 小时。过期后需重新扫码授权。
# 2026-10-16 用户实测确认：token 存 72 小时后报 AuthenticationError。
# 2026-10-29：改为实例级可配置（weixin.token_ttl_hours），此处仅作默认值。
WEIXIN_TOKEN_TTL_SEC = 72 * 3600
# 临期提醒阈值：剩余不足 12 小时即在状态与日志中提示重新扫码。
WEIXIN_TOKEN_WARN_SEC = 12 * 3600
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = str((2 << 16) | (4 << 8) | 10)  # 132106 (v2.4.10)
BOT_TYPE = "3"
CHANNEL_VERSION = "2.4.10"
BOT_AGENT = "AlterEgo/2.4.10"

_SUBMITTED_RECEIPT = "已提交给目标应用，正在确认生成结果。"
_PROGRESS_TIMEOUT_SEC = 3.0


def _build_uin() -> str:
    """生成随机微信 UIN Header (Base64 uint32)"""
    val = random.randint(100000000, 999999999)
    return base64.b64encode(str(val).encode("utf-8")).decode("utf-8")


def _hours_to_sec(value: Any) -> float | None:
    """把 weixin.*_hours 配置转成秒；非法值返回 None，交给通道走默认值。"""
    try:
        hours = float(value)
    except (TypeError, ValueError):
        return None
    return hours * 3600 if hours > 0 else None


class WeixinClient:
    """封装腾讯 iLink Bot API 基础通信协议。"""

    def __init__(self, base_url: str = FIXED_BASE_URL):
        self.base_url = base_url.rstrip("/")
        # 发送互斥锁：避免多线程并发调用 send_message 抢占 session 导致腾讯服务端静默丢弃
        self._send_lock = threading.Lock()
        # 最近一次发送/长轮询失败（供 get_status 透出，避免「绑定成功但通道异常」看不出来）
        self.last_send_error = ""
        self.last_poll_error = ""
        self.last_error_source = ""
        self.last_error_at = 0.0

    def _note_error(self, kind: str, err: Exception | str) -> None:
        msg = " ".join(str(err).split())[:200]
        if kind == "send":
            self.last_send_error = msg
        else:
            self.last_poll_error = msg
        self.last_error_source = kind
        self.last_error_at = time.time()

    @staticmethod
    def _parse_body(text: str, endpoint: str) -> dict[str, Any]:
        """空串与 {} 都是成功响应；非 JSON 必须视为协议错误，不能伪装成功。"""
        text = (text or "").strip()
        if not text or text == "{}":
            return {"ret": 0}
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"{endpoint} 返回非 JSON 响应: {text[:120]!r}") from e
        if not isinstance(data, dict):
            raise ValueError(f"{endpoint} 返回类型异常: {type(data).__name__}")
        return data

    def _post(
        self,
        endpoint: str,
        body: dict[str, Any],
        token: str,
        timeout_sec: float,
        base_url: str | None = None,
    ) -> dict[str, Any]:
        """发送与接收使用同一份字节串，Content-Length 与实发字节严格一致。"""
        host = (base_url or self.base_url).rstrip("/")
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = self._build_headers(token=token, content_length=len(raw))
        with httpx.Client(timeout=timeout_sec) as client:
            resp = client.post(f"{host}/ilink/bot/{endpoint}", content=raw, headers=headers)
            resp.raise_for_status()
            return self._parse_body(resp.text, endpoint)

    @staticmethod
    def _get_err_code(data: Any) -> int:
        """从响应体中提取错误码（兼容 ret, errcode, code 等多种协议字段）。"""
        if not isinstance(data, dict):
            return 0
        if "ret" in data and data["ret"] is not None:
            return int(data["ret"])
        if "errcode" in data and data["errcode"] is not None:
            return int(data["errcode"])
        if "code" in data and data["code"] is not None:
            return int(data["code"])
        return 0

    @staticmethod
    def _is_success(data: Any) -> bool:
        """判断 API 响应是否真正执行成功（排除 None/非字典/以及非 0 错误码）。"""
        if not isinstance(data, dict):
            return False
        return WeixinClient._get_err_code(data) == 0

    def _build_headers(self, token: str | None = None, content_length: int | None = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "iLink-App-Id": ILINK_APP_ID,
            "iLink-App-ClientVersion": ILINK_APP_CLIENT_VERSION,
            "X-WECHAT-UIN": _build_uin(),
            "User-Agent": f"OpenClaw/{CHANNEL_VERSION}",
        }
        if token and token.strip():
            headers["AuthorizationType"] = "ilink_bot_token"
            headers["Authorization"] = f"Bearer {token.strip()}"
        if content_length is not None:
            headers["Content-Length"] = str(content_length)
        return headers

    def _build_base_info(self) -> dict[str, str]:
        return {
            "channel_version": CHANNEL_VERSION,
            "bot_agent": BOT_AGENT,
        }

    def fetch_qrcode(self, bot_type: str = BOT_TYPE) -> dict[str, Any]:
        """获取登录二维码与扫描链接。"""
        url = f"{self.base_url}/ilink/bot/get_bot_qrcode?bot_type={bot_type}"
        headers = self._build_headers()
        body = {"local_token_list": []}
        with httpx.Client(timeout=15.0) as client:
            resp = client.post(url, json=body, headers=headers)
            resp.raise_for_status()
            return resp.json()

    def poll_qrcode_status(
        self,
        qrcode: str,
        base_url: str | None = None,
        timeout_sec: float = 35.0,
    ) -> dict[str, Any]:
        """长轮询二维码扫描状态。

        返回 status:
        - 'wait': 等待扫描
        - 'scaned': 已扫描正在验证
        - 'confirmed': 已在微信客户端授权确认
        - 'expired': 二维码已失效
        - 'scaned_but_redirect': 跨机房重定向
        """
        host = (base_url or self.base_url).rstrip("/")
        url = f"{host}/ilink/bot/get_qrcode_status?qrcode={qrcode}"
        headers = self._build_headers()
        try:
            with httpx.Client(timeout=timeout_sec) as client:
                resp = client.get(url, headers=headers)
                resp.raise_for_status()
                return resp.json()
        except (httpx.TimeoutException, httpx.ReadTimeout):
            return {"status": "wait"}
        except Exception as e:
            logger.warning(f"poll_qrcode_status 网络异常重试: {e}")
            return {"status": "wait"}

    def get_updates(
        self,
        token: str,
        base_url: str | None = None,
        get_updates_buf: str = "",
        timeout_sec: float = 35.0,
    ) -> dict[str, Any]:
        """长轮询同步微信用户消息。"""
        body = {
            "get_updates_buf": get_updates_buf,
            "base_info": self._build_base_info(),
        }
        try:
            data = self._post("getupdates", body, token, timeout_sec, base_url)
        except (httpx.TimeoutException, httpx.ReadTimeout):
            return {"ret": 0, "msgs": [], "get_updates_buf": get_updates_buf}
        except Exception as e:
            self._note_error("poll", e)
            raise
        self.last_poll_error = ""
        return data

    def send_message(
        self,
        token: str,
        to_user_id: str,
        from_user_id: str = "",
        text: str = "",
        context_token: str | None = None,
        base_url: str | None = None,
        timeout_sec: float = 15.0,
    ) -> dict[str, Any]:
        """向微信用户推送回复文本；timeout_sec 限制每个网络 I/O 阶段。"""
        import uuid
        client_id = f"alterego:{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        msg_payload: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": 2,  # BOT
            "message_state": 2,  # FINISH
            "item_list": [
                {
                    "type": 1,  # TEXT
                    "text_item": {"text": text},
                }
            ],
        }
        if context_token:
            msg_payload["context_token"] = context_token
        body = {
            "msg": msg_payload,
            "base_info": self._build_base_info(),
        }

        try:
            with self._send_lock:
                data = self._post("sendmessage", body, token, timeout_sec, base_url)
        except Exception as e:
            self._note_error("send", e)
            raise
        err_code = self._get_err_code(data)
        if err_code != 0:
            err_msg = data.get("errmsg") or ""
            logger.error(f"send_message 异常: code={err_code} {err_msg} (payload={data})")
            self._note_error("send", f"code={err_code} {err_msg}")
            if err_code == -14:
                logger.warning("微信 token 已失效 (session timeout)，需重新扫码。")
            return data
        self.last_send_error = ""
        return data

    def send_image(
        self,
        token: str,
        to_user_id: str,
        image_bytes: bytes | None = None,
        image_path: str | Path | None = None,
        context_token: str | None = None,
        base_url: str | None = None,
        timeout_sec: float = 30.0,
    ) -> dict[str, Any]:
        """向微信用户推送图片消息（基于 iLink CDN 加密上传协议）。"""
        import base64
        import hashlib
        import os
        import urllib.parse
        import uuid
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        raw_bytes = b""
        if image_path:
            p = Path(image_path)
            if p.exists():
                try:
                    raw_bytes = p.read_bytes()
                except Exception as read_err:
                    logger.warning("读取图片文件失败 (%s): %s", image_path, read_err)
        if not raw_bytes and image_bytes:
            raw_bytes = image_bytes

        if not raw_bytes:
            return {"ret": -1, "errmsg": "no image data provided"}

        rawsize = len(raw_bytes)
        rawfilemd5 = hashlib.md5(raw_bytes).hexdigest()
        aes_key = os.urandom(16)
        aes_hex = aes_key.hex()

        # PKCS#7 填充并使用 AES-128-ECB 加密
        pad_len = 16 - (rawsize % 16)
        padded = raw_bytes + bytes([pad_len] * pad_len)
        cipher = Cipher(algorithms.AES(aes_key), modes.ECB(), backend=default_backend())
        enc = cipher.encryptor()
        ciphertext = enc.update(padded) + enc.finalize()
        filesize = len(ciphertext)

        # 1. 申请 CDN 预签名上传凭证
        filekey = f"img_{uuid.uuid4().hex[:16]}"
        req_body = {
            "filekey": filekey,
            "media_type": 1,
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "aeskey": aes_hex,
            "no_need_thumb": True,
            "base_info": self._build_base_info(),
        }
        res = self._post("getuploadurl", req_body, token, timeout_sec, base_url)
        err = self._get_err_code(res)
        if err != 0:
            logger.warning("getuploadurl 失败 (code=%s): %s", err, res)
            if err == -14:
                logger.warning("微信 token 已失效 (session timeout)，需重新扫码。")
            return {"ret": err, "errmsg": res.get("errmsg") or f"getuploadurl error {err}"}

        upload_param = res.get("upload_param") or ""
        upload_full_url = res.get("upload_full_url") or ""
        if upload_full_url:
            upload_url = upload_full_url
        elif upload_param:
            param_quoted = urllib.parse.quote(upload_param, safe="")
            filekey_quoted = urllib.parse.quote(filekey, safe="")
            upload_url = f"https://novac2c.cdn.weixin.qq.com/c2c/upload?encrypted_query_param={param_quoted}&filekey={filekey_quoted}"
        else:
            logger.warning("getuploadurl 缺少有效的上传路径: %s", res)
            return {"ret": -2, "errmsg": "missing upload url from server"}

        # 2. 上传加密密文到微信 CDN
        upload_headers = {
            "Content-Type": "application/octet-stream",
            "Content-Length": str(filesize),
        }
        download_param = ""
        # 遵循官方重试策略：HTTP 4xx 立即中止，其他异常最多重试 2 次
        for attempt in range(3):
            try:
                with httpx.Client(timeout=timeout_sec) as client:
                    upload_resp = client.post(upload_url, content=ciphertext, headers=upload_headers)
                    if 400 <= upload_resp.status_code < 500:
                        logger.error("微信 CDN 上传返回客户端错误 %s: %s", upload_resp.status_code, upload_resp.text[:120])
                        return {"ret": -4, "errmsg": f"cdn upload error: {upload_resp.status_code}"}
                    upload_resp.raise_for_status()
                    download_param = (
                        upload_resp.headers.get("x-encrypted-param")
                        or upload_resp.headers.get("download_param")
                        or ""
                    )
                    if download_param:
                        break
            except Exception as up_err:
                logger.warning("微信 CDN 上传异常 (尝试 %d/3): %s", attempt + 1, up_err)
                if attempt < 2:
                    time.sleep(0.5)

        if not download_param:
            logger.warning("微信 CDN 上传完成但未收到 x-encrypted-param 凭证响应头")
            return {"ret": -3, "errmsg": "missing x-encrypted-param from cdn"}

        # 3. 构造 sendmessage 媒体消息并发送
        # 遵循腾讯微信 iLink 官方 CDN 媒体协议（参考 openclaw-weixin 规范与 docs/protocol.md）：
        # 对于 IMAGE 图片类型，微信原生客户端 (iOS/Android) 经 C2C CDN 下载后使用 media.aes_key 解密。
        # 协议标准：aes_key 字段必须为 32 字符 hex 密钥的 Base64 编码（长度为 44 字符，对应 JS 的 Buffer.from(aeskey_hex).toString("base64")）。
        # 微信原生客户端先解码 Base64 得到 32 字符 hex 字符串，再按十六进制转为 16 字节 AES-128 密钥解密。
        # 若直接传入 16 字节原始密钥的 Base64（长度 24 字符），微信原生客户端无法按 hex 字符串解析密钥，导致解密失败并提示“图片已过期或被清理”。
        # 同时严格遵循官方 ImageItem 契约：包含 media (encrypt_query_param, aes_key, encrypt_type)、mid_size 及顶层 aeskey (32字符 hex)，
        # 彻底移除非标准的 full_url 与 url 冗余字段，保障微信移动端协议反序列化与解密 100% 成功。
        b64_aes_hex = base64.b64encode(aes_hex.encode("ascii")).decode("ascii")

        client_id = f"alterego:{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
        msg_payload: dict[str, Any] = {
            "from_user_id": "",
            "to_user_id": to_user_id,
            "client_id": client_id,
            "message_type": 2,  # BOT
            "message_state": 2,  # FINISH
            "item_list": [
                {
                    "type": 2,  # IMAGE
                    "image_item": {
                        "media": {
                            "encrypt_query_param": download_param,
                            "aes_key": b64_aes_hex,
                            "encrypt_type": 1,
                        },
                        "mid_size": filesize,
                        "aeskey": aes_hex,
                    },
                }
            ],
        }
        if context_token:
            msg_payload["context_token"] = context_token
        body = {
            "msg": msg_payload,
            "base_info": self._build_base_info(),
        }
        with self._send_lock:
            data = self._post("sendmessage", body, token, timeout_sec, base_url)
        return data

    def download_and_decrypt_image(
        self,
        encrypt_query_param: str,
        aes_key_str: str,
        timeout_sec: float = 30.0,
    ) -> bytes:
        """从微信 CDN 下载并解密用户发送的图片素材。"""
        import base64
        import urllib.parse
        from cryptography.hazmat.backends import default_backend
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        if not encrypt_query_param or not aes_key_str:
            return b""

        try:
            # 兼容 hex (32字符)、base64 raw (24字符/16字节) 或 base64 of hex (44字符)
            if len(aes_key_str) == 32:
                try:
                    aes_key = bytes.fromhex(aes_key_str)
                except Exception:
                    aes_key = base64.b64decode(aes_key_str)
            else:
                raw_decoded = base64.b64decode(aes_key_str)
                if len(raw_decoded) == 16:
                    aes_key = raw_decoded
                elif len(raw_decoded) == 32:
                    try:
                        aes_key = bytes.fromhex(raw_decoded.decode("ascii"))
                    except Exception:
                        aes_key = raw_decoded[:16]
                else:
                    aes_key = raw_decoded[:16]
        except Exception as e:
            logger.warning("解析 aes_key 失败 (%s): %s", aes_key_str[:10], e)
            return b""

        # 如果已经是完整 http/https 链接直接请求，否则拼接微信 CDN 地址
        if encrypt_query_param.startswith("http://") or encrypt_query_param.startswith("https://"):
            cdn_url = encrypt_query_param
        else:
            param_enc = urllib.parse.quote(encrypt_query_param, safe="")
            cdn_url = f"https://novac2c.cdn.weixin.qq.com/c2c/download?encrypted_query_param={param_enc}"

        try:
            with httpx.Client(timeout=timeout_sec) as client:
                resp = client.get(cdn_url)
                if resp.status_code == 404 and "/c2c/download" in cdn_url:
                    fallback_url = cdn_url.replace("/c2c/download", "/download")
                    resp = client.get(fallback_url)
                resp.raise_for_status()
                ciphertext = resp.content
        except Exception as e:
            logger.warning("从微信 CDN 下载图片失败 (%s): %s", cdn_url[:60], e)
            return b""

        if not ciphertext or len(ciphertext) % 16 != 0:
            logger.warning("下载的密文为空或长度非 16 字节倍数 (%d 字节)", len(ciphertext))
            return b""

        try:
            cipher = Cipher(algorithms.AES(aes_key), modes.ECB(), backend=default_backend())
            dec = cipher.decryptor()
            padded = dec.update(ciphertext) + dec.finalize()

            pad_len = padded[-1]
            if 1 <= pad_len <= 16:
                return padded[:-pad_len]
            return padded
        except Exception as e:
            logger.warning("解密微信图片失败: %s", e)
            return b""


class WeixinChannel:
    """微信通道管理器：扫码绑定、后台消息消费、免鼠键审批联动。"""

    def __init__(
        self,
        data_dir: Path,
        orch: Any = None,
        approval_mgr: Any = None,
        takeover_mgr: Any = None,
        session_store: Any = None,
        on_event: Callable[[str, dict], None] | None = None,
        tracer: Any = None,
        vault: Any = None,
        turn_lock: Any = None,
        token_ttl_sec: float | None = None,
        token_warn_sec: float | None = None,
    ):
        self.data_dir = Path(data_dir)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.creds_file = self.data_dir / "weixin_credentials.json"
        self.qr_img_path = self.data_dir / "weixin_qr.png"
        self.token_ttl_sec = self._coerce_seconds(token_ttl_sec, WEIXIN_TOKEN_TTL_SEC, "token_ttl_sec")
        self.token_warn_sec = self._coerce_seconds(token_warn_sec, WEIXIN_TOKEN_WARN_SEC, "token_warn_sec")
        if self.token_warn_sec > self.token_ttl_sec:
            self.token_warn_sec = self.token_ttl_sec
        self.credential_source = ""
        self.last_save_error = ""
        self._expired_logged_for: float | None = None
        self._soon_logged_for: float | None = None
        self._auto_renewal_sent_for: float | None = None

        self.orch = orch
        self.turn_lock = turn_lock if turn_lock is not None else (
            getattr(orch, "turn_lock", None) or threading.RLock())
        if orch is not None:
            orch.turn_lock = self.turn_lock
        self.approval_mgr = approval_mgr
        self.takeover_mgr = takeover_mgr
        self.session_store = session_store
        self.on_event = on_event
        self.tracer = tracer or getattr(orch, "tracer", None)
        self.vault = vault

        self.client = WeixinClient()
        self.context_tokens: dict[str, str] = {}
        self.get_updates_buf: str = ""
        self.credentials: dict[str, Any] | None = self.load_credentials()

        self.running = False
        self.active_qr: dict[str, Any] | None = None
        import uuid
        self.weixin_session_id: str = f"s-wx-{uuid.uuid4().hex[:8]}"

        self._login_thread: threading.Thread | None = None
        self._loop_thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._active_approval_for_user: dict[str, str] = {}
        self._active_takeover_for_user: dict[str, str] = {}
        self._active_takeovers: dict[str, dict[str, Any]] = {}
        self._sent_images: dict[str, dict[str, float]] = {}
        self._sent_images_lock = threading.Lock()
        import collections
        self._processed_inbound_ids: collections.OrderedDict[str, float] = collections.OrderedDict()
        self._processed_inbound_lock = threading.Lock()

        if self.takeover_mgr and getattr(self.takeover_mgr, "on_event", None) is None:
            self.takeover_mgr.on_event = self._on_takeover_manager_event

        # 如果已有凭证，启动后台消息监听与启动期临期自愈检测
        if self.is_connected():
            self.start_message_loop()
            threading.Thread(
                target=self._delayed_startup_renewal_check,
                daemon=True,
            ).start()

    @staticmethod
    def _coerce_seconds(value: Any, default: float, label: str) -> float:
        """把配置里的秒数转成合法浮点；非法值回退默认并告警。"""
        try:
            if value is None or value == "":
                return float(default)
            sec = float(value)
        except (TypeError, ValueError):
            logger.warning(
                "微信 %s 配置非法（%r），回退默认 %.1f 小时。",
                label, value, float(default) / 3600,
            )
            return float(default)
        if sec <= 0:
            logger.warning(
                "微信 %s 必须为正数（%r），回退默认 %.1f 小时。",
                label, value, float(default) / 3600,
            )
            return float(default)
        return sec

    @staticmethod
    def _resolved(path: Path) -> Path:
        try:
            return Path(path).resolve()
        except Exception:
            return Path(path).absolute()

    def _legacy_credential_paths(self) -> list[Path]:
        """历史版本的凭证落点（永不包含当前规范路径）。

        2026-10-29 根因修复：旧实现把 data_dir.parent/"weixin" 当“冗余路径”清理，
        生产布局 data_dir=<root>/data/weixin 时它恰好等于规范文件本身，
        save_credentials 写完立刻自删，导致每次重启都掉线。
        """
        current = self._resolved(self.creds_file)
        if self.data_dir.name == "weixin" and self.data_dir.parent.name == "data":
            root = self.data_dir.parent.parent
            candidates = [
                root / "weixin" / "weixin_credentials.json",
                root / "weixin_credentials.json",
                self.data_dir.parent / "weixin_credentials.json",
            ]
        else:
            candidates = [
                self.data_dir.parent / "weixin_credentials.json",
                self.data_dir.parent / "data" / "weixin" / "weixin_credentials.json",
            ]
        out: list[Path] = []
        seen = {current}
        for p in candidates:
            rp = self._resolved(p)
            if rp in seen:
                continue
            seen.add(rp)
            out.append(p)
        return out

    def is_connected(self) -> bool:
        """有 bot_token 且未过期才算已连接。

        2026-10-16 修正：之前只检查 token 是否存在，不检查过期，
        导致 72 小时后用过期 token 调接口报 AuthenticationError。
        过期后返回 False，调用方应触发重新扫码流程。
        """
        if not (self.credentials and self.credentials.get("bot_token")):
            return False
        connected_at = float(self.credentials.get("connected_at") or 0)
        remaining = max(0.0, connected_at + self.token_ttl_sec - time.time())
        if time.time() - connected_at > self.token_ttl_sec:
            if self._expired_logged_for != connected_at:
                self._expired_logged_for = connected_at
                logger.warning(
                    "微信 bot_token 已过期（超过 %.0f 小时），需要重新扫码授权。",
                    self.token_ttl_sec / 3600,
                )
            return False
        if (self.token_warn_sec > 0 and remaining <= self.token_warn_sec
                and self._soon_logged_for != connected_at):
            self._soon_logged_for = connected_at
            logger.warning(
                "微信 bot_token 剩余约 %.1f 小时，请尽快重新扫码授权。",
                remaining / 3600,
            )
        return True

    def is_token_expired(self) -> bool:
        """token 是否已过期（有 token 但超过有效期限）。"""
        if not (self.credentials and self.credentials.get("bot_token")):
            return False
        connected_at = float(self.credentials.get("connected_at") or 0)
        return time.time() - connected_at > self.token_ttl_sec

    def _delayed_startup_renewal_check(self):
        time.sleep(2.0)
        self._check_auto_renewal()

    def _check_auto_renewal(self):
        """临期自动检测：在有效授权剩余时间不足时，自动拉取并下发续期二维码至手机微信。"""
        if not self.is_connected() or not self.credentials:
            return
        connected_at = float(self.credentials.get("connected_at") or 0)
        if connected_at <= 0:
            return
        remaining = max(0.0, connected_at + self.token_ttl_sec - time.time())
        if remaining <= self.token_warn_sec:
            if self._auto_renewal_sent_for != connected_at:
                self._auto_renewal_sent_for = connected_at
                logger.info(
                    "检测到微信授权临期（剩余 %.1f 小时），正在自动生成并推送续期二维码至手机微信...",
                    remaining / 3600,
                )
                threading.Thread(
                    target=self.trigger_auto_renewal,
                    kwargs={"reason": "expiring_soon"},
                    daemon=True,
                ).start()

    def load_credentials(self) -> dict[str, Any] | None:
        candidates = [self.creds_file, *self._legacy_credential_paths()]
        for p in candidates:
            if p.exists():
                try:
                    with open(p, "r", encoding="utf-8") as f:
                        data = json.load(f)
                        if data and data.get("bot_token"):
                            # 旧文件没有 connected_at 时，用文件修改时间兜底
                            if "connected_at" not in data:
                                try:
                                    data["connected_at"] = p.stat().st_mtime
                                except OSError:
                                    data["connected_at"] = 0
                            # 恢复离线游标与各会话 context_token
                            if data.get("context_tokens") and isinstance(data["context_tokens"], dict):
                                self.context_tokens.update(data["context_tokens"])
                            if data.get("get_updates_buf"):
                                self.get_updates_buf = str(data["get_updates_buf"])
                            self.credential_source = str(p)
                            if self._resolved(p) != self._resolved(self.creds_file):
                                logger.info("已从历史路径恢复微信凭证：%s", p)
                            return data
                except Exception as e:
                    logger.warning(f"读取微信凭证失败 ({p}): {e}")
        return None

    def _verify_saved_credentials(self, expected: dict[str, Any]) -> bool:
        """回读校验：文件存在、可解析且 bot_token 与内存一致。"""
        try:
            with open(self.creds_file, "r", encoding="utf-8") as f:
                on_disk = json.load(f)
        except Exception as e:
            self.last_save_error = f"回读失败: {e}"[:200]
            logger.error(f"微信凭证回读失败 ({self.creds_file}): {e}")
            return False
        if not isinstance(on_disk, dict) or on_disk.get("bot_token") != expected.get("bot_token"):
            self.last_save_error = "回读校验不一致: bot_token 缺失或不同"
            logger.error(f"微信凭证回读校验失败 ({self.creds_file})：落盘内容与内存不一致。")
            return False
        return True

    def save_credentials(self, creds: dict[str, Any]) -> bool:
        # 补时间戳：没有 connected_at 的旧格式凭证按当前时间算，
        # 避免 is_connected() 误判为过期。
        if "connected_at" not in creds:
            creds = {**creds, "connected_at": time.time()}
        creds = dict(creds)
        if "get_updates_buf" not in creds:
            creds["get_updates_buf"] = getattr(self, "get_updates_buf", "")
        else:
            self.get_updates_buf = str(creds["get_updates_buf"])
        if "context_tokens" not in creds:
            creds["context_tokens"] = dict(self.context_tokens)
        else:
            self.context_tokens.update(creds["context_tokens"])

        self.credentials = creds
        # 统一保存至单处（self.creds_file），原子写入 + 回读校验
        try:
            self.creds_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.creds_file.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(creds, f, ensure_ascii=False, indent=2)
            tmp.replace(self.creds_file)
        except Exception as e:
            self.last_save_error = f"写入失败: {e}"[:200]
            logger.error(f"保存微信凭证失败 ({self.creds_file}): {e}")
            return False

        if not self._verify_saved_credentials(creds):
            # 落盘不可信时保留历史文件，避免把最后的可恢复凭证一起清掉
            return False
        self.last_save_error = ""
        self.credential_source = str(self.creds_file)

        # 仅在规范文件确认落盘后，再清理历史冗余路径
        for lp in self._legacy_credential_paths():
            try:
                if lp.exists():
                    lp.unlink(missing_ok=True)
            except Exception:
                pass
        logger.info("微信凭证已安全持久化到本地。")
        return True

    def clear_credentials(self):
        with self._lock:
            self.credentials = None
            self.credential_source = ""
            all_candidates = [self.creds_file, *self._legacy_credential_paths()]
            for p in all_candidates:
                try:
                    if p.exists():
                        p.unlink(missing_ok=True)
                except Exception as e:
                    logger.warning(f"清除凭证文件失败 ({p}): {e}")
            self.running = False

    def get_status(self) -> dict[str, Any]:
        """获取当前通道运行状态。"""
        connected = self.is_connected()
        token_expired = self.is_token_expired()
        has_qr = bool(self.active_qr and not connected)
        has_token = bool(self.credentials and self.credentials.get("bot_token"))
        connected_at = float(self.credentials.get("connected_at") or 0) if has_token else 0.0
        expires_at = (connected_at + self.token_ttl_sec) if connected_at else 0.0
        remaining_sec = max(0.0, expires_at - time.time()) if expires_at else 0.0
        expires_soon = bool(
            has_token and not token_expired
            and self.token_warn_sec > 0 and remaining_sec <= self.token_warn_sec
        )

        def _scrub(msg: str) -> str:
            if msg and self.vault and hasattr(self.vault, "scrub"):
                try:
                    return self.vault.scrub(msg)
                except Exception:
                    return msg
            return msg

        last_error = _scrub(self.client.last_send_error or self.client.last_poll_error)
        last_save_error = _scrub(self.last_save_error)
        return {
            "connected": connected,
            "token_expired": token_expired,
            "credential_missing": not has_token,
            "credential_file_exists": self.creds_file.exists(),
            "credential_source": self.credential_source,
            "expires_at": expires_at or None,
            "remaining_hours": round(remaining_sec / 3600, 2),
            "expires_soon": expires_soon,
            "token_ttl_hours": round(self.token_ttl_sec / 3600, 2),
            "token_warn_hours": round(self.token_warn_sec / 3600, 2),
            "bot_id": self.credentials.get("ilink_bot_id", "") if self.credentials else "",
            "user_id": self.credentials.get("ilink_user_id", "") if self.credentials else "",
            "has_active_qr": has_qr,
            "qrcode_url": self.active_qr.get("qrcode_img_content", "") if has_qr else "",
            "qr_image_exists": self.qr_img_path.exists(),
            "last_error": last_error,
            "last_error_source": self.client.last_error_source if last_error else "",
            "last_error_at": self.client.last_error_at or None,
            "last_save_error": last_save_error,
        }

    def start_qr_login(self, force: bool = False) -> dict[str, Any]:
        """发起微信扫码绑定流程，返回二维码链接并启动轮询。"""
        with self._lock:
            if not force and self.is_connected():
                return {
                    "status": "already_connected",
                    "message": "微信已绑定连接，无需重复扫码。",
                }

            # 1. 向腾讯服务拉取二维码
            res = self.client.fetch_qrcode()
            self.active_qr = res
            qr_url = res.get("qrcode_img_content", "")

            # 2. 生成本地 PNG 二维码图片供 Web 展示或用户扫描
            try:
                import qrcode
                img = qrcode.make(qr_url)
                img.save(str(self.qr_img_path))
            except Exception as e:
                logger.warning(f"生成二维码图片失败: {e}")

            # 3. 启动后台线程长轮询直到确认
            if not self._login_thread or not self._login_thread.is_alive():
                self._login_thread = threading.Thread(
                    target=self._poll_login_worker,
                    args=(res.get("qrcode"),),
                    daemon=True,
                )
                self._login_thread.start()

            return {
                "status": "waiting_scan",
                "qrcode": res.get("qrcode"),
                "qrcode_url": qr_url,
                "qr_image_path": str(self.qr_img_path),
            }

    def trigger_auto_renewal(self, user_id: str | None = None, reason: str = "expiring_soon") -> dict[str, Any]:
        """主动或临期自动拉取最新授权二维码，并直接下发至手机微信供用户长按扫码续期。"""
        with self._lock:
            creds = self.credentials or {}
            token = creds.get("bot_token")
            target_user = user_id or creds.get("ilink_user_id")
            base_url = creds.get("baseurl") or FIXED_BASE_URL

            if not token or not target_user:
                logger.warning("无法触发微信续期：缺失有效 token 或目标 user_id。")
                return {"status": "error", "message": "未连接或缺失用户ID"}

            try:
                res = self.client.fetch_qrcode()
            except Exception as e:
                logger.warning("获取微信续期二维码异常: %s", e)
                return {"status": "error", "message": f"获取二维码失败: {e}"}

            qrcode_str = res.get("qrcode")
            qr_url = res.get("qrcode_img_content", "")
            if not qrcode_str or not qr_url:
                logger.warning("获取微信续期二维码失败：%s", res)
                return {"status": "error", "message": "获取二维码失败"}

            self.active_qr = res

            # 保存二维码图片（专用续约图片，并同步覆盖 qr_img_path）
            renewal_qr_path = self.data_dir / "weixin_renewal_qr.png"
            try:
                import qrcode
                img = qrcode.make(qr_url)
                img.save(str(renewal_qr_path))
                img.save(str(self.qr_img_path))
            except Exception as qr_err:
                logger.warning("生成续期二维码图片失败: %s", qr_err)
                return {"status": "error", "message": f"生成二维码图片失败: {qr_err}"}

            # 启动或重启轮询线程
            self._login_thread = threading.Thread(
                target=self._poll_login_worker,
                args=(qrcode_str,),
                daemon=True,
            )
            self._login_thread.start()

        # 异步通过已有可用通道向目标用户的微信发送二维码图片与指引说明
        ctx_token = self.context_tokens.get(target_user)
        try:
            self.client.send_image(
                token=token,
                to_user_id=target_user,
                image_path=str(renewal_qr_path),
                context_token=ctx_token,
                base_url=base_url,
            )
        except Exception as img_err:
            logger.warning("下发微信续期二维码图片失败: %s", img_err)

        connected_at = float(creds.get("connected_at") or 0)
        remaining_h = max(0.0, connected_at + self.token_ttl_sec - time.time()) / 3600
        hint_text = (
            f"⚠️【微信授权临期续约指引】\n"
            f"● 当前授权剩余约 {remaining_h:.1f} 小时；\n"
            f"● 为避免到期后任务中断，已为您自动生成上方续约二维码。\n\n"
            f"👉 操作指引：\n"
            f"手机微信长按上方二维码，选择「识别图中二维码」确认授权，即可自动顺延 72 小时！\n"
            f"（两端无需重复点击，随时在微信回复「续期」可重新获取二维码）"
        )
        try:
            self.client.send_message(
                token=token,
                to_user_id=target_user,
                from_user_id=creds.get("ilink_bot_id") or "",
                text=hint_text,
                context_token=ctx_token,
                base_url=base_url,
            )
        except Exception as txt_err:
            logger.warning("下发微信续期指引文本失败: %s", txt_err)

        logger.info("已成功生成续期二维码并推送到用户 (%s) 微信端 (reason=%s)。", target_user, reason)
        return {
            "status": "waiting_scan",
            "qrcode": qrcode_str,
            "qrcode_url": qr_url,
            "qr_image_path": str(renewal_qr_path),
        }

    def _poll_login_worker(self, qrcode_str: str):
        """后台轮询扫码状态线程。"""
        logger.info("开始轮询微信 ClawBot 扫码绑定状态...")
        curr_base = FIXED_BASE_URL
        deadline = time.time() + 480  # 最长 8 分钟

        while time.time() < deadline:
            if not self.active_qr or self.active_qr.get("qrcode") != qrcode_str:
                break
            try:
                st = self.client.poll_qrcode_status(qrcode_str, base_url=curr_base, timeout_sec=35.0)
                status = st.get("status")

                if status == "scaned":
                    logger.info("用户已扫描二维码，等待手机确认...")
                    if self.on_event:
                        self.on_event("weixin_login_progress", {"status": "scaned"})

                elif status == "scaned_but_redirect":
                    redir = st.get("redirect_host")
                    if redir:
                        curr_base = f"https://{redir}"
                        logger.info(f"微信机房重定向至: {curr_base}")

                elif status == "confirmed":
                    bot_token = st.get("bot_token")
                    bot_id = st.get("ilink_bot_id")
                    user_id = st.get("ilink_user_id")
                    base_url = st.get("baseurl") or curr_base

                    is_renewal = bool(self.credentials and self.credentials.get("bot_token"))

                    creds = {
                        "bot_token": bot_token,
                        "ilink_bot_id": bot_id,
                        "ilink_user_id": user_id,
                        "baseurl": base_url,
                        "connected_at": time.time(),
                    }
                    self.save_credentials(creds)
                    self.active_qr = None
                    self._expired_logged_for = None
                    self._soon_logged_for = None
                    self._auto_renewal_sent_for = None
                    logger.info(f"✅ 微信 ClawBot 成功{'续期' if is_renewal else '绑定'}！用户: {user_id}")

                    if self.on_event:
                        self.on_event("weixin_login_progress", {"status": "confirmed", "user_id": user_id})

                    if is_renewal:
                        renew_msg = (
                            "🎉 微信通道已成功无感续期！\n\n"
                            "● 授权有效期已从当前时间顺延 72 小时；\n"
                            "● 后续如需续期，可随时在微信直接回复「续期」获取二维码；\n"
                            "● 手机电脑两端无需重复点击，任务可继续无缝执行。"
                        )
                        try:
                            self.client.send_message(
                                token=bot_token,
                                to_user_id=user_id,
                                from_user_id="",
                                text=renew_msg,
                                base_url=base_url,
                            )
                        except Exception as e:
                            logger.warning(f"发送续期确认消息失败: {e}")
                    else:
                        welcome_msg = (
                            "🎉 AlterEgo 桌面智能体与微信连接成功！\n\n"
                            "💡 使用技巧：\n"
                            "1. 在此可直接发送任务指令控制电脑（如「打开 Clash」）；\n"
                            "2. 当电脑执行敏感操作触发授权时，系统会自动发通知到微信；\n"
                            "3. 收到授权卡后，回复「1」仅本次、「2」本会话同目标、「3」始终同目标，无需操作电脑键鼠！"
                        )
                        try:
                            self.client.send_message(
                                token=bot_token,
                                to_user_id=user_id,
                                from_user_id="",
                                text=welcome_msg,
                                base_url=base_url,
                            )
                        except Exception as e:
                            logger.warning(f"发送欢迎消息失败: {e}")

                    # 启动消息循环
                    self.start_message_loop()
                    return

                elif status == "expired":
                    logger.info("二维码已过期，停止本轮轮询。")
                    self.active_qr = None
                    if self.on_event:
                        self.on_event("weixin_login_progress", {"status": "expired"})
                    return

            except Exception as e:
                logger.warning(f"轮询异常: {e}")

            time.sleep(1.0)

    def start_message_loop(self):
        """启动后台消息长轮询线程。"""
        with self._lock:
            if self.running and self._loop_thread and self._loop_thread.is_alive():
                return
            self.running = True

        if not self._loop_thread or not self._loop_thread.is_alive():
            self._loop_thread = threading.Thread(
                target=self._message_loop_worker,
                daemon=True,
            )
            self._loop_thread.start()

    def stop_message_loop(self):
        with self._lock:
            self.running = False

    def _message_loop_worker(self):
        """持续消费来自微信的长轮询消息。"""
        logger.info("微信 ClawBot 消息后台服务已启动。")
        get_buf = getattr(self, "get_updates_buf", "") or (self.credentials.get("get_updates_buf", "") if self.credentials else "")
        backoff = 1.0

        while self.running and self.is_connected():
            creds = self.credentials or {}
            token = creds.get("bot_token")
            bot_id = creds.get("ilink_bot_id")
            base_url = creds.get("baseurl") or FIXED_BASE_URL

            if not token:
                break

            # 周期性临期自动自愈检查
            self._check_auto_renewal()

            try:
                res = self.client.get_updates(
                    token=token,
                    base_url=base_url,
                    get_updates_buf=get_buf,
                    timeout_sec=35.0,
                )
                backoff = 1.0  # 成功，重置退避时间

                is_error = (res.get("ret") is not None and res.get("ret") != 0) or (
                    res.get("errcode") is not None and res.get("errcode") != 0
                )
                if not is_error:
                    new_buf = res.get("get_updates_buf")
                    if new_buf and new_buf != get_buf:
                        get_buf = new_buf
                        self.get_updates_buf = new_buf
                        if self.credentials:
                            self.save_credentials({**self.credentials, "get_updates_buf": new_buf, "context_tokens": self.context_tokens})
                    msgs = res.get("msgs", [])
                    for msg in msgs:
                        self._handle_inbound_message(msg, token, bot_id, base_url)
                else:
                    err_code = res.get("errcode") if res.get("errcode") is not None else res.get("ret")
                    err_msg = res.get("errmsg") or ""
                    if err_code == -14:  # STALE_TOKEN / session timeout
                        logger.warning("微信 token 已失效 (session timeout)，需重新扫码绑定。")
                        self.clear_credentials()
                        break
                    logger.warning(f"get_updates 返回异常: code={err_code}, errmsg={err_msg}")
                    time.sleep(2.0)

            except Exception as e:
                logger.warning(f"微信长轮询发生网络异常: {e}，将在 {backoff:.1f} 秒后重试")
                time.sleep(backoff)
                backoff = min(backoff * 1.5, 30.0)

        logger.info("微信 ClawBot 消息后台服务已停止。")
        with self._lock:
            self.running = False

    def _handle_inbound_message(self, msg: dict[str, Any], token: str, bot_id: str, base_url: str):
        """处理单条微信消息。支持免键鼠审批联动与任务执行。"""
        # 入站消息去重，防止网络重试或轮询重叠导致单条指令被重复执行/重复显示
        msg_id = (
            str(msg.get("message_id") or "")
            or str(msg.get("msg_id") or "")
            or str(msg.get("client_id") or "")
            or str(msg.get("seq") or "")
            or str(msg.get("msgseq") or "")
        )
        now = time.time()
        with self._processed_inbound_lock:
            if msg_id:
                if msg_id in self._processed_inbound_ids:
                    logger.info("忽略微信重复入站消息 (msg_id=%s)", msg_id)
                    return
                self._processed_inbound_ids[msg_id] = now
                if len(self._processed_inbound_ids) > 2000:
                    self._processed_inbound_ids.popitem(last=False)

        from_user = msg.get("from_user_id")
        context_token = msg.get("context_token")
        if context_token and from_user:
            if self.context_tokens.get(from_user) != context_token:
                self.context_tokens[from_user] = context_token
                if self.credentials:
                    self.save_credentials({**self.credentials, "context_tokens": self.context_tokens, "get_updates_buf": self.get_updates_buf})

        items = msg.get("item_list", [])
        user_texts: list[str] = []
        inbound_images: list[Any] = []
        saved_image_urls: list[str] = []

        for it in items:
            # 1. 提取文字
            text_item = it.get("text_item") or {}
            t = (text_item.get("text") or "").strip()
            if t:
                user_texts.append(t)

            # 2. 提取并解密图片素材（用户发送的截图、照片）
            image_item = it.get("image_item") or {}
            if image_item or it.get("type") == 2:
                media = image_item.get("media") or {}
                param = media.get("encrypt_query_param") or image_item.get("encrypt_query_param") or ""
                aes_key = media.get("aes_key") or image_item.get("aeskey") or image_item.get("aes_key") or ""
                if param and aes_key:
                    try:
                        raw_bytes = self.client.download_and_decrypt_image(param, aes_key)
                        if raw_bytes:
                            import uuid
                            upload_dir = self.data_dir.parent / "uploads"
                            upload_dir.mkdir(parents=True, exist_ok=True)
                            fname = f"wx_recv_{int(time.time()*1000)}_{uuid.uuid4().hex[:6]}.jpg"
                            fpath = upload_dir / fname
                            fpath.write_bytes(raw_bytes)

                            from agent.models import ImagePart
                            inbound_images.append(ImagePart(data=raw_bytes, mime="image/jpeg"))
                            saved_image_urls.append(f"/uploads/{fname}")
                            logger.info("已成功下载并解密来自微信用户 (%s) 的图片素材: %s", from_user, fpath)
                    except Exception as img_err:
                        logger.warning("处理微信入站图片素材异常: %s", img_err)

        user_text = "\n".join(user_texts).strip()
        if not user_text and inbound_images:
            user_text = "请查看我发送的这张图片/素材，并进行分析处理。"

        if not user_text and not inbound_images:
            return

        # 若无全局唯一消息 ID，针对同一用户在 3 秒内的瞬时相同指令进行防抖去重
        if user_text:
            burst_key = f"{from_user}:{user_text}"
            with self._processed_inbound_lock:
                last_burst = self._processed_inbound_ids.get(burst_key, 0.0)
                if now - last_burst < 3.0:
                    logger.info("忽略微信瞬时重复文本消息防抖: %s", burst_key[:30])
                    return
                self._processed_inbound_ids[burst_key] = now
                if len(self._processed_inbound_ids) > 2000:
                    self._processed_inbound_ids.popitem(last=False)

        logger.info(f"收到来自微信用户 ({from_user}) 的消息: text={user_text!r}, images={len(inbound_images)}")

        # 1. 优先检查是否是对待审批卡片的回复（1/同意 或 0/拒绝）
        if self._check_and_resolve_approval(user_text, token, from_user, bot_id, base_url, context_token):
            return

        # 1.2 检查是否是对人工接管请求的回复（完成/好了/扫完了 或 取消）
        if self._check_and_resolve_takeover(user_text, token, from_user, bot_id, base_url, context_token):
            return

        # 1.5 快捷重置会话指令
        if user_text.lower() in ["重置", "新会话", "/reset", "reset", "清空"]:
            import uuid
            self.weixin_session_id = f"s-wx-{uuid.uuid4().hex[:8]}"
            if hasattr(self, "orch") and self.orch:
                self.orch.session_id = self.weixin_session_id
                if hasattr(self.orch, "reset_cancel"):
                    self.orch.reset_cancel()
            self.client.send_message(
                token,
                to_user_id=from_user,
                text="✨ 会话已成功重置为全新净室状态！所有上下文已清空，您可以开始全新测试。",
                from_user_id=bot_id,
                base_url=base_url,
                context_token=context_token,
            )
            return

        # 1.6 快捷停止/取消当前任务指令
        if user_text.strip().lower() in ["停止", "取消", "停止任务", "中止", "中止任务", "退出任务", "/stop"]:
            if getattr(self.orch, "is_running", None) is True:
                if hasattr(self.orch, "request_stop"):
                    self.orch.request_stop()
                elif hasattr(self.orch, "cancel"):
                    self.orch.cancel()
                self.client.send_message(
                    token,
                    to_user_id=from_user,
                    text="🛑 已收到中止指令，正在停止当前正在执行的任务...",
                    from_user_id=bot_id,
                    base_url=base_url,
                    context_token=context_token,
                )
                return

        # 1.7 快捷微信授权续期指令
        if user_text.strip().lower() in [
            "续期", "续约", "重新绑定", "更新凭证", "获取二维码", "生成二维码", "微信续期", "/renew"
        ]:
            threading.Thread(
                target=self.trigger_auto_renewal,
                kwargs={"user_id": from_user, "reason": "user_requested"},
                daemon=True,
            ).start()
            return

        # 2. 常规 Agent 任务执行（携带图片素材与文本）
        self._dispatch_agent_task(
            user_text,
            token,
            from_user,
            bot_id,
            base_url,
            context_token,
            images=inbound_images,
            image_urls=saved_image_urls,
        )

    def _check_and_resolve_approval(
        self,
        text: str,
        token: str,
        user_id: str,
        bot_id: str,
        base_url: str,
        context_token: str | None,
    ) -> bool:
        """检查是否有待审批事项，并支持通过微信数字/指令决断。

        user_id 必须是发消息的人类用户（msg.from_user_id），审批卡在
        notify_approval 时也是按这个 id 绑定的；机器人 id 只用于发送。
        """
        if not self.approval_mgr:
            return False

        pending_cards = getattr(self.approval_mgr, "_pending", {})
        if not pending_cards and user_id not in self._active_approval_for_user:
            return False

        approved_tokens = {"1", "同意", "yes", "y", "ok", "确认", "通过", "批准", "行", "准"}
        session_tokens = {"2", "本会话", "会话同意", "本会话同意"}
        always_tokens = {"3", "始终", "始终同意", "永久同意"}
        rejected_tokens = {"0", "拒绝", "no", "n", "取消", "驳回", "不", "别", "不行"}

        cleaned = text.strip().lower()
        all_tokens = approved_tokens | session_tokens | always_tokens | rejected_tokens
        if cleaned not in all_tokens:
            return False

        is_approved = cleaned not in rejected_tokens
        scope = ("session" if cleaned in session_tokens
                 else "always" if cleaned in always_tokens else "once")
        # 严格绑定发送者与待决卡片（B3-06），杜绝误批其他用户或桌面会话卡片
        target_aid = None
        target_card = None
        stale_mapping = False
        with getattr(self.approval_mgr, "_lock"):
            candidate_aid = self._active_approval_for_user.get(user_id)
            if candidate_aid:
                p = pending_cards.get(candidate_aid)
                if p is not None and p.get("decision") is None:
                    target_aid = candidate_aid
                    target_card = p.get("card")
                else:
                    stale_mapping = True
            if not target_aid:
                # 匹配显式绑定该微信用户的待决卡片（后来推送覆盖了映射时兜底）
                for aid, p in pending_cards.items():
                    c = p.get("card")
                    if getattr(c, "target_user", "") == user_id and p.get("decision") is None:
                        target_aid = aid
                        target_card = c
                        break

        if target_aid:
            self._active_approval_for_user.pop(user_id, None)
            action_name = getattr(target_card, "action_cn", "") or getattr(target_card, "action", "操作")
            high_risk_once = bool(is_approved and scope == "always"
                                  and getattr(target_card, "risk", "") == "L3")
            effective_scope = "once" if high_risk_once else scope
            result = self.approval_mgr.resolve_card(
                target_aid, approved=is_approved, scope=effective_scope)
            if not isinstance(result, dict) or not result.get("ok"):
                reply = "ℹ️ 这条审批已被处理，无需重复操作。"
            else:
                card_scope = getattr(target_card, "scope_key", "")
                if effective_scope == "session" and "workspace" in card_scope:
                    scope_label = "本会话工作区同类操作"
                else:
                    scope_label = {"once": "本次", "session": "本会话相同目标", "always": "始终相同目标"}[effective_scope]
                if high_risk_once:
                    scope_label = "本次（高风险不允许始终授权）"
                reply = (
                    f"✅ 已通过{scope_label}授权！Agent 正在电脑端继续执行：{action_name}"
                    if is_approved
                    else f"❌ 已拒绝执行该操作 ({action_name})，Agent 将调整执行路径。"
                )
            self._send_approval_reply(
                token, user_id, base_url, context_token, reply,
                target_card, text, is_approved)
            return True

        if stale_mapping:
            # 卡片已在电脑端处理，映射还留着：明确告知，绝不把 "1" 当新任务派发
            self._active_approval_for_user.pop(user_id, None)
            self._send_approval_reply(
                token, user_id, base_url, context_token,
                "ℹ️ 这条审批已在电脑端处理，无需重复操作。", None, text, is_approved)
            return True

        return False

    def _send_approval_reply(
        self,
        token: str,
        user_id: str,
        base_url: str,
        context_token: str | None,
        reply: str,
        card: Any,
        raw_text: str,
        is_approved: bool,
    ):
        try:
            self.client.send_message(
                token=token,
                to_user_id=user_id,
                from_user_id="",
                text=reply,
                context_token=context_token,
                base_url=base_url,
            )
        except Exception as e:
            self._log_runtime_error("weixin_approval_reply_error", e, session_id=getattr(card, "session_id", "") or "")

        # 同步微信审批决断至前端 UI，并带上归属会话，避免串台
        if self.on_event:
            sid = getattr(card, "session_id", "") or ""
            try:
                self.on_event("message", {
                    "id": f"msg_wx_u_{int(time.time() * 1000)}",
                    "type": "user",
                    "role": "user",
                    "content": f"📱 [微信用户] {raw_text.strip()} ({'同意授权' if is_approved else '拒绝授权'})",
                    "tool_calls": [],
                    "created_at": time.strftime("%H:%M", time.localtime()),
                    "session_id": sid,
                })
                self.on_event("message", {
                    "id": f"msg_wx_a_{int(time.time() * 1000)}",
                    "type": "assistant_final",
                    "role": "agent",
                    "content": reply,
                    "tool_calls": [],
                    "created_at": time.strftime("%H:%M", time.localtime()),
                    "session_id": sid,
                })
            except Exception as e:
                self._log_runtime_error("weixin_approval_event_error", e, session_id=sid)
            if sid:
                self._emit_session_activity(sid, created=False)

    def _check_and_resolve_takeover(
        self,
        text: str,
        token: str,
        user_id: str,
        bot_id: str,
        base_url: str,
        context_token: str | None,
    ) -> bool:
        """检查是否有待处理的人工接管，并支持通过微信指令完成/取消接管。"""
        mgr = getattr(self, "takeover_mgr", None)
        if not mgr:
            try:
                from agent.takeover import get_takeover_manager
                mgr = get_takeover_manager()
            except Exception:
                mgr = None

        if not mgr:
            return False

        completed_tokens = {
            "完成", "好了", "已完成", "搞定", "扫完了", "弄好了",
            "好了继续", "ok", "done", "8", "办好了", "登好了", "已扫码", "扫了", "继续", "完成接管"
        }
        cancel_tokens = {
            "取消", "取消接管", "中止", "中止接管", "放弃", "放弃接管", "退出", "cancel"
        }

        cleaned = text.strip().lower()
        all_tokens = completed_tokens | cancel_tokens
        if cleaned not in all_tokens:
            return False

        task_id = self._active_takeover_for_user.get(user_id)
        if not task_id:
            # 容错：如果 TakeoverManager 中有且仅有一个 active 接管，且用户回复完成/取消，自动关联
            try:
                with getattr(mgr, "_lock"):
                    active_tids = [
                        tid for tid, r in getattr(mgr, "_requests", {}).items()
                        if getattr(r, "status", "") == "active"
                    ]
                if len(active_tids) == 1:
                    task_id = active_tids[0]
            except Exception:
                pass

        if not task_id:
            return False

        # 检查接管任务在 TakeoverManager 中的实际状态
        st = mgr.get_status(task_id) if hasattr(mgr, "get_status") else {}
        current_status = st.get("status")

        if current_status != "active":
            # 该接管已在电脑端或页内完成/取消
            self._active_takeover_for_user.pop(user_id, None)
            self._active_takeovers.pop(task_id, None)
            reply = "ℹ️ 该人工接管已在电脑端处理，无需重复操作。"
            try:
                self.client.send_message(
                    token=token,
                    to_user_id=user_id,
                    from_user_id="",
                    text=reply,
                    context_token=context_token,
                    base_url=base_url,
                )
            except Exception as e:
                logger.warning(f"发送微信接管状态通知失败: {e}")
            return True

        # 执行决断
        is_completed = cleaned in completed_tokens
        outcome = "completed" if is_completed else "cancelled"
        summary = "微信用户回复确认接管完成" if is_completed else "微信用户回复取消接管"

        self._active_takeover_for_user.pop(user_id, None)
        self._active_takeovers.pop(task_id, None)

        mgr.resolve(task_id, outcome=outcome, summary=summary)

        reply = (
            "✅ 已确认人工接管完成！Agent 正在电脑端恢复自动化执行..."
            if is_completed
            else "❌ 已取消人工接管，Agent 任务已中止。"
        )

        try:
            self.client.send_message(
                token=token,
                to_user_id=user_id,
                from_user_id="",
                text=reply,
                context_token=context_token,
                base_url=base_url,
            )
        except Exception as e:
            self._log_runtime_error("weixin_takeover_reply_error", e)

        # 同步事件到前端 UI，保留微信会话上下文
        if self.on_event:
            sid = getattr(self.orch, "session_id", "") or self.weixin_session_id or ""
            try:
                self.on_event("message", {
                    "id": f"msg_wx_u_{int(time.time() * 1000)}",
                    "type": "user",
                    "role": "user",
                    "content": f"📱 [微信用户] {text.strip()} ({'接管完成' if is_completed else '取消接管'})",
                    "tool_calls": [],
                    "created_at": time.strftime("%H:%M", time.localtime()),
                    "session_id": sid,
                })
                self.on_event("message", {
                    "id": f"msg_wx_a_{int(time.time() * 1000)}",
                    "type": "assistant_final",
                    "role": "agent",
                    "content": reply,
                    "tool_calls": [],
                    "created_at": time.strftime("%H:%M", time.localtime()),
                    "session_id": sid,
                })
            except Exception as e:
                self._log_runtime_error("weixin_takeover_event_error", e, session_id=sid)
            if sid:
                self._emit_session_activity(sid, created=False)

        return True

    def _session_exists(self, sid: str) -> bool:
        if not sid or not self.session_store:
            return False
        try:
            return bool(self.session_store.db.execute(
                "SELECT 1 FROM sessions WHERE session_id=?", (sid,)).fetchone())
        except Exception:
            return False

    def _emit_session_activity(self, sid: str, created: bool, title_hint: str = ""):
        """广播微信会话活动：前端据此刷新会话列表并标记未读。

        微信会话在后台推进，前端只有收到这类事件才会重新拉取会话列表；
        否则要重启/新建会话才能看见微信聊天记录。
        """
        if not sid or not self.on_event:
            return
        try:
            self.on_event("session_created" if created else "session_updated", {
                "id": sid,
                "title": f"微信: {title_hint[:12]}" if created and title_hint else "",
                "source": "weixin",
                "last_ts": int(time.time() * 1000),
            })
        except Exception as e:
            self._log_runtime_error("weixin_session_event_error", e, session_id=sid)

    def _log_runtime_error(self, event: str, exc: Exception, **metadata):
        logger.error("%s (%s)", event, type(exc).__name__)
        if self.tracer:
            try:
                self.tracer.log_event(event, {
                    "error_type": type(exc).__name__, "channel": "weixin", **metadata,
                })
            except Exception:
                logger.error("weixin_runtime_log_write_failed")


    def _record_image_sent(self, to_user: str, img_path: str | Path) -> None:
        """记录已发送给用户的图片路径与时间戳，避免重复回传相同图片。"""
        if not to_user or not img_path:
            return
        try:
            p_str = str(Path(img_path).resolve())
            with self._sent_images_lock:
                if to_user not in self._sent_images:
                    self._sent_images[to_user] = {}
                self._sent_images[to_user][p_str] = time.time()
        except Exception:
            pass

    def _is_image_recently_sent(self, to_user: str, img_path: str | Path, max_age_sec: float = 600.0) -> bool:
        """检查图片是否在最近指定时间内已发送给该微信用户。"""
        if not to_user or not img_path:
            return False
        try:
            p_str = str(Path(img_path).resolve())
            with self._sent_images_lock:
                user_map = self._sent_images.get(to_user, {})
                last_time = user_map.get(p_str)
                if last_time is None:
                    return False
                return (time.time() - last_time) < max_age_sec
        except Exception:
            return False

    def _extract_turn_images(
        self_or_orch: Any,
        orch_or_reply: Any = None,
        reply_or_user: Any = "",
        to_user: str | None = None,
    ) -> list[Path]:
        """提取本回合工具产物或回复文本中的本地图片文件路径并智能去重。支持实例调用与类调用。"""
        import re

        channel: WeixinChannel | None = None
        if isinstance(self_or_orch, WeixinChannel):
            channel = self_or_orch
            orch = orch_or_reply
            reply = str(reply_or_user or "")
            user_target = to_user
        else:
            # 兼容 WeixinChannel._extract_turn_images(fake_orch, reply)
            channel = None
            orch = self_or_orch
            reply = str(orch_or_reply or "")
            user_target = str(reply_or_user) if reply_or_user and isinstance(reply_or_user, str) else to_user

        candidates: list[str] = []

        # 1. 从本轮工具执行结果中提取
        records = getattr(orch, "last_turn_tool_records", None) or []
        for rec in records:
            res = str(rec.get("result") or "")
            for m in re.findall(r'[\w\d_\-\\/:.]+?\.(?:jpg|jpeg|png|webp)', res, re.IGNORECASE):
                candidates.append(m)

        # 2. 从本轮 history 最后的 tool 消息中提取
        history = getattr(orch, "history", None) or []
        for m in reversed(history[-6:]):
            if getattr(m, "role", "") == "tool":
                c = str(getattr(m, "content", "") or "")
                for match in re.findall(r'[\w\d_\-\\/:.]+?\.(?:jpg|jpeg|png|webp)', c, re.IGNORECASE):
                    candidates.append(match)

        # 3. 从最终答复文本中提取
        for m in re.findall(r'!\[.*?\]\(([\w\d_\-\\/:.]+?\.(?:jpg|jpeg|png|webp))\)', reply, re.IGNORECASE):
            candidates.append(m)
        for m in re.findall(r'(?:screenshots|downloads|artifacts|uploads)[\\/][\w\d_\-\\/.]+\.(?:jpg|jpeg|png|webp)', reply, re.IGNORECASE):
            candidates.append(m)

        # 4. 验证存在性并去重
        valid_paths: list[Path] = []
        seen = set()
        root = Path.cwd()

        for cand_str in candidates:
            cand_str = cand_str.strip().strip("'\"()[]<>")
            p = Path(cand_str)
            found: Path | None = None
            if p.is_absolute() and p.exists() and p.is_file():
                found = p.resolve()
            else:
                cp = root / p
                if cp.exists() and cp.is_file():
                    found = cp.resolve()
            if found and found not in seen:
                # 过滤 10 分钟内已经推送过的重复图片（如人工接管二维码/现场快照）
                if channel and user_target and channel._is_image_recently_sent(user_target, found, max_age_sec=600.0):
                    logger.debug("图片 %s 最近已发送给用户 %s，自动去重跳过", found.name, user_target)
                    continue
                seen.add(found)
                valid_paths.append(found)

        # 5. 优化截屏类素材：如果包含多张过程截屏，仅保留最后 1 张最新截屏，避免多步操作连续刷屏
        def _is_screenshot(p: Path) -> bool:
            name = p.name.lower()
            posix = p.as_posix().lower()
            return (
                "screenshot" in posix
                or "shot_" in name
                or "takeover" in name
                or "desktop_shot" in name
                or "/screenshots/" in posix
                or "\\screenshots\\" in posix
            )

        screenshots = [p for p in valid_paths if _is_screenshot(p)]
        other_images = [p for p in valid_paths if not _is_screenshot(p)]
        if len(screenshots) > 1:
            screenshots = [max(screenshots, key=lambda p: p.stat().st_mtime if p.exists() else 0)]

        final_images = other_images + screenshots
        return final_images[:3]  # 最多 3 张，防刷屏

    def _dispatch_agent_task(
        self,
        user_text: str,
        token: str,
        to_user: str,
        from_user: str,
        base_url: str,
        context_token: str | None,
        images: list[Any] | None = None,
        image_urls: list[str] | None = None,
    ):
        """派发任务给 Orchestrator，并将对话全链路实时同步到前端 UI 与会话数据库。"""
        if not self.orch:
            self.client.send_message(
                token=token,
                to_user_id=to_user,
                from_user_id="",
                text="⚠️ 本地 Agent 引擎未就绪。",
                context_token=context_token,
                base_url=base_url,
            )
            return

        # 0. 中途对话 / 任务执行期间动态插话与知识注入支持
        orch_running = getattr(self.orch, "is_running", None) is True
        if orch_running:
            from agent.models import Message
            user_msg = Message(role="user", content=user_text, images=images or [])
            injected = False
            try:
                injected = self.orch.inject_user_message(user_msg)
            except Exception as exc:
                logger.warning(f"注入微信中途消息失败: {exc}")

            if injected:
                sid = getattr(self.orch, "session_id", None) or self.weixin_session_id
                # 尝试唤醒可能正在等待人工接管的等待点
                try:
                    tmgr = getattr(self, "takeover_mgr", None)
                    if not tmgr:
                        from agent.takeover import get_takeover_manager
                        tmgr = get_takeover_manager()
                    with getattr(tmgr, "_lock"):
                        active_tids = [
                            tid for tid, r in getattr(tmgr, "_requests", {}).items()
                            if getattr(r, "status", "") == "active"
                        ]
                    for tid in active_tids:
                        tmgr.resolve(tid, outcome="completed", summary=f"微信用户中途补充指令：{user_text[:50]}")
                except Exception as e:
                    logger.warning(f"Wake takeover on weixin steer failed: {e}")

                # 持久化到会话历史
                if sid and self.session_store:
                    try:
                        cur_hist = self.session_store.load_history(sid)
                        cur_hist.append(user_msg)
                        self.session_store.save_history(sid, cur_hist)
                    except Exception as e:
                        logger.warning(f"Failed to save weixin steer to store: {e}")

                # 广播到前端 UI
                if self.on_event:
                    msg_item = {
                        "id": f"msg_wx_u_{int(time.time() * 1000)}",
                        "type": "user",
                        "role": "user",
                        "content": f"📱 [微信用户中途补充] {user_text}",
                        "tool_calls": [],
                        "created_at": time.strftime("%H:%M", time.localtime()),
                        "session_id": sid or "",
                    }
                    if image_urls:
                        msg_item["images"] = list(image_urls)
                    self.on_event("message", msg_item)

                # 立即向微信回复确认回执，不阻塞微信用户
                steer_reply = (
                    f"💡 已收到你的中途补充信息：\n"
                    f"「{user_text}」\n\n"
                    f"已实时同步给正在执行中的任务，Agent 将在下一步执行中结合该信息继续推进。"
                )
                try:
                    self.client.send_message(
                        token=token,
                        to_user_id=to_user,
                        from_user_id="",
                        text=steer_reply,
                        context_token=context_token,
                        base_url=base_url,
                    )
                except Exception as e:
                    logger.warning(f"发送微信中途补充回执失败: {e}")
                return

        def _run():
            with self.turn_lock:
                previous_session = getattr(self.orch, "session_id", None)
                previous_callback = getattr(self.orch, "on_history", None)
                previous_event = getattr(self.orch, "on_event", None)
                try:
                    _run_locked(previous_event)
                finally:
                    self.orch.on_event = previous_event
                    self.orch.on_history = previous_callback
                    self.orch.session_id = previous_session

        def _run_locked(previous_event):
            from agent.models import Message
            from agent.state_text import tool_summary, result_summary

            sid = self.weixin_session_id
            history_ready = self.session_store is None
            self.orch.on_history = None
            if self.session_store is not None:
                # A failed load must never reuse another session's live history.
                self.orch.history = []
            try:
                # 1. 显式绑定或创建独立微信会话（B3-06），杜绝窃取桌面会话
                if not sid and self.session_store:
                    sid = self.session_store.new_session(f"微信: {user_text[:12] or to_user}")
                    self.weixin_session_id = sid
                self.orch.session_id = sid or f"weixin:{to_user}"

                # 2. Bind persistence only after the intended history was loaded.
                if sid and self.session_store:
                    self.orch.history = self.session_store.load_history(sid)
                    history_ready = True
                    self.orch.on_history = (
                        lambda history, session_id=sid: self.session_store.save_history(
                            session_id, history)
                    )

                # 3. Broadcast the accepted user message.
                if self.on_event:
                    msg_item = {
                        "id": f"msg_wx_u_{int(time.time() * 1000)}",
                        "type": "user",
                        "role": "user",
                        "content": f"📱 [微信用户] {user_text}",
                        "tool_calls": [],
                        "created_at": time.strftime("%H:%M", time.localtime()),
                        "session_id": sid or "",
                    }
                    if image_urls:
                        msg_item["images"] = list(image_urls)
                    self.on_event("message", msg_item)

                user_msg = Message(role="user", content=user_text, images=images or [])
                self.orch.history.append(user_msg)
                if sid and self.session_store:
                    created = not self._session_exists(sid)
                    self.session_store.save_history(sid, self.orch.history)
                    if created:
                        # save_history 的兜底标题取首条消息，对微信会话不够辨识，
                        # 首次落库后统一改成「微信: 」前缀，列表里一眼可辨。
                        self.session_store.update_title(sid, f"微信: {user_text[:12] or to_user}")
                    self._emit_session_activity(sid, created, user_text)
                # The callback is scoped to this turn and never forwards model-supplied
                # text to Weixin. Mark before attempting delivery, including failures.
                active_session_id = self.orch.session_id
                progress_attempted = False
                progress_open = True
                progress_lock = threading.Lock()

                def _on_task_event(event, payload):
                    nonlocal progress_attempted
                    if callable(previous_event):
                        try:
                            previous_event(event, payload)
                        except Exception:
                            # Orchestrator.emit already treats UI callbacks as optional.
                            pass
                    if event != "task_progress" or not isinstance(payload, dict):
                        return
                    with progress_lock:
                        origin_id = user_msg.metadata.get("task_origin_id") or user_msg.id
                        if (not progress_open or progress_attempted
                                or payload.get("stage") != "submitted"
                                or payload.get("session_id") != active_session_id
                                or self.orch.session_id != active_session_id
                                or payload.get("task_origin_id") != origin_id):
                            return
                        progress_attempted = True
                        try:
                            result = self.client.send_message(
                                token=token, to_user_id=to_user, from_user_id="",
                                text=_SUBMITTED_RECEIPT, context_token=context_token,
                                base_url=base_url, timeout_sec=_PROGRESS_TIMEOUT_SEC,
                            )
                            if isinstance(result, dict) and result.get("ret") not in (None, 0):
                                raise RuntimeError("Weixin progress delivery rejected")
                        except Exception as progress_exc:
                            self._log_runtime_error(
                                "weixin_progress_delivery_error", progress_exc,
                                session_id=active_session_id,
                            )

                # 4. Agent 核心执行处理。A short synchronous send guarantees the
                # progress receipt finishes before the final reply; no late worker.
                self.orch.on_event = _on_task_event
                try:
                    handle_input = user_msg if images else user_text
                    raw_reply = self.orch.handle(handle_input)
                finally:
                    with progress_lock:
                        progress_open = False
                reply = raw_reply.strip() if raw_reply else "本轮未生成回复，请查看任务状态。"
                if self.vault:
                    reply = self.vault.scrub(reply)

                # 5. 持久化最新会话历史
                if sid and self.session_store:
                    try:
                        self.session_store.save_history(sid, self.orch.history)
                        self._emit_session_activity(sid, created=False)
                    except Exception as _e:
                        self._log_runtime_error("weixin_history_save_error", _e, session_id=sid)

                # 6. 获取本轮工具调用信息
                tool_calls = []
                if hasattr(self.orch, "last_turn_tool_records"):
                    for rec in self.orch.last_turn_tool_records:
                        rec_copy = dict(rec)
                        rec_copy["summary"] = tool_summary(rec.get("tool", ""), rec.get("args"))
                        rec_copy["result_summary"] = result_summary(rec.get("result", ""), max_len=60)
                        tool_calls.append(rec_copy)

                # 7. 实时向前端 UI 广播 Agent 的最终答复
                if self.on_event:
                    self.on_event("message", {
                        "id": f"msg_wx_a_{int(time.time() * 1000)}",
                        "type": "assistant_final" if reply else "tool_step",
                        "role": "agent",
                        "content": reply,
                        "tool_calls": tool_calls,
                        "status": getattr(self.orch, "last_turn_status", "done"),
                        "created_at": time.strftime("%H:%M", time.localtime()),
                        "session_id": sid or "",
                    })

                # 8. 回传失败只影响消息交付，不能推翻已完成并保存的电脑任务。
                # 8.1 自动回传本回合产出的图片素材（如截图、图像产物等，附带防重复与智能去重过滤）
                try:
                    turn_images = self._extract_turn_images(self.orch, reply, to_user=to_user)
                    for img_p in turn_images:
                        try:
                            self.client.send_image(
                                token=token,
                                to_user_id=to_user,
                                image_path=img_p,
                                context_token=context_token,
                                base_url=base_url,
                            )
                            self._record_image_sent(to_user, img_p)
                            logger.info("已将任务产物图片 (%s) 发送至微信用户 %s", img_p, to_user)
                        except Exception as img_err:
                            logger.warning("发送任务产物图片到微信异常: %s", img_err)
                except Exception as ext_err:
                    logger.debug("提取产物图片异常: %s", ext_err)

                # 8.2 发送最终答复文本
                try:
                    self.client.send_message(
                        token=token,
                        to_user_id=to_user,
                        from_user_id="",
                        text=reply,
                        context_token=context_token,
                        base_url=base_url,
                    )
                except Exception as delivery_exc:
                    self._log_runtime_error(
                        "weixin_delivery_error", delivery_exc, session_id=sid or "")
            except Exception as e:
                self._log_runtime_error("weixin_task_error", e, session_id=sid or "")
                # 2026-10-16：AuthenticationError 99% 是 LLM key 无效
                # （openai 包抛的），不是微信 token 问题——微信推送失败
                # 在 notify_approval/send_message 里已单独捕获，不会到这里。
                # 在消息里给出来源提示，避免误判。
                err_type = type(e).__name__
                hint = ""
                if err_type == "AuthenticationError":
                    hint = "（通常是 LLM API key 无效，检查 vault/环境变量）"
                elif err_type in ("APIConnectionError", "Timeout"):
                    hint = "（网络连接问题）"
                err_msg = f"⚠️ 微信任务发生异常（{err_type}）{hint}，本轮未完成，请重试。"
                error_message = Message(role="assistant", content=err_msg)
                self.orch.history.append(error_message)
                self.orch.last_turn_status = "error"
                # A failed load is audited in runtime events, not by overwriting
                # an existing session with an incomplete or unrelated history.
                if history_ready and sid and self.session_store:
                    try:
                        self.session_store.save_history(sid, self.orch.history)
                    except Exception as save_exc:
                        self._log_runtime_error(
                            "weixin_error_history_save_error", save_exc, session_id=sid)
                if self.on_event:
                    try:
                        self.on_event("agent_state", {
                            "state": "error", "detail": err_msg,
                            "model": getattr(getattr(self.orch, "llm", None), "model", ""),
                        })
                        self.on_event("message", {
                            "id": error_message.id,
                            "type": "assistant_final",
                            "role": "agent",
                            "content": err_msg,
                            "tool_calls": [],
                            "status": "error",
                            "created_at": time.strftime("%H:%M", time.localtime()),
                            "session_id": sid or "",
                        })
                    except Exception as event_exc:
                        self._log_runtime_error("weixin_error_event_failed", event_exc)
                try:
                    self.client.send_message(
                        token=token,
                        to_user_id=to_user,
                        from_user_id="",
                        text=err_msg,
                        context_token=context_token,
                        base_url=base_url,
                    )
                except Exception as send_exc:
                    self._log_runtime_error("weixin_error_reply_failed", send_exc)

        threading.Thread(target=_run, daemon=True).start()

    def notify_approval(self, card: Any) -> str:
        """当系统触发敏感操作审批时，主动推送微信卡片提醒，实现免键鼠审批。

        返回推送状态，前端据此在审批卡上显示可见标记，不再静默：
        sent / skipped:not_connected / skipped:no_credentials / failed:<原因>
        """
        if not self.is_connected():
            return "skipped:not_connected"

        creds = self.credentials or {}
        token = creds.get("bot_token")
        bot_id = creds.get("ilink_bot_id")
        user_id = creds.get("ilink_user_id")
        base_url = creds.get("baseurl") or FIXED_BASE_URL
        context_token = self.context_tokens.get(user_id)

        if not token or not user_id or not bot_id:
            return "skipped:no_credentials"

        action_cn = getattr(card, "action_cn", "") or getattr(card, "action", "操作")
        summary_cn = getattr(card, "summary_cn", "") or getattr(card, "detail", "")
        intent_cn = getattr(card, "intent_cn", "") or "推进当前任务"
        risk_level = getattr(card, "risk_level", getattr(card, "risk", "L2"))
        always_line = "" if risk_level == "L3" else "【3】：始终允许相同操作/同一文件\n"
        card_scope = getattr(card, "scope_key", "")
        session_text = "【2】：本会话允许工作区同类操作（不再询问）\n" if "workspace" in card_scope else "【2】：本会话允许相同操作/同一文件\n"

        notice = (
            "🛡️ 【桌面操作授权确认】\n"
            f"● 操作类型：{action_cn}\n"
            f"● 操作概要：{summary_cn}\n"
            f"● 操作目的：{intent_cn}\n"
            f"● 风险等级：{risk_level}\n\n"
            "👉 请在手机微信直接回复：\n"
            "【1】或「同意」：仅本次授权\n"
            f"{session_text}"
            f"{always_line}"
            "【0】或「拒绝」：拒绝操作\n"
            "（注：在微信中确认无需动电脑键鼠，保障桌面自动化坐标绝对精准）"
        )

        # 回执必须能绑定到人：卡片记住推送对象，消息侧按人类用户匹配
        try:
            card.target_user = user_id
        except Exception:
            pass

        try:
            self.client.send_message(
                token=token,
                to_user_id=user_id,
                from_user_id=bot_id,
                text=notice,
                context_token=context_token,
                base_url=base_url,
            )
            aid = getattr(card, "approval_id", None)
            if aid:
                self._active_approval_for_user[user_id] = aid
            logger.info("已将审批申请实时推送到用户手机微信。")
            return "sent"
        except Exception as e:
            logger.warning(f"推送微信审批申请失败: {e}")
            return f"failed:{e}"


    def _on_takeover_manager_event(self, event: str, payload: dict[str, Any]):
        if event == "takeover_request":
            self.notify_takeover(payload)
        elif event == "takeover_update":
            self.on_takeover_resolved(payload)

    def notify_takeover(self, data: dict[str, Any]) -> str:
        """当系统触发人工接管协同（如扫码登录、滑块验证）时，主动推送微信提醒与现场截图。

        返回推送状态：
        sent / skipped:not_connected / skipped:no_credentials / failed:<原因>
        """
        if not self.is_connected():
            return "skipped:not_connected"

        creds = self.credentials or {}
        token = creds.get("bot_token")
        bot_id = creds.get("ilink_bot_id")
        user_id = creds.get("ilink_user_id")
        base_url = creds.get("baseurl") or FIXED_BASE_URL
        context_token = self.context_tokens.get(user_id)

        if not token or not user_id or not bot_id:
            return "skipped:no_credentials"

        task_id = data.get("task_id", "")
        target = data.get("target") or "Chrome"
        reason = data.get("reason") or "需要人工介入协同"
        page_url = data.get("page_url") or ""
        screenshot_path = data.get("screenshot_path") or ""

        # 记录该微信用户的活跃接管映射
        if task_id:
            self._active_takeover_for_user[user_id] = task_id
            self._active_takeovers[task_id] = data

        # 1. 若有截图，尝试优先推送截图图片（供长按直接扫码识别）
        img_sent = False
        resolved_img = None
        if screenshot_path:
            p = Path(screenshot_path)
            if p.is_absolute() and p.exists():
                resolved_img = p
            else:
                for base in [Path.cwd(), self.data_dir.parent, self.data_dir.parent.parent]:
                    cand = base / p
                    if cand.exists():
                        resolved_img = cand
                        break

        if not resolved_img:
            for s_dir in [
                Path("downloads"),
                self.data_dir.parent / "downloads",
                Path("screenshots"),
                self.data_dir.parent / "screenshots",
                Path("artifacts"),
            ]:
                if s_dir.exists() and s_dir.is_dir():
                    recent_imgs = sorted(
                        [f for f in s_dir.rglob("*") if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")],
                        key=lambda x: x.stat().st_mtime,
                        reverse=True
                    )
                    if recent_imgs and (time.time() - recent_imgs[0].stat().st_mtime) < 180:
                        resolved_img = recent_imgs[0]
                        break

        if resolved_img and resolved_img.exists():
            try:
                img_res = self.client.send_image(
                    token=token,
                    to_user_id=user_id,
                    image_path=resolved_img,
                    context_token=context_token,
                    base_url=base_url,
                )
                err_code = self.client._get_err_code(img_res)
                if isinstance(img_res, dict) and err_code == 0:
                    img_sent = True
                    self._record_image_sent(user_id, resolved_img)
                    logger.info("已将人工接管截图发送至微信用户 %s", user_id)
                else:
                    logger.warning("发送人工接管截图未成功 (res=%s)", img_res)
            except Exception as img_err:
                logger.warning("发送微信接管截图异常（将继续发送文字指引）: %s", img_err)

        # 2. 发送文字通知与协同指令说明
        if img_sent:
            qr_hint = "（已在上方发送现场截图，手机微信长按可直接「识别图中二维码」扫码登录）\n"
        else:
            qr_hint = "（现场截图未在手机发送，请直接在电脑端屏幕上扫码登录）\n"
        url_line = f"● 网页地址：{page_url}\n" if page_url else ""
        notice = (
            "⚠️ 【需要人工协助接管】\n"
            f"● 目标应用：{target}\n"
            f"● 介入原因：{reason}\n"
            f"{url_line}"
            f"{qr_hint}\n"
            "👉 操作指引：\n"
            "1. 手机长按上方图片「识别图中二维码」或电脑扫码登录；\n"
            "2. 扫码成功后网页将自动跳转，Agent 会自动感知并恢复任务（两端均无需点击任何按钮）；\n"
            "3. 如遇页面未自动跳转，也可随时在手机微信回复：\n"
            "   【完成】或「好了」：通知 Agent 继续自动化执行\n"
            "   【取消】：中止当前任务"
        )

        try:
            self.client.send_message(
                token=token,
                to_user_id=user_id,
                from_user_id=bot_id,
                text=notice,
                context_token=context_token,
                base_url=base_url,
            )
            logger.info("已将人工接管指引实时推送到用户手机微信。")
            return "sent"
        except Exception as e:
            logger.warning(f"推送微信接管通知失败: {e}")
            return f"failed:{e}"

    def on_takeover_resolved(self, data: dict[str, Any]) -> None:
        """当外部（桌面 UI 或网页横幅）完成接管时，清理关联映射并同步告知微信用户。"""
        task_id = data.get("task_id")
        if not task_id:
            return
        status = data.get("status")
        self._active_takeovers.pop(task_id, None)
        to_notify = []
        for uid, tid in list(self._active_takeover_for_user.items()):
            if tid == task_id:
                to_notify.append(uid)
                self._active_takeover_for_user.pop(uid, None)

        if not self.is_connected() or not to_notify:
            return

        creds = self.credentials or {}
        token = creds.get("bot_token")
        bot_id = creds.get("ilink_bot_id")
        base_url = creds.get("baseurl") or FIXED_BASE_URL
        if not token:
            return

        outcome_cn = "已在电脑端完成" if status == "completed" else "已在电脑端取消"
        tip = f"ℹ️ 提示：人工接管{outcome_cn}，Agent 正在继续执行。"
        for uid in to_notify:
            try:
                self.client.send_message(
                    token=token,
                    to_user_id=uid,
                    from_user_id=bot_id or "",
                    text=tip,
                    context_token=self.context_tokens.get(uid),
                    base_url=base_url,
                )
            except Exception as e:
                logger.debug("推送电脑端接管同步通知失败: %s", e)


if __name__ == "__main__":
    import shutil
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    root_dir = Path(__file__).resolve().parent.parent
    data_dir = root_dir / "data" / "weixin"
    data_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 60)
    print("🚀 AlterEgo 微信 ClawBot 通道启动器")
    print("协议标准：Tencent/openclaw-weixin (iLink Bot Protocol)")
    print("=" * 60)

    # 尝试加载完整 Agent 引擎（Orchestrator 与 ApprovalManager）
    orch = None
    approval_mgr = None
    weixin_cfg: dict[str, Any] = {}
    try:
        from agent.main import load_config, resolve_llm_key, resolve_backup_llm_key
        from agent.llm import LLMClient
        from agent.tools_registry import ToolRegistry
        from agent.context import ContextBuilder
        from agent.orchestrator import Orchestrator
        from agent.approval import ApprovalManager
        from tools import register_all
        from vault import Vault

        cfg = load_config()
        raw_weixin = cfg.get("weixin") if isinstance(cfg, dict) else None
        if isinstance(raw_weixin, dict):
            weixin_cfg = raw_weixin
        vault = Vault.for_machine(root_dir)
        llm_key = resolve_llm_key(vault)
        backup_key = resolve_backup_llm_key(vault)
        llm = LLMClient.from_config(cfg, api_key=llm_key, fallback_api_key=backup_key)
        tools = ToolRegistry()
        register_all(tools, cfg, api_key=backup_key or llm_key)
        approval_mgr = ApprovalManager(db_path=str(root_dir / "approvals.db"))
        ctx = ContextBuilder(max_tokens=cfg.get("context", {}).get("max_context_tokens", 8000))
        orch = Orchestrator(llm=llm, tools=tools, ctx=ctx)
        print("✓ Agent 核心引擎与工具注册表就绪。")
    except Exception as err:
        print(f"⚠️ 以独立通道模式运行 (未注入完整桌面引擎: {err})")

    channel = WeixinChannel(
        data_dir=data_dir,
        orch=orch,
        approval_mgr=approval_mgr,
        token_ttl_sec=_hours_to_sec(weixin_cfg.get("token_ttl_hours")),
        token_warn_sec=_hours_to_sec(weixin_cfg.get("token_warn_hours")),
    )

    if channel.is_connected():
        print(f"\n✅ 微信 ClawBot 已连接！绑定用户 ID: {channel.credentials.get('ilink_user_id')}")
        print("后台长连接运行中，您可以直接在微信中发送指令或等待操作授权。")
    else:
        print("\n⏳ 正在向腾讯微信 iLink 服务器申请绑定二维码...")
        login_res = channel.start_qr_login(force=True)
        qr_url = login_res.get("qrcode_url", "")
        img_path = login_res.get("qr_image_path", "")

        print("\n" + "=" * 60)
        print("📱 请使用手机微信扫码绑定 ClawBot：")
        print("操作步骤：手机微信 ->「我」->「设置」->「插件」->「微信 ClawBot」-> 点击「开始扫一扫」")
        print("🔗 绑定链接：", qr_url)
        print("🖼️ 二维码图片：", img_path)
        print("=" * 60)

        # 复制到脑图产物目录
        artifact_dir = Path(r"C:\Users\YouTube\.gemini\antigravity\brain\dcef2a6d-7416-41e3-ba37-29a4168944b0")
        if artifact_dir.exists() and Path(img_path).exists():
            shutil.copy2(img_path, artifact_dir / "weixin_qr.png")
            print(f"✓ 已将二维码同步至交互视图: {artifact_dir / 'weixin_qr.png'}")

    print("\n通道守护进程运行中... 按 Ctrl+C 退出。\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n正在停止微信通道...")
        channel.stop_message_loop()
        sys.exit(0)

