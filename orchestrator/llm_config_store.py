"""LLM 模型预设管理、API Key 脱敏与 .env 安全持久化模块。

安全红线：
- 任何接口响应严禁返回明文 API Key，仅返回 has_api_key 与脱敏 masked_key。
- 持久化写入项目根目录 .env（已受 .gitignore 保护，禁止提交至代码仓库）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from orchestrator.cache import atomic_write_text
from orchestrator.config import Settings


@dataclass(frozen=True)
class ModelPreset:
    """前端与后端对齐的模型预设定义。"""

    preset_id: str
    display_name: str
    provider: str
    base_url: str
    model_id: str
    requires_api_key: bool = True


MODEL_PRESETS: dict[str, ModelPreset] = {
    "deepseek_v4_1_flash": ModelPreset(
        preset_id="deepseek_v4_1_flash",
        display_name="DeepSeek-V4.1-Flash-1214",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        model_id="deepseek-flash",
        requires_api_key=True,
    ),
    "deepseek_v4_pro": ModelPreset(
        preset_id="deepseek_v4_pro",
        display_name="DeepSeek-V4-Pro",
        provider="deepseek",
        base_url="https://api.deepseek.com",
        model_id="deepseek-v4-pro",
        requires_api_key=True,
    ),
    "ollama_local": ModelPreset(
        preset_id="ollama_local",
        display_name="本地 Ollama",
        provider="ollama",
        base_url="http://127.0.0.1:11434/v1",
        model_id="qwen3:8b",
        requires_api_key=False,
    ),
    "custom": ModelPreset(
        preset_id="custom",
        display_name="自定义 (OpenAI 兼容)",
        provider="custom",
        base_url="",
        model_id="",
        requires_api_key=True,
    ),
}


def mask_api_key(raw_key: str | None) -> str:
    """将 API Key 脱敏为 sk-****abcd 格式；空值或占位符返回空字符串。"""
    key = (raw_key or "").strip()
    if not key or key == "your_api_key_here":
        return ""
    if len(key) <= 7:
        return "****"
    prefix = key[:3] if len(key) >= 10 else key[:2]
    return f"{prefix}****{key[-4:]}"


def infer_preset_and_display_name(settings: Settings) -> tuple[str, str]:
    """根据当前 Settings 推断匹配的预设 ID 与简洁展示名。"""
    model_id = (settings.llm_model or "").strip()
    base_url = (settings.llm_base_url or "").strip().rstrip("/")
    preset_id = (settings.llm_preset or "").strip()

    if preset_id in MODEL_PRESETS and preset_id != "custom":
        preset = MODEL_PRESETS[preset_id]
        if preset.model_id == model_id:
            return preset_id, settings.llm_display_name.strip() or preset.display_name

    for pid, preset in MODEL_PRESETS.items():
        if pid == "custom":
            continue
        if preset.model_id == model_id and (
            not preset.base_url or base_url.startswith(preset.base_url.rstrip("/"))
        ):
            return pid, preset.display_name

    if "11434" in base_url or settings.llm_provider.lower() == "ollama":
        return "ollama_local", f"Ollama · {model_id}" if model_id else "本地 Ollama"

    display = settings.llm_display_name.strip() or model_id or "自定义模型"
    return "custom", display


def is_local_ollama_endpoint(base_url: str, provider: str = "") -> bool:
    """判断是否为无需 API Key 的本地 Ollama 端点。"""
    lower_url = (base_url or "").lower()
    return provider.lower() == "ollama" or ":11434" in lower_url


def persist_env_updates(project_root: Path, updates: dict[str, str]) -> Path:
    """安全将配置热更新持久化写入项目根目录 .env（保留其他既有配置项）。"""
    env_path = project_root / ".env"
    example_path = project_root / ".env.example"

    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif example_path.exists():
        lines = example_path.read_text(encoding="utf-8").splitlines()
    else:
        lines = []

    remaining = dict(updates)
    new_lines: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            new_lines.append(line)
            continue
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            new_lines.append(f"{key}={remaining.pop(key)}")
        else:
            new_lines.append(line)

    if remaining:
        if new_lines and new_lines[-1].strip() != "":
            new_lines.append("")
        for k, v in remaining.items():
            new_lines.append(f"{k}={v}")

    atomic_write_text(env_path, "\n".join(new_lines) + "\n")
    return env_path
