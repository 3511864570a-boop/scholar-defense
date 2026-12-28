"""Phase 2 集成与验收测试：
1. 使用根目录真实 9 页顶会论文 sample_paper.pdf (DenseNet) 跑通 Docling 高精度解析与切片提取，
   验证真实原图 PNG 产出、原文 Caption、TextChunk 与二次 SHA-256 缓存秒级命中。
2. 验证 mcp_wrappers/presenton_mcp.py 在 Presenton (:5001) 关闭状态下自动触发 python-pptx
   离线兜底渲染器，并重新打开产出的 .pptx 校验页数、真实嵌入原图与备注区溯源角标。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pptx import Presentation

from mcp_wrappers.presenton_mcp import execute_render_defense_pptx
from orchestrator.adapters.docling_adapter import DoclingAdapter
from orchestrator.cache import CacheManager
from orchestrator.config import Settings
from orchestrator.schemas import CitationAnchor, SlideDeckPlan, SlideItem

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PAPER = PROJECT_ROOT / "sample_paper.pdf"


@pytest.mark.asyncio
async def test_phase2_real_paper_docling_and_pptx_fallback() -> None:
    """拿真实论文 sample_paper.pdf 全程跑通 Docling 切片提取 -> SlideDeckPlan 绑定 -> python-pptx 离线渲染。"""
    assert SAMPLE_PAPER.exists(), (
        f"Phase 2 前置门禁未满足：缺少真实测试论文 {SAMPLE_PAPER}"
    )

    settings = Settings(
        DEMO_MODE=True,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    cache = CacheManager(settings.cache_root_path)
    adapter = DoclingAdapter(settings=settings, cache_manager=cache)

    # 1. 首次解析真实 9 页 DenseNet 论文
    progress_logs: list[str] = []

    async def _log(msg: str) -> None:
        progress_logs.append(msg)

    task_id = "phase2_real_test"
    parse_result = await adapter.parse_papers(
        task_id=task_id,
        pdf_entries=[(SAMPLE_PAPER.name, SAMPLE_PAPER)],
        use_cache=True,
        on_progress=_log,
    )

    assert parse_result.degraded is False, f"期望原生 Docling 解析成功，不应降级: {parse_result.degraded_reason}"
    assert parse_result.papers[0].page_count == 9
    assert len(parse_result.chunks) >= 8, "应从 9 页论文中提取出丰富的原文溯源块"
    assert len(parse_result.assets) >= 4, (
        f"应从真实论文提取出至少 4 张原图或表格切片，当前仅 {len(parse_result.assets)}"
    )

    # 验证每个 AssetRef 对应的 PNG 切片真实存在且非空
    for asset in parse_result.assets:
        abs_img = settings.project_root / Path(asset.local_path)
        assert abs_img.exists(), f"原图切片文件不存在: {abs_img}"
        assert abs_img.stat().st_size > 1024, f"原图切片过小疑似损坏: {abs_img}"
        assert asset.caption.strip() != ""

    # 2. 二次解析同一篇 PDF，必须秒级命中 SHA-256 缓存且路径正确映射至新 task_id
    cache_logs: list[str] = []
    cached_result = await adapter.parse_papers(
        task_id="phase2_cache_hit_test",
        pdf_entries=[(SAMPLE_PAPER.name, SAMPLE_PAPER)],
        use_cache=True,
        on_progress=lambda m: _async_append(cache_logs, m),
    )
    assert cached_result.combined_sha256 == parse_result.combined_sha256
    assert any("缓存" in line for line in cache_logs)
    assert cached_result.assets[0].preview_url.startswith("/assets/phase2_cache_hit_test/")

    # 3. 构造绑定真实 asset_id 的 SlideDeckPlan，并经 presenton_mcp 触发 python-pptx 离线兜底
    first_chunk = parse_result.chunks[0]
    citation = CitationAnchor(
        label=f"[{SAMPLE_PAPER.name}, {first_chunk.section}/p.{first_chunk.page_number}]",
        paper_name=SAMPLE_PAPER.name,
        section=first_chunk.section,
        page_number=first_chunk.page_number,
        chunk_id=first_chunk.chunk_id,
        quote_snippet=first_chunk.content[:120],
    )

    chosen_assets = parse_result.assets[:2]
    plan = SlideDeckPlan(
        task_id=task_id,
        deck_title=parse_result.papers[0].title,
        subtitle="Phase 2 真实论文离线兜底答辩演示",
        total_duration_minutes=10,
        slides=[
            SlideItem(
                slide_index=1,
                section_tag="答辩封面",
                title=parse_result.papers[0].title,
                layout_type="title",
                bullets=["密集连接卷积网络核心思想", "端到端原图零失真回填验证"],
                asset_ids=[],
                speaker_notes=f"欢迎各位评委，本次汇报围绕 DenseNet 展开 {citation.label}。",
                citations=[citation],
                estimated_seconds=45,
            ),
            SlideItem(
                slide_index=2,
                section_tag="核心架构",
                title="密集连接机制与原文架构图",
                layout_type="text_with_asset",
                bullets=[
                    "任意两层之间建立直接前向连接，极大缓解梯度消失",
                    "特征复用显著降低模型参数量与计算开销",
                    "右侧直接嵌入 Docling 切出的论文原图，严禁重绘",
                ],
                asset_ids=[chosen_assets[0].asset_id],
                speaker_notes=f"请重点关注右侧论文原图展示的连接结构 {citation.label}。",
                citations=[citation],
                estimated_seconds=90,
            ),
            SlideItem(
                slide_index=3,
                section_tag="实验对比",
                title="基准数据集结果与图表对照",
                layout_type="two_assets" if len(chosen_assets) == 2 else "text_with_asset",
                bullets=[
                    "在 CIFAR-10/100、SVHN 与 ImageNet 上刷新 SOTA",
                    "同等精度下参数量大幅优于 ResNet 基线",
                ],
                asset_ids=[a.asset_id for a in chosen_assets],
                speaker_notes=f"实验数据详见论文原表与曲线图 {citation.label}。",
                citations=[citation],
                estimated_seconds=100,
            ),
        ],
    ).bind_and_validate_assets(parse_result.assets)

    output_rel = f"assets_cache/{task_id}/defense_phase2_test.pptx"
    render_res = await execute_render_defense_pptx(
        slide_deck_plan_json=plan.model_dump_json(),
        output_relative_path=output_rel,
        force_fallback=False,  # :5001 未启动时自动触发 python-pptx 离线兜底
    )

    assert render_res["renderer_used"] == "python_pptx_fallback"
    assert render_res["degraded"] is True
    assert render_res["slide_count"] == 3
    assert render_res["embedded_assets_count"] >= 2

    pptx_file = settings.project_root / Path(render_res["ppt_local_path"])
    assert pptx_file.exists() and pptx_file.stat().st_size > 20_000

    # 4. 重新打开 .pptx 验证可编辑性、图片嵌入与每页备注区溯源角标
    prs = Presentation(str(pptx_file))
    assert len(prs.slides) == 3

    picture_shapes = 0
    for slide in prs.slides:
        notes_text = slide.notes_slide.notes_text_frame.text
        assert "[" in notes_text and "]" in notes_text, "每页备注区必须保留溯源角标"
        for shape in slide.shapes:
            if shape.shape_type == 13:  # MSO_SHAPE_TYPE.PICTURE == 13
                picture_shapes += 1
                assert len(shape.image.blob) > 1024

    assert picture_shapes >= 2, f"PPT 中实际嵌入的真实图片数量不足: {picture_shapes}"


async def _async_append(buf: list[str], msg: str) -> None:
    buf.append(msg)
