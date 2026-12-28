"""Presenton FastMCP Server（固定端口 8001，SSE 模式）。

严格遵循核心架构红线：
- 不魔改 Presenton 上游源码；通过 FastMCP 将 Presenton (:5001) REST API 封装为标准 MCP Tool。
- 接收锁死的 SlideDeckPlan JSON 与 asset_id 原图映射，套用学术母版生成可编辑 .pptx。
- 内置 python-pptx 离线兜底渲染器：当 Presenton (:5001) 未启动、超时或异常时无缝降级，
  保障比赛现场演示与离线开发 100% 产出可编辑 .pptx。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
from fastmcp import FastMCP
from starlette.requests import Request
from starlette.responses import JSONResponse

from orchestrator.config import get_settings
from orchestrator.renderers.pptx_fallback import render_slide_deck_fallback
from orchestrator.schemas import SlideDeckPlan

mcp = FastMCP("scholar-defense-presenton")


def _resolve_output_path(output_relative_path: str, project_root: Path) -> Path:
    raw = Path(output_relative_path)
    return raw if raw.is_absolute() else (project_root / raw)


async def _probe_presenton(api_url: str, timeout: float = 0.4) -> tuple[bool, str]:
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=0.3),
            trust_env=False,
        ) as client:
            resp = await client.get(f"{api_url.rstrip('/')}/")
            return resp.status_code < 500, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, f"{type(exc).__name__}: {exc}"


async def _try_presenton_rest_api(
    plan: SlideDeckPlan,
    output_path: Path,
    api_url: str,
    timeout_seconds: int,
) -> dict[str, Any] | None:
    """尝试调用外部 Presenton (:5001) REST API 生成 PPTX。

    若服务未启动、接口不兼容或返回异常，返回 None 以触发 python-pptx 离线兜底。
    """
    reachable, _ = await _probe_presenton(api_url)
    if not reachable:
        return None

    payload = {
        "title": plan.deck_title,
        "subtitle": plan.subtitle,
        "n_slides": len(plan.slides),
        "language": "Chinese",
        "slides": [
            {
                "slide_index": s.slide_index,
                "section_tag": s.section_tag,
                "title": s.title,
                "layout_type": s.layout_type,
                "bullets": s.bullets,
                "asset_ids": s.asset_ids,
                "assets": [a.model_dump() for a in s.assets],
                "speaker_notes": s.speaker_notes,
            }
            for s in plan.slides
        ],
    }

    endpoint = f"{api_url.rstrip('/')}/api/v1/ppt/presentation/generate"
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(float(timeout_seconds), connect=5.0),
            trust_env=False,
        ) as client:
            resp = await client.post(endpoint, json=payload)
            if resp.status_code != 200:
                return None

            content_type = resp.headers.get("content-type", "")
            output_path.parent.mkdir(parents=True, exist_ok=True)

            if "presentationml" in content_type or "octet-stream" in content_type:
                output_path.write_bytes(resp.content)
                return {
                    "slide_count": len(plan.slides),
                    "embedded_assets_count": sum(len(s.assets) for s in plan.slides),
                }

            data = resp.json()
            download_path = data.get("path") or data.get("download_url")
            if download_path:
                dl_url = (
                    download_path
                    if str(download_path).startswith("http")
                    else f"{api_url.rstrip('/')}/{str(download_path).lstrip('/')}"
                )
                file_resp = await client.get(dl_url)
                if file_resp.status_code == 200 and file_resp.content:
                    output_path.write_bytes(file_resp.content)
                    return {
                        "slide_count": len(plan.slides),
                        "embedded_assets_count": sum(len(s.assets) for s in plan.slides),
                    }
    except Exception:
        return None

    return None


async def execute_render_defense_pptx(
    slide_deck_plan_json: str,
    output_relative_path: str,
    force_fallback: bool = False,
) -> dict[str, Any]:
    """核心渲染执行函数：主走 Presenton REST API，异常自动无缝切 python-pptx 兜底。"""
    settings = get_settings()
    plan = SlideDeckPlan.model_validate_json(slide_deck_plan_json)
    output_path = _resolve_output_path(output_relative_path, settings.project_root)

    if not force_fallback:
        presenton_res = await _try_presenton_rest_api(
            plan=plan,
            output_path=output_path,
            api_url=settings.presenton_api_url,
            timeout_seconds=settings.long_call_timeout_seconds,
        )
        if presenton_res is not None:
            rel_path = (
                output_path.relative_to(settings.project_root).as_posix()
                if output_path.is_relative_to(settings.project_root)
                else output_path.as_posix()
            )
            return {
                "ppt_local_path": rel_path,
                "renderer_used": "presenton_mcp",
                "slide_count": presenton_res["slide_count"],
                "embedded_assets_count": presenton_res["embedded_assets_count"],
                "degraded": False,
                "degraded_reason": None,
            }

    # 离线兜底渲染：python-pptx 学术母版 + 真实原图嵌入 + 备注区溯源角标
    theme_path = settings.templates_dir_path / "ppt_templates" / "academic_theme.json"
    fallback_res = render_slide_deck_fallback(
        plan=plan,
        output_path=output_path,
        project_root=settings.project_root,
        theme_path=theme_path,
    )
    rel_path = (
        output_path.relative_to(settings.project_root).as_posix()
        if output_path.is_relative_to(settings.project_root)
        else output_path.as_posix()
    )
    reason = (
        "手动启用离线兜底渲染"
        if force_fallback
        else f"Presenton ({settings.presenton_api_url}) 不可达或未响应，已自动切换 python-pptx 离线兜底渲染器"
    )
    return {
        "ppt_local_path": rel_path,
        "renderer_used": "python_pptx_fallback",
        "slide_count": fallback_res["slide_count"],
        "embedded_assets_count": fallback_res["embedded_assets_count"],
        "degraded": True,
        "degraded_reason": reason,
    }


@mcp.custom_route("/health", methods=["GET"])
async def presenton_mcp_health(_: Request) -> JSONResponse:
    """FastMCP Server 健康检查端点，供中央编排 :8000/health 探测。"""
    settings = get_settings()
    reachable, detail = await _probe_presenton(settings.presenton_api_url)
    return JSONResponse(
        {
            "status": "ok",
            "service": "presenton-fastmcp",
            "port": settings.presenton_mcp_port,
            "presenton_upstream_reachable": reachable,
            "presenton_upstream_detail": detail,
            "fallback_renderer": "python-pptx",
        }
    )


@mcp.tool()
async def check_presenton_health() -> str:
    """检查外部 Presenton (:5001) 服务连通性与离线兜底状态。"""
    settings = get_settings()
    reachable, detail = await _probe_presenton(settings.presenton_api_url)
    return json.dumps(
        {
            "presenton_api_url": settings.presenton_api_url,
            "reachable": reachable,
            "detail": detail,
            "fallback_available": True,
            "fallback_renderer": "python-pptx",
        },
        ensure_ascii=False,
    )


@mcp.tool()
async def render_defense_pptx(
    slide_deck_plan_json: str,
    output_relative_path: str,
    force_fallback: bool = False,
) -> str:
    """接收 SlideDeckPlan JSON 与 asset_id 原图映射，生成可编辑的学术答辩 .pptx。"""
    result = await execute_render_defense_pptx(
        slide_deck_plan_json=slide_deck_plan_json,
        output_relative_path=output_relative_path,
        force_fallback=force_fallback,
    )
    return json.dumps(result, ensure_ascii=False)


if __name__ == "__main__":
    cfg = get_settings()
    mcp.run(
        transport="sse",
        host=cfg.presenton_mcp_host,
        port=cfg.presenton_mcp_port,
    )
