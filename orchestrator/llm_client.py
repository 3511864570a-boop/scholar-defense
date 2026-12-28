"""统一 OpenAI 兼容 LLM 客户端（支持 DeepSeek / Gemini / 本地 Ollama 兜底）。

核心防幻觉保障：
1. 强制将目标 Pydantic v2 JSON Schema 注入系统提示词。
2. 当响应解析或 Schema 校验失败时，携带精确 ValidationError 自动触发结构化重试（最多 2 次）。
3. 当主通道网络失败或未配置密钥且开启降级时，平滑切换至本地 Ollama 兜底。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Awaitable, Callable, TypeVar

import httpx
from pydantic import BaseModel, ValidationError

from orchestrator.config import Settings

T = TypeVar("T", bound=BaseModel)

JSON_FENCE_PATTERN = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
THINK_TAG_PATTERN = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)

ChatInvoker = Callable[[str, str, str, list[dict[str, str]]], Awaitable[str]]


class StructuredGenerationError(RuntimeError):
    """在重试与降级均失败后抛出的结构化生成异常。"""


@dataclass(frozen=True)
class LLMEndpoint:
    """单个 OpenAI 兼容端点配置。"""

    provider: str
    base_url: str
    api_key: str
    model: str


def extract_json_payload(raw_text: str) -> str:
    """从大模型（含思考模式）自由文本或 Markdown 代码块中稳健提取 JSON 字符串。"""
    # 自动剥离部分思考模型（如 DeepSeek 思考模式 / Qwen3）在正文中残留的 <think>...</think>
    cleaned = THINK_TAG_PATTERN.sub("", raw_text or "").strip()
    fence_match = JSON_FENCE_PATTERN.search(cleaned)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    first_brace = cleaned.find("{")
    last_brace = cleaned.rfind("}")
    if first_brace != -1 and last_brace > first_brace:
        return cleaned[first_brace : last_brace + 1].strip()
    return cleaned


class LLMClient:
    """支持 Pydantic v2 契约重试与 Ollama 断网兜底的异步 LLM 客户端。"""

    def __init__(
        self,
        settings: Settings,
        invoker: ChatInvoker | None = None,
        request_timeout_seconds: float = 180.0,
    ) -> None:
        self.settings = settings
        self._invoker = invoker or self._http_chat_completion
        self.request_timeout_seconds = request_timeout_seconds

    def _build_endpoints(self) -> list[LLMEndpoint]:
        """构造按优先级排列的端点列表：[主 LLM, 本地 Ollama 兜底]。"""
        endpoints: list[LLMEndpoint] = []
        if self.settings.is_llm_configured:
            is_local_ollama = (
                self.settings.llm_provider.lower() == "ollama"
                or ":11434" in self.settings.llm_base_url
            )
            endpoints.append(
                LLMEndpoint(
                    provider=self.settings.llm_provider,
                    base_url=self.settings.llm_base_url.rstrip("/"),
                    api_key="ollama" if is_local_ollama else self.settings.llm_api_key.strip(),
                    model=self.settings.llm_model,
                )
            )
        if self.settings.llm_fallback_enabled:
            fallback_base = self.settings.ollama_base_url.rstrip("/")
            if not any(ep.base_url == fallback_base for ep in endpoints):
                endpoints.append(
                    LLMEndpoint(
                        provider="ollama",
                        base_url=fallback_base,
                        api_key="ollama",
                        model=self.settings.ollama_model,
                    )
                )
        return endpoints

    async def _http_chat_completion(
        self,
        base_url: str,
        api_key: str,
        model: str,
        messages: list[dict[str, str]],
    ) -> str:
        """通过标准 OpenAI 兼容 /chat/completions 接口发起请求。

        兼容 DeepSeek-V4.1-Flash-1214 (deepseek-flash) 思考模式：
        - 仅提取 message.content，忽略 reasoning_content 字段；
        - 若思考模型拒绝 response_format 或 temperature 参数，自动剥离后重试。
        """
        url = f"{base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }
        payload: dict = {
            "model": model,
            "messages": messages,
            "temperature": 0.2,
            "max_tokens": 8192,
            "response_format": {"type": "json_object"},
        }
        is_local = any(h in base_url.lower() for h in ("127.0.0.1", "localhost", "::1"))
        async with httpx.AsyncClient(
            timeout=self.request_timeout_seconds,
            trust_env=not is_local,
        ) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 400:
                err_lower = resp.text.lower()
                changed = False
                if "response_format" in err_lower or "json" in err_lower:
                    payload.pop("response_format", None)
                    changed = True
                if "temperature" in err_lower or "reason" in err_lower:
                    payload.pop("temperature", None)
                    changed = True
                if "max_tokens" in err_lower:
                    payload.pop("max_tokens", None)
                    changed = True
                if not changed:
                    # 通用降级：部分思考模式端点不接受 response_format/temperature
                    payload.pop("response_format", None)
                    payload.pop("temperature", None)
                resp = await client.post(url, headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
            message = data["choices"][0]["message"]
            # 严格只读取 message.content，绝不混入 reasoning_content
            content = message.get("content")
            if not content or not isinstance(content, str):
                raise ValueError("模型返回体中 message.content 为空，无法提取结构化 JSON")
            return content

    async def generate_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_cls: type[T],
        max_retries: int | None = None,
    ) -> tuple[T, str]:
        """生成并校验严格符合 Pydantic v2 契约的结构化对象。

        Returns:
            (已校验的 Pydantic 模型实例, 实际命中的 provider 标识)
        """
        endpoints = self._build_endpoints()
        if not endpoints:
            raise StructuredGenerationError(
                "未配置主 LLM_API_KEY 且未开启 Ollama 兜底，无法执行结构化生成"
            )

        retry_limit = (
            self.settings.llm_max_schema_retries
            if max_retries is None
            else min(max(max_retries, 0), 2)
        )
        schema_json = json.dumps(schema_cls.model_json_schema(), ensure_ascii=False, indent=2)
        enforced_system = (
            f"{system_prompt}\n\n"
            "【严格输出契约】你必须仅输出一个合法的 JSON 对象，不得输出任何解释文字。"
            "所有字段必须严格符合以下 JSON Schema：\n"
            f"{schema_json}"
        )

        endpoint_errors: list[str] = []

        for endpoint in endpoints:
            messages: list[dict[str, str]] = [
                {"role": "system", "content": enforced_system},
                {"role": "user", "content": user_prompt},
            ]
            last_validation_error: str | None = None

            for attempt in range(retry_limit + 1):
                try:
                    raw_output = await self._invoker(
                        endpoint.base_url,
                        endpoint.api_key,
                        endpoint.model,
                        messages,
                    )
                except Exception as exc:  # 网络异常/超时/HTTP 5xx：切换下一个兜底端点
                    endpoint_errors.append(
                        f"[{endpoint.provider}:{endpoint.model}] 调用失败: {exc}"
                    )
                    last_validation_error = None
                    break

                json_text = extract_json_payload(raw_output)
                try:
                    parsed = schema_cls.model_validate_json(json_text)
                    return parsed, endpoint.provider
                except (ValidationError, json.JSONDecodeError, ValueError) as exc:
                    last_validation_error = str(exc)
                    if attempt < retry_limit:
                        messages.append({"role": "assistant", "content": raw_output})
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"你的 JSON 未通过 Pydantic v2 契约校验（第 {attempt + 1}/{retry_limit} 次纠错重试）。"
                                    f"请根据以下错误精确修复，仅返回合法 JSON：\n{last_validation_error}"
                                ),
                            }
                        )

            if last_validation_error is not None:
                endpoint_errors.append(
                    f"[{endpoint.provider}:{endpoint.model}] 经过 {retry_limit} 次结构化重试后仍未通过 Schema 校验: {last_validation_error}"
                )

        raise StructuredGenerationError(" | ".join(endpoint_errors))
