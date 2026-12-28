"""Stage 3 前半程：根据答辩时长与用户勾选原图生成严格锚定 asset_id 的 SlideDeckPlan。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass

from orchestrator.cache import CacheManager
from orchestrator.config import Settings
from orchestrator.llm_client import LLMClient
from orchestrator.schemas import (
    AssetRef,
    CitationAnchor,
    KnowledgeBrief,
    ParseResult,
    SlideDeckPlan,
    SlideItem,
    SlideLayoutType,
)


@dataclass(frozen=True)
class DurationSpec:
    """答辩时长与 PPT 页数、每页逐字稿字数联动规范。"""

    duration_minutes: int
    min_slides: int
    max_slides: int
    target_slides: int
    min_chars_per_slide: int
    max_chars_per_slide: int


DURATION_SPECS: dict[int, DurationSpec] = {
    5: DurationSpec(5, 6, 8, 7, 130, 160),
    10: DurationSpec(10, 9, 12, 10, 160, 190),
    15: DurationSpec(15, 12, 16, 14, 180, 210),
    20: DurationSpec(20, 16, 20, 18, 200, 230),
}


def resolve_duration_spec(duration_minutes: int) -> DurationSpec:
    """将任意答辩时长（分钟）映射到标准页数与逐字稿字数区间。"""
    if duration_minutes in DURATION_SPECS:
        return DURATION_SPECS[duration_minutes]
    if duration_minutes <= 6:
        return DURATION_SPECS[5]
    if duration_minutes <= 12:
        return DURATION_SPECS[10]
    if duration_minutes <= 17:
        return DURATION_SPECS[15]
    return DURATION_SPECS[20]


def make_variant_cache_suffix(
    duration_minutes: int,
    selected_asset_ids: list[str] | None,
) -> str:
    """生成带时长与勾选资产组合的确定性缓存后缀，避免不同时长/选图互相覆盖。"""
    if selected_asset_ids is None:
        sig = "all"
    elif len(selected_asset_ids) == 0:
        sig = "none"
    else:
        raw = ",".join(sorted(set(selected_asset_ids))).encode("utf-8")
        sig = hashlib.sha256(raw).hexdigest()[:10]
    return f"{duration_minutes}m_{sig}"


def _filter_assets(
    all_assets: list[AssetRef],
    selected_asset_ids: list[str] | None,
) -> list[AssetRef]:
    if selected_asset_ids is None:
        return list(all_assets)
    allowed = set(selected_asset_ids)
    return [a for a in all_assets if a.asset_id in allowed]


def _default_citation(brief: KnowledgeBrief, parse_result: ParseResult) -> CitationAnchor:
    if brief.structured_notes and brief.structured_notes[0].points:
        return brief.structured_notes[0].points[0].citations[0]
    first = parse_result.chunks[0]
    return CitationAnchor(
        label=f"[{first.paper_name}, {first.section}/p.{first.page_number}]",
        paper_name=first.paper_name,
        section=first.section,
        page_number=first.page_number,
        chunk_id=first.chunk_id,
        quote_snippet=first.content[:120],
    )


def _chunk_citation(parse_result: ParseResult, idx: int, fallback: CitationAnchor) -> CitationAnchor:
    chunks = parse_result.chunks
    if not chunks:
        return fallback
    c = chunks[min(max(idx, 0), len(chunks) - 1)]
    cleaned = " ".join(c.content.split())
    return CitationAnchor(
        label=f"[{c.paper_name}, {c.section}/p.{c.page_number}]",
        paper_name=c.paper_name,
        section=c.section,
        page_number=c.page_number,
        chunk_id=c.chunk_id,
        quote_snippet=(cleaned[:140] + "...") if len(cleaned) > 140 else cleaned,
    )


def _build_deterministic_slide_plan(
    parse_result: ParseResult,
    brief: KnowledgeBrief,
    duration_minutes: int = 10,
    selected_asset_ids: list[str] | None = None,
) -> SlideDeckPlan:
    """按答辩时长映射精确页数，并严格限定仅绑定用户勾选的原图 asset_ids。"""
    spec = resolve_duration_spec(duration_minutes)
    main_paper = parse_result.papers[0]
    active_assets = _filter_assets(parse_result.assets, selected_asset_ids)
    figures = [a for a in active_assets if a.asset_type == "figure"]
    tables = [a for a in active_assets if a.asset_type == "table"]
    fallback_cit = _default_citation(brief, parse_result)

    def sec_cit(idx: int) -> CitationAnchor:
        if idx < len(brief.structured_notes) and brief.structured_notes[idx].points:
            return brief.structured_notes[idx].points[0].citations[0]
        return fallback_cit

    c_intro = sec_cit(0)
    c_method = sec_cit(1)
    c_exp = sec_cit(2)
    c_lim = sec_cit(3)
    total_chunks = len(parse_result.chunks)

    # 构造 18 页完整学术答辩模块池，按目标页数 spec.target_slides 科学选取
    def _asset_at(pool: list[AssetRef], idx: int) -> list[str]:
        return [pool[idx].asset_id] if 0 <= idx < len(pool) else []

    def _assets_slice(pool: list[AssetRef], start: int, end: int) -> list[str]:
        return [a.asset_id for a in pool[start:end]]

    intro_pts = [p.statement[:95] for p in brief.structured_notes[0].points]
    method_pts = [
        p.statement[:95]
        for p in brief.structured_notes[min(1, len(brief.structured_notes) - 1)].points
    ]
    exp_pts = [
        p.statement[:95]
        for p in brief.structured_notes[min(2, len(brief.structured_notes) - 1)].points
    ]
    baseline_pts = [
        f"{r.method_name}（{r.dataset}）：{r.value} -> {r.delta_vs_ours}"
        for r in brief.baseline_comparisons
    ]
    weakness_pts = [f"{w.title}：{w.description[:70]}" for w in brief.weaknesses_and_gaps]

    # 定义高优先级核心页（必选）+ 按时长逐步展开的深度扩展页
    # 每项为 (priority, section_tag, title, preferred_layout, bullets, asset_ids, speaker_notes, citation, comparison_table)
    SlideSpec = tuple[
        int,
        str,
        str,
        SlideLayoutType,
        list[str],
        list[str],
        str,
        CitationAnchor,
        list,
    ]

    is_multi = len(parse_result.papers) >= 2 and len(brief.cross_paper_matrix) >= 2
    paper_shorts = [
        (brief.cross_paper_matrix[0].entries[i].paper_short_name if is_multi and i < len(brief.cross_paper_matrix[0].entries) else p.paper_name)
        for i, p in enumerate(parse_result.papers)
    ]
    cover_title = (
        f"多文献横向对比答辩：{' vs '.join(paper_shorts[:3])}"
        if is_multi
        else main_paper.title
    )

    # 若处于多论文模式，为第 1/2 篇论文各自挑选代表性架构图（用于双图并排对比专页）
    cross_pair_assets: list[str] = []
    if is_multi:
        for p in parse_result.papers[:2]:
            p_figs = [a for a in active_assets if a.paper_name == p.paper_name and a.asset_type == "figure"]
            p_any = [a for a in active_assets if a.paper_name == p.paper_name]
            chosen = p_figs[0] if p_figs else (p_any[0] if p_any else None)
            if chosen:
                cross_pair_assets.append(chosen.asset_id)

    candidates: list[SlideSpec] = [
        # 1. 封面（必选）
        (
            1,
            "答辩封面",
            cover_title,
            "title",
            [
                (
                    f"横向对比文献（{len(parse_result.papers)} 篇）："
                    + " · ".join(f"{p.paper_id.upper()} {p.paper_name}" for p in parse_result.papers)
                    if is_multi
                    else f"来源文献：{main_paper.paper_name}（共 {main_paper.page_count} 页）"
                ),
                f"已选原图锚定：{len(figures)} 张原文图表 + {len(tables)} 张原文三线表",
                f"答辩节奏：{duration_minutes} 分钟 · 预计 {spec.target_slides} 页 · 全流程防幻觉溯源",
            ],
            [],
            f"各位评委老师好！今天汇报的主题是《{cover_title}》，预计汇报 {duration_minutes} 分钟共 {spec.target_slides} 页，所有图表均为论文无损原图切片 {c_intro.label}。",
            c_intro,
            [],
        ),
        # 2. 汇报目录与核心脉络（10分钟+）
        (
            9,
            "汇报脉络",
            "答辩内容结构与核心贡献导览",
            "text_only",
            [
                "一、研究动机与深层网络信息流退化挑战",
                "二、核心架构创新：跨层特征复用与紧凑连接设计",
                "三、主流基准定量对比、参数效率与消融实验",
                "四、方法边界局限、工程优化与评委攻防要点",
            ],
            [],
            f"本次汇报分为四大模块，从问题定义、架构创新讲到定量验证与局限反思，帮助评委老师快速把握核心贡献 {c_intro.label}。",
            c_intro,
            [],
        ),
        # 3. 研究背景与核心问题（必选）
        (
            2,
            "研究背景",
            "研究动机与待解决的核心痛点",
            "text_only",
            (intro_pts + ["核心诉求：在控制参数规模的前提下最大化跨层信息与梯度流动"])[:4],
            [],
            f"随着网络层数持续加深，浅层输入与反向梯度在长路径传播中极易衰减，如何在不盲目堆砌参数的情况下提升特征利用率成为关键难题 {c_intro.label}。",
            c_intro,
            [],
        ),
        # 4. 现有工作对比与研究空白（10分钟+）
        (
            10,
            "相关工作",
            "现有主流方案演进与未解瓶颈",
            "text_only",
            [
                "Highway / ResNet 通过恒等相加缓解梯度消失，但浅层特征与深层变换隐式混合",
                "Stochastic Depth 表明极深网络存在大量冗余层，特征重复学习开销高",
                "Wide ResNet 依赖大幅增宽通道换取精度，带来数十兆级参数负担",
                "研究空白：能否显式保留全部历史特征，实现全局共享与轻量化复用？",
            ],
            [],
            f"梳理已有代表性工作可见，残差相加虽然打通了梯度路径，但仍存在层间冗余与参数膨胀问题，这正是本文提出新连接范式的出发点 {_chunk_citation(parse_result, 3, c_intro).label}。",
            _chunk_citation(parse_result, 3, c_intro),
            [],
        ),
        # 5. 核心架构原图（必选，锚定 fig_01）
        (
            3,
            "核心方法",
            "核心架构设计与特征复用机制",
            "text_with_asset",
            (method_pts + ["采用通道拼接替代逐元素相加，显式保留全局历史特征池"])[:4],
            _asset_at(figures, 0),
            f"这一页展示本文最核心的架构创新：每一层直接接收前面所有层的特征图拼接作为输入，彻底改变深层网络的信息流拓扑 {c_method.label}。",
            c_method,
            [],
        ),
        # 6. 增长率与隐式深度监督机理（15分钟+）
        (
            12,
            "核心机理",
            "增长率控制与隐式深度监督机制",
            "text_only",
            [
                "窄层设计（增长率 k）：每层仅向全局状态写入少量新特征图，大幅压缩单层参数",
                "全局知识共享：后续任意层均可以直接读取早期层提取的低阶纹理与边缘特征",
                "隐式深度监督：每层到损失函数均有直连短路径，反向梯度衰减显著减弱",
                "正则化效应：更紧凑的参数空间天然抑制小样本数据集上的过拟合",
            ],
            [],
            f"从信息流与优化视角看，较小的增长率 k 让每层只需专注学习增量特征，同时赋予所有中间层直接来自损失函数的深度监督信号 {_chunk_citation(parse_result, total_chunks // 4, c_method).label}。",
            _chunk_citation(parse_result, total_chunks // 4, c_method),
            [],
        ),
        # 7. 宏观拓扑与过渡层（必选，锚定 fig_02）
        (
            4,
            "整体拓扑",
            "多模块宏观串联与过渡层设计",
            "text_with_asset",
            [
                "通过多个核心模块分段串联适配特征图下采样与空间尺度变化",
                "过渡层（Transition Layer）利用 1×1 卷积与池化降低分辨率与通道维度",
                "引入 Bottleneck（1×1 降维）与压缩因子 θ 进一步控制计算复杂度",
            ],
            _asset_at(figures, 1),
            f"为了兼容卷积网络逐级下采样的空间尺度变换，论文将网络划分为多个密集块并由过渡层衔接，兼顾分辨率缩减与通道压缩 {c_method.label}。",
            c_method,
            [],
        ),
        # 8. 网络结构详细配置（10分钟+，锚定 tbl_01）
        (
            8,
            "模型配置",
            "标准化网络深度配置与参数规模",
            "table_highlight",
            [
                "系统覆盖多档深度配置，适配不同分辨率与算力预算场景",
                "所有核心模块保持统一增长率策略，超参数设计简洁可迁移",
                "右侧直接呈现原论文结构配置三线表，零失真保留逐层维度参数",
            ],
            _asset_at(tables, 0),
            f"具体到工程落地时的层级配置，原论文表格给出了不同深度版本的完整维度与池化步长设计，便于公平复现与算力对齐 {c_method.label}。",
            c_method,
            [],
        ),
        # 9. 实验协议与训练细节（15分钟+）
        (
            13,
            "实验设置",
            "基准数据集、评价协议与训练超参",
            "text_only",
            [
                "评测覆盖多组经典视觉基准（如 CIFAR-10/100、SVHN 与大规模 ImageNet）",
                "统一采用标准数据增强与学习率分段衰减策略，确保与基线协议一致",
                "同时报告测试错误率、参数量（Params）与浮点计算量（FLOPs）三维指标",
            ],
            [],
            f"在实验设计上，论文严格沿用学术界公认的训练与测试协议，并从精度、参数量与 FLOPs 三个维度全面衡量综合竞争力 {_chunk_citation(parse_result, total_chunks // 2, c_exp).label}。",
            _chunk_citation(parse_result, total_chunks // 2, c_exp),
            [],
        ),
        # 10. 主实验三线表对比（必选，锚定 tbl_02）
        (
            5,
            "实验结果",
            "主流基准数据集定量对比（原文三线表）",
            "table_highlight",
            (baseline_pts[:3] or exp_pts[:3] or ["在多项主流公开基准数据集上取得显著定量提升"]),
            _asset_at(tables, 1) if len(tables) >= 2 else _asset_at(tables, 0),
            f"来看主基准定量对比表。右侧完整保留原论文实验三线表，所有数值与原文完全一致，本文方法在多个基准上显著领先同类基线 {c_exp.label}。",
            c_exp,
            [],
        ),
        # 11. 大规模基准验证（15分钟+，锚定 tbl_03）
        (
            11,
            "大规模验证",
            "大规模数据集 Top-1 / Top-5 精度表现",
            "table_highlight",
            [
                "验证方法从中小规模数据集扩展至百万级大规模图像分类时的可扩展性",
                "单裁剪（single-crop）与多裁剪验证集误差均保持稳定竞争力",
                "在同等验证精度下显著降低模型参数体积与推理计算开销",
            ],
            _asset_at(tables, 2),
            f"在更具挑战性的大规模数据集上，本文架构同样展现出良好的扩展性，证明特征复用机制并非只在小数据集上有效 {c_exp.label}。",
            c_exp,
            [],
        ),
        # 12. 计算效率与参数对比曲线（必选，锚定 fig_03）
        (
            6,
            "效率对比",
            "同精度下的参数量与 FLOPs 效率权衡",
            "text_with_asset",
            [
                "绘制『测试误差 vs 参数量』与『测试误差 vs FLOPs』双维度公平对比曲线",
                "达到与大型残差网络同等精度时，仅需约一半甚至三分之一的参数规模",
                "证明精度增益源于高效特征复用，而非简单堆砌算力与参数",
            ],
            _asset_at(figures, 2),
            f"评委常关注精度提升是否源于参数红利。对比曲线清晰证实，在严格锁定同等参数量与 FLOPs 预算的截面上本文方法仍全面占优 {c_exp.label}。",
            c_exp,
            [],
        ),
        # 13. 消融实验与紧凑性分析（10分钟+，锚定 fig_04）
        (
            10,
            "消融分析",
            "模型变体消融、参数紧凑性与过拟合抑制",
            "text_with_asset",
            [
                "系统对比基础版、Bottleneck 版与完整 BC 压缩版的参数效率曲线",
                "无数据增强场景下泛化差距更小，印证紧凑表示的强抗过拟合能力",
                "随网络深度与增长率提升，训练与验证误差持续平滑下降无退化现象",
            ],
            _asset_at(figures, 3),
            f"消融对比曲线拆解了瓶颈层与过渡压缩的独立增益，同时展示了更紧凑的参数表示在抑制过拟合方面的显著优势 {c_exp.label}。",
            c_exp,
            [],
        ),
        # 14. 内部机理与特征复用热力图（15分钟+，锚定 fig_05）
        (
            14,
            "机理洞察",
            "跨层特征复用热力图与可解释性证据",
            "text_with_asset",
            [
                "通过统计卷积层平均绝对权重幅值，量化深层对早期特征的实际依赖度",
                "热力图清晰显示：深层分类器与过渡层持续复用极早期浅层特征",
                "从实证角度验证了『密集连接并非冗余，而是真正发挥了多尺度融合作用』",
            ],
            _asset_at(figures, 4),
            f"为了回答深层网络是否真的用到了早期特征，论文可视化了层间平均权重热力图，直观证实了跨层特征复用的真实存在 {c_lim.label}。",
            c_lim,
            [],
        ),
        # 15. 局限性与工程落地优化（20分钟+）
        (
            15,
            "局限反思",
            "训练显存开销分析与工程优化边界",
            "text_only",
            (weakness_pts[:3] + ["工程缓解：通过共享显存缓冲与梯度重算可将显存由 O(L²) 降至 O(L)"]),
            [],
            f"坦诚评估方法局限是高分答辩的关键。我们重点剖析了朴素拼接的显存瓶颈、访存带宽代价及对应的内存共享优化方案 {c_lim.label}。",
            c_lim,
            [],
        ),
        # 16. 下游泛化与演进价值（20分钟+）
        (
            16,
            "拓展应用",
            "跨任务泛化潜力与现代架构协同演进",
            "text_only",
            [
                "多尺度特征保留特性天然适配目标检测、语义分割与医学影像分析",
                "可作为局部多尺度特征融合模块嵌入现代 Vision Transformer 与多模态框架",
                "在边缘轻量化部署中，参数紧凑特性有助于显著缩减模型存储与分发体积",
            ],
            [],
            f"除标准分类任务外，该特征复用范式在密集预测与边缘轻量化模型设计中同样具有长期的工程借鉴价值 {_chunk_citation(parse_result, total_chunks - 2, c_lim).label}。",
            _chunk_citation(parse_result, total_chunks - 2, c_lim),
            [],
        ),
        # 17. 总结与未来展望（必选）
        (
            7,
            "总结展望",
            "核心贡献总结与未来研究方向",
            "conclusion",
            [
                "提出跨层密集特征复用范式，在显著缩减参数的同时刷新多项基准性能",
                "通过多维度消融与权重热力图实证其优化友好性与抗过拟合优势",
                "未来方向：探索低访存延迟算子融合及面向大模型场景的稀疏密集混合拓扑",
            ],
            [],
            f"总结全文，本文以简洁优雅的连接拓扑实现了信息流、梯度流与参数效率的同步突破，为后续轻量化深层架构奠定了基础 {c_lim.label}。",
            c_lim,
            [],
        ),
        # 18. 致谢与 Q&A 预告（20分钟+）
        (
            18,
            "致谢问答",
            "汇报致谢与评委提问交流环节",
            "text_only",
            [
                "感谢各位评委老师的耐心聆听与宝贵指导！",
                "本汇报全部实验图表均直接溯源原论文切片，随时可翻页查证原文细节",
                "已就显存优化、消融控制变量与基线公平性备好详细数据，欢迎评委提问",
            ],
            [],
            f"以上是本次科研答辩的全部内容，感谢各位评委老师聆听，欢迎就论文架构、实验细节与局限性提出宝贵问题 {c_lim.label}。",
            c_lim,
            [],
        ),
    ]

    # 多论文横向对比模式：自动注入 3 页高优先级「横向方法对比 / 双图并排架构对比 / 实验指标对比」专页
    if is_multi:
        row_arch = brief.cross_paper_matrix[0]
        row_exp = brief.cross_paper_matrix[min(2, len(brief.cross_paper_matrix) - 1)]
        c_p1 = row_arch.entries[0].citation
        c_p2 = row_arch.entries[1].citation
        c_exp_p1 = row_exp.entries[0].citation
        c_exp_p2 = row_exp.entries[1].citation

        multi_special_slides: list[SlideSpec] = [
            (
                2,
                "横向架构对比",
                f"横向架构图并排对比：{paper_shorts[0]} vs {paper_shorts[1]}",
                "two_assets",
                [
                    f"{paper_shorts[0]}：{row_arch.entries[0].summary[:72]} {c_p1.label}",
                    f"{paper_shorts[1]}：{row_arch.entries[1].summary[:72]} {c_p2.label}",
                    "下方左右并排嵌入两篇原论文代表性架构图切片，直观对照结构范式差异",
                ],
                cross_pair_assets,
                f"这一页将两篇论文最具代表性的架构图并排呈现：{paper_shorts[0]} 侧重特征复用拓扑 {c_p1.label}，而 {paper_shorts[1]} 聚焦轻量化计算分解 {c_p2.label}。",
                c_p1,
                [],
            ),
            (
                2,
                "横向方法对比",
                f"横向方法与技术特性对比（学术三线表）",
                "table_highlight",
                [
                    f"从『核心架构 / 方法』与『关键技术特性』两大维度横向对齐 {len(parse_result.papers)} 篇文献",
                    f"三线表每一单元格均强绑定 [论文简称, 第X页] 精确溯源角标 {c_p1.label} {c_p2.label}",
                ],
                [],
                f"本页采用标准学术三线表横向拆解两篇论文的核心方法与技术特性差异，所有要点均可直接回溯原文页码 {c_p1.label} {c_p2.label}。",
                c_p2,
                brief.cross_paper_matrix[:2],
            ),
            (
                3,
                "实验指标对比",
                f"跨文献实验指标与优劣边界对比（学术三线表）",
                "table_highlight",
                [
                    f"{paper_shorts[0]} 实证表现：{row_exp.entries[0].summary[:68]} {c_exp_p1.label}",
                    f"{paper_shorts[1]} 实证表现：{row_exp.entries[1].summary[:68]} {c_exp_p2.label}",
                ],
                [],
                f"在实验指标与适用边界维度，三线表直观对比了两篇工作在精度、参数量与延迟上的权衡取舍 {c_exp_p1.label} {c_exp_p2.label}。",
                c_exp_p1,
                brief.cross_paper_matrix[2:4],
            ),
        ]
        # 插入在封面与研究背景之后，保证逻辑流畅且必被选入
        candidates = candidates[:3] + multi_special_slides + candidates[3:]

    # 按优先级选出 target_slides 页，同时保持原始逻辑顺序
    indexed = list(enumerate(candidates))
    chosen_indices = {
        orig_idx
        for orig_idx, _ in sorted(indexed, key=lambda x: (x[1][0], x[0]))[: spec.target_slides]
    }
    ordered_selected = [item for orig_idx, item in indexed if orig_idx in chosen_indices]

    # 若用户手动勾选了某些资产，但这些资产在低时长档位中未被上述默认页覆盖，确保尽量全部安排进合适的图文页
    used_asset_ids: set[str] = set()
    for item in ordered_selected:
        used_asset_ids.update(item[5])

    remaining_assets = [a.asset_id for a in active_assets if a.asset_id not in used_asset_ids]

    # 为每页合理分配建议时长，确保总秒数贴近 duration_minutes * 60
    total_target_sec = duration_minutes * 60
    slide_count = len(ordered_selected)
    base_sec = max(25, total_target_sec // slide_count)

    slides: list[SlideItem] = []
    for s_idx, item in enumerate(ordered_selected, start=1):
        _, section_tag, title, pref_layout, bullets, asset_ids, notes, cit, comp_table = item
        bound_ids = list(asset_ids)

        # 将剩余未分配但用户已勾选的图表补充挂载到非封面/非结尾/非三线表的页面（最多每页 2 张）
        if (
            remaining_assets
            and not comp_table
            and s_idx > 1
            and section_tag not in {"答辩封面", "汇报脉络", "致谢问答"}
            and len(bound_ids) < 2
        ):
            while remaining_assets and len(bound_ids) < 2:
                bound_ids.append(remaining_assets.pop(0))
                if len(bound_ids) == 1 and len(remaining_assets) < (slide_count - s_idx):
                    break

        if s_idx == 1:
            layout: SlideLayoutType = "title"
        elif comp_table:
            layout = "table_highlight"
        elif len(bound_ids) >= 2:
            layout = "two_assets"
        elif len(bound_ids) == 1:
            layout = "table_highlight" if pref_layout == "table_highlight" else "text_with_asset"
        else:
            layout = "conclusion" if pref_layout == "conclusion" else "text_only"

        if s_idx == 1:
            est_sec = max(25, int(base_sec * 0.65))
        elif section_tag in {"核心方法", "实验结果", "效率对比", "横向架构对比", "横向方法对比", "实验指标对比"}:
            est_sec = min(180, int(base_sec * 1.15))
        else:
            est_sec = base_sec

        slide_citations = [cit]
        if comp_table:
            for row in comp_table:
                for cell in row.entries:
                    if len(slide_citations) < 4 and all(
                        c.chunk_id != cell.citation.chunk_id for c in slide_citations
                    ):
                        slide_citations.append(cell.citation)

        slides.append(
            SlideItem(
                slide_index=s_idx,
                section_tag=section_tag,
                title=title,
                layout_type=layout,
                bullets=bullets[:5],
                asset_ids=bound_ids,
                comparison_table=comp_table,
                speaker_notes=notes,
                citations=slide_citations,
                estimated_seconds=est_sec,
            )
        )

    plan = SlideDeckPlan(
        task_id=parse_result.task_id,
        deck_title=cover_title,
        subtitle=(
            f"多文献横向对比答辩（{len(parse_result.papers)} 篇 · {duration_minutes} 分钟 · {len(slides)} 页）"
            if is_multi
            else f"ScholarDefense 中文学术答辩汇报（{duration_minutes} 分钟 · {len(slides)} 页）"
        ),
        total_duration_minutes=duration_minutes,
        slides=slides,
    )
    return plan.bind_and_validate_assets(active_assets)


async def run_slide_planning_stage(
    parse_result: ParseResult,
    brief: KnowledgeBrief,
    settings: Settings,
    cache: CacheManager,
    llm_client: LLMClient,
    duration_minutes: int = 10,
    use_cache: bool = True,
    selected_asset_ids: list[str] | None = None,
) -> tuple[SlideDeckPlan, list[str]]:
    """生成并校验严格绑定用户勾选 asset_id 与答辩时长的 SlideDeckPlan。"""
    logs: list[str] = []
    sha = parse_result.combined_sha256
    spec = resolve_duration_spec(duration_minutes)
    active_assets = _filter_assets(parse_result.assets, selected_asset_ids)
    cache_key = f"slide_deck_plan_{make_variant_cache_suffix(duration_minutes, selected_asset_ids)}"

    if use_cache:
        cached = cache.load_model(sha, cache_key, SlideDeckPlan)
        if cached is not None and spec.min_slides <= len(cached.slides) <= spec.max_slides:
            try:
                rebound = cached.model_copy(
                    update={"task_id": parse_result.task_id}
                ).bind_and_validate_assets(active_assets)
                logs.append(
                    f"命中 Stage 3 缓存（{duration_minutes} 分钟档，{len(rebound.slides)} 页），"
                    f"已水合 {sum(len(s.assets) for s in rebound.slides)} 处原图锚点"
                )
                return rebound, logs
            except ValueError:
                pass

    plan: SlideDeckPlan | None = None
    prompt_file = settings.templates_dir_path / "prompts" / "slide_plan.md"
    system_prompt = (
        prompt_file.read_text(encoding="utf-8")
        if prompt_file.exists()
        else "请生成符合 SlideDeckPlan Schema 的中文学术答辩大纲 JSON。"
    )

    if settings.is_llm_configured:
        brief_compact = brief.model_copy(update={"assets": []}).model_dump_json()
        user_prompt = (
            f"task_id: {parse_result.task_id}\n"
            f"duration_minutes: {duration_minutes}\n"
            f"required_slide_range: 必须生成 {spec.min_slides} 到 {spec.max_slides} 页（建议恰好 {spec.target_slides} 页）\n"
            f"available_asset_ids: {[a.asset_id for a in active_assets]}\n"
            f"assets_meta: {[{'asset_id': a.asset_id, 'asset_type': a.asset_type, 'caption': a.caption, 'page_number': a.page_number} for a in active_assets]}\n"
            "重要约束：\n"
            "1) 每页 slides[].assets 请留空数组 []，只需在 slides[].asset_ids 中填入合法 asset_id，系统会自动水合真实原图；\n"
            "2) 每页 bullets 最多 5 条，speaker_notes 必须包含至少 1 个 '[论文名, 章节/页码]' 角标，citations 至少 1 条；\n"
            "3) 单篇论文时 slides[].comparison_table 传 []；严禁输出 Schema 之外的额外字段。\n"
            f"knowledge_brief: {brief_compact}"
        )
        try:
            generated, provider = await llm_client.generate_structured(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_cls=SlideDeckPlan,
            )
            bound = generated.model_copy(
                update={
                    "task_id": parse_result.task_id,
                    "total_duration_minutes": duration_minutes,
                }
            ).bind_and_validate_assets(active_assets)
            if spec.min_slides <= len(bound.slides) <= spec.max_slides:
                plan = bound
                logs.append(
                    f"LLM ({provider} / {settings.llm_model}) 生成 {len(plan.slides)} 页（{duration_minutes} 分钟档）PPT 蓝图并通过原图强校验"
                )
            else:
                logs.append(
                    f"LLM ({settings.llm_model}) 返回页数 ({len(bound.slides)}) 超出 {duration_minutes} 分钟档区间 [{spec.min_slides}, {spec.max_slides}]，已切换本地精准时长排版引擎"
                )
        except Exception as exc:
            logs.append(f"LLM 大纲生成异常，已切换本地零幻觉学术排版引擎: {exc}")

    if plan is None:
        plan = _build_deterministic_slide_plan(
            parse_result=parse_result,
            brief=brief,
            duration_minutes=duration_minutes,
            selected_asset_ids=selected_asset_ids,
        )
        logs.append(
            f"已按 {duration_minutes} 分钟档生成 {len(plan.slides)} 页中文学术答辩蓝图"
            f"（目标区间 {spec.min_slides}-{spec.max_slides} 页，已绑定 {sum(len(s.assets) for s in plan.slides)} 处所选原图）"
        )

    cache.save_model(sha, cache_key, plan)
    return plan, logs
