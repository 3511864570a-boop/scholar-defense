# ScholarDefense Pipeline · 科研答辩全自动工作站

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/Python-3.11%2B-blue.svg)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows-lightgrey.svg)](#快速开始)

把 1 篇或多篇学术论文 PDF，自动转化为可直接上台的答辩材料：

- **结构化拆解笔记与跨文献三线对比表**（每条结论带原文溯源角标）
- **完全可编辑的中文学术答辩 `.pptx`**（嵌入原论文真实图表，备注区附溯源信息）
- **按答辩时长匹配字数的逐页演讲逐字稿**（5 / 10 / 15 / 20 分钟联动页数）
- **“魔鬼评委” Q&A 攻防清单**（直击 Limitations、消融实验、Baseline 公平性与方法机理）

> 详细操作指南、实现原理与 FAQ 见 [使用说明.md](使用说明.md)。

![ScholarDefense 工作台](docs/images/workbench.png)

*工作台界面：论文输入与任务配置、四阶段流水线状态机，以及 PPT 预览 / 原图画廊 / 逐字稿 / 魔鬼评委 Q&A 标签页。*

## 功能亮点

- **四阶段显式流水线**：解析（PARSING）→ 对齐（ALIGNING）→ 生成 PPT（GENERATING_PPT）→ 答辩准备（DEFENSE_PREP），SSE 实时推送进度
- **原图零失真锚定**：PPT 中的架构图、曲线图、三线表全部来自原论文高清切片，禁止大模型凭空重绘实验图；支持在原图画廊中手动勾选图表后局部重生成
- **防幻觉溯源**：论点、对比数据、PPT 备注与 Q&A 回答均附 `[论文名, 章节/页码]` 角标，点击可滑出原文段落高亮定位
- **多论文横向对比**：同时拖入 2 篇及以上 PDF，自动产出学术三线表与双图并排对比专页
- **结构化契约校验**：阶段间数据用 Pydantic v2 冻结 Schema，大模型输出不合法时自动纠错重试（最多 2 次）
- **断网容灾演示**：SHA-256 内容哈希缓存 + 本地降级路径，比赛现场无网也能完整跑通演示
- **模型自由接入**：DeepSeek、本地 Ollama 或任意 OpenAI 兼容接口，网页内配置、密钥仅存本地 `.env`
- **零构建前端**：原生 HTML/CSS/JS 工作台，无需 Node.js 构建环境

## 架构

```mermaid
flowchart LR
    UI["Web 工作台<br/>frontend/ :8000"] --> ORCH["FastAPI 中央编排器<br/>orchestrator/ :8000"]
    ORCH --> S1["Stage 1 解析<br/>Docling Adapter / pypdf 兜底"]
    ORCH --> S2["Stage 2 对齐<br/>Open Notebook Adapter / 本地索引"]
    ORCH --> S3["Stage 3 生成 PPT<br/>Presenton FastMCP :8001 / python-pptx 兜底"]
    ORCH --> S4["Stage 4 答辩准备<br/>逐字稿 + 魔鬼评委 Q&A"]
    S1 --> CACHE["SHA-256 缓存<br/>assets_cache/"]
```

设计原则：**松耦合、防幻觉、高容灾**。Docling、Open Notebook、Presenton 均作为独立外部服务或 MCP Server 调用，不修改任何上游源码；全部业务逻辑收敛在自研的 `orchestrator/` 与 `mcp_wrappers/` 中。任一下游服务不可用时自动平滑降级（本地解析、本地对齐、`python-pptx` 离线渲染、Ollama 本地模型、演示缓存回放）。

## 快速开始

### 方式一：独立 EXE 版（推荐演示使用）

从本仓库的 **Releases** 下载演示包，解压后双击 `ScholarDefense.exe`，程序会自动拉起本地服务并打开浏览器工作台（`http://127.0.0.1:8000`）。无需预先安装 Python。退出时关闭控制台窗口即可。

### 方式二：源码运行（Windows）

环境要求：Python 3.11+（建议 3.12 或更高）。

```powershell
git clone https://github.com/3511864570a-boop/scholar-defense.git
cd scholar-defense
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env   # 按需修改，真实密钥只写进 .env，不要提交
.\一键启动.bat
```

启动后浏览器访问 `http://127.0.0.1:8000`；健康检查为 `http://127.0.0.1:8000/health`。停止服务可双击 `一键停止.bat`，或在启动窗口按任意键优雅退出。

首次体验可直接使用内置的断网演示缓存模式；配置在线大模型时，在网页右上角模型状态处填写 API Key（支持 DeepSeek、本地 Ollama 与自定义 OpenAI 兼容接口），保存后密钥仅持久化到本地 `.env`，界面只显示脱敏占位符。

## 配置

复制 `.env.example` 为 `.env` 后按需修改。常用项：

| 变量 | 说明 | 默认值 |
| :--- | :--- | :--- |
| `DEMO_MODE` | 演示/离线兜底模式 | `true` |
| `ORCHESTRATOR_PORT` | 中央编排服务端口 | `8000` |
| `PRESENTON_MCP_PORT` | Presenton FastMCP 端口 | `8001` |
| `DOCLING_SERVICE_URL` | 外部 Docling 服务地址 | `http://127.0.0.1:5002` |
| `OPEN_NOTEBOOK_API_URL` | 外部 Open Notebook API 地址 | `http://127.0.0.1:5055` |
| `PRESENTON_API_URL` | 外部 Presenton 服务地址 | `http://127.0.0.1:5001` |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | 主大模型（OpenAI 兼容）配置 | 见 `.env.example` |
| `OLLAMA_BASE_URL` / `OLLAMA_MODEL` | 本地 Ollama 兜底配置 | `http://127.0.0.1:11434/v1` / `qwen3:8b` |

> ⚠️ `.env` 已被 `.gitignore` 排除。切勿把真实 API Key 提交到仓库；分发演示包前请确认包内没有个人 `.env`。

## 目录结构

```text
scholar-defense/
├── orchestrator/     # FastAPI 中央编排后端：状态机、缓存、LLM 适配、渲染器
├── mcp_wrappers/     # 自研 MCP 封装（如 Presenton FastMCP Server）
├── frontend/         # 零构建单页 Web 工作台（HTML / CSS / JS）
├── templates/        # 中文学术 PPT 母版规范与 Prompt 模板
├── tests/            # pytest 测试（契约、流水线、多论文、配置等）
├── launcher.py       # EXE 独立版统一入口
├── start_dev.ps1     # 源码版一键启动（拉起双服务 + 健康检查）
├── stop_dev.ps1      # 停止服务
├── build_exe.ps1     # PyInstaller 打包脚本
├── 一键启动.bat / 一键停止.bat
├── 使用说明.md        # 完整操作指南与实现原理
└── .env.example      # 环境变量模板
```

运行期产物（`assets_cache/` 任务目录、`logs/`、`build/`、`dist/`）不纳入版本管理；EXE 与演示包通过 Releases 分发。

## 测试

```powershell
.venv\Scripts\python.exe -m pytest
```

## 演示样例论文

内置演示使用两篇经典论文做单篇与双篇对比演示：

- *Densely Connected Convolutional Networks*（DenseNet，CVPR 2017）：<https://arxiv.org/abs/1608.06993>
- *MobileNets: Efficient Convolutional Neural Networks for Mobile Vision Applications*（2017）：<https://arxiv.org/abs/1704.04861>

论文版权归原作者及出版方所有，本仓库不收录论文 PDF 原文；演示包中如附带样例文件，仅供本地功能演示，请勿再分发。

## 已知限制

- 目前主要面向 Windows 本地运行；其他平台可尝试源码方式启动，但启动脚本为 PowerShell/Batch
- 高精度解析、知识对齐与在线生成依赖外部服务或大模型接口，未配置时自动降级为本地能力与演示缓存，效果会有差异
- AI 生成的笔记、PPT、逐字稿与 Q&A 必须经人工核对后再用于正式答辩；溯源角标是核对入口，不替代原文阅读
- 本地缓存与配置保存在本机，不做跨设备同步

## 致谢

本项目站在以下优秀开源项目的肩膀上，特此致谢。各上游项目以独立服务或库的形式被调用，本项目未修改其源码，也与上游项目无隶属关系；使用时请同时遵守各上游项目的许可证与条款。

| 项目 | 在本项目中的用途 | 许可证 |
| :--- | :--- | :--- |
| [Docling](https://github.com/docling-project/docling) | PDF 版面解析、表格与图表抽取 | MIT |
| [Open Notebook](https://github.com/lfnovo/open-notebook) | 文献知识对齐与检索 | MIT |
| [Presenton](https://github.com/presenton/presenton) | AI 演示文稿生成服务（经 FastMCP 封装调用） | Apache-2.0 |
| [FastMCP](https://github.com/jlowin/fastmcp) | MCP 协议封装层 | Apache-2.0 |
| [FastAPI](https://github.com/fastapi/fastapi) / [Uvicorn](https://github.com/encode/uvicorn) | 中央编排后端与 ASGI 服务 | MIT / BSD-3-Clause |
| [Pydantic](https://github.com/pydantic/pydantic) | 阶段间 JSON 契约校验 | MIT |
| [python-pptx](https://github.com/scanny/python-pptx) | 离线 PPT 渲染兜底与原生三线表 | MIT |
| [pypdf](https://github.com/py-pdf/pypdf) / [Pillow](https://github.com/python-pillow/Pillow) | PDF 轻量提取与图像处理 | BSD-3-Clause / HPND |
| [PyInstaller](https://github.com/pyinstaller/pyinstaller) | EXE 独立版打包 | GPL-2.0 with bootloader exception |

同时感谢 DenseNet 与 MobileNets 论文作者提供的经典研究工作（见上文演示样例说明），以及 DeepSeek、Ollama 等模型服务提供的推理能力（需用户自备账号与密钥，并遵守其服务条款）。

## 许可证

本项目以 [MIT License](LICENSE) 开源。第三方组件与演示材料遵循其各自的许可证与版权声明，见上文致谢一节。
