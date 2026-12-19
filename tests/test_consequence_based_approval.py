"""测试基于 museAI 后果导向与工作区自治分级体系的审批治理逻辑。"""
import pytest
from agent.approval import ApprovalManager, ApprovalCard
from channels.weixin import WeixinChannel


def _mgr(settings=None):
    return ApprovalManager(":memory:", timeout_sec=60, settings=settings)


def test_workspace_file_and_script_scope_key_grouping():
    m = _mgr()

    # 1. 工作区内的多个不同文件，均归一到 file_modify:workspace
    k1 = m._scope_key("file_write", {"path": "db_inspect1.py", "content": "# code 1"})
    k2 = m._scope_key("file_write", {"path": "db_inspect2.py", "content": "# code 2"})
    k3 = m._scope_key("file_edit", {"path": "subfolder/helper.py", "target": "a", "replacement": "b"})
    assert k1 == "file_modify:workspace"
    assert k2 == "file_modify:workspace"
    assert k3 == "file_modify:workspace"

    # 2. 工作区内的多个不同 Python 脚本与白名单测试模块执行，均归一到 shell_exec:python_workspace
    s1 = m._scope_key("shell_exec", {"command": "python db_inspect1.py"})
    s2 = m._scope_key("shell_exec", {"command": "python.exe -u db_inspect2.py --flag"})
    s3 = m._scope_key("shell_exec", {"command": "python -m pytest tests/"})
    s4 = m._scope_key("shell_exec", {"command": "python -m unittest discover"})
    s5 = m._scope_key("shell_exec", {"command": "pytest tests/test_unit.py"})
    assert s1 == "shell_exec:python_workspace"
    assert s2 == "shell_exec:python_workspace"
    assert s3 == "shell_exec:python_workspace"
    assert s4 == "shell_exec:python_workspace"
    assert s5 == "shell_exec:python_workspace"

    # 3. 包含破坏性/环境修改关键字（pip install/uninstall, rm, del, format, git push 等）的命令，绝不走工作区免批！
    d1 = m._scope_key("shell_exec", {"command": "rm -rf db_inspect1.py"})
    d2 = m._scope_key("shell_exec", {"command": "del /f db_inspect1.py"})
    d3 = m._scope_key("shell_exec", {"command": "git push origin main"})
    p1 = m._scope_key("shell_exec", {"command": "python -m pip install requests"})
    p2 = m._scope_key("shell_exec", {"command": "pip install flask"})
    p3 = m._scope_key("shell_exec", {"command": "python -m http.server 8080"})
    assert d1 != "shell_exec:python_workspace"
    assert d2 != "shell_exec:python_workspace"
    assert d3 != "shell_exec:python_workspace"
    assert p1 != "shell_exec:python_workspace"
    assert p2 != "shell_exec:python_workspace"
    assert p3 != "shell_exec:python_workspace"
    assert p1.startswith("shell_exec:")
    assert d1 != d2


def test_session_approval_allows_subsequent_workspace_operations():
    m = _mgr()
    ask_count = 0

    def user_approves_session(card):
        nonlocal ask_count
        ask_count += 1
        return True, "session"

    # 任务执行第一步：写入 db_inspect1.py -> 弹卡审批，用户回复「2」授予 session
    assert m.check("file_write", {"path": "db_inspect1.py", "content": "# 1"}, on_ask=user_approves_session, prov_level=2) is True
    assert ask_count == 1

    # 任务执行第二步：写入 db_inspect2.py -> 命中 workspace 会话免批，零打扰直接放行！
    assert m.check("file_write", {"path": "db_inspect2.py", "content": "# 2"}, on_ask=user_approves_session, prov_level=2) is True
    assert ask_count == 1

    # 任务执行第三步：运行 db_inspect1.py -> 弹卡审批，用户回复「2」授予 session
    assert m.check("shell_exec", {"command": "python db_inspect1.py"}, on_ask=user_approves_session, prov_level=2) is True
    assert ask_count == 2

    # 任务执行第四步：运行 db_inspect2.py 或重新跑带参数的脚本 -> 命中 python_workspace 会话免批，直接放行！
    assert m.check("shell_exec", {"command": "python db_inspect2.py --verbose"}, on_ask=user_approves_session, prov_level=2) is True
    assert ask_count == 2


def test_l3_batch_merge_allows_merging_pending_requests():
    m = _mgr()

    # 构造一个 L3 宿主待决卡片
    card = ApprovalCard(
        approval_id="ap-host-l3",
        action="shell_exec",
        detail="python heavy_task.py",
        risk="L3",
        scope_key="shell_exec:python_workspace",
    )
    import threading
    event = threading.Event()
    m._pending["ap-host-l3"] = {
        "card": card,
        "event": event,
        "decision": None,
        "scope": "once",
    }

    # 寻找同一目标、同一 L3 风险的宿主卡
    host = m._find_batch_host("shell_exec", "L3", "shell_exec:python_workspace")
    assert host is not None
    assert host["card"].approval_id == "ap-host-l3"


def test_weixin_approval_notice_and_reply_workspace_label(tmp_path):
    channel = WeixinChannel(data_dir=tmp_path, approval_mgr=ApprovalManager(":memory:"))

    # 1. 测试工作区卡片的微信推送文案
    card = ApprovalCard(
        approval_id="ap-test",
        action="file_write",
        detail="path=db_inspect.py",
        action_cn="写入本地文件",
        summary_cn="写入 db_inspect.py",
        intent_cn="排查数据库状态",
        risk="L3",
        scope_key="file_modify:workspace",
    )

    import time
    channel.credentials = {
        "bot_token": "mock_token",
        "ilink_bot_id": "bot_123",
        "ilink_user_id": "user_456",
        "connected_at": time.time(),
    }

    sent_messages = []
    class MockClient:
        def send_message(self, **kwargs):
            sent_messages.append(kwargs)

    channel.client = MockClient()
    channel.notify_approval(card)

    assert len(sent_messages) == 1
    notice_text = sent_messages[0]["text"]
    assert "本会话允许工作区同类操作（不再询问）" in notice_text
