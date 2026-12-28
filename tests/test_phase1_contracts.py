"""Phase 1 契约冻结、缓存编码、LLM 结构化重试与 /health 单元测试。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from orchestrator.cache import CacheManager, compute_combined_sha256, compute_file_sha256
from orchestrator.config import Settings
from orchestrator.llm_client import LLMClient, StructuredGenerationError
from orchestrator.main import create_app
from orchestrator.schemas import (
    AssetRef,
    BaselineRow,
    CitationAnchor,
    DefensePack,
    DevilQAItem,
    KnowledgeBrief,
    NotePoint,
    ParsedPaperMeta,
    ParseResult,
    SlideDeckPlan,
    SlideItem,
    SlideScriptItem,
    StructuredNoteSection,
    TextChunk,
    WeaknessItem,
)


def _sample_asset(asset_id: str = "p1_fig_01") -> AssetRef:
    return AssetRef(
        asset_id=asset_id,
        asset_type="figure",
        local_path=r"assets_cache\task_001\p1_fig_01.png",
        preview_url="/assets/task_001/p1_fig_01.png",
        caption="Figure 1: Overall architecture of ScholarDefense.",
        paper_name="sample_paper.pdf",
        page_number=2,
        section="3. Method",
    )


def _sample_citation() -> CitationAnchor:
    return CitationAnchor(
        label="[sample_paper.pdf, 3. Method/p.2]",
        paper_name="sample_paper.pdf",
        section="3. Method",
        page_number=2,
        chunk_id="p1_c_001",
        quote_snippet="Our pipeline anchors every figure via asset_id.",
    )


def test_full_pipeline_contracts_and_asset_binding() -> None:
    """验证 ParseResult -> KnowledgeBrief -> SlideDeckPlan -> DefensePack 字段锁死与水合。"""
    sha = "a" * 64
    asset = _sample_asset()
    assert asset.local_path == "assets_cache/task_001/p1_fig_01.png"

    parse_result = ParseResult(
        task_id="task_001",
        combined_sha256=sha,
        papers=[
            ParsedPaperMeta(
                paper_id="p1",
                paper_name="sample_paper.pdf",
                sha256=sha,
                page_count=8,
                title="Test Academic Paper",
                authors=["Alice", "Bob"],
                markdown_path="assets_cache/task_001/p1.md",
            )
        ],
        chunks=[
            TextChunk(
                chunk_id="p1_c_001",
                paper_name="sample_paper.pdf",
                section="3. Method",
                page_number=2,
                content="Our pipeline anchors every figure via asset_id.",
            )
        ],
        assets=[asset],
    )

    citation = _sample_citation()
    brief = KnowledgeBrief(
        task_id="task_001",
        executive_summary="本文提出零失真原图锚定流水线 [sample_paper.pdf, 3. Method/p.2]。",
        structured_notes=[
            StructuredNoteSection(
                section_title="核心方法",
                summary="通过 asset_id 精确回填原图。",
                points=[NotePoint(statement="禁止模型重绘实验曲线。", citations=[citation])],
            )
        ],
        baseline_comparisons=[
            BaselineRow(
                method_name="Baseline-A",
                dataset="Bench-2025",
                metric_name="F1",
                value="82.4%",
                delta_vs_ours="+4.1%",
                citations=[citation],
            )
        ],
        weaknesses_and_gaps=[
            WeaknessItem(
                category="limitations",
                title="缺少跨语种测试",
                description="仅验证了中英文双语场景。",
                citations=[citation],
            )
        ],
        assets=parse_result.assets,
    )
    assert brief.assets[0].asset_id == parse_result.assets[0].asset_id
    assert brief.assets[0].caption == parse_result.assets[0].caption

    plan = SlideDeckPlan(
        task_id="task_001",
        deck_title="科研答辩汇报",
        slides=[
            SlideItem(
                slide_index=1,
                section_tag="核心方法",
                title="系统架构设计",
                layout_type="text_with_asset",
                bullets=["松耦合编排", "原图锚定"],
                asset_ids=["p1_fig_01"],
                speaker_notes="架构如图 1 所示 [sample_paper.pdf, 3. Method/p.2]。",
                citations=[citation],
                estimated_seconds=75,
            )
        ],
    )
    bound_plan = plan.bind_and_validate_assets(parse_result.assets)
    assert len(bound_plan.slides[0].assets) == 1
    assert bound_plan.slides[0].assets[0].local_path == asset.local_path
    assert bound_plan.slides[0].assets[0].caption == asset.caption

    # 伪造不存在的 asset_id 必须报错拦截
    bad_plan = plan.model_copy(
        update={
            "slides": [
                plan.slides[0].model_copy(update={"asset_ids": ["p1_fig_999"]})
            ]
        }
    )
    with pytest.raises(ValueError, match="p1_fig_999"):
        bad_plan.bind_and_validate_assets(parse_result.assets)

    # DefensePack 必须严格包含 5 个魔鬼评委 Q&A
    qa_items = [
        DevilQAItem(
            qa_id=f"qa_0{i}",
            attack_category="limitations" if i % 2 == 0 else "ablation",
            sharp_question=f"尖锐追问 {i}",
            why_judges_ask="考察实验严谨性",
            recommended_answer=f"原文消融实验表明性能稳定 [sample_paper.pdf, 3. Method/p.2]。",
            key_evidence_numbers=["+4.1% F1"],
            citations=[citation],
            related_asset_ids=["p1_fig_01"],
        )
        for i in range(1, 6)
    ]
    pack = DefensePack(
        task_id="task_001",
        ppt_local_path="assets_cache/task_001/defense.pptx",
        ppt_download_url="/api/tasks/task_001/download/pptx",
        renderer_used="python_pptx_fallback",
        slide_scripts=[
            SlideScriptItem(
                slide_index=1,
                slide_title="系统架构设计",
                allocated_seconds=75,
                pacing_tip="先讲总体框图，再强调原图锚定模块。",
                verbatim_script="各位评委老师好，这一页展示核心架构。",
                citations=[citation],
            )
        ],
        devil_qa=qa_items,
    )
    assert len(pack.devil_qa) == 5

    # 少于 5 个 Q&A 时必须触发校验错误
    with pytest.raises(ValidationError):
        DefensePack(
            task_id="task_001",
            ppt_local_path="assets_cache/task_001/defense.pptx",
            ppt_download_url="/api/tasks/task_001/download/pptx",
            renderer_used="python_pptx_fallback",
            slide_scripts=pack.slide_scripts,
            devil_qa=qa_items[:4],
        )


def test_citation_validation_rejects_missing_or_invalid_labels() -> None:
    """验证非合规角标与缺失角标的备注区被严格拦截。"""
    with pytest.raises(ValidationError):
        CitationAnchor(
            label="无括号角标",
            paper_name="sample_paper.pdf",
            section="Intro",
            page_number=1,
            chunk_id="p1_c_001",
            quote_snippet="text",
        )

    with pytest.raises(ValidationError):
        SlideItem(
            slide_index=1,
            section_tag="背景",
            title="研究背景",
            bullets=["要点一"],
            speaker_notes="这段备注没有写任何角标，应该被拦截。",
            citations=[_sample_citation()],
        )


def test_cache_manager_sha256_and_utf8_roundtrip(tmp_path: Path) -> None:
    """验证 SHA-256 计算、多篇联合哈希及含中文 UTF-8 缓存读写。"""
    pdf1 = tmp_path / "论文一.pdf"
    pdf2 = tmp_path / "论文二.pdf"
    pdf1.write_bytes(b"%PDF-1.4 sample content 1")
    pdf2.write_bytes(b"%PDF-1.4 sample content 2")

    sha1 = compute_file_sha256(pdf1)
    assert len(sha1) == 64
    assert compute_combined_sha256([pdf1]) == sha1
    assert compute_combined_sha256([pdf1, pdf2]) == compute_combined_sha256([pdf2, pdf1])

    cache = CacheManager(tmp_path / "assets_cache")
    sample = ParseResult(
        task_id="t_cn",
        combined_sha256=sha1,
        papers=[
            ParsedPaperMeta(
                paper_id="p1",
                paper_name="论文一.pdf",
                sha256=sha1,
                page_count=6,
                title="中文科研答辩测试论文",
                authors=["张三"],
                markdown_path="assets_cache/t_cn/p1.md",
            )
        ],
        chunks=[
            TextChunk(
                chunk_id="p1_c_001",
                paper_name="论文一.pdf",
                section="引言",
                page_number=1,
                content="包含中文与公式 α + β = γ 的原文内容。",
            )
        ],
        assets=[],
    )
    cache.save_model(sha1, "parse_result", sample)
    loaded = cache.load_model(sha1, "parse_result", ParseResult)
    assert loaded is not None
    assert loaded.papers[0].title == "中文科研答辩测试论文"
    assert "α + β = γ" in loaded.chunks[0].content


@pytest.mark.asyncio
async def test_llm_client_schema_retries_and_ollama_fallback() -> None:
    """验证 Pydantic 校验失败最多 2 次自动重试，以及主端点异常自动切 Ollama 兜底。"""
    cfg = Settings(
        LLM_API_KEY="sk-test-key",
        LLM_PROVIDER="deepseek",
        LLM_FALLBACK_ENABLED=True,
        LLM_MAX_SCHEMA_RETRIES=2,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )

    valid_json = json.dumps(
        {
            "label": "[sample_paper.pdf, Intro/p.1]",
            "paper_name": "sample_paper.pdf",
            "section": "Intro",
            "page_number": 1,
            "chunk_id": "p1_c_001",
            "quote_snippet": "Verified quote",
        },
        ensure_ascii=False,
    )

    # 场景 1：前两次返回非法 JSON/字段错误，第 3 次（第 2 次重试）返回合法 JSON
    calls: list[str] = []

    async def flaky_schema_invoker(base_url, api_key, model, messages) -> str:
        calls.append(base_url)
        if len(calls) == 1:
            return "not-a-json"
        if len(calls) == 2:
            return json.dumps({"label": "bad-format", "paper_name": "x"})
        return f"```json\n{valid_json}\n```"

    client = LLMClient(cfg, invoker=flaky_schema_invoker)
    result, provider = await client.generate_structured("sys", "user", CitationAnchor)
    assert provider == "deepseek"
    assert result.chunk_id == "p1_c_001"
    assert len(calls) == 3  # 初次 + 2 次重试

    # 场景 2：主端点网络异常，自动平滑降级到本地 Ollama
    providers_hit: list[str] = []

    async def fallback_invoker(base_url, api_key, model, messages) -> str:
        providers_hit.append(base_url)
        if "deepseek" in base_url:
            raise ConnectionError("network unreachable")
        return valid_json

    client2 = LLMClient(cfg, invoker=fallback_invoker)
    result2, provider2 = await client2.generate_structured("sys", "user", CitationAnchor)
    assert provider2 == "ollama"
    assert result2.paper_name == "sample_paper.pdf"
    assert len(providers_hit) == 2

    # 场景 3：主端点与兜底端点均失败时抛出 StructuredGenerationError
    async def always_fail(base_url, api_key, model, messages) -> str:
        return "{}"

    client3 = LLMClient(cfg, invoker=always_fail)
    with pytest.raises(StructuredGenerationError):
        await client3.generate_structured("sys", "user", CitationAnchor)


def test_health_endpoint_returns_200_and_port_8000(tmp_path: Path) -> None:
    """验证 /health 健康检查返回 200 OK 且遵守端口与超时红线。"""
    cfg = Settings(
        DEMO_MODE=True,
        CACHE_DIR=str(tmp_path / "assets_cache"),
        ORCHESTRATOR_PORT=8000,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["port"] == 8000
    assert body["long_call_timeout_seconds"] >= 600
    assert len(body["services"]) == 6
    svc_names = {s["name"] for s in body["services"]}
    assert {"llm", "docling", "open_notebook", "presenton", "presenton_mcp", "ollama"} <= svc_names
