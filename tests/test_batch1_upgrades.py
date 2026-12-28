"""批次 1 升级验证测试：
1. /health 返回真实 LLM 探测条目（未配置时 reachable=False）与本地 Docling SDK 绿灯（reachable=True）。
2. 当 demo_mode=False 且 .env 有效时，Stage 2 / Stage 3 / Stage 4 真正调用在线大模型而非离线模板缓存。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from orchestrator.cache import CacheManager
from orchestrator.config import Settings
from orchestrator.llm_client import LLMClient
from orchestrator.main import create_app
from orchestrator.schemas import (
    AssetRef,
    BaselineRow,
    CitationAnchor,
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
from orchestrator.adapters.open_notebook_adapter import OpenNotebookAdapter
from orchestrator.stages.aligning import run_aligning_stage
from orchestrator.stages.defense_prep import run_defense_prep_stage
from orchestrator.stages.slide_planning import run_slide_planning_stage


def test_health_reports_local_docling_green_and_llm_status(tmp_path: Path) -> None:
    """验证本机已安装 docling 时 /health 中 docling 亮绿灯，且包含 llm 模型状态。"""
    cfg = Settings(
        DEMO_MODE=True,
        CACHE_DIR=str(tmp_path / "assets_cache"),
        LLM_API_KEY="",
        LLM_PROVIDER="deepseek",
        LLM_MODEL="deepseek-chat",
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)
    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    svc_map = {item["name"]: item for item in body["services"]}

    assert "docling" in svc_map
    assert svc_map["docling"]["reachable"] is True
    assert "Docling" in svc_map["docling"]["detail"]

    assert "llm" in svc_map
    assert svc_map["llm"]["reachable"] is False
    assert "deepseek-chat" in svc_map["llm"]["detail"]
    assert body["extra"]["llm_model"] == "deepseek-chat"


@pytest.mark.asyncio
async def test_online_llm_called_in_stage2_3_4_when_demo_mode_off(tmp_path: Path) -> None:
    """验证关闭演示模式且配置有效 LLM_API_KEY 时，Stage 2/3/4 绕过离线模板真正调用在线 LLM。"""
    cfg = Settings(
        DEMO_MODE=False,
        CACHE_DIR=str(tmp_path / "assets_cache"),
        LLM_API_KEY="sk-live-simulated-key",
        LLM_PROVIDER="deepseek",
        LLM_MODEL="deepseek-chat",
        LLM_FALLBACK_ENABLED=False,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    cache = CacheManager(cfg.cache_root_path)
    sha = "b" * 64
    asset = AssetRef(
        asset_id="p1_fig_01",
        asset_type="figure",
        local_path="assets_cache/t_live/p1_fig_01.png",
        preview_url="/assets/t_live/p1_fig_01.png",
        caption="Figure 1: Live LLM Test Architecture",
        paper_name="live_paper.pdf",
        page_number=1,
        section="Method",
    )
    parse_result = ParseResult(
        task_id="t_live",
        combined_sha256=sha,
        papers=[
            ParsedPaperMeta(
                paper_id="p1",
                paper_name="live_paper.pdf",
                sha256=sha,
                page_count=6,
                title="Live LLM Integration Paper",
                authors=["Tester"],
                markdown_path="assets_cache/t_live/p1.md",
            )
        ],
        chunks=[
            TextChunk(
                chunk_id="p1_c_001",
                paper_name="live_paper.pdf",
                section="Method",
                page_number=1,
                content="Our live method improves accuracy to 95.2%.",
            )
        ],
        assets=[asset],
    )

    cit = CitationAnchor(
        label="[live_paper.pdf, Method/p.1]",
        paper_name="live_paper.pdf",
        section="Method",
        page_number=1,
        chunk_id="p1_c_001",
        quote_snippet="Our live method improves accuracy to 95.2%.",
    )

    live_brief = KnowledgeBrief(
        task_id="t_live",
        executive_summary="在线大模型生成的实时摘要 [live_paper.pdf, Method/p.1]。",
        structured_notes=[
            StructuredNoteSection(
                section_title="在线生成拆解",
                summary="来自实时 LLM",
                points=[NotePoint(statement="实时精度 95.2%", citations=[cit])],
            )
        ],
        baseline_comparisons=[
            BaselineRow(
                method_name="Base-X",
                dataset="TestBench",
                metric_name="Acc",
                value="90.0%",
                delta_vs_ours="+5.2%",
                citations=[cit],
            )
        ],
        weaknesses_and_gaps=[
            WeaknessItem(
                category="limitations",
                title="局限性",
                description="仅测单基准",
                citations=[cit],
            )
        ],
        assets=[asset],
    )

    live_plan = SlideDeckPlan(
        task_id="t_live",
        deck_title="在线大模型答辩 PPT",
        total_duration_minutes=5,
        slides=[
            SlideItem(
                slide_index=i,
                section_tag="核心方法",
                title=f"实时大模型编排页 {i}",
                layout_type="text_with_asset" if i == 2 else "text_only",
                bullets=["实时要点 1", "实时要点 2"],
                asset_ids=["p1_fig_01"] if i == 2 else [],
                speaker_notes="在线生成的备注内容 [live_paper.pdf, Method/p.1]。",
                citations=[cit],
                estimated_seconds=50,
            )
            for i in range(1, 7)
        ],
    )

    live_defense_draft = {
        "slide_scripts": [
            SlideScriptItem(
                slide_index=i,
                slide_title=f"实时大模型编排页 {i}",
                allocated_seconds=50,
                pacing_tip="平稳讲述",
                verbatim_script="这是在线大模型生成的逐字稿。",
                citations=[cit],
            ).model_dump()
            for i in range(1, 7)
        ],
        "devil_qa": [
            DevilQAItem(
                qa_id=f"qa_0{i}",
                attack_category="limitations" if i % 2 == 0 else "ablation",
                sharp_question=f"在线大模型追问 {i}",
                why_judges_ask="检验泛化性",
                recommended_answer=f"实时证据显示精度 95.2% [live_paper.pdf, Method/p.1]。",
                key_evidence_numbers=["95.2%"],
                citations=[cit],
                related_asset_ids=["p1_fig_01"],
            ).model_dump()
            for i in range(1, 6)
        ],
    }

    invoked_stages: list[int] = []

    async def mock_online_invoker(base_url, api_key, model, messages) -> str:
        assert api_key == "sk-live-simulated-key"
        call_no = len(invoked_stages) + 1
        invoked_stages.append(call_no)
        if call_no == 1:
            return live_brief.model_dump_json()
        if call_no == 2:
            return live_plan.model_dump_json()
        return json.dumps(live_defense_draft, ensure_ascii=False)

    llm_client = LLMClient(cfg, invoker=mock_online_invoker)
    onb = OpenNotebookAdapter(cfg)

    # 非演示模式传入 use_cache=False：三个阶段全部真实触发 mock_online_invoker
    brief, logs2 = await run_aligning_stage(
        parse_result=parse_result,
        settings=cfg,
        cache=cache,
        open_notebook=onb,
        llm_client=llm_client,
        use_cache=False,
    )
    assert "在线大模型生成的实时摘要" in brief.executive_summary
    assert any("LLM (deepseek" in m for m in logs2)

    plan, logs3 = await run_slide_planning_stage(
        parse_result=parse_result,
        brief=brief,
        settings=cfg,
        cache=cache,
        llm_client=llm_client,
        duration_minutes=5,
        use_cache=False,
    )
    assert plan.deck_title == "在线大模型答辩 PPT"
    assert len(plan.slides) == 6
    assert len(plan.slides[1].assets) == 1
    assert any("LLM (deepseek" in m for m in logs3)

    pack, logs4 = await run_defense_prep_stage(
        parse_result=parse_result,
        brief=brief,
        plan=plan,
        ppt_local_path="assets_cache/t_live/defense.pptx",
        ppt_download_url="/api/tasks/t_live/download/pptx",
        renderer_used="python_pptx_fallback",
        settings=cfg,
        cache=cache,
        llm_client=llm_client,
        use_cache=False,
    )
    assert pack.slide_scripts[0].verbatim_script == "这是在线大模型生成的逐字稿。"
    assert len(pack.devil_qa) == 5
    assert any("LLM (deepseek" in m for m in logs4)
    assert invoked_stages == [1, 2, 3]
