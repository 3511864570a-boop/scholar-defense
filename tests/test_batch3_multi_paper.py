"""批次 3 升级验收测试：多论文横向对比引擎（双真实 PDF 全流程 + 缓存复现）。

使用两篇真实 9 页顶会论文（sample_paper.pdf: DenseNet, sample_paper_2.pdf: MobileNets）验证：
1. 自动识别多论文模式（is_multi_paper=True, paper_count=2）；
2. Docling 切片按 doc1_ / doc2_ 清晰区分来源文献，无编号冲突；
3. Stage 2 自动产出 4 维度跨论文对比三线表（每格含 [论文简称, 第X页] 角标）；
4. Stage 3 自动增加横向架构双图并排 + 横向方法对比三线表 + 实验指标对比三线表共 3 页专页，
   且 .pptx 真实包含原生可编辑 PowerPoint Table 与双篇原图；
5. Stage 4 魔鬼评委 Q&A 含至少 2 个针对两篇方法优劣取舍与适用边界的对比类追问；
6. 缓存模式二次上传相同 2 篇 PDF 能秒级完整复现多论文对比全部产物与原图。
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
PAPER_1 = PROJECT_ROOT / "sample_paper.pdf"
PAPER_2 = PROJECT_ROOT / "sample_paper_2.pdf"


def _wait_completed(client: TestClient, task_id: str, max_wait_s: float = 360.0) -> dict:
    deadline = time.time() + max_wait_s
    while time.time() < deadline:
        st = client.get(f"/api/tasks/{task_id}").json()
        if st["stage"] in {"COMPLETED", "FAILED"}:
            return st
        time.sleep(0.2)
    raise TimeoutError(f"任务 {task_id} 超时未完成")


def test_multi_paper_horizontal_comparison_and_cache_replay() -> None:
    """拿两篇真实顶会论文跑通多论文横向对比引擎与缓存秒级复现。"""
    assert PAPER_1.exists() and PAPER_2.exists(), "缺少两篇真实测试论文 sample_paper.pdf 与 sample_paper_2.pdf"

    cfg = Settings(
        DEMO_MODE=True,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. 首次同时上传 2 篇真实 PDF
        with PAPER_1.open("rb") as f1, PAPER_2.open("rb") as f2:
            resp = client.post(
                "/api/tasks",
                files=[
                    ("files", ("DenseNet_CVPR.pdf", f1, "application/pdf")),
                    ("files", ("MobileNets_Google.pdf", f2, "application/pdf")),
                ],
                data={"demo_mode": "true", "duration_minutes": "15", "use_cache": "true"},
            )
        assert resp.status_code == 200, resp.text
        created = resp.json()
        assert created["is_multi_paper"] is True
        assert created["paper_count"] == 2
        tid1 = created["task_id"]

        state1 = _wait_completed(client, tid1, max_wait_s=400.0)
        assert state1["stage"] == "COMPLETED", state1.get("error_message")
        assert state1["is_multi_paper"] is True
        assert state1["paper_count"] == 2

        # 2. 校验 doc1_ / doc2_ 资产命名严格区分来源文献且无冲突
        assets = state1["parse_result"]["assets"]
        doc1_assets = [a for a in assets if a["asset_id"].startswith("doc1_")]
        doc2_assets = [a for a in assets if a["asset_id"].startswith("doc2_")]
        assert len(doc1_assets) >= 2, "第一篇论文应提取出 doc1_* 切片资产"
        assert len(doc2_assets) >= 2, "第二篇论文应提取出 doc2_* 切片资产"
        assert len({a["asset_id"] for a in assets}) == len(assets)

        # 3. 校验 Stage 2 跨论文对比三线表（4 维度 + 每格合法角标）
        matrix = state1["knowledge_brief"]["cross_paper_matrix"]
        assert len(matrix) == 4
        dims = [row["dimension"] for row in matrix]
        assert any("架构" in d for d in dims)
        assert any("特性" in d for d in dims)
        assert any("实验" in d for d in dims)
        assert any("优势" in d or "局限" in d for d in dims)
        for row in matrix:
            assert len(row["entries"]) == 2
            for cell in row["entries"]:
                assert cell["citation"]["label"].startswith("[")
                assert cell["citation"]["label"].endswith("]")

        # 4. 校验 Stage 3 横向对比专页（架构双图并排 + 方法三线表 + 实验指标三线表）
        slides = state1["slide_deck_plan"]["slides"]
        assert 12 <= len(slides) <= 16
        comp_slides = [s for s in slides if s["section_tag"] in {"横向架构对比", "横向方法对比", "实验指标对比"}]
        assert len(comp_slides) >= 2, f"应至少包含 2-3 页横向对比专页，实际 {len(comp_slides)}"

        table_slides = [s for s in slides if len(s.get("comparison_table") or []) > 0]
        assert len(table_slides) >= 2, "应包含携带结构化三线表的对比专页"

        pair_slides = [
            s
            for s in slides
            if any(a.startswith("doc1_") for a in s["asset_ids"])
            and any(a.startswith("doc2_") for a in s["asset_ids"])
        ]
        assert len(pair_slides) >= 1, "应包含将两篇论文架构图并排排版的对比专页"

        # 5. 验证 .pptx 可编辑文件真实包含原生 PowerPoint Table 与双篇原图
        dl_resp = client.get(state1["defense_pack"]["ppt_download_url"])
        assert dl_resp.status_code == 200
        prs = Presentation(io.BytesIO(dl_resp.content))
        assert len(prs.slides) == len(slides)
        table_shape_cnt = sum(1 for s in prs.slides for sh in s.shapes if sh.has_table)
        pic_shape_cnt = sum(1 for s in prs.slides for sh in s.shapes if sh.shape_type == 13)
        assert table_shape_cnt >= 2, f".pptx 中应包含原生学术三线表，当前仅 {table_shape_cnt}"
        assert pic_shape_cnt >= 4

        # 6. 验证 Stage 4 魔鬼评委 Q&A 至少包含 2 个双文献优劣取舍与适用边界对比追问
        qa_list = state1["defense_pack"]["devil_qa"]
        assert len(qa_list) == 5
        comparison_qas = [
            q
            for q in qa_list
            if len({c["paper_name"] for c in q["citations"]}) >= 2
        ]
        assert len(comparison_qas) >= 2, "魔鬼评委 Q&A 应至少有 2 题针对两篇方法优劣取舍与边界对比"

        # 7. 缓存模式二次上传相同 2 篇 PDF：秒级复现全部多论文对比产物与原图
        t0 = time.perf_counter()
        with PAPER_1.open("rb") as f1, PAPER_2.open("rb") as f2:
            resp2 = client.post(
                "/api/tasks",
                files=[
                    ("files", ("DenseNet_CVPR.pdf", f1, "application/pdf")),
                    ("files", ("MobileNets_Google.pdf", f2, "application/pdf")),
                ],
                data={"demo_mode": "true", "duration_minutes": "15", "use_cache": "true"},
            )
        assert resp2.status_code == 200
        tid2 = resp2.json()["task_id"]
        state2 = _wait_completed(client, tid2, max_wait_s=20.0)
        elapsed_replay = time.perf_counter() - t0
        assert state2["stage"] == "COMPLETED"
        assert elapsed_replay < 10.0, f"缓存模式复现多论文对比耗时过长: {elapsed_replay:.2f}s"
        assert state2["is_multi_paper"] is True
        assert len(state2["knowledge_brief"]["cross_paper_matrix"]) == 4
        assert any("缓存" in log["message"] for log in state2["logs"])
        # 验证缓存恢复后两篇论文切片图预览 URL 均正常返回 200
        for sample_a in (
            next(a for a in state2["parse_result"]["assets"] if a["asset_id"].startswith("doc1_")),
            next(a for a in state2["parse_result"]["assets"] if a["asset_id"].startswith("doc2_")),
        ):
            r_img = client.get(sample_a["preview_url"])
            assert r_img.status_code == 200 and len(r_img.content) > 1024
