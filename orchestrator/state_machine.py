"""ScholarDefense 四阶段异步状态机与 SSE 实时事件总线。

显式维护四个核心阶段状态：
PARSING -> ALIGNING -> GENERATING_PPT -> DEFENSE_PREP -> COMPLETED (或 FAILED)
并通过 asyncio.Queue 向所有前端 SSE 订阅者实时推送进度、日志与最终快照。
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncGenerator, Literal

from orchestrator.adapters.docling_adapter import DoclingAdapter
from orchestrator.adapters.open_notebook_adapter import OpenNotebookAdapter
from orchestrator.adapters.presenton_client import PresentonClient
from orchestrator.cache import CacheManager, atomic_write_text
from orchestrator.config import Settings
from orchestrator.llm_client import LLMClient
from orchestrator.schemas import PipelineStage, RendererType, TaskLogEntry, TaskState
from orchestrator.stages.aligning import run_aligning_stage
from orchestrator.stages.defense_prep import run_defense_prep_stage
from orchestrator.stages.slide_planning import run_slide_planning_stage


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class PipelineOrchestrator:
    """科研答辩全自动流水线中央编排状态机。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.cache = CacheManager(settings.cache_root_path)
        self.llm_client = LLMClient(settings)
        self.docling_adapter = DoclingAdapter(settings=settings, cache_manager=self.cache)
        self.open_notebook_adapter = OpenNotebookAdapter(settings=settings)
        self.presenton_client = PresentonClient(settings=settings)

        self.tasks: dict[str, TaskState] = {}
        self._bg_tasks: dict[str, asyncio.Task] = {}
        self._subscribers: dict[str, list[asyncio.Queue[dict]]] = {}

    def refresh_settings(self, new_settings: Settings) -> None:
        """动态同步最新 .env 配置，确保修改密钥后无需重启即可生效。"""
        self.settings = new_settings
        self.llm_client.settings = new_settings
        self.docling_adapter.settings = new_settings
        self.open_notebook_adapter.settings = new_settings
        self.presenton_client.settings = new_settings

    def _broadcast(self, task_id: str, event_type: str, payload: dict) -> None:
        queues = self._subscribers.get(task_id, [])
        for q in list(queues):
            try:
                q.put_nowait({"event": event_type, "data": payload})
            except asyncio.QueueFull:
                pass

    def _persist_snapshot(self, state: TaskState) -> None:
        task_dir = self.settings.cache_root_path / state.task_id
        task_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(task_dir / "task_state.json", state.model_dump_json(indent=2))

    def _update_state(
        self,
        task_id: str,
        *,
        stage: PipelineStage | None = None,
        progress: int | None = None,
        log_msg: str | None = None,
        log_level: Literal["info", "warning", "error", "success"] = "info",
        degraded_flag: str | None = None,
        error_message: str | None = None,
        **extra_updates,
    ) -> TaskState:
        state = self.tasks[task_id]
        updates: dict = {"updated_at": _utc_now(), **extra_updates}

        effective_stage = stage or state.stage
        if stage is not None:
            updates["stage"] = stage
        if progress is not None:
            updates["progress"] = max(0, min(100, progress))
        if error_message is not None:
            updates["error_message"] = error_message

        if degraded_flag and degraded_flag not in state.degraded_flags:
            updates["degraded_flags"] = [*state.degraded_flags, degraded_flag]

        new_entry: TaskLogEntry | None = None
        if log_msg:
            new_entry = TaskLogEntry(
                stage=effective_stage,
                level=log_level,
                message=log_msg,
            )
            updates["logs"] = [*state.logs, new_entry]

        new_state = state.model_copy(update=updates)
        self.tasks[task_id] = new_state

        self._broadcast(
            task_id,
            "progress",
            {
                "task_id": task_id,
                "stage": new_state.stage.value,
                "progress": new_state.progress,
                "is_multi_paper": new_state.is_multi_paper,
                "paper_count": new_state.paper_count,
                "degraded_flags": new_state.degraded_flags,
                "error_message": new_state.error_message,
                "log": new_entry.model_dump() if new_entry else None,
            },
        )
        return new_state

    def start_task(
        self,
        pdf_entries: list[tuple[str, Path]],
        demo_mode: bool,
        duration_minutes: int = 10,
        use_cache: bool = True,
        task_id: str | None = None,
    ) -> TaskState:
        """创建任务并异步启动四阶段流水线。"""
        tid = task_id or f"task_{uuid.uuid4().hex[:10]}"
        paper_count = len(pdf_entries)
        is_multi = paper_count >= 2
        mode_desc = (
            f"多文献横向对比模式（{paper_count} 篇）" if is_multi else "单论文深度答辩模式"
        )
        initial = TaskState(
            task_id=tid,
            stage=PipelineStage.PENDING,
            progress=0,
            demo_mode=demo_mode,
            is_multi_paper=is_multi,
            paper_count=paper_count,
            logs=[
                TaskLogEntry(
                    stage=PipelineStage.PENDING,
                    level="info",
                    message=(
                        f"任务已创建 [{mode_desc}]：共接收 {paper_count} 篇 PDF "
                        f"({', '.join(name for name, _ in pdf_entries)})，"
                        f"运行模式={'断网演示缓存模式' if demo_mode else '标准在线模式'}"
                    ),
                )
            ],
        )
        self.tasks[tid] = initial
        self._subscribers.setdefault(tid, [])

        bg = asyncio.create_task(
            self._execute_pipeline(
                task_id=tid,
                pdf_entries=pdf_entries,
                demo_mode=demo_mode,
                duration_minutes=duration_minutes,
                use_cache=use_cache,
            )
        )
        self._bg_tasks[tid] = bg
        return initial

    async def _execute_pipeline(
        self,
        task_id: str,
        pdf_entries: list[tuple[str, Path]],
        demo_mode: bool,
        duration_minutes: int,
        use_cache: bool,
    ) -> None:
        """依次执行 PARSING -> ALIGNING -> GENERATING_PPT -> DEFENSE_PREP。"""
        smooth_delay = 0.15 if demo_mode else 0.05
        # 当关闭演示模式且 .env 已配置有效大模型密钥时，Stage 2-4 绕过离线模板缓存，真实调用在线大模型
        llm_stage_use_cache = demo_mode or (use_cache and not self.settings.is_llm_configured)

        try:
            # ==================================================================
            # Stage 1: PARSING
            # ==================================================================
            self._update_state(
                task_id,
                stage=PipelineStage.PARSING,
                progress=8,
                log_msg="[Stage 1/4 PARSING] 启动 Docling 学术论文解析与原图切片提取...",
            )

            async def _on_parse_progress(msg: str) -> None:
                self._update_state(task_id, progress=18, log_msg=msg)

            parse_result = await self.docling_adapter.parse_papers(
                task_id=task_id,
                pdf_entries=pdf_entries,
                use_cache=use_cache or demo_mode,
                on_progress=_on_parse_progress,
            )
            self._update_state(
                task_id,
                stage=PipelineStage.PARSING,
                progress=25,
                parse_result=parse_result,
                degraded_flag="docling_fallback" if parse_result.degraded else None,
                log_level="success",
                log_msg=(
                    f"[PARSING 完成] 解析 {len(parse_result.papers)} 篇论文，"
                    f"提取 {len(parse_result.chunks)} 个原文溯源块与 {len(parse_result.assets)} 张真实原图/三线表切片"
                ),
            )
            await asyncio.sleep(smooth_delay)

            # ==================================================================
            # Stage 2: ALIGNING
            # ==================================================================
            self._update_state(
                task_id,
                stage=PipelineStage.ALIGNING,
                progress=32,
                log_msg="[Stage 2/4 ALIGNING] 执行跨文献知识对齐、结构化论文拆解与 Baseline 对比...",
            )
            brief, align_logs = await run_aligning_stage(
                parse_result=parse_result,
                settings=self.settings,
                cache=self.cache,
                open_notebook=self.open_notebook_adapter,
                llm_client=self.llm_client,
                use_cache=llm_stage_use_cache,
            )
            for msg in align_logs:
                self._update_state(
                    task_id,
                    progress=45,
                    log_level="warning" if ("降级" in msg or "未启动" in msg) else "info",
                    log_msg=msg,
                )
            self._update_state(
                task_id,
                stage=PipelineStage.ALIGNING,
                progress=50,
                knowledge_brief=brief,
                degraded_flag=None if brief.open_notebook_synced else "open_notebook_local_fallback",
                log_level="success",
                log_msg=(
                    f"[ALIGNING 完成] 产出 {len(brief.structured_notes)} 节拆解笔记、"
                    f"{len(brief.baseline_comparisons)} 条 Baseline 对比与 {len(brief.weaknesses_and_gaps)} 项薄弱点"
                ),
            )
            await asyncio.sleep(smooth_delay)

            # ==================================================================
            # Stage 3: GENERATING_PPT
            # ==================================================================
            self._update_state(
                task_id,
                stage=PipelineStage.GENERATING_PPT,
                progress=58,
                log_msg="[Stage 3/4 GENERATING_PPT] 规划中文学术答辩 PPT 蓝图并强制绑定原图 asset_id...",
            )
            plan, plan_logs = await run_slide_planning_stage(
                parse_result=parse_result,
                brief=brief,
                settings=self.settings,
                cache=self.cache,
                llm_client=self.llm_client,
                duration_minutes=duration_minutes,
                use_cache=llm_stage_use_cache,
            )
            for msg in plan_logs:
                self._update_state(task_id, progress=66, log_msg=msg)

            self._update_state(
                task_id,
                slide_deck_plan=plan,
                progress=72,
                log_msg="正在通过 Presenton FastMCP (:8001) 渲染可编辑中文学术答辩 .pptx...",
            )
            ppt_rel_path = f"{self.settings.cache_root_path.name}/{task_id}/scholar_defense.pptx"
            render_res = await self.presenton_client.render_pptx(
                plan=plan,
                output_relative_path=ppt_rel_path,
                force_fallback=False,
            )
            renderer_used: RendererType = render_res["renderer_used"]
            if render_res.get("degraded") and render_res.get("degraded_reason"):
                self._update_state(
                    task_id,
                    progress=78,
                    degraded_flag="python_pptx_fallback",
                    log_level="warning",
                    log_msg=render_res["degraded_reason"],
                )
            self._update_state(
                task_id,
                stage=PipelineStage.GENERATING_PPT,
                progress=80,
                log_level="success",
                log_msg=(
                    f"[GENERATING_PPT 完成] 已输出 {render_res['slide_count']} 页可编辑 .pptx "
                    f"（嵌入 {render_res['embedded_assets_count']} 张论文原图，渲染引擎: {renderer_used}）"
                ),
            )
            await asyncio.sleep(smooth_delay)

            # ==================================================================
            # Stage 4: DEFENSE_PREP
            # ==================================================================
            self._update_state(
                task_id,
                stage=PipelineStage.DEFENSE_PREP,
                progress=88,
                log_msg="[Stage 4/4 DEFENSE_PREP] 生成逐页演讲逐字稿、时间分配建议与 5 个魔鬼评委 Q&A...",
            )
            ppt_download_url = f"/api/tasks/{task_id}/download/pptx"
            pack, prep_logs = await run_defense_prep_stage(
                parse_result=parse_result,
                brief=brief,
                plan=plan,
                ppt_local_path=render_res["ppt_local_path"],
                ppt_download_url=ppt_download_url,
                renderer_used=renderer_used,
                settings=self.settings,
                cache=self.cache,
                llm_client=self.llm_client,
                use_cache=llm_stage_use_cache,
            )
            for msg in prep_logs:
                self._update_state(task_id, progress=95, log_msg=msg)

            final_state = self._update_state(
                task_id,
                stage=PipelineStage.COMPLETED,
                progress=100,
                defense_pack=pack,
                log_level="success",
                log_msg="[全流程完成] 论文拆解笔记、可编辑 .pptx、逐页逐字稿与 5 条魔鬼评委 Q&A 已就绪！",
            )
            self._persist_snapshot(final_state)
            self._broadcast(
                task_id,
                "done",
                {
                    "task_id": task_id,
                    "stage": PipelineStage.COMPLETED.value,
                    "progress": 100,
                },
            )
        except Exception as exc:
            failed = self._update_state(
                task_id,
                stage=PipelineStage.FAILED,
                error_message=f"{type(exc).__name__}: {exc}",
                log_level="error",
                log_msg=f"流水线执行失败: {type(exc).__name__}: {exc}",
            )
            self._persist_snapshot(failed)
            self._broadcast(
                task_id,
                "done",
                {
                    "task_id": task_id,
                    "stage": PipelineStage.FAILED.value,
                    "error_message": failed.error_message,
                },
            )

    def get_task(self, task_id: str) -> TaskState | None:
        return self.tasks.get(task_id)

    async def regenerate_ppt(
        self,
        task_id: str,
        selected_asset_ids: list[str],
        duration_minutes: int | None = None,
    ) -> TaskState:
        """跳过 PDF 解析与对齐，直接复用已有解析结果按用户勾选的 asset_id 重新生成 PPT 与逐字稿。"""
        state = self.tasks.get(task_id)
        if state is None:
            raise KeyError(f"任务不存在: {task_id}")
        if state.parse_result is None or state.knowledge_brief is None:
            raise RuntimeError("该任务尚未完成 PDF 解析或知识对齐，无法局部重生成 PPT")

        available_ids = {a.asset_id for a in state.parse_result.assets}
        invalid_ids = [aid for aid in selected_asset_ids if aid not in available_ids]
        if invalid_ids:
            raise ValueError(f"包含不存在的 asset_id: {invalid_ids}")

        # 去重并保持原论文提取顺序
        selected_set = set(selected_asset_ids)
        ordered_selected = [
            a.asset_id for a in state.parse_result.assets if a.asset_id in selected_set
        ]

        target_duration = (
            duration_minutes
            if duration_minutes is not None
            else (
                state.slide_deck_plan.total_duration_minutes
                if state.slide_deck_plan is not None
                else 10
            )
        )

        self._update_state(
            task_id,
            stage=PipelineStage.GENERATING_PPT,
            progress=60,
            log_msg=(
                f"[局部重生成] 跳过 PDF 解析，按所选 {len(ordered_selected)}/{len(available_ids)} 张原图"
                f"与 {target_duration} 分钟答辩时长重新编排 PPT..."
            ),
        )

        # 局部重生成强制绕过旧缓存（若在线大模型可用且非演示模式，走真实大模型；否则走精准确定性引擎）
        llm_use_cache = False
        plan, plan_logs = await run_slide_planning_stage(
            parse_result=state.parse_result,
            brief=state.knowledge_brief,
            settings=self.settings,
            cache=self.cache,
            llm_client=self.llm_client,
            duration_minutes=target_duration,
            use_cache=llm_use_cache,
            selected_asset_ids=ordered_selected,
        )
        for msg in plan_logs:
            self._update_state(task_id, progress=70, log_msg=msg)

        regen_tag = uuid.uuid4().hex[:6]
        ppt_rel_path = (
            f"{self.settings.cache_root_path.name}/{task_id}/scholar_defense_{regen_tag}.pptx"
        )
        render_res = await self.presenton_client.render_pptx(
            plan=plan,
            output_relative_path=ppt_rel_path,
            force_fallback=False,
        )
        renderer_used: RendererType = render_res["renderer_used"]

        self._update_state(
            task_id,
            stage=PipelineStage.DEFENSE_PREP,
            progress=85,
            slide_deck_plan=plan,
            log_msg=(
                f"[局部重生成] 已渲染 {render_res['slide_count']} 页新 .pptx "
                f"（嵌入 {render_res['embedded_assets_count']} 张所选原图），正在同步更新逐页逐字稿..."
            ),
        )

        ppt_download_url = f"/api/tasks/{task_id}/download/pptx?v={regen_tag}"
        pack, prep_logs = await run_defense_prep_stage(
            parse_result=state.parse_result,
            brief=state.knowledge_brief,
            plan=plan,
            ppt_local_path=render_res["ppt_local_path"],
            ppt_download_url=ppt_download_url,
            renderer_used=renderer_used,
            settings=self.settings,
            cache=self.cache,
            llm_client=self.llm_client,
            use_cache=llm_use_cache,
            selected_asset_ids=ordered_selected,
        )
        for msg in prep_logs:
            self._update_state(task_id, progress=95, log_msg=msg)

        final_state = self._update_state(
            task_id,
            stage=PipelineStage.COMPLETED,
            progress=100,
            slide_deck_plan=plan,
            defense_pack=pack,
            log_level="success",
            log_msg=(
                f"[局部重生成完成] 新 PPT（{len(plan.slides)} 页，已保留 {len(ordered_selected)} 张所选原图）与逐字稿已就绪！"
            ),
        )
        self._persist_snapshot(final_state)
        return final_state

    def list_tasks(self) -> list[dict]:
        items = sorted(self.tasks.values(), key=lambda t: t.created_at, reverse=True)
        return [
            {
                "task_id": t.task_id,
                "stage": t.stage.value,
                "progress": t.progress,
                "demo_mode": t.demo_mode,
                "degraded_flags": t.degraded_flags,
                "created_at": t.created_at,
                "title": (
                    t.parse_result.papers[0].title
                    if t.parse_result and t.parse_result.papers
                    else "解析中..."
                ),
            }
            for t in items
        ]

    async def subscribe_sse(self, task_id: str) -> AsyncGenerator[str, None]:
        """生成标准 SSE 文本事件流（含首帧快照、实时进度日志与 10 秒心跳保活）。"""
        state = self.tasks.get(task_id)
        if state is None:
            yield f"event: error\ndata: {json.dumps({'detail': 'task not found'}, ensure_ascii=False)}\n\n"
            return

        queue: asyncio.Queue[dict] = asyncio.Queue(maxsize=200)
        self._subscribers.setdefault(task_id, []).append(queue)

        try:
            # 首帧推送当前完整状态摘要与历史日志
            snapshot = {
                "task_id": state.task_id,
                "stage": state.stage.value,
                "progress": state.progress,
                "demo_mode": state.demo_mode,
                "is_multi_paper": state.is_multi_paper,
                "paper_count": state.paper_count,
                "degraded_flags": state.degraded_flags,
                "error_message": state.error_message,
                "logs": [entry.model_dump() for entry in state.logs],
            }
            yield f"event: snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"

            if state.stage in {PipelineStage.COMPLETED, PipelineStage.FAILED}:
                yield f"event: done\ndata: {json.dumps({'task_id': task_id, 'stage': state.stage.value, 'progress': state.progress}, ensure_ascii=False)}\n\n"
                return

            while True:
                try:
                    msg = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield f"event: {msg['event']}\ndata: {json.dumps(msg['data'], ensure_ascii=False)}\n\n"
                    if msg["event"] == "done":
                        break
                except asyncio.TimeoutError:
                    current = self.tasks.get(task_id)
                    if current and current.stage in {
                        PipelineStage.COMPLETED,
                        PipelineStage.FAILED,
                    }:
                        yield f"event: done\ndata: {json.dumps({'task_id': task_id, 'stage': current.stage.value, 'progress': current.progress}, ensure_ascii=False)}\n\n"
                        break
                    yield f"event: heartbeat\ndata: {json.dumps({'timestamp': _utc_now()}, ensure_ascii=False)}\n\n"
        finally:
            subs = self._subscribers.get(task_id, [])
            if queue in subs:
                subs.remove(queue)
