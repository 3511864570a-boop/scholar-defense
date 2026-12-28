---
description: 科研答辩全自动流水线 (ScholarDefense Pipeline) 核心架构、目录端口、防幻觉与开发验收规范
---

# Project Rules: 科研答辩全自动流水线 (ScholarDefense Pipeline)

## 1. 核心架构红线（松耦合原则）

- **严禁魔改上游源码**：`Docling`、`Open Notebook`、`Presenton` 均作为独立外部服务或 MCP Server 运行，所有业务逻辑必须在自研的 `orchestrator/`（Python FastAPI）和 `mcp_wrappers/` 目录中完成。
- **统一协议层**：三大能力统一通过 MCP 或标准化 Adapter 调度；Presenton 的 REST API 必须通过 `FastMCP` 封装为独立 MCP Tool（`mcp_wrappers/presenton_mcp.py`）。
- **状态机驱动**：流水线必须显式维护 4 个阶段状态（`PARSING` -> `ALIGNING` -> `GENERATING_PPT` -> `DEFENSE_PREP`），通过 SSE 或 WebSocket 向前端实时推送进度与日志。

## 2. 目录与端口规范

- **统一目录结构**：
  - `orchestrator/`：FastAPI 中央编排后端、状态机、缓存层、LLM 适配层
  - `mcp_wrappers/`：自研 MCP 封装（含 `presenton_mcp.py`）
  - `frontend/`：轻量级单页 Web 控制台（HTML/JS 或 Vite+React，禁止引入过重框架）
  - `assets_cache/`：Docling 导出的论文原图、公式切片及本地演示缓存
  - `templates/`：中文学术答辩 PPT 母版及 Prompt 模板
- **固定本地端口映射（禁止擅自变更）**：
  - `8000`：自研 FastAPI 中央编排后端 + 前端静态托管
  - `5055` / `8502`：Open Notebook API / UI
  - `5001`：Presenton 服务端口
  - `8001`：Presenton FastMCP Server（若采用 SSE 模式）

## 3. 学术真实性与防幻觉铁律

- **原图零失真锚定**：Docling 解析阶段必须将原论文中的图表、架构图、关键表格切片保存至 `assets_cache/{task_id}/`，并分配唯一 `asset_id`。生成 PPT 时严禁让大模型“凭空重绘实验数据图”，必须通过 `asset_id` 回填原图。
- **强制引用溯源**：所有提炼的论点、实验对比数据、PPT 备注区（Speaker Notes）和评委 Q&A 回答，都必须附带 `[来源文献名, 章节/页码]` 角标。
- **JSON 契约校验**：各阶段流转的数据必须使用 `Pydantic v2` 定义严格 Schema，解析失败需自动触发结构化重试（最多 2 次）。

## 4. 环境、安全与比赛容灾要求

- **密钥零硬编码**：所有大模型 API Key（支持 OpenAI 兼容接口，如 DeepSeek、Gemini、Ollama）和外部服务地址必须从 `.env` 读取，提供 `.env.example`。
- **本地优先与断网容灾模式**：系统必须内置 `DEMO_MODE=true/false` 与本地缓存机制。同一篇 PDF（按 SHA-256 哈希）解析结果自动缓存；当外部网络或某个下游服务不可用时，支持平滑降级到本地缓存或 Ollama 兜底，保证比赛现场演示不中断。
- **跨平台与 Windows 兼容**：所有文件路径必须使用 `pathlib.Path`，文件读写显式指定 `encoding="utf-8"`；长耗时调用（如 Docling 首次解析长 PDF）超时时间不得低于 `600` 秒。

## 5. 开发与验收标准

- 每完成一个模块必须附带最小可运行的健康检查（`/health`）或 `pytest` 单元测试。
- 前端联调完成后，需通过内置浏览器验证完整上传、进度推进、PPT 下载及 Q&A 面板展示流程，确保控制台无未捕获异常。
