"""ScholarDefense Pipeline 全链路冻结数据契约（Pydantic v2）。

注意：
- 本文件定义的共享原子模型（AssetRef / CitationAnchor / TextChunk）与四阶段主模型
  （ParseResult / KnowledgeBrief / SlideDeckPlan / DefensePack）为全系统唯一真源。
- 严禁各模块私自重命名 asset_id、local_path、caption、chunk_id、citations 等锁死字段。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

# 强制引用角标格式：[论文名, 章节/页码]（兼容中英文逗号）
CITATION_LABEL_PATTERN = re.compile(r"^\[[^\[\],，]+[,，]\s*[^\[\]]+\]$")
CITATION_INLINE_PATTERN = re.compile(r"\[[^\[\],，]+[,，]\s*[^\[\]]+\]")

AssetType = Literal["figure", "table", "formula"]
SlideLayoutType = Literal[
    "title",
    "text_only",
    "text_with_asset",
    "two_assets",
    "table_highlight",
    "conclusion",
]
WeaknessCategory = Literal["limitations", "ablation", "baseline", "methodology"]
RendererType = Literal["presenton_mcp", "python_pptx_fallback", "demo_cache"]


class PipelineStage(str, Enum):
    """四阶段状态机枚举。"""

    PENDING = "PENDING"
    PARSING = "PARSING"
    ALIGNING = "ALIGNING"
    GENERATING_PPT = "GENERATING_PPT"
    DEFENSE_PREP = "DEFENSE_PREP"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class StrictBaseModel(BaseModel):
    """统一 Pydantic v2 基类：禁用未声明字段，确保契约零漂移。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


# ==============================================================================
# 一、全链路共享不可变原子模型
# ==============================================================================


class AssetRef(StrictBaseModel):
    """原论文图表/表格/公式切片的零失真锚点（全链路字段锁死）。"""

    asset_id: str = Field(..., min_length=1, description="全局唯一原图索引 ID，如 p1_fig_01")
    asset_type: AssetType = Field(..., description="切片类型：figure / table / formula")
    local_path: str = Field(..., min_length=1, description="相对工作区的 POSIX 路径")
    preview_url: str = Field(..., min_length=1, description="前端画廊可访问的静态预览 URL")
    caption: str = Field(..., min_length=1, description="原文图注或表注 Caption，禁止篡改")
    paper_name: str = Field(..., min_length=1, description="来源论文名称")
    page_number: int = Field(..., ge=1, description="1-indexed 原文页码")
    section: str = Field(default="Unknown", min_length=1, description="所属章节标题")

    @field_validator("local_path")
    @classmethod
    def normalize_local_path(cls, value: str) -> str:
        """统一规范为正斜杠相对路径，消除 Windows/POSIX 分隔符差异。"""
        return value.replace("\\", "/")


class TextChunk(StrictBaseModel):
    """论文解析后的原文片段，供前端点击溯源角标高亮反查。"""

    chunk_id: str = Field(..., min_length=1, description="全局唯一原文切片 ID，如 p1_c_001")
    paper_name: str = Field(..., min_length=1, description="来源论文名称")
    section: str = Field(..., min_length=1, description="所属章节标题")
    page_number: int = Field(..., ge=1, description="1-indexed 原文页码")
    content: str = Field(..., min_length=1, description="原文 Markdown 或纯文本内容")


class CitationAnchor(StrictBaseModel):
    """防幻觉溯源角标模型：强制符合 [论文名, 章节/页码] 并绑定原文 chunk_id。"""

    label: str = Field(..., description="强制角标文本，格式 [来源文献名, 章节/页码]")
    paper_name: str = Field(..., min_length=1, description="来源论文名")
    section: str = Field(..., min_length=1, description="来源章节")
    page_number: int = Field(..., ge=1, description="1-indexed 原文页码")
    chunk_id: str = Field(..., min_length=1, description="指向 ParseResult.chunks 的片段 ID")
    quote_snippet: str = Field(..., min_length=1, description="原文支撑证据摘录")

    @field_validator("label")
    @classmethod
    def validate_citation_label(cls, value: str) -> str:
        """强制校验角标必须符合 [来源文献名, 章节/页码] 格式。"""
        if not CITATION_LABEL_PATTERN.match(value):
            raise ValueError(
                f"引用角标格式不合法: '{value}'，必须符合 '[来源文献名, 章节/页码]' 格式"
            )
        return value


# ==============================================================================
# 二、Stage 1 (PARSING) -> ParseResult
# ==============================================================================


class ParsedPaperMeta(StrictBaseModel):
    """单篇上传论文的解析元数据。"""

    paper_id: str = Field(..., min_length=1, description="任务内论文序号 ID，如 p1")
    paper_name: str = Field(..., min_length=1, description="原始 PDF 文件名或简称")
    sha256: str = Field(..., min_length=64, max_length=64, description="单篇 PDF 的 SHA-256 哈希")
    page_count: int = Field(..., ge=1, description="PDF 总页数")
    title: str = Field(..., min_length=1, description="论文标题")
    authors: list[str] = Field(default_factory=list, description="作者列表")
    markdown_path: str = Field(..., min_length=1, description="导出结构化 Markdown 相对路径")

    @field_validator("markdown_path")
    @classmethod
    def normalize_markdown_path(cls, value: str) -> str:
        return value.replace("\\", "/")


class ParseResult(StrictBaseModel):
    """Stage 1 (PARSING) 标准输出契约。"""

    task_id: str = Field(..., min_length=1)
    combined_sha256: str = Field(..., min_length=64, max_length=64, description="单篇或多篇联合 SHA-256")
    papers: list[ParsedPaperMeta] = Field(..., min_length=1)
    chunks: list[TextChunk] = Field(..., min_length=1)
    assets: list[AssetRef] = Field(default_factory=list)
    degraded: bool = Field(default=False, description="是否触发了降级解析或缓存回放")
    degraded_reason: str | None = Field(default=None, description="降级原因说明")

    @model_validator(mode="after")
    def ensure_unique_ids(self) -> "ParseResult":
        """校验 asset_id 与 chunk_id 全局唯一。"""
        asset_ids = [item.asset_id for item in self.assets]
        if len(asset_ids) != len(set(asset_ids)):
            raise ValueError("ParseResult.assets 中存在重复的 asset_id")

        chunk_ids = [item.chunk_id for item in self.chunks]
        if len(chunk_ids) != len(set(chunk_ids)):
            raise ValueError("ParseResult.chunks 中存在重复的 chunk_id")
        return self

    def asset_map(self) -> dict[str, AssetRef]:
        """返回按 asset_id 索引的字典。"""
        return {item.asset_id: item for item in self.assets}

    def chunk_map(self) -> dict[str, TextChunk]:
        """返回按 chunk_id 索引的字典。"""
        return {item.chunk_id: item for item in self.chunks}


# ==============================================================================
# 三、Stage 2 (ALIGNING) -> KnowledgeBrief
# ==============================================================================


class NotePoint(StrictBaseModel):
    """结构化拆解笔记中的单条论点，必须绑定溯源角标。"""

    statement: str = Field(..., min_length=1, description="提炼后的核心论点或方法要点")
    citations: list[CitationAnchor] = Field(..., min_length=1, description="强制引用溯源")


class StructuredNoteSection(StrictBaseModel):
    """论文拆解笔记分节。"""

    section_title: str = Field(..., min_length=1, description="拆解维度，如 研究动机/核心方法/实验结果")
    summary: str = Field(..., min_length=1)
    points: list[NotePoint] = Field(..., min_length=1)


class BaselineRow(StrictBaseModel):
    """跨文献或论文内实验 Baseline 对比条目。"""

    method_name: str = Field(..., min_length=1)
    dataset: str = Field(..., min_length=1)
    metric_name: str = Field(..., min_length=1)
    value: str = Field(..., min_length=1)
    delta_vs_ours: str = Field(..., min_length=1, description="与本文方法的对比差距")
    citations: list[CitationAnchor] = Field(..., min_length=1)


class WeaknessItem(StrictBaseModel):
    """论文薄弱点分析，供魔鬼评委攻防阶段使用。"""

    category: WeaknessCategory
    title: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    citations: list[CitationAnchor] = Field(..., min_length=1)


class CrossPaperCell(StrictBaseModel):
    """跨论文对比三线表中的单篇文献单元格（强绑定溯源角标）。"""

    paper_id: str = Field(..., min_length=1, description="来源文献标识，如 doc1 / doc2")
    paper_name: str = Field(..., min_length=1, description="原始文献文件名")
    paper_short_name: str = Field(..., min_length=1, description="用于表头与角标的论文简称")
    summary: str = Field(..., min_length=1, description="该文献在此维度的精炼对比内容")
    citation: CitationAnchor = Field(..., description="强制 [论文简称, 第X页] 溯源角标")


class CrossPaperComparisonRow(StrictBaseModel):
    """跨论文横向对比三线表中的单行维度记录。"""

    dimension: str = Field(
        ...,
        min_length=1,
        description="横向对比维度，如 核心架构/方法、关键技术特性、代表性实验指标/Baseline、主要优势与局限",
    )
    entries: list[CrossPaperCell] = Field(..., min_length=2)


class KnowledgeBrief(StrictBaseModel):
    """Stage 2 (ALIGNING) 标准输出契约。"""

    task_id: str = Field(..., min_length=1)
    executive_summary: str = Field(..., min_length=1, description="带引用角标的总体拆解摘要")
    structured_notes: list[StructuredNoteSection] = Field(..., min_length=1)
    baseline_comparisons: list[BaselineRow] = Field(default_factory=list)
    cross_paper_matrix: list[CrossPaperComparisonRow] = Field(
        default_factory=list,
        description="多论文横向对比三线表（上传 >= 2 篇 PDF 时自动生成）",
    )
    weaknesses_and_gaps: list[WeaknessItem] = Field(..., min_length=1)
    assets: list[AssetRef] = Field(default_factory=list, description="原样透传 ParseResult.assets")
    open_notebook_synced: bool = Field(default=False, description="是否成功写入 Open Notebook")

    @field_validator("executive_summary")
    @classmethod
    def ensure_summary_has_citation(cls, value: str) -> str:
        if not CITATION_INLINE_PATTERN.search(value):
            raise ValueError("executive_summary 必须至少包含 1 个 '[来源文献名, 章节/页码]' 角标")
        return value


# ==============================================================================
# 四、Stage 3 (GENERATING_PPT) -> SlideDeckPlan
# ==============================================================================


class SlideItem(StrictBaseModel):
    """单页学术答辩 PPT 规划契约。"""

    slide_index: int = Field(..., ge=1)
    section_tag: str = Field(..., min_length=1, description="章节标签，如 研究背景 / 核心方法 / 实验结果")
    title: str = Field(..., min_length=1)
    layout_type: SlideLayoutType = Field(default="text_with_asset")
    bullets: list[str] = Field(..., min_length=1, max_length=6)
    asset_ids: list[str] = Field(default_factory=list, description="回填的原图 asset_id 列表")
    assets: list[AssetRef] = Field(default_factory=list, description="水合后的完整原图锚点列表")
    comparison_table: list[CrossPaperComparisonRow] = Field(
        default_factory=list,
        description="多论文横向对比专页携带的学术三线表数据",
    )
    speaker_notes: str = Field(..., min_length=1, description="PPT 备注区内容，必须含溯源角标")
    citations: list[CitationAnchor] = Field(..., min_length=1)
    estimated_seconds: int = Field(default=60, ge=15, le=600)

    @field_validator("speaker_notes")
    @classmethod
    def ensure_notes_have_citation(cls, value: str) -> str:
        """强制每页 PPT 备注区必须包含至少 1 个 [来源文献名, 章节/页码] 角标。"""
        if not CITATION_INLINE_PATTERN.search(value):
            raise ValueError("speaker_notes 必须至少包含 1 个 '[来源文献名, 章节/页码]' 溯源角标")
        return value


class SlideDeckPlan(StrictBaseModel):
    """Stage 3 (GENERATING_PPT) 标准输出契约。"""

    task_id: str = Field(..., min_length=1)
    deck_title: str = Field(..., min_length=1)
    subtitle: str = Field(default="学术论文答辩汇报")
    total_duration_minutes: int = Field(default=10, ge=3, le=60)
    slides: list[SlideItem] = Field(..., min_length=1)

    def bind_and_validate_assets(self, available_assets: list[AssetRef]) -> "SlideDeckPlan":
        """严格校验所有 asset_ids 均来自真实原图切片，并自动水合完整 AssetRef。"""
        asset_lookup = {asset.asset_id: asset for asset in available_assets}
        bound_slides: list[SlideItem] = []

        for slide in self.slides:
            missing = [aid for aid in slide.asset_ids if aid not in asset_lookup]
            if missing:
                raise ValueError(
                    f"第 {slide.slide_index} 页引用了不存在的 asset_id: {missing}，严禁凭空编造图表锚点"
                )
            hydrated_assets = [asset_lookup[aid] for aid in slide.asset_ids]
            bound_slides.append(slide.model_copy(update={"assets": hydrated_assets}))

        return self.model_copy(update={"slides": bound_slides})


# ==============================================================================
# 五、Stage 4 (DEFENSE_PREP) -> DefensePack
# ==============================================================================


class SlideScriptItem(StrictBaseModel):
    """逐页演讲逐字稿与时间分配建议。"""

    slide_index: int = Field(..., ge=1)
    slide_title: str = Field(..., min_length=1)
    allocated_seconds: int = Field(..., ge=15, le=600, description="建议讲解时长（秒）")
    pacing_tip: str = Field(..., min_length=1, description="节奏与重点停顿建议")
    verbatim_script: str = Field(..., min_length=1, description="可直接朗读的逐页演讲逐字稿")
    citations: list[CitationAnchor] = Field(..., min_length=1)


class DevilQAItem(StrictBaseModel):
    """“魔鬼评委”尖锐追问与带原文数据支撑的应答话术。"""

    qa_id: str = Field(..., min_length=1, description="问答唯一编号，如 qa_01")
    attack_category: WeaknessCategory = Field(..., description="攻防维度：limitations/ablation/baseline/methodology")
    sharp_question: str = Field(..., min_length=1, description="评委尖锐追问")
    why_judges_ask: str = Field(..., min_length=1, description="评委考察意图与潜在坑点")
    recommended_answer: str = Field(..., min_length=1, description="带原文数据支撑的高分应答话术")
    key_evidence_numbers: list[str] = Field(default_factory=list, description="关键数字/消融指标弹药")
    citations: list[CitationAnchor] = Field(..., min_length=1)
    related_asset_ids: list[str] = Field(default_factory=list, description="可翻页佐证的原图 asset_id")

    @field_validator("recommended_answer")
    @classmethod
    def ensure_answer_has_citation(cls, value: str) -> str:
        """强制每条评委 Q&A 回答必须携带 [来源文献名, 章节/页码] 角标。"""
        if not CITATION_INLINE_PATTERN.search(value):
            raise ValueError("recommended_answer 必须包含至少 1 个 '[来源文献名, 章节/页码]' 溯源角标")
        return value


class DefensePack(StrictBaseModel):
    """Stage 4 (DEFENSE_PREP) 最终聚合输出契约。"""

    task_id: str = Field(..., min_length=1)
    ppt_local_path: str = Field(..., min_length=1, description="最终可编辑 .pptx 相对路径")
    ppt_download_url: str = Field(..., min_length=1, description="前端下载接口 URL")
    renderer_used: RendererType = Field(..., description="实际使用的 PPT 渲染器标识")
    slide_scripts: list[SlideScriptItem] = Field(..., min_length=1)
    devil_qa: list[DevilQAItem] = Field(
        ...,
        min_length=5,
        max_length=5,
        description="严格锁定 5 个针对 Limitations/消融/基线薄弱点的魔鬼评委追问",
    )

    @field_validator("ppt_local_path")
    @classmethod
    def normalize_ppt_path(cls, value: str) -> str:
        return value.replace("\\", "/")


# ==============================================================================
# 六、任务状态机与健康检查契约
# ==============================================================================


class TaskLogEntry(StrictBaseModel):
    """实时推送到前端 SSE 的单条日志。"""

    timestamp: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    stage: PipelineStage
    level: Literal["info", "warning", "error", "success"] = "info"
    message: str = Field(..., min_length=1)


class TaskState(StrictBaseModel):
    """流水线任务全局状态模型。"""

    task_id: str = Field(..., min_length=1)
    stage: PipelineStage = Field(default=PipelineStage.PENDING)
    progress: int = Field(default=0, ge=0, le=100)
    demo_mode: bool = Field(default=False)
    is_multi_paper: bool = Field(default=False, description="是否处于多文献横向对比模式（>=2篇PDF）")
    paper_count: int = Field(default=1, ge=1, description="本次上传论文总数")
    degraded_flags: list[str] = Field(default_factory=list)
    error_message: str | None = Field(default=None)
    logs: list[TaskLogEntry] = Field(default_factory=list)
    parse_result: ParseResult | None = Field(default=None)
    knowledge_brief: KnowledgeBrief | None = Field(default=None)
    slide_deck_plan: SlideDeckPlan | None = Field(default=None)
    defense_pack: DefensePack | None = Field(default=None)
    created_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    updated_at: str = Field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )


class RegeneratePptRequest(StrictBaseModel):
    """原图画廊局部重生成 PPT 请求模型。"""

    selected_asset_ids: list[str] = Field(
        ...,
        description="用户手动勾选保留的 asset_id 列表（允许空列表表示纯文本排版）",
    )
    duration_minutes: int | None = Field(
        default=None,
        ge=3,
        le=60,
        description="可选：同步调整答辩时长（分钟）",
    )


class LLMConfigResponse(StrictBaseModel):
    """GET/POST /api/config/llm 脱敏响应契约（严禁包含明文 API Key）。"""

    preset: str = Field(..., min_length=1)
    display_name: str = Field(..., min_length=1)
    provider: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1)
    base_url: str = Field(..., min_length=1)
    has_api_key: bool = Field(default=False)
    masked_key: str = Field(default="")
    reachable: bool = Field(default=False)
    status_detail: str = Field(default="")


class LLMConfigUpdateRequest(StrictBaseModel):
    """POST /api/config/llm 保存并热更新请求契约。"""

    preset: str = Field(default="custom", min_length=1)
    display_name: str = Field(default="")
    base_url: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1)
    api_key: str | None = Field(
        default=None,
        description="留空或 None 表示保留已保存的原 API Key 不变",
    )


class LLMConfigTestRequest(StrictBaseModel):
    """POST /api/config/llm/test 连通性测试请求契约。"""

    preset: str | None = Field(default=None)
    base_url: str = Field(..., min_length=1)
    model_id: str = Field(..., min_length=1)
    api_key: str | None = Field(
        default=None,
        description="留空时自动复用已保存的 API Key 进行测试",
    )


class LLMConfigTestResponse(StrictBaseModel):
    """POST /api/config/llm/test 连通性测试结果契约。"""

    ok: bool
    latency_ms: int = Field(..., ge=0)
    model_id: str
    reply_preview: str = Field(default="")
    error: str | None = Field(default=None)


class ServiceHealthItem(StrictBaseModel):
    """单个外部/内部子服务健康探测状态。"""

    name: str
    url: str
    reachable: bool
    detail: str


class HealthResponse(StrictBaseModel):
    """GET /health 响应模型。"""

    status: Literal["ok", "degraded"]
    service: str = "scholar-defense-orchestrator"
    python_version: str
    port: int
    demo_mode: bool
    long_call_timeout_seconds: int
    llm_provider: str
    llm_configured: bool
    services: list[ServiceHealthItem]
    extra: dict[str, Any] = Field(default_factory=dict)
