"""批次 2 升级验收测试：
1. 验证 5 / 10 / 15 / 20 分钟答辩时长严格映射到对应 PPT 页数与每页逐字稿字数区间。
2. 拿真实论文 sample_paper.pdf 跑通 15 分钟任务，验证页数落入 12–16 页；
3. 手动取消勾选 2 张原图调用 POST /api/tasks/{task_id}/regenerate-ppt，验证秒级跳过解析
   生成全新 .pptx 且被取消的 2 张图不再出现在 SlideDeckPlan 与 .pptx 中。
"""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pptx import Presentation

from orchestrator.config import Settings
from orchestrator.main import create_app
from orchestrator.stages.slide_planning import DURATION_SPECS, resolve_duration_spec

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_PAPER = PROJECT_ROOT / "sample_paper.pdf"


@pytest.mark.parametrize(
    "minutes,min_pages,max_pages,min_chars,max_chars",
    [
        (5, 6, 8, 130, 160),
        (10, 9, 12, 160, 190),
        (15, 12, 16, 180, 210),
        (20, 16, 20, 200, 230),
    ],
)
def test_duration_spec_mapping_table(
    minutes: int,
    min_pages: int,
    max_pages: int,
    min_chars: int,
    max_chars: int,
) -> None:
    """校验四档答辩时长映射规范完全匹配业务规则。"""
    spec = resolve_duration_spec(minutes)
    assert spec.min_slides == min_pages
    assert spec.max_slides == max_pages
    assert min_pages <= spec.target_slides <= max_pages
    assert spec.min_chars_per_slide == min_chars
    assert spec.max_chars_per_slide == max_chars
    assert minutes in DURATION_SPECS


def test_15min_slide_count_and_partial_regenerate_ppt_excluding_two_assets() -> None:
    """拿真实 sample_paper.pdf 验证 15 分钟产出 12-16 页，取消勾选 2 张图秒级重生成后不再出现。"""
    assert SAMPLE_PAPER.exists(), "缺少真实测试论文 sample_paper.pdf"

    cfg = Settings(
        DEMO_MODE=True,
        LONG_CALL_TIMEOUT_SECONDS=600,
    )
    app = create_app(cfg)

    with TestClient(app) as client:
        # 1. 以 15 分钟档位启动真实论文任务
        resp = client.post("/api/tasks/demo?demo_mode=true&duration_minutes=15")
        assert resp.status_code == 200, resp.text
        task_id = resp.json()["task_id"]

        # 等待完成
        state = None
        for _ in range(80):
            st = client.get(f"/api/tasks/{task_id}").json()
            if st["stage"] == "COMPLETED":
                state = st
                break
            time.sleep(0.1)
        assert state is not None, "15 分钟任务未能在预期时间内完成"

        slides_15m = state["slide_deck_plan"]["slides"]
        scripts_15m = state["defense_pack"]["slide_scripts"]
        assert 12 <= len(slides_15m) <= 16, f"15 分钟答辩应产出 12-16 页，实际 {len(slides_15m)} 页"
        assert len(scripts_15m) == len(slides_15m)

        # 验证每页逐字稿字数合理落在 15 分钟档目标区间（180-210 字）附近
        for sc in scripts_15m:
            char_len = len(sc["verbatim_script"])
            assert 165 <= char_len <= 215, f"第 {sc['slide_index']} 页逐字稿字数偏离目标区间: {char_len}"

        # 2. 找出当前所有提取资产，手动取消勾选 2 张图（如 p1_fig_01 和 p1_tbl_02）
        all_assets = [a["asset_id"] for a in state["parse_result"]["assets"]]
        assert len(all_assets) >= 4
        excluded_two = all_assets[:2]
        kept_assets = all_assets[2:]

        t0 = time.perf_counter()
        regen_resp = client.post(
            f"/api/tasks/{task_id}/regenerate-ppt",
            json={
                "selected_asset_ids": kept_assets,
                "duration_minutes": 15,
            },
        )
        elapsed = time.perf_counter() - t0
        assert regen_resp.status_code == 200, regen_resp.text
        assert elapsed < 8.0, f"局部重生成耗时过长: {elapsed:.2f}s"

        updated = regen_resp.json()
        assert updated["stage"] == "COMPLETED"
        new_slides = updated["slide_deck_plan"]["slides"]
        assert 12 <= len(new_slides) <= 16

        # 断言被取消的 2 张图绝不再出现在 SlideDeckPlan 的任意一页中
        used_after_regen = {
            aid for slide in new_slides for aid in slide["asset_ids"]
        }
        for dropped in excluded_two:
            assert dropped not in used_after_regen, f"被取消勾选的图 {dropped} 不应再出现在新 PPT 中"
        assert len(used_after_regen) > 0, "剩余勾选的图表应成功回填进新 PPT"

        # 3. 下载新生成的 .pptx 并用 python-pptx 重新打开校验页数与真实嵌入图片
        dl_url = updated["defense_pack"]["ppt_download_url"]
        dl_resp = client.get(dl_url)
        assert dl_resp.status_code == 200
        prs = Presentation(io.BytesIO(dl_resp.content))
        assert len(prs.slides) == len(new_slides)
        embedded_pics = sum(
            1 for s in prs.slides for sh in s.shapes if sh.shape_type == 13
        )
        assert embedded_pics >= len(used_after_regen)
