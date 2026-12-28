"""Docling 本地 MCP 封装（FastMCP）。

将 DoclingAdapter 的学术论文高精度解析能力封装为标准 MCP Tool，
确保三大底层能力均遵守“统一协议层（MCP / 标准化 Adapter）”红线。
"""

from __future__ import annotations

from pathlib import Path

from fastmcp import FastMCP

from orchestrator.adapters.docling_adapter import DoclingAdapter
from orchestrator.cache import CacheManager
from orchestrator.config import get_settings

mcp = FastMCP("scholar-defense-docling")


@mcp.tool()
async def parse_academic_pdf(
    task_id: str,
    pdf_paths: list[str],
    use_cache: bool = True,
) -> str:
    """解析 1 篇或多篇学术论文 PDF，导出原图切片并返回 ParseResult JSON。"""
    settings = get_settings()
    cache = CacheManager(settings.cache_root_path)
    adapter = DoclingAdapter(settings=settings, cache_manager=cache)

    entries: list[tuple[str, Path]] = []
    for raw in pdf_paths:
        p = Path(raw)
        if not p.is_absolute():
            p = settings.project_root / p
        entries.append((p.name, p))

    result = await adapter.parse_papers(
        task_id=task_id,
        pdf_entries=entries,
        use_cache=use_cache,
    )
    return result.model_dump_json(indent=2)


if __name__ == "__main__":
    mcp.run(transport="stdio")
