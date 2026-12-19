# -*- coding: utf-8 -*-
"""
Tests for Provider-Scoped Model Instance Isolation and Triad (model, url, key) Binding.
Verifies that:
1. Multiple cloud providers hosting the same open-source model ID (e.g., deepseek-v3)
   coexist without overwriting or colliding.
2. API Keys are strictly bound to URL domains and instance IDs, eliminating cross-cloud key contamination.
"""
import pytest
import os
import json
from unittest.mock import MagicMock
from agent.llm import resolve_key_for_target, LLMClient
from vault import Vault
from ui.server import provider_from_url, make_instance_id, format_model_entry


class DummyVault:
    def __init__(self, store=None):
        self._store = store or {}

    def resolve(self, key: str, caller: str = "") -> str:
        return self._store.get(key, "")

    def set(self, key: str, value: str):
        self._store[key] = value


def test_resolve_key_url_domain_strictness(monkeypatch):
    """验证 resolve_key_for_target 严格根据 URL 域名匹配 Key，绝不因模型名叫 deepseek 就错拿 DashScope/DeepSeek Key。"""
    # 清空可能干扰的环境变量
    for env_var in (
        "DASHSCOPE_API_KEY", "DEEPSEEK_API_KEY", "CUCLOUD_API_KEY", "AIPING_API_KEY",
        "ALTEREGO_LLM_API_KEY", "LLM_API_KEY"
    ):
        monkeypatch.delenv(env_var, raising=False)

    vault = DummyVault({
        "dashscope_api_key": "sk-dashscope-secret",
        "deepseek_api_key": "sk-deepseek-official-secret",
        "cucloud_api_key": "sk-cucloud-secret",
        "aiping_api_key": "sk-aiping-secret",
    })

    # 1. 联通云机房部署的 deepseek-v3: 必须取 cucloud_api_key
    k1 = resolve_key_for_target("https://api.cucloud.cn/v1", "deepseek-v3", vault=vault)
    assert k1 == "sk-cucloud-secret", f"Expected cucloud key, got {k1}"

    # 2. 爱屏云机房部署的 deepseek-v3: 必须取 aiping_api_key
    k2 = resolve_key_for_target("https://aiping.cn/api/v1", "deepseek-v3", vault=vault)
    assert k2 == "sk-aiping-secret", f"Expected aiping key, got {k2}"

    # 3. 阿里百炼部署的 deepseek-v3: 必须取 dashscope_api_key
    k3 = resolve_key_for_target("https://dashscope.aliyuncs.com/compatible-mode/v1", "deepseek-v3", vault=vault)
    assert k3 == "sk-dashscope-secret", f"Expected dashscope key, got {k3}"

    # 4. DeepSeek 官方端点部署的 deepseek-v3: 必须取 deepseek_api_key
    k4 = resolve_key_for_target("https://api.deepseek.com/v1", "deepseek-v3", vault=vault)
    assert k4 == "sk-deepseek-official-secret", f"Expected deepseek key, got {k4}"


def test_instance_id_highest_priority(monkeypatch):
    """验证 instance_id 绑定的专属 Vault Key 拥有绝对最高检索优先级。"""
    for env_var in ("CUCLOUD_API_KEY", "ALTEREGO_LLM_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    vault = DummyVault({
        "dashscope_api_key": "sk-dashscope-generic",
        "cucloud_api_key": "sk-cucloud-generic",
        "key_instance_cucloud_deepseek_v3_special": "sk-instance-dedicated-cucloud",
    })

    # 虽然 URL 是 cucloud，但传入了专属 instance_id，必须精准返回专属实例密钥
    k = resolve_key_for_target(
        "https://api.cucloud.cn/v1",
        "deepseek-v3",
        vault=vault,
        instance_id="cucloud_deepseek_v3_special"
    )
    assert k == "sk-instance-dedicated-cucloud"


def test_ui_provider_inference_and_instance_generation():
    """测试 ui.server 中的 provider_from_url 与 make_instance_id。"""
    # 验证服务商识别
    p_cu, lbl_cu = provider_from_url("https://api.cucloud.cn/v1", "deepseek-v3")
    assert p_cu == "cucloud"
    assert "联通" in lbl_cu

    p_ali, lbl_ali = provider_from_url("https://dashscope.aliyuncs.com/compatible-mode/v1", "deepseek-v3")
    assert p_ali == "dashscope"
    assert "阿里" in lbl_ali

    p_aiping, lbl_aiping = provider_from_url("https://aiping.cn/api/v1", "deepseek-v3")
    assert p_aiping == "aiping"
    assert "爱屏" in lbl_aiping

    # 验证同一模型名在不同端点生成的 instance_id 绝对不相同
    inst_cu = make_instance_id("deepseek-v3", "https://api.cucloud.cn/v1", p_cu)
    inst_ali = make_instance_id("deepseek-v3", "https://dashscope.aliyuncs.com/compatible-mode/v1", p_ali)
    assert inst_cu != inst_ali
    assert "cucloud" in inst_cu
    assert "dashscope" in inst_ali


def test_same_model_id_coexistence(tmp_path):
    """测试相同模型名称从不同服务商添加时，在 custom_models.json 中和平并存，互不覆盖。"""
    custom_file = tmp_path / "custom_models.json"

    # 1. 模拟写入阿里百炼版 deepseek-v3
    entry_ali = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "supports_images": True,
        "is_custom": True,
    })
    # 2. 模拟写入联通云版 deepseek-v3
    entry_cu = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://api.cucloud.cn/v1",
        "supports_images": True,
        "is_custom": True,
    })

    # 保存两个模型
    models = [entry_ali, entry_cu]
    custom_file.write_text(json.dumps(models, ensure_ascii=False, indent=2), encoding="utf-8")

    # 重新读取并验证
    loaded = json.loads(custom_file.read_text(encoding="utf-8"))
    assert len(loaded) == 2, f"Expected 2 models to coexist, got {len(loaded)}"
    urls = {m["base_url"] for m in loaded}
    assert "https://dashscope.aliyuncs.com/compatible-mode/v1" in urls
    assert "https://api.cucloud.cn/v1" in urls

    inst_ids = {m["instance_id"] for m in loaded}
    assert len(inst_ids) == 2, "Each instance must have a unique instance_id"


def test_format_model_entry_display_name():
    """测试模型展示名正确展示服务商标签，便于用户在前端下拉菜单中清晰辨认。"""
    m1 = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://api.cucloud.cn/v1"
    })
    assert "联通云" in m1["display_name"] or "联通" in m1["name"]

    m2 = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1"
    })
    assert "阿里百炼" in m2["display_name"] or "阿里" in m2["name"]


def test_auto_vendor_suffix_generation_without_user_manual_typing():
    """测试用户添加模型时不写厂商名字，系统自动根据 URL 识别厂商并追加 (厂商) 后缀，且防止二次重复追加。"""
    # 1. 阿里百炼
    ali = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "name": "deepseek-v3",
    })
    assert ali["display_name"] == "deepseek-v3 (阿里百炼)"
    assert ali["provider_label"] == "阿里百炼"

    # 2. 联通云
    cu = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://api.cucloud.cn/v1",
        "name": "",  # 未填名称
    })
    assert cu["display_name"] == "deepseek-v3 (联通云)"
    assert cu["provider_label"] == "联通云"

    # 3. 硅基流动
    sf = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://api.siliconflow.cn/v1",
    })
    assert sf["display_name"] == "deepseek-v3 (硅基流动)"

    # 4. 火山引擎
    volc = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
    })
    assert volc["display_name"] == "deepseek-v3 (火山引擎)"

    # 5. 防重复追加：若用户或界面已带有 (阿里百炼)，不能变成 deepseek-v3 (阿里百炼) (阿里百炼)
    already_ali = format_model_entry({
        "id": "deepseek-v3",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "name": "deepseek-v3 (阿里百炼)",
    })
    assert already_ali["display_name"] == "deepseek-v3 (阿里百炼)"
    assert already_ali["display_name"].count("阿里百炼") == 1


def test_deduplication_same_url_overwrites_different_url_coexists(tmp_path):
    """验证按 (url, model_id) 精准去重：
    - 同一个 URL 下不能有两个相同的 model_id（重复提交相同 url + model_id 则覆盖更新，不增加条数）
    - 不同服务商的 URL 可以拥有相同的 model_id（独立共存，互不覆盖）
    """
    custom_list = []

    def simulate_save(model_id: str, base_url: str, custom_name: str = ""):
        entry = format_model_entry({
            "id": model_id.strip(),
            "name": custom_name.strip() or model_id.strip(),
            "base_url": base_url,
            "is_custom": True,
        })
        clean_url = (entry.get("base_url") or "").strip().lower().rstrip("/")
        clean_mid = (entry.get("id") or "").strip()
        existing_idx = next(
            (i for i, m in enumerate(custom_list)
             if m.get("instance_id") == entry["instance_id"] or
                ((m.get("base_url") or "").strip().lower().rstrip("/") == clean_url and (m.get("id") or "").strip() == clean_mid)),
            None
        )
        if existing_idx is not None:
            merged = dict(custom_list[existing_idx])
            merged.update(entry)
            custom_list[existing_idx] = merged
        else:
            custom_list.append(entry)

    # 1. 首次添加：阿里百炼的 deepseek-v3
    simulate_save("deepseek-v3", "https://dashscope.aliyuncs.com/compatible-mode/v1")
    assert len(custom_list) == 1
    assert custom_list[0]["display_name"] == "deepseek-v3 (阿里百炼)"

    # 2. 再次添加相同 URL 的 deepseek-v3（URL 末尾带斜杠），必须覆盖更新而不是新增
    simulate_save("deepseek-v3", "https://dashscope.aliyuncs.com/compatible-mode/v1/", custom_name="deepseek-v3-ali-v2")
    assert len(custom_list) == 1, "同一 URL 下相同的 model_id 必须去重覆盖，不应出现重复条目"
    assert "deepseek-v3-ali-v2" in custom_list[0]["display_name"]
    assert "阿里百炼" in custom_list[0]["display_name"]

    # 3. 添加联通云机房的 deepseek-v3（不同 URL，相同 model_id），必须和平共存
    simulate_save("deepseek-v3", "https://api.cucloud.cn/v1")
    assert len(custom_list) == 2, "不同云厂商 URL 下的同名模型必须共存"
    assert custom_list[1]["display_name"] == "deepseek-v3 (联通云)"
    assert custom_list[0]["instance_id"] != custom_list[1]["instance_id"]

    # 4. 添加爱屏云机房的 deepseek-v3（再一个不同 URL，相同 model_id），继续共存
    simulate_save("deepseek-v3", "https://aiping.cn/api/v1")
    assert len(custom_list) == 3, "三个不同云厂商机房的同名模型应当各自独立存在"
    assert custom_list[2]["display_name"] == "deepseek-v3 (爱屏云)"

    # 5. 再次更新联通云的 deepseek-v3，只更新联通云条目，总数仍为 3
    simulate_save("deepseek-v3", "https://api.cucloud.cn/v1/", custom_name="deepseek-v3-unicom-custom")
    assert len(custom_list) == 3
    assert "unicom" in custom_list[1]["name"].lower()



def test_real_vault_instance_and_provider_allowlist_e2e(tmp_path, monkeypatch):
    """端到端验证真实 Windows DPAPI / 文件 Vault 与实例专属 Key、厂商 Key 的联动。
    
    直接防止出现代码假定可以写入 key_instance_* 或 <provider>_api_key，
    但底层 Vault.ALLOWLIST 白名单未开放导致运行时拒绝的问题。
    """
    for env_var in ("AIPING_API_KEY", "ALTEREGO_AIPING_API_KEY", "ALTEREGO_LLM_API_KEY", "LLM_API_KEY"):
        monkeypatch.delenv(env_var, raising=False)

    vault = Vault(tmp_path / "vault")
    inst_name = "key_instance_aiping_DeepSeek-V4.1-Flash-1017_efb05c"
    prov_name = "aiping_api_key"

    # 1. 验证动态 instance key 与 provider key 可以安全写入真实 Vault
    vault.set(inst_name, "sk-aiping-real-instance-secret")
    vault.set(prov_name, "sk-aiping-real-provider-secret")
    assert vault.has(inst_name)
    assert vault.has(prov_name)

    # 2. 验证非白名单非法格式 key 依然被严密拦截
    with pytest.raises(ValueError):
        vault.set("unknown_malicious_key", "secret")
    with pytest.raises(ValueError):
        vault.set("none_api_key", "secret")

    # 3. 验证 resolve_key_for_target 从真实 Vault 取出 instance key
    resolved_inst = resolve_key_for_target(
        "https://aiping.cn/api/v1",
        "DeepSeek-V4.1-Flash-1017",
        vault=vault,
        instance_id="aiping_DeepSeek-V4.1-Flash-1017_efb05c"
    )
    assert resolved_inst == "sk-aiping-real-instance-secret"

    # 4. 验证在未指定 instance_id 时，URL 匹配能够取出 provider key
    resolved_prov = resolve_key_for_target(
        "https://aiping.cn/api/v1",
        "DeepSeek-V4.1-Flash-1017",
        vault=vault,
        instance_id=""
    )
    assert resolved_prov == "sk-aiping-real-provider-secret"

    # 5. 验证审计日志记录 ok=1
    accesses = vault.recent_accesses(10)
    inst_access = next((a for a in accesses if a["key"] == inst_name), None)
    assert inst_access is not None
    assert inst_access["ok"] is True


def test_unconfigured_llm_client_reports_model_and_instance():
    """验证未配置 Key 的客户端在 chat 抛出 RuntimeError 时，附带清晰的模型与实例标识。"""
    client = LLMClient(
        base_url="https://aiping.cn/api/v1",
        model="DeepSeek-V4.1-Flash-1017",
        api_key="",
        instance_id="aiping_DeepSeek-V4.1-Flash-1017_efb05c"
    )
    with pytest.raises(RuntimeError) as exc_info:
        client.chat([])
    err_msg = str(exc_info.value)
    assert "尚未配置模型 API Key" in err_msg
    assert "DeepSeek-V4.1-Flash-1017" in err_msg
    assert "aiping_DeepSeek-V4.1-Flash-1017_efb05c" in err_msg

