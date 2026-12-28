"""ScholarDefense Pipeline FastAPI 中央编排后端入口（固定端口 8000）。

统一职责：
- 静态托管 frontend/ 极简单页 Web 工作台与 assets_cache/ 原图切片
- 提供 /health 健康探测、多 PDF 上传、一键 Demo 演示、SSE 实时进度流、
  溯源角标原文片段查询（/chunks/{chunk_id}）及可编辑 .pptx 下载接口
"""

from __future__ import annotations

import asyncio
import importlib.metadata
import importlib.util
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from orchestrator.config import Settings, get_settings
from orchestrator.llm_config_store import (
    MODEL_PRESETS,
    infer_preset_and_display_name,
    is_local_ollama_endpoint,
    mask_api_key,
    persist_env_updates,
)
from orchestrator.schemas import (
    HealthResponse,
    LLMConfigResponse,
    LLMConfigTestRequest,
    LLMConfigTestResponse,
    LLMConfigUpdateRequest,
    RegeneratePptRequest,
    ServiceHealthItem,
    TaskState,
)
from orchestrator.state_machine import PipelineOrchestrator


async def probe_http_service(name: str, url: str, timeout: float = 2.0) -> ServiceHealthItem:
    """低延迟异步探测外部或本地依赖服务可达性，绕过系统代理以避免本机回环超时。"""
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=0.5),
            trust_env=False,
        ) as client:
            resp = await client.get(url)
            return ServiceHealthItem(
                name=name,
                url=url,
                reachable=resp.status_code < 500,
                detail=f"HTTP {resp.status_code}",
            )
    except Exception as exc:
        return ServiceHealthItem(
            name=name,
            url=url,
            reachable=False,
            detail=type(exc).__name__,
        )


def _is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host in {"127.0.0.1", "localhost", "::1"}


async def probe_docling_service(cfg: Settings) -> ServiceHealthItem:
    """优先探测独立 Docling HTTP 服务，若未启动则检测本地 Python docling SDK 可用性。"""
    remote_url = f"{cfg.docling_service_url.rstrip('/')}/health"
    remote = await probe_http_service("docling", remote_url, timeout=1.0)
    if remote.reachable:
        return ServiceHealthItem(
            name="docling",
            url=remote_url,
            reachable=True,
            detail=f"独立服务在线 ({remote.detail})",
        )

    if importlib.util.find_spec("docling") is not None:
        try:
            ver = importlib.metadata.version("docling")
        except importlib.metadata.PackageNotFoundError:
            ver = "installed"
        return ServiceHealthItem(
            name="docling",
            url="local://python-docling-sdk",
            reachable=True,
            detail=f"本地 Docling SDK 就绪 (v{ver})",
        )

    return ServiceHealthItem(
        name="docling",
        url=remote_url,
        reachable=False,
        detail="未安装本地 docling 且远端离线 (pypdf 兜底)",
    )


async def run_minimal_llm_chat_test(
    base_url: str,
    api_key: str,
    model_id: str,
    timeout_seconds: float = 25.0,
) -> LLMConfigTestResponse:
    """使用指定参数发起极简对话测试，返回是否成功、延迟 (ms) 及兼容思考模式的正文预览。"""
    clean_base = base_url.strip().rstrip("/")
    is_local = _is_local_url(clean_base)
    effective_key = "ollama" if (is_local and not api_key.strip()) else api_key.strip()
    if not effective_key and not is_local:
        return LLMConfigTestResponse(
            ok=False,
            latency_ms=0,
            model_id=model_id,
            error="未提供 API Key 且服务端尚未保存密钥",
        )

    url = f"{clean_base}/chat/completions"
    headers = {
        "Authorization": f"Bearer {effective_key}",
        "Content-Type": "application/json",
    }
    payload: dict = {
        "model": model_id.strip(),
        "messages": [{"role": "user", "content": "请仅回复 OK"}],
        "max_tokens": 32,
    }
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout_seconds, connect=6.0),
            trust_env=not is_local,
        ) as client:
            resp = await client.post(url, headers=headers, json=payload)
            if resp.status_code == 400 and "max_tokens" in resp.text.lower():
                payload.pop("max_tokens", None)
                resp = await client.post(url, headers=headers, json=payload)
            latency_ms = int((time.perf_counter() - t0) * 1000)
            if not (200 <= resp.status_code < 300):
                err_snippet = resp.text[:260].strip()
                return LLMConfigTestResponse(
                    ok=False,
                    latency_ms=latency_ms,
                    model_id=model_id,
                    error=f"HTTP {resp.status_code}: {err_snippet}",
                )
            data = resp.json()
            msg = data["choices"][0]["message"]
            content = (msg.get("content") or "").strip()
            has_reasoning = bool(msg.get("reasoning_content"))
            preview = content[:80] if content else ("(思考模式已响应)" if has_reasoning else "OK")
            return LLMConfigTestResponse(
                ok=True,
                latency_ms=latency_ms,
                model_id=model_id,
                reply_preview=preview,
                error=None,
            )
    except Exception as exc:
        latency_ms = int((time.perf_counter() - t0) * 1000)
        return LLMConfigTestResponse(
            ok=False,
            latency_ms=latency_ms,
            model_id=model_id,
            error=f"{type(exc).__name__}: {exc}",
        )


async def probe_llm_service(cfg: Settings) -> ServiceHealthItem:
    """真实探测 .env 配置的大模型端点连通性；未配置密钥时明确返回未配置状态。"""
    base = cfg.llm_base_url.rstrip("/")
    _, display_name = infer_preset_and_display_name(cfg)
    model_tag = f"{display_name} ({cfg.llm_model})"
    is_ollama = is_local_ollama_endpoint(base, cfg.llm_provider)

    if not cfg.is_llm_configured:
        return ServiceHealthItem(
            name="llm",
            url=base,
            reachable=False,
            detail=f"未配置 API Key ({cfg.llm_provider} / {cfg.llm_model})",
        )

    headers = {
        "Authorization": f"Bearer {'ollama' if is_ollama else cfg.llm_api_key.strip()}",
        "Content-Type": "application/json",
    }
    trust_env = not _is_local_url(base)
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(4.0, connect=2.5),
            trust_env=trust_env,
        ) as client:
            resp = await client.get(f"{base}/models", headers=headers)
            if 200 <= resp.status_code < 300:
                return ServiceHealthItem(
                    name="llm",
                    url=base,
                    reachable=True,
                    detail=f"{model_tag} (已连通 HTTP {resp.status_code})",
                )
            if resp.status_code in {404, 405}:
                test_res = await run_minimal_llm_chat_test(
                    base_url=base,
                    api_key="" if is_ollama else cfg.llm_api_key.strip(),
                    model_id=cfg.llm_model,
                    timeout_seconds=8.0,
                )
                return ServiceHealthItem(
                    name="llm",
                    url=base,
                    reachable=test_res.ok,
                    detail=(
                        f"{model_tag} (已连通 {test_res.latency_ms}ms)"
                        if test_res.ok
                        else f"{model_tag} 异常 ({test_res.error})"
                    ),
                )
            return ServiceHealthItem(
                name="llm",
                url=base,
                reachable=False,
                detail=f"{model_tag} 不可用 (HTTP {resp.status_code})",
            )
    except Exception as exc:
        return ServiceHealthItem(
            name="llm",
            url=base,
            reachable=False,
            detail=f"{model_tag} 连接失败 ({type(exc).__name__})",
        )


def create_app(settings: Settings | None = None) -> FastAPI:
    """构建 FastAPI 应用实例，便于测试与生产启动复用。"""
    cfg = settings or get_settings()
    allow_env_reload = settings is None
    runtime_cfg_holder: dict[str, Settings] = {"current": cfg}
    orchestrator = PipelineOrchestrator(cfg)

    def _current_settings() -> Settings:
        if allow_env_reload:
            fresh = Settings()
            runtime_cfg_holder["current"] = fresh
            orchestrator.refresh_settings(fresh)
            return fresh
        return runtime_cfg_holder["current"]

    def _apply_runtime_settings(new_cfg: Settings) -> None:
        runtime_cfg_holder["current"] = new_cfg
        orchestrator.refresh_settings(new_cfg)
        get_settings.cache_clear()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        cfg.cache_root_path.mkdir(parents=True, exist_ok=True)
        yield

    app = FastAPI(
        title="ScholarDefense Pipeline Orchestrator",
        version="0.4.0",
        description="科研答辩全自动流水线中央编排服务",
        lifespan=lifespan,
    )
    app.state.orchestrator = orchestrator
    app.state.settings = cfg

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def disable_frontend_cache(request: Request, call_next):
        """禁止浏览器强缓存首页与前端静态资源，避免与同端口其他本地项目缓存串台。"""
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
        return response

    # 静态挂载 assets_cache，供前端原图画廊按 /assets/{task_id}/{file} 访问
    cfg.cache_root_path.mkdir(parents=True, exist_ok=True)
    app.mount(
        "/assets",
        StaticFiles(directory=str(cfg.cache_root_path)),
        name="assets_cache",
    )

    # 若存在 frontend/ 目录则挂载为 /static
    if cfg.frontend_dir_path.exists():
        app.mount(
            "/static",
            StaticFiles(directory=str(cfg.frontend_dir_path)),
            name="frontend_static",
        )

    @app.get("/", include_in_schema=False)
    async def serve_index():
        """托管前端单页工作台首页。"""
        index_file = cfg.frontend_dir_path / "index.html"
        if index_file.exists():
            return FileResponse(str(index_file), media_type="text/html; charset=utf-8")
        return HTMLResponse(
            "<h1>ScholarDefense Orchestrator Ready</h1><p>frontend/index.html 尚未就绪。</p>"
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def serve_favicon() -> Response:
        """返回内联 SVG 站点图标，消除浏览器默认 /favicon.ico 404 日志。"""
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
            '<rect width="64" height="64" rx="14" fill="#16324f"/>'
            '<text x="50%" y="54%" dominant-baseline="middle" text-anchor="middle" '
            'fill="#ffffff" font-family="Arial,sans-serif" font-size="28" font-weight="bold">SD</text>'
            "</svg>"
        )
        return Response(content=svg, media_type="image/svg+xml")

    @app.get("/health", response_model=HealthResponse, tags=["system"])
    async def health_check() -> HealthResponse:
        """系统最小健康检查与下游依赖探测接口（实时读取 .env 检测 LLM 与本地 Docling）。"""
        active_cfg = _current_settings()
        probes = await asyncio.gather(
            probe_llm_service(active_cfg),
            probe_docling_service(active_cfg),
            probe_http_service(
                "open_notebook", f"{active_cfg.open_notebook_api_url.rstrip('/')}/health"
            ),
            probe_http_service("presenton", f"{active_cfg.presenton_api_url.rstrip('/')}/"),
            probe_http_service(
                "presenton_mcp",
                f"http://{active_cfg.presenton_mcp_host}:{active_cfg.presenton_mcp_port}/health",
            ),
            probe_http_service(
                "ollama",
                f"{active_cfg.ollama_base_url.rstrip('/').removesuffix('/v1')}/api/tags",
            ),
        )
        probe_map = {item.name: item for item in probes}
        core_ready = probe_map["docling"].reachable and probe_map["presenton_mcp"].reachable
        sample_exists = (active_cfg.project_root / "sample_paper.pdf").exists()
        preset_id, display_name = infer_preset_and_display_name(active_cfg)
        return HealthResponse(
            status="ok" if (core_ready or active_cfg.demo_mode) else "degraded",
            python_version=sys.version.split()[0],
            port=active_cfg.orchestrator_port,
            demo_mode=active_cfg.demo_mode,
            long_call_timeout_seconds=active_cfg.long_call_timeout_seconds,
            llm_provider=active_cfg.llm_provider,
            llm_configured=active_cfg.is_llm_configured,
            services=list(probes),
            extra={
                "cache_dir": str(active_cfg.cache_root_path),
                "templates_dir": str(active_cfg.templates_dir_path),
                "sample_paper_available": sample_exists,
                "llm_preset": preset_id,
                "llm_display_name": display_name,
                "llm_model": active_cfg.llm_model,
                "llm_masked_key": mask_api_key(active_cfg.llm_api_key),
                "docling_local_installed": importlib.util.find_spec("docling") is not None,
            },
        )

    @app.get("/api/config/llm", response_model=LLMConfigResponse, tags=["config"])
    async def get_llm_config() -> LLMConfigResponse:
        """读取当前生效的 LLM 模型配置（脱敏返回，严禁返回明文 API Key）。"""
        active_cfg = _current_settings()
        preset_id, display_name = infer_preset_and_display_name(active_cfg)
        probe = await probe_llm_service(active_cfg)
        masked = mask_api_key(active_cfg.llm_api_key)
        return LLMConfigResponse(
            preset=preset_id,
            display_name=display_name,
            provider=active_cfg.llm_provider,
            model_id=active_cfg.llm_model,
            base_url=active_cfg.llm_base_url,
            has_api_key=bool(masked),
            masked_key=masked,
            reachable=probe.reachable,
            status_detail=probe.detail,
        )

    @app.post("/api/config/llm", response_model=LLMConfigResponse, tags=["config"])
    async def update_llm_config(payload: LLMConfigUpdateRequest) -> LLMConfigResponse:
        """热更新内存中的 LLM 客户端配置，并安全持久化至项目根目录 .env。"""
        active_cfg = _current_settings()
        preset_id = payload.preset if payload.preset in MODEL_PRESETS else "custom"
        preset_obj = MODEL_PRESETS[preset_id]

        clean_base = payload.base_url.strip().rstrip("/")
        clean_model = payload.model_id.strip()
        if not clean_base or not clean_model:
            raise HTTPException(status_code=400, detail="Base URL 和 Model ID 不能为空")

        if is_local_ollama_endpoint(clean_base, preset_obj.provider):
            provider = "ollama"
        elif "deepseek" in clean_base.lower() or preset_id.startswith("deepseek"):
            provider = "deepseek"
        else:
            provider = preset_obj.provider or "custom"

        display_name = (
            payload.display_name.strip()
            or (preset_obj.display_name if preset_id != "custom" else clean_model)
        )

        # 仅当用户显式输入非空新 Key 时覆盖；留空则保持原已保存 Key 不变
        incoming_key = (payload.api_key or "").strip()
        effective_key = incoming_key if incoming_key else active_cfg.llm_api_key.strip()

        env_updates: dict[str, str] = {
            "LLM_PRESET": preset_id,
            "LLM_DISPLAY_NAME": display_name,
            "LLM_PROVIDER": provider,
            "LLM_BASE_URL": clean_base,
            "LLM_MODEL": clean_model,
        }
        if incoming_key:
            env_updates["LLM_API_KEY"] = incoming_key

        if allow_env_reload:
            persist_env_updates(active_cfg.project_root, env_updates)

        new_cfg = active_cfg.model_copy(
            update={
                "llm_preset": preset_id,
                "llm_display_name": display_name,
                "llm_provider": provider,
                "llm_base_url": clean_base,
                "llm_model": clean_model,
                "llm_api_key": effective_key,
            }
        )
        _apply_runtime_settings(new_cfg)

        probe = await probe_llm_service(new_cfg)
        masked = mask_api_key(new_cfg.llm_api_key)
        return LLMConfigResponse(
            preset=preset_id,
            display_name=display_name,
            provider=provider,
            model_id=clean_model,
            base_url=clean_base,
            has_api_key=bool(masked),
            masked_key=masked,
            reachable=probe.reachable,
            status_detail=probe.detail,
        )

    @app.post("/api/config/llm/test", response_model=LLMConfigTestResponse, tags=["config"])
    async def test_llm_config(payload: LLMConfigTestRequest) -> LLMConfigTestResponse:
        """使用表单传入（或已保存）的参数发起极简真实对话测试，返回连通性与延迟 (ms)。"""
        active_cfg = _current_settings()
        incoming_key = (payload.api_key or "").strip()
        effective_key = incoming_key if incoming_key else active_cfg.llm_api_key.strip()
        return await run_minimal_llm_chat_test(
            base_url=payload.base_url,
            api_key=effective_key,
            model_id=payload.model_id,
        )

    @app.post("/api/tasks", tags=["pipeline"])
    async def create_pipeline_task(
        files: list[UploadFile] = File(..., description="上传 1 篇或多篇学术论文 PDF"),
        demo_mode: bool = Form(default=True),
        duration_minutes: int = Form(default=10, ge=3, le=60),
        use_cache: bool = Form(default=True),
    ) -> dict:
        """上传 1~N 篇 PDF 并异步启动四阶段科研答辩流水线。"""
        if not files:
            raise HTTPException(status_code=400, detail="请至少上传 1 篇 PDF 论文")

        active_cfg = _current_settings()
        task_id = f"task_{uuid.uuid4().hex[:10]}"
        inputs_dir = active_cfg.cache_root_path / task_id / "inputs"
        inputs_dir.mkdir(parents=True, exist_ok=True)

        pdf_entries: list[tuple[str, Path]] = []
        for idx, upload in enumerate(files, start=1):
            orig_name = Path(upload.filename or f"paper_{idx}.pdf").name
            if not orig_name.lower().endswith(".pdf"):
                raise HTTPException(
                    status_code=400,
                    detail=f"仅支持 PDF 文件，收到不支持的文件: {orig_name}",
                )
            content = await upload.read()
            if not content:
                raise HTTPException(status_code=400, detail=f"文件为空: {orig_name}")
            # 使用 ASCII 安全文件名落盘，彻底规避 Windows 中文/空格路径问题
            safe_path = inputs_dir / f"paper_{idx}.pdf"
            safe_path.write_bytes(content)
            pdf_entries.append((orig_name, safe_path))

        state = orchestrator.start_task(
            pdf_entries=pdf_entries,
            demo_mode=demo_mode,
            duration_minutes=duration_minutes,
            use_cache=use_cache,
            task_id=task_id,
        )
        return {
            "task_id": state.task_id,
            "stage": state.stage.value,
            "demo_mode": state.demo_mode,
            "is_multi_paper": state.is_multi_paper,
            "paper_count": state.paper_count,
            "events_url": f"/api/tasks/{state.task_id}/events",
            "status_url": f"/api/tasks/{state.task_id}",
        }

    @app.post("/api/tasks/demo", tags=["pipeline"])
    async def create_demo_task(
        demo_mode: bool = Query(default=True),
        duration_minutes: int = Query(default=10, ge=3, le=60),
        multi_paper: bool = Query(default=False),
    ) -> dict:
        """一键使用内置真实顶会论文触发完整流水线（支持单篇或双篇横向对比演示）。"""
        active_cfg = _current_settings()
        sample_pdf = active_cfg.project_root / "sample_paper.pdf"
        if not sample_pdf.exists():
            raise HTTPException(
                status_code=404,
                detail="未找到根目录演示论文 sample_paper.pdf，请先上传自定义 PDF",
            )
        entries: list[tuple[str, Path]] = [(sample_pdf.name, sample_pdf)]
        if multi_paper:
            sample_pdf_2 = active_cfg.project_root / "sample_paper_2.pdf"
            if not sample_pdf_2.exists():
                raise HTTPException(
                    status_code=404,
                    detail="未找到第二篇演示论文 sample_paper_2.pdf，请手动拖入 2 篇 PDF",
                )
            entries.append((sample_pdf_2.name, sample_pdf_2))

        state = orchestrator.start_task(
            pdf_entries=entries,
            demo_mode=demo_mode,
            duration_minutes=duration_minutes,
            use_cache=True,
        )
        return {
            "task_id": state.task_id,
            "stage": state.stage.value,
            "demo_mode": state.demo_mode,
            "is_multi_paper": state.is_multi_paper,
            "paper_count": state.paper_count,
            "events_url": f"/api/tasks/{state.task_id}/events",
            "status_url": f"/api/tasks/{state.task_id}",
        }

    @app.get("/api/tasks", tags=["pipeline"])
    async def list_pipeline_tasks() -> dict:
        """列出当前会话内所有任务摘要。"""
        return {"tasks": orchestrator.list_tasks()}

    @app.get("/api/tasks/{task_id}", response_model=TaskState, tags=["pipeline"])
    async def get_pipeline_task(task_id: str) -> TaskState:
        """查询任务完整状态与四阶段结构化产物。"""
        state = orchestrator.get_task(task_id)
        if state is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        return state

    @app.post(
        "/api/tasks/{task_id}/regenerate-ppt",
        response_model=TaskState,
        tags=["pipeline"],
    )
    async def regenerate_task_ppt(
        task_id: str,
        payload: RegeneratePptRequest,
    ) -> TaskState:
        """跳过 PDF 重新解析，按用户勾选的 asset_id 列表秒级重排并生成新的 .pptx 与逐字稿。"""
        _current_settings()
        try:
            return await orchestrator.regenerate_ppt(
                task_id=task_id,
                selected_asset_ids=payload.selected_asset_ids,
                duration_minutes=payload.duration_minutes,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/tasks/{task_id}/events", tags=["pipeline"])
    async def stream_task_events(task_id: str) -> StreamingResponse:
        """SSE 实时推流接口：推送阶段进度、日志与完成事件。"""
        if orchestrator.get_task(task_id) is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {task_id}")
        return StreamingResponse(
            orchestrator.subscribe_sse(task_id),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/tasks/{task_id}/chunks/{chunk_id}", tags=["citations"])
    async def get_citation_chunk(task_id: str, chunk_id: str) -> dict:
        """供前端点击 [论文名, 章节/页码] 溯源角标高亮查看原文对应片段。"""
        state = orchestrator.get_task(task_id)
        if state is None or state.parse_result is None:
            raise HTTPException(status_code=404, detail="任务或解析结果不存在")

        chunks = state.parse_result.chunks
        target_idx = next(
            (idx for idx, c in enumerate(chunks) if c.chunk_id == chunk_id), None
        )
        if target_idx is None:
            raise HTTPException(status_code=404, detail=f"未找到原文片段: {chunk_id}")

        target = chunks[target_idx]
        prev_chunk = chunks[target_idx - 1] if target_idx > 0 else None
        next_chunk = chunks[target_idx + 1] if target_idx + 1 < len(chunks) else None

        return {
            "task_id": task_id,
            "chunk": target.model_dump(),
            "prev_chunk": prev_chunk.model_dump() if prev_chunk else None,
            "next_chunk": next_chunk.model_dump() if next_chunk else None,
        }

    @app.get("/api/tasks/{task_id}/download/pptx", tags=["artifacts"])
    async def download_presentation_pptx(task_id: str) -> FileResponse:
        """下载完全可编辑的中文学术答辩 .pptx 文件。"""
        state = orchestrator.get_task(task_id)
        if state is None or state.defense_pack is None:
            raise HTTPException(status_code=404, detail="PPT 尚未生成或任务不存在")

        ppt_path = Path(state.defense_pack.ppt_local_path)
        if not ppt_path.is_absolute():
            ppt_path = cfg.project_root / ppt_path
        if not ppt_path.exists():
            raise HTTPException(status_code=404, detail="PPTX 文件已丢失")

        return FileResponse(
            path=str(ppt_path),
            filename=f"ScholarDefense_{task_id}.pptx",
            media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        )

    return app


app = create_app()
