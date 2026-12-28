"""极简模型选择器 + 隐藏式 API Key 配置 + DeepSeek 思考模式清洗单元测试。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from orchestrator.config import Settings
from orchestrator.llm_client import extract_json_payload
from orchestrator.llm_config_store import mask_api_key, persist_env_updates
from orchestrator.main import create_app


def test_mask_api_key_and_think_json_cleaning() -> None:
    """验证密钥脱敏与 DeepSeek 思考模式 (<think> + markdown ```json) 容错清洗。"""
    assert mask_api_key("") == ""
    assert mask_api_key("your_api_key_here") == ""
    assert mask_api_key("sk-0123456789abcdef0123456789abcdef") == "sk-****cdef"

    noisy = (
        "<think>先分析 JSON 结构，注意不要带额外字段...</think>\n"
        "下面是严格 JSON 输出：\n"
        "```json\n"
        '{"status": "ok", "model": "deepseek-flash"}\n'
        "```\n"
    )
    cleaned = extract_json_payload(noisy)
    assert cleaned == '{"status": "ok", "model": "deepseek-flash"}'


def test_llm_config_api_never_exposes_plaintext_key_and_preserves_key_on_blank_submit(
    tmp_path: Path,
) -> None:
    """验证 GET/POST /api/config/llm 严禁泄露明文 Key，且留空提交保持原 Key 不变。"""
    secret_key = "sk-secret9999testkey1234"
    cfg = Settings(
        DEMO_MODE=True,
        CACHE_DIR=str(tmp_path / "assets_cache"),
        LLM_PRESET="deepseek_v4_1_flash",
        LLM_DISPLAY_NAME="DeepSeek-V4.1-Flash-1214",
        LLM_PROVIDER="deepseek",
        LLM_BASE_URL="https://api.deepseek.com",
        LLM_MODEL="deepseek-flash",
        LLM_API_KEY="",
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)
    client = TestClient(app)

    # 1. 初始未配置状态
    r0 = client.get("/api/config/llm")
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["has_api_key"] is False
    assert d0["masked_key"] == ""
    assert "api_key" not in d0

    # 2. 保存新 Key：响应严禁含明文 Key，仅返回脱敏 masked_key
    r1 = client.post(
        "/api/config/llm",
        json={
            "preset": "deepseek_v4_1_flash",
            "display_name": "DeepSeek-V4.1-Flash-1214",
            "base_url": "https://api.deepseek.com",
            "model_id": "deepseek-flash",
            "api_key": secret_key,
        },
    )
    assert r1.status_code == 200
    assert secret_key not in r1.text
    d1 = r1.json()
    assert d1["has_api_key"] is True
    assert d1["masked_key"] == "sk-****1234"

    # 3. 留空 API Key 切换模型：必须保留原 Key 不丢失，且响应依然不含明文
    r2 = client.post(
        "/api/config/llm",
        json={
            "preset": "deepseek_v4_pro",
            "display_name": "DeepSeek-V4-Pro",
            "base_url": "https://api.deepseek.com",
            "model_id": "deepseek-v4-pro",
            "api_key": "",
        },
    )
    assert r2.status_code == 200
    assert secret_key not in r2.text
    d2 = r2.json()
    assert d2["model_id"] == "deepseek-v4-pro"
    assert d2["has_api_key"] is True
    assert d2["masked_key"] == "sk-****1234"


def test_persist_env_updates_keeps_existing_keys(tmp_path: Path) -> None:
    """验证 .env 持久化只更新目标字段，保留其他既有配置项。"""
    (tmp_path / ".env").write_text("DEMO_MODE=true\nLLM_MODEL=old-model\n", encoding="utf-8")
    env_file = persist_env_updates(
        tmp_path,
        {
            "LLM_MODEL": "deepseek-flash",
            "LLM_BASE_URL": "https://api.deepseek.com",
        },
    )
    content = env_file.read_text(encoding="utf-8")
    assert "DEMO_MODE=true" in content
    assert "LLM_MODEL=deepseek-flash" in content
    assert "LLM_BASE_URL=https://api.deepseek.com" in content
