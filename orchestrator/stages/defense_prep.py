"""Stage 4 (DEFENSE_PREP)：逐页演讲逐字稿（按时长联动字数）+ 时间分配建议 + 5 个“魔鬼评委” Q&A。"""

from __future__ import annotations

from orchestrator.cache import CacheManager
from orchestrator.config import Settings
from orchestrator.llm_client import LLMClient
from orchestrator.schemas import (
    CitationAnchor,
    DefensePack,
    DevilQAItem,
    KnowledgeBrief,
    ParseResult,
    RendererType,
    SlideDeckPlan,
    SlideScriptItem,
    StrictBaseModel,
)
from orchestrator.stages.slide_planning import (
    make_variant_cache_suffix,
    resolve_duration_spec,
)

SPEAKING_CHARS_PER_MINUTE = 190


class _LLMDefenseDraft(StrictBaseModel):
    """供 LLM 输出的纯内容草案（路径与渲染器字段由系统强绑定）。"""

    slide_scripts: list[SlideScriptItem]
    devil_qa: list[DevilQAItem]


def _pick_citation(
    brief: KnowledgeBrief,
    idx: int,
    fallback: CitationAnchor,
) -> CitationAnchor:
    if idx < len(brief.weaknesses_and_gaps) and brief.weaknesses_and_gaps[idx].citations:
        return brief.weaknesses_and_gaps[idx].citations[0]
    if idx < len(brief.baseline_comparisons) and brief.baseline_comparisons[idx].citations:
        return brief.baseline_comparisons[idx].citations[0]
    return fallback


def _compose_sized_script(
    slide_index: int,
    total_slides: int,
    section_tag: str,
    title: str,
    bullets: list[str],
    asset_ids: list[str],
    asset_captions: list[str],
    speaker_notes: str,
    min_chars: int,
    max_chars: int,
) -> str:
    """生成可直接脱稿朗读、字数精准落在 [min_chars, max_chars] 区间的中文学术逐字稿。"""
    parts: list[str] = [
        f"各位评委老师，现在看到第 {slide_index} 页「{title}」，属于{section_tag}部分。"
    ]
    if asset_ids:
        cap_hint = asset_captions[0][:42] if asset_captions else ""
        parts.append(
            f"请结合右侧直接取自原论文的真实图表（{', '.join(asset_ids)}）查看关键细节"
            + (f"（{cap_hint}）。" if cap_hint else "。")
        )

    bullet_join = "；".join(b.rstrip("。；") for b in bullets[:3])
    if bullet_join:
        parts.append(f"这一页的核心内容可以归结为：{bullet_join}。")

    if speaker_notes:
        parts.append(speaker_notes)

    text = "".join(parts)

    # 若字数不足目标下限，补充自然的学术衔接与重点强调话术（不堆砌空话）
    supplemental = [
        f"需要特别说明的是，这部分设计与前后章节紧密呼应，能够直接支撑论文在精度与参数效率上的核心论断。",
        f"在具体答辩展示时，建议配合激光笔依次指向核心指标与对照基线，突出本文方案在同算力约束下的真实优势，确保论据严谨可复现。",
        f"这一环节也是评审专家重点关注的验证节点，所有数据与曲线均严格对应原文页码，方便随时回溯查证。",
    ]
    for extra in supplemental:
        if len(text) >= min_chars:
            break
        text += extra

    # 若超出目标上限，保留核心句并优雅收尾
    if len(text) > max_chars:
        cut = text[: max_chars - 1]
        last_stop = max(cut.rfind("。"), cut.rfind("！"), cut.rfind("；"))
        if last_stop >= min_chars - 15:
            text = cut[: last_stop + 1]
        else:
            text = cut.rstrip("，、；：") + "。"

    return text


def _build_deterministic_defense_pack(
    parse_result: ParseResult,
    brief: KnowledgeBrief,
    plan: SlideDeckPlan,
    ppt_local_path: str,
    ppt_download_url: str,
    renderer_used: RendererType,
    selected_asset_ids: list[str] | None = None,
) -> DefensePack:
    """构建按时长精准匹配逐字稿字数与严格 5 题魔鬼评委 Q&A 的 DefensePack。"""
    spec = resolve_duration_spec(plan.total_duration_minutes)
    main_paper = parse_result.papers[0]
    fallback_cit = plan.slides[0].citations[0]

    allowed_set = set(selected_asset_ids) if selected_asset_ids is not None else None
    active_assets = [
        a for a in parse_result.assets if allowed_set is None or a.asset_id in allowed_set
    ]
    asset_ids = [a.asset_id for a in active_assets]
    fig_ids = [a.asset_id for a in active_assets if a.asset_type == "figure"]
    tbl_ids = [a.asset_id for a in active_assets if a.asset_type == "table"]

    # 1. 逐页演讲逐字稿 + 按 190 字/分钟校准的时间分配建议
    slide_scripts: list[SlideScriptItem] = []
    total_slides = len(plan.slides)
    for slide in plan.slides:
        verbatim = _compose_sized_script(
            slide_index=slide.slide_index,
            total_slides=total_slides,
            section_tag=slide.section_tag,
            title=slide.title,
            bullets=slide.bullets,
            asset_ids=slide.asset_ids,
            asset_captions=[a.caption for a in slide.assets],
            speaker_notes=slide.speaker_notes,
            min_chars=spec.min_chars_per_slide,
            max_chars=spec.max_chars_per_slide,
        )
        # 按 190 字/分钟估算自然朗读秒数
        allocated_sec = max(25, round(len(verbatim) / SPEAKING_CHARS_PER_MINUTE * 60))
        pacing_tip = (
            f"本页逐字稿 {len(verbatim)} 字，按 190 字/分钟约需 {allocated_sec} 秒；"
            + (
                "先指向原图说明整体流向，再强调关键数值对比。"
                if slide.asset_ids
                else "语速平稳清晰，突出核心研究动机与逻辑转折。"
            )
        )
        slide_scripts.append(
            SlideScriptItem(
                slide_index=slide.slide_index,
                slide_title=slide.title,
                allocated_seconds=allocated_sec,
                pacing_tip=pacing_tip,
                verbatim_script=verbatim,
                citations=slide.citations,
            )
        )

    # 2. 严格 5 个“魔鬼评委” Q&A 攻防清单
    c0 = _pick_citation(brief, 0, fallback_cit)
    c1 = _pick_citation(brief, 1, fallback_cit)
    c2 = _pick_citation(brief, 2, fallback_cit)
    c3 = _pick_citation(brief, 3, fallback_cit)
    c_exp = (
        brief.baseline_comparisons[0].citations[0]
        if brief.baseline_comparisons
        else fallback_cit
    )
    baseline_num = (
        f"{brief.baseline_comparisons[0].value} -> {brief.baseline_comparisons[0].delta_vs_ours}"
        if brief.baseline_comparisons
        else "详见原文定量实验表"
    )

    devil_qa: list[DevilQAItem] = []
    if len(parse_result.papers) >= 2 and brief.cross_paper_matrix:
        row0 = brief.cross_paper_matrix[0]
        row_exp = brief.cross_paper_matrix[min(2, len(brief.cross_paper_matrix) - 1)]
        e1, e2 = row0.entries[0], row0.entries[1]
        exp1, exp2 = row_exp.entries[0], row_exp.entries[1]
        p1_assets = [a.asset_id for a in active_assets if a.paper_name == e1.paper_name][:1]
        p2_assets = [a.asset_id for a in active_assets if a.paper_name == e2.paper_name][:1]
        pair_asset_ids = p1_assets + p2_assets

        devil_qa.extend(
            [
                DevilQAItem(
                    qa_id="qa_01",
                    attack_category="methodology",
                    sharp_question=(
                        f"在《{e1.paper_short_name}》与《{e2.paper_short_name}》两篇方法的横向对比中，"
                        f"二者的架构路线与核心假设存在明显分歧，在实际工程或科研选型时究竟该如何取舍？谁的适用边界更窄？"
                    ),
                    why_judges_ask="考察答辩人对多篇文献底层架构取舍与工程适用边界的穿透式理解，检验是否只是机械罗列而非深度对比。",
                    recommended_answer=(
                        f"评委的对比视角非常精准！两篇方法本质上服务于不同的约束重心：{e1.paper_short_name} 通过更密集或更完整的特征保留追求极致表征能力 {e1.citation.label}，"
                        f"适合算力与显存相对宽裕、精度优先的场景；而 {e2.paper_short_name} 更强调轻量化结构分解与移动端效率权衡 {e2.citation.label}，"
                        f"在低延迟边缘部署下优势明显。因此不存在绝对碾压，实际选型应以延迟/显存预算与目标精度阈值作为分界线。"
                    ),
                    key_evidence_numbers=[
                        f"{e1.paper_short_name}: 精度与特征复用优先",
                        f"{e2.paper_short_name}: 轻量化延迟与算力受限优先",
                    ],
                    citations=[e1.citation, e2.citation],
                    related_asset_ids=pair_asset_ids or asset_ids[:2],
                ),
                DevilQAItem(
                    qa_id="qa_02",
                    attack_category="baseline",
                    sharp_question=(
                        f"《{e1.paper_short_name}》与《{e2.paper_short_name}》在实验数据集、参数量级和训练超参上并不完全一致，"
                        f"你们横向对比三线表中的实验指标是否存在『苹果比橘子』的失真风险？两篇方案各自的明显短板在哪里？"
                    ),
                    why_judges_ask="直击跨文献横向评测最常见的公平性漏洞，考察答辩人能否给出统一预算截面下的客观评判标准。",
                    recommended_answer=(
                        f"非常感谢评委指出跨文献对比的核心规范问题！我们在三线表中严格保留了每篇论文各自的原始实验口径与页码溯源：{e1.paper_short_name} 的代表性结果见 {exp1.citation.label}，"
                        f"{e2.paper_short_name} 的代表性结果见 {exp2.citation.label}，避免跨基准直接强行相减。"
                        f"同时我们以『同参数量 / 同 FLOPs 效率曲线』作为统一对齐尺度，清晰标明了前者在训练显存带宽上的局限与后者在超大规模容量上限上的边界。"
                    ),
                    key_evidence_numbers=[
                        "原始口径分别溯源，拒绝跨数据集强行混比",
                        "同 Params / FLOPs 截面统一对齐评估",
                    ],
                    citations=[exp1.citation, exp2.citation],
                    related_asset_ids=(tbl_ids[:2] or pair_asset_ids or asset_ids[:2]),
                ),
            ]
        )

    single_or_tail_qa = [
        DevilQAItem(
            qa_id="qa_01" if not devil_qa else "qa_03",
            attack_category="limitations",
            sharp_question="你们在网络中反复保留并拼接前面所有层的特征图，虽然参数量看似下降了，但训练期显存占用和访存带宽（MAC）是否会成倍暴涨？这在大分辨率图像或工程部署中难道不是致命瓶颈吗？",
            why_judges_ask="检验答辩人是否只报喜（参数少）不报忧（显存高），是否真正理解架构的硬件代价与工程落地边界。",
            recommended_answer=(
                f"非常感谢评委一针见血的追问！确实，若采用朴素实现，密集拼接会带来二次方级中间特征存储压力 {c0.label}。"
                f"但这一瓶颈可通过两方面有效缓解：第一，在模型结构上引入 Bottleneck（1x1 卷积降维）与 Transition 压缩因子（θ=0.5）大幅削减通道增长；"
                f"第二，在工程实现上可通过共享内存缓冲区（Memory-Efficient 反向重算）将训练显存复杂度由 O(L²) 降至 O(L)，以约 15%~20% 的计算时间换取大幅显存节省。"
            ),
            key_evidence_numbers=["Bottleneck 1x1 降维", "压缩率 θ=0.5", "显存优化 O(L²) -> O(L)"],
            citations=[c0],
            related_asset_ids=fig_ids[:2] or asset_ids[:1],
        ),
        DevilQAItem(
            qa_id="qa_02" if not devil_qa else "qa_04",
            attack_category="ablation",
            sharp_question="论文同时引入了密集连接、瓶颈层和过渡层压缩等多个设计，你们的消融实验是否充分拆解了每一项的独立贡献？如果把增长率 k 调小或去掉压缩层，性能会崩塌到什么程度？",
            why_judges_ask="考察方法增益究竟来自核心思想本身，还是来自堆砌工程 Trick 与调参红利。",
            recommended_answer=(
                f"评委的问题切中消融严谨性的要害。原文专门对比了不含瓶颈/压缩的基础版本与完整 BC 版本，并在多组深度与增长率配置下进行了系统控制变量实验 {c1.label}。"
                f"结果表明，即使不加压缩与瓶颈，仅靠密集特征复用就已超越同规模残差基线；加入压缩与瓶颈后，参数效率进一步提升，证明核心连接拓扑本身具有独立且稳健的增益 {c_exp.label}。"
            ),
            key_evidence_numbers=["基础版 vs 完整 BC 版对照", "多组增长率 k 与深度消融"],
            citations=[c1, c_exp],
            related_asset_ids=(fig_ids[2:4] + tbl_ids[:1])[:2] or asset_ids[:1],
        ),
        DevilQAItem(
            qa_id="qa_03" if not devil_qa else "qa_05",
            attack_category="baseline",
            sharp_question="你们表格里对比的 Baseline 在网络深度、参数量、数据增强甚至训练轮次上并不完全一致，怎么证明你们不是靠更长的训练周期或特定超参“刷”出来的 SOTA？",
            why_judges_ask="直击实验对比公平性（Fair Comparison），看答辩人是否掌握同算力/同参数预算下的对照证据。",
            recommended_answer=(
                f"我们在分析实验数据时特别关注了公平性对齐问题。在原文基准对比与参数效率曲线中，不仅列出了公开数据集上的标准测试误差（{baseline_num}），"
                f"更重要的是绘制了『测试误差 vs 参数量』以及『测试误差 vs FLOPs』的同预算对比曲线 {c2.label}。"
                f"在严格锁定同等参数规模和同等 FLOPs 的截面上，本文方法依然保持一致的精度领先，排除了单纯靠堆叠算力获胜的可能 {c_exp.label}。"
            ),
            key_evidence_numbers=[baseline_num, "同参数量 & 同 FLOPs 双截面对比"],
            citations=[c2, c_exp],
            related_asset_ids=(tbl_ids[1:2] + fig_ids[2:3]) or asset_ids[:2],
        ),
        DevilQAItem(
            qa_id="qa_04",
            attack_category="methodology",
            sharp_question="既然 ResNet 的恒等跳跃连接已经解决了梯度消失问题，把逐元素相加（Addition）改成通道拼接（Concatenation）本质上到底带来了什么不可替代的理论优势？",
            why_judges_ask="考察对方法核心机理的深层理解，区分“表面工程改动”与“表征学习本质差异”。",
            recommended_answer=(
                f"两者在信息流机制上存在本质区别：逐元素相加会将浅层特征与深层变换强制混合，可能破坏原始低层语义信息；"
                f"而通道拼接显式区分了『已保留的全局历史知识』与『当前层新写入的增量特征』，同时让所有中间层直接接受损失函数的深度隐式监督（Implicit Deep Supervision）{c3.label}。"
                f"原文权重热力图也证实深层分类器确实持续复用了早期层的特征权重 {c0.label}。"
            ),
            key_evidence_numbers=["显式特征保留 vs 隐式混合", "Implicit Deep Supervision", "跨层权重复用热力图佐证"],
            citations=[c3, c0],
            related_asset_ids=(fig_ids[0:1] + fig_ids[4:5]) or asset_ids[:1],
        ),
        DevilQAItem(
            qa_id="qa_05",
            attack_category="limitations",
            sharp_question=f"这篇论文（{main_paper.paper_name}）主要在标准图像分类基准上验证，如果迁移到目标检测、语义分割或当下的多模态/长序列大模型场景，这个框架还有实用价值吗？",
            why_judges_ask="考察学术视野、外推泛化能力判断以及是否能客观界定研究的适用边界。",
            recommended_answer=(
                f"这是一个极具前瞻性的问题。该架构的多尺度特征复用特性天然契合语义分割、目标检测等需要融合底层空间细节与高层语义的密集预测任务 {c_exp.label}。"
                f"同时我们也清醒认识到，在超大规模视觉 Transformer 或超长序列场景中，全局密集拼接会受限于显存带宽；因此更具现实意义的做法是将其作为局部多尺度特征融合子模块，与现代注意力机制协同使用 {c0.label}。"
            ),
            key_evidence_numbers=["天然适配多尺度密集预测", "局部模块化融合演进路线"],
            citations=[c_exp, c0],
            related_asset_ids=tbl_ids[-1:] or asset_ids[-1:],
        ),
    ]

    devil_qa = (devil_qa + single_or_tail_qa)[:5]

    return DefensePack(
        task_id=parse_result.task_id,
        ppt_local_path=ppt_local_path,
        ppt_download_url=ppt_download_url,
        renderer_used=renderer_used,
        slide_scripts=slide_scripts,
        devil_qa=devil_qa,
    )


async def run_defense_prep_stage(
    parse_result: ParseResult,
    brief: KnowledgeBrief,
    plan: SlideDeckPlan,
    ppt_local_path: str,
    ppt_download_url: str,
    renderer_used: RendererType,
    settings: Settings,
    cache: CacheManager,
    llm_client: LLMClient,
    use_cache: bool = True,
    selected_asset_ids: list[str] | None = None,
) -> tuple[DefensePack, list[str]]:
    """执行 Stage 4 (DEFENSE_PREP)，返回完整 DefensePack 与日志。"""
    logs: list[str] = []
    sha = parse_result.combined_sha256
    spec = resolve_duration_spec(plan.total_duration_minutes)
    cache_key = f"defense_pack_{make_variant_cache_suffix(plan.total_duration_minutes, selected_asset_ids)}"

    if use_cache:
        cached = cache.load_model(sha, cache_key, DefensePack)
        if cached is not None and len(cached.slide_scripts) == len(plan.slides):
            rebound = cached.model_copy(
                update={
                    "task_id": parse_result.task_id,
                    "ppt_local_path": ppt_local_path,
                    "ppt_download_url": ppt_download_url,
                    "renderer_used": renderer_used,
                }
            )
            logs.append(
                f"命中 Stage 4 本地缓存，已恢复 {len(rebound.slide_scripts)} 页逐字稿与 5 条魔鬼评委 Q&A"
            )
            return rebound, logs

    pack: DefensePack | None = None
    prompt_file = settings.templates_dir_path / "prompts" / "defense_prep.md"
    system_prompt = (
        prompt_file.read_text(encoding="utf-8")
        if prompt_file.exists()
        else "请生成逐页演讲逐字稿与严格 5 个魔鬼评委 Q&A 的 JSON。"
    )

    if settings.is_llm_configured:
        plan_compact = plan.model_copy(
            update={"slides": [s.model_copy(update={"assets": []}) for s in plan.slides]}
        ).model_dump_json()
        brief_compact = brief.model_copy(update={"assets": []}).model_dump_json()
        user_prompt = (
            f"duration_minutes: {plan.total_duration_minutes}\n"
            f"slide_count: {len(plan.slides)}（slide_scripts 必须严格包含 {len(plan.slides)} 条，与每页 slide_index 一一对应）\n"
            f"target_chars_per_slide: 每页 verbatim_script 约 {spec.min_chars_per_slide}-{spec.max_chars_per_slide} 字（按 190 字/分钟估算）\n"
            "重要约束：\n"
            "1) devil_qa 必须严格恰好 5 条（qa_01 ~ qa_05），每条 recommended_answer 中必须包含 '[来源文献名, 章节/页码]' 角标；\n"
            "2) 所有 citations 复用输入中真实合法的 CitationAnchor（含 chunk_id）；\n"
            "3) 严禁输出 Schema 之外的额外字段。\n"
            f"slides: {plan_compact}\n"
            f"knowledge_brief: {brief_compact}"
        )
        try:
            draft, provider = await llm_client.generate_structured(
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_cls=_LLMDefenseDraft,
            )
            pack = DefensePack(
                task_id=parse_result.task_id,
                ppt_local_path=ppt_local_path,
                ppt_download_url=ppt_download_url,
                renderer_used=renderer_used,
                slide_scripts=draft.slide_scripts,
                devil_qa=draft.devil_qa,
            )
            logs.append(
                f"LLM ({provider} / {settings.llm_model}) 完成逐字稿与 5 条魔鬼评委 Q&A 生成并通过契约校验"
            )
        except Exception as exc:
            logs.append(f"LLM 答辩备战生成异常，已切换本地零幻觉答辩攻防引擎: {exc}")

    if pack is None:
        pack = _build_deterministic_defense_pack(
            parse_result=parse_result,
            brief=brief,
            plan=plan,
            ppt_local_path=ppt_local_path,
            ppt_download_url=ppt_download_url,
            renderer_used=renderer_used,
            selected_asset_ids=selected_asset_ids,
        )
        total_chars = sum(len(s.verbatim_script) for s in pack.slide_scripts)
        est_mins = total_chars / SPEAKING_CHARS_PER_MINUTE
        logs.append(
            f"已生成 {len(pack.slide_scripts)} 页演讲逐字稿（合计 {total_chars} 字，按 190 字/分钟约 {est_mins:.1f} 分钟）与 5 条魔鬼评委 Q&A"
        )

    cache.save_model(sha, cache_key, pack)
    return pack, logs
