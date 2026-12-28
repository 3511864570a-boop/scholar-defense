"""Presenton MCP 客户端适配器。

优先通过标准 MCP (SSE :8001) 调用 mcp_wrappers/presenton_mcp.py 暴露的
render_defense_pptx 工具；若 :8001 独立进程尚未启动，则直接复用同一套
execute_render_defense_pptx 逻辑（仍保持 Presenton -> python-pptx 兜底）。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from mcp_wrappers.presenton_mcp import execute_render_defense_pptx
from orchestrator.config import Settings
from orchestrator.schemas import SlideDeckPlan


class PresentonClient:
    """编排层调用 Presenton FastMCP 的统一客户端。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def _is_mcp_server_up(self) -> bool:
        health_url = (
            f"http://{self.settings.presenton_mcp_host}:{self.settings.presenton_mcp_port}/health"
        )
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(1.0, connect=0.5),
                trust_env=False,
            ) as client:
                resp = await client.get(health_url)
                return resp.status_code == 200
        except Exception:
            return False

    async def render_pptx(
        self,
        plan: SlideDeckPlan,
        output_relative_path: str,
        force_fallback: bool = False,
    ) -> dict[str, Any]:
        """调用 FastMCP 工具渲染 .pptx，返回路径与渲染器元数据。"""
        plan_json = plan.model_dump_json()

        if await self._is_mcp_server_up():
            try:
                from fastmcp import Client

                async with Client(self.settings.presenton_mcp_sse_url) as client:
                    tool_result = await client.call_tool(
                        "render_defense_pptx",
                        {
                            "slide_deck_plan_json": plan_json,
                            "output_relative_path": output_relative_path,
                            "force_fallback": force_fallback,
                        },
                    )
                    # 兼容 fastmcp 2.x/3.x/4.x 返回结构提取 JSON 文本
                    raw_text = None
                    if hasattr(tool_result, "content") and tool_result.content:
                        first = tool_result.content[0]
                        raw_text = getattr(first, "text", None) or str(first)
                    elif isinstance(tool_result, list) and tool_result:
                        first = tool_result[0]
                        raw_text = getattr(first, "text", None) or str(first)
                    if raw_text:
                        parsed = json.loads(raw_text)
                        parsed["via_mcp_sse"] = True
                        return parsed
            except Exception:
                pass

        # 若独立 MCP SSE 服务未运行或瞬时异常，回退进程内同一 MCP Tool 实现
        result = await execute_render_defense_pptx(
            slide_deck_plan_json=plan_json,
            output_relative_path=output_relative_path,
            force_fallback=force_fallback,
        )
        result["via_mcp_sse"] = False
        return result
