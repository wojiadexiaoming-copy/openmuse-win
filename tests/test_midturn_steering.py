"""测试任务执行中途中途对话与动态知识注入功能（Mid-Turn Steering）：
1. Orchestrator:
   - 任务运行期间 is_running=True，支持 inject_user_message 注入用户补充消息；
   - 在下一步推理前自动 drain 并拼装为系统级中途提示，提供给 LLM 吸收；
   - 任务未运行时 inject_user_message 返回 False；
2. UI Server (/api/chat):
   - 当任务正在运行中，前端发送补充信息不阻塞，立即返回 {"ok": True, "steered": True}；
   - 自动唤醒处于活跃等待态的 Takeover；
3. WeixinChannel:
   - 当任务正在运行中，微信用户发消息不阻塞在 turn_lock，立即回复中途确认回执并注入任务；
   - 微信用户发送「停止」或「取消」指令时，立即触发 request_stop() 终止任务并回复。
"""
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from agent.context import ContextBuilder
from agent.models import Message, ToolCall
from agent.orchestrator import Orchestrator
from agent.takeover import TakeoverManager
from agent.tools_registry import ToolDefinition, ToolRegistry
from channels.weixin import WeixinChannel


class SteeringMockLLM:
    """第一轮执行工具（模拟长任务），在第二轮接收注入的消息后生成最终回复。"""

    def __init__(self, on_first_turn=None):
        self.step = 0
        self.on_first_turn = on_first_turn
        self.received_messages = []

    def chat(self, messages, tools=None, known_tools=None):
        self.step += 1
        self.received_messages.append(list(messages))
        if self.step == 1:
            if callable(self.on_first_turn):
                self.on_first_turn()
            tc = ToolCall(id="t1", name="dummy_step", arguments={})
            return Message(role="assistant", content="", tool_calls=[tc])
        return Message(role="assistant", content="已结合你的中途补充信息完成任务！")


def test_orchestrator_midturn_injection():
    """测试 Orchestrator 核心循环中途注入消息并被 LLM 接收。"""
    reg = ToolRegistry()
    reg.register(ToolDefinition(
        name="dummy_step", description="d",
        parameters={"type": "object", "properties": {}},
        func=lambda args: "step 1 ok",
    ))
    reg.set_approval(SimpleNamespace(check=lambda *args, **kwargs: True))

    orch = None

    def _inject_during_step():
        # 在 step 1 期间注入中途消息
        assert orch.is_running is True
        steer_msg = Message(role="user", content="请注意：腾讯云已切换为微信扫码登录，不要使用账号密码")
        ok = orch.inject_user_message(steer_msg)
        assert ok is True

    mock_llm = SteeringMockLLM(on_first_turn=_inject_during_step)
    orch = Orchestrator(mock_llm, reg, ContextBuilder(max_tokens=4000))

    # 任务启动前未在运行
    assert orch.is_running is False
    assert orch.inject_user_message(Message(role="user", content="not running")) is False

    reply = orch.handle("帮我登录腾讯云并领取模型额度")
    assert orch.is_running is False
    assert "已结合你的中途补充信息" in reply

    # 验证第二轮 LLM 接收到的消息中包含了中途补充信息
    assert len(mock_llm.received_messages) >= 2
    second_round = mock_llm.received_messages[1]
    has_steer_prompt = any(
        "【用户在任务执行中途补充的最新信息/知识点与指令】" in m.content
        and "腾讯云已切换为微信扫码登录" in m.content
        for m in second_round
    )
    assert has_steer_prompt is True


def test_server_chat_midturn_steering(tmp_path):
    """测试 Server 的 /api/chat 接口在任务运行中途被调用时不阻塞且正确注入。"""
    import io
    import json
    from ui.server import AgentServer

    server = AgentServer(data_dir=tmp_path)
    mock_orch = MagicMock()
    mock_orch.is_running = True
    mock_orch.session_id = "s_test_123"
    mock_orch.inject_user_message.return_value = True

    server.orch = mock_orch
    app = server.app

    raw_body = json.dumps({"session_id": "s_test_123", "content": "补充一条新知识：验证码是 9527"}).encode("utf-8")
    res_info = []

    def start_response(status, headers, exc_info=None):
        res_info.append(status)

    env = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/api/chat",
        "HTTP_AUTHORIZATION": f"Bearer {server.api_token}",
        "wsgi.input": io.BytesIO(raw_body),
        "wsgi.errors": io.StringIO(),
        "CONTENT_LENGTH": str(len(raw_body)),
        "CONTENT_TYPE": "application/json",
    }
    resp_data = b"".join(app(env, start_response))
    resp = json.loads(resp_data.decode("utf-8")) if resp_data else {}

    assert "200" in res_info[0]
    assert resp["ok"] is True
    assert resp["steered"] is True
    assert "补充信息实时同步" in resp["message"]

    mock_orch.inject_user_message.assert_called_once()
    injected_msg = mock_orch.inject_user_message.call_args[0][0]
    assert injected_msg.content == "补充一条新知识：验证码是 9527"


def test_weixin_channel_midturn_steering(tmp_path):
    """测试微信通道在任务运行中接收消息立即回复 ACK 并注入任务。"""
    mock_orch = MagicMock()
    mock_orch.is_running = True
    mock_orch.session_id = "s_wx_active"
    mock_orch.inject_user_message.return_value = True

    takeover_mgr = TakeoverManager()
    takeover_mgr.request_takeover(
        task_id="takeover_midturn_task",
        reason="扫码中",
        target="Chrome",
        page_url="https://cloud.tencent.com/login",
    )

    ch = WeixinChannel(data_dir=tmp_path, orch=mock_orch, takeover_mgr=takeover_mgr)
    ch.save_credentials({
        "bot_token": "mock_token",
        "ilink_bot_id": "bot_1",
        "ilink_user_id": "user_1",
        "baseurl": "https://ilinkai.weixin.qq.com",
    })

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}

        inbound = {
            "from_user_id": "user_1",
            "context_token": "ctx_123",
            "item_list": [{"type": 1, "text_item": {"text": "已扫码成功，继续领取免费额度"}}],
        }
        ch._handle_inbound_message(inbound, "mock_token", "bot_1", "https://ilinkai.weixin.qq.com")

        # 验证注入了 Orchestrator
        mock_orch.inject_user_message.assert_called_once()
        msg_injected = mock_orch.inject_user_message.call_args[0][0]
        assert "已扫码成功，继续领取免费额度" in msg_injected.content

        # 验证发送了微信快速确认回执
        mock_send.assert_called_once()
        ack_text = mock_send.call_args[1]["text"]
        assert "已收到你的中途补充信息" in ack_text
        assert "已扫码成功，继续领取免费额度" in ack_text

        # 验证处于 active 的接管请求已被自动唤醒解除
        st = takeover_mgr.get_status("takeover_midturn_task")
        assert st["status"] == "completed"


def test_weixin_channel_midturn_stop(tmp_path):
    """测试微信用户发送「停止」指令时触发任务中止。"""
    mock_orch = MagicMock()
    mock_orch.is_running = True
    mock_orch.session_id = "s_wx_active"

    ch = WeixinChannel(data_dir=tmp_path, orch=mock_orch)
    ch.save_credentials({
        "bot_token": "mock_token",
        "ilink_bot_id": "bot_1",
        "ilink_user_id": "user_1",
        "baseurl": "https://ilinkai.weixin.qq.com",
    })

    with patch.object(ch.client, "send_message") as mock_send:
        mock_send.return_value = {"ret": 0}

        inbound = {
            "from_user_id": "user_1",
            "context_token": "ctx_123",
            "item_list": [{"type": 1, "text_item": {"text": "停止"}}],
        }
        ch._handle_inbound_message(inbound, "mock_token", "bot_1", "https://ilinkai.weixin.qq.com")

        # 验证调用了 request_stop
        mock_orch.request_stop.assert_called_once()
        mock_send.assert_called_once()
        assert "已收到中止指令" in mock_send.call_args[1]["text"]
