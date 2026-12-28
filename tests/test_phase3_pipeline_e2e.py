"""Phase 3 端到端全链路测试：
使用真实 9 页顶会论文 sample_paper.pdf 完整走通：
POST /api/tasks -> SSE 实时事件流 -> PARSING -> ALIGNING -> GENERATING_PPT -> DEFENSE_PREP -> COMPLETED
-> 原文溯源片段反查 (/chunks/{chunk_id}) -> 可编辑 .pptx 下载与重新解析验证。
"""

from __future__ import annotations

import io
import time
from pathlib import Path

from fastapi.testclient import TestClient
from pptx import Presentation

from orchestrator.config import Settings
from orchestrator.main import create_app

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PAPER = PROJECT_ROOT / "sample_paper.pdf"


def test_phase3_full_pipeline_e2e_with_real_paper() -> None:
    """使用真实论文 sample_paper.pdf 跑通完整 4 阶段状态机、SSE、角标反查与 PPTX 下载。"""
    assert SAMPLE_PAPER.exists(), "缺少真实测试论文 sample_paper.pdf"

    cfg = Settings(
        DEMO_MODE=True,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. 上传真实论文（同时测试中文原始文件名兼容）
        with SAMPLE_PAPER.open("rb") as fh:
            resp = client.post(
                "/api/tasks",
                files={"files": ("DenseNet_论文测试.pdf", fh, "application/pdf")},
                data={"demo_mode": "true", "duration_minutes": "10", "use_cache": "true"},
            )
        assert resp.status_code == 200, resp.text
        created = resp.json()
        task_id = created["task_id"]

        # 2. 订阅 SSE 实时事件流直至完成
        sse_events: list[str] = []
        with client.stream("GET", f"/api/tasks/{task_id}/events") as stream:
            assert stream.status_code == 200
            for line in stream.iter_lines():
                if line:
                    sse_events.append(line)
                if line.startswith("event: done"):
                    break

        joined_sse = "\n".join(sse_events)
        assert "event: snapshot" in joined_sse
        assert "event: done" in joined_sse

        # 3. 查询完整任务产物并逐项严格断言
        detail_resp = client.get(f"/api/tasks/{task_id}")
        assert detail_resp.status_code == 200
        state = detail_resp.json()
        assert state["stage"] == "COMPLETED", state
        assert state["progress"] == 100

        # 验证四个核心阶段均显式留痕
        stages_seen = {entry["stage"] for entry in state["logs"]}
        for required_stage in ("PARSING", "ALIGNING", "GENERATING_PPT", "DEFENSE_PREP"):
            assert required_stage in stages_seen, f"缺少阶段日志: {required_stage}"

        # 校验 ParseResult -> KnowledgeBrief -> SlideDeckPlan -> DefensePack 契约锁死
        parse_res = state["parse_result"]
        brief = state["knowledge_brief"]
        plan = state["slide_deck_plan"]
        pack = state["defense_pack"]

        assert len(parse_res["assets"]) >= 6
        assert len(brief["structured_notes"]) >= 3
        assert len(brief["baseline_comparisons"]) >= 1
        assert len(plan["slides"]) >= 6
        assert len(pack["slide_scripts"]) == len(plan["slides"])
        assert len(pack["devil_qa"]) == 5  # 严格 5 个魔鬼评委追问

        # 验证 SlideDeckPlan 至少有 3 页成功回填了真实原图切片
        bound_asset_count = sum(len(s["assets"]) for s in plan["slides"])
        assert bound_asset_count >= 4

        # 4. 验证溯源角标点击反查原文片段接口 (/chunks/{chunk_id})
        qa_citation = pack["devil_qa"][0]["citations"][0]
        chunk_id = qa_citation["chunk_id"]
        chunk_resp = client.get(f"/api/tasks/{task_id}/chunks/{chunk_id}")
        assert chunk_resp.status_code == 200
        chunk_body = chunk_resp.json()
        assert chunk_body["chunk"]["chunk_id"] == chunk_id
        assert len(chunk_body["chunk"]["content"]) > 20

        # 5. 验证原图静态预览 URL 可访问
        preview_url = parse_res["assets"][0]["preview_url"]
        img_resp = client.get(preview_url)
        assert img_resp.status_code == 200
        assert len(img_resp.content) > 1024

        # 6. 验证可编辑 .pptx 下载并重新打开校验内嵌图与备注角标
        dl_resp = client.get(pack["ppt_download_url"])
        assert dl_resp.status_code == 200
        assert len(dl_resp.content) > 25_000

        prs = Presentation(io.BytesIO(dl_resp.content))
        assert len(prs.slides) == len(plan["slides"])
        pic_count = 0
        for slide in prs.slides:
            notes_text = slide.notes_slide.notes_text_frame.text
            assert "[" in notes_text and "]" in notes_text
            for shape in slide.shapes:
                if shape.shape_type == 13:
                    pic_count += 1
        assert pic_count >= 4

        # 7. 验证一键 Demo 演示接口
        demo_resp = client.post("/api/tasks/demo?demo_mode=true")
        assert demo_resp.status_code == 200
        demo_tid = demo_resp.json()["task_id"]
        for _ in range(40):
            st = client.get(f"/api/tasks/{demo_tid}").json()
            if st["stage"] == "COMPLETED":
                break
            time.sleep(0.1)
        assert client.get(f"/api/tasks/{demo_tid}").json()["stage"] == "COMPLETED"
