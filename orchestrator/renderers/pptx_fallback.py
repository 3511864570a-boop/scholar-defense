"""基于 python-pptx 的离线兜底 PPT 渲染器。

当外部 Presenton (:5001) 服务未启动、超时或异常时，本模块直接消费锁死的
SlideDeckPlan 契约，按中文学术答辩母版输出完全可编辑的 .pptx 文件：
- 严格通过 slide.assets[].local_path 等比嵌入原论文真实图表切片（严禁重绘）
- 图片下方保留原文 caption 与 asset_id 锚点标识
- 每页备注区（Notes Slide）强制写入带 [论文名, 章节/页码] 角标的 speaker_notes
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.xmlchemy import OxmlElement
from pptx.util import Inches, Pt

from orchestrator.schemas import AssetRef, CrossPaperComparisonRow, SlideDeckPlan, SlideItem


def _hex_to_rgb(hex_color: str) -> RGBColor:
    cleaned = hex_color.lstrip("#")
    return RGBColor(int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _load_theme(theme_path: Path | None) -> dict[str, Any]:
    default_theme: dict[str, Any] = {
        "slide_width_inches": 13.333,
        "slide_height_inches": 7.5,
        "colors": {
            "primary_navy": "#1B365D",
            "secondary_teal": "#2E6F95",
            "accent_gold": "#C59B27",
            "bg_light": "#F8FAFC",
            "card_bg": "#FFFFFF",
            "border_gray": "#D9E2EC",
            "text_dark": "#102A43",
            "text_muted": "#486581",
        },
        "fonts": {
            "heading": "Microsoft YaHei",
            "body": "Microsoft YaHei",
            "caption": "Microsoft YaHei",
        },
    }
    if theme_path and theme_path.exists():
        loaded = json.loads(theme_path.read_text(encoding="utf-8"))
        default_theme.update(loaded)
    return default_theme


def _set_slide_background(slide, rgb: RGBColor) -> None:
    fill = slide.background.fill
    fill.solid()
    fill.fore_color.rgb = rgb


def _add_fitted_picture(
    slide,
    img_path: Path,
    box_left: float,
    box_top: float,
    box_width: float,
    box_height: float,
) -> bool:
    """按原始宽高比等比缩放并居中嵌入图片，杜绝拉伸失真。"""
    if not img_path.exists():
        return False

    with Image.open(img_path) as img:
        img_w, img_h = img.size

    if img_w <= 0 or img_h <= 0:
        return False

    box_ratio = box_width / box_height
    img_ratio = img_w / img_h

    if img_ratio > box_ratio:
        render_w = box_width
        render_h = box_width / img_ratio
    else:
        render_h = box_height
        render_w = box_height * img_ratio

    left = box_left + (box_width - render_w) / 2.0
    top = box_top + (box_height - render_h) / 2.0
    slide.shapes.add_picture(
        str(img_path),
        Inches(left),
        Inches(top),
        width=Inches(render_w),
        height=Inches(render_h),
    )
    return True


def _add_asset_card(
    slide,
    asset: AssetRef,
    project_root: Path,
    colors: dict[str, RGBColor],
    font_name: str,
    left: float,
    top: float,
    width: float,
    height: float,
) -> bool:
    """绘制带白底边框、原图与原文 Caption 的资产卡片。"""
    card = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    card.fill.solid()
    card.fill.fore_color.rgb = colors["card_bg"]
    card.line.color.rgb = colors["border_gray"]
    card.line.width = Pt(1.0)

    caption_h = 0.72
    img_pad = 0.14
    img_path = Path(asset.local_path)
    if not img_path.is_absolute():
        img_path = project_root / img_path

    embedded = _add_fitted_picture(
        slide,
        img_path=img_path,
        box_left=left + img_pad,
        box_top=top + img_pad,
        box_width=width - 2 * img_pad,
        box_height=height - caption_h - 2 * img_pad,
    )

    cap_box = slide.shapes.add_textbox(
        Inches(left + 0.14),
        Inches(top + height - caption_h),
        Inches(width - 0.28),
        Inches(caption_h - 0.06),
    )
    tf = cap_box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    caption_short = (
        asset.caption if len(asset.caption) <= 120 else asset.caption[:117] + "..."
    )
    p.text = f"[{asset.asset_id} | p.{asset.page_number}] {caption_short}"
    p.font.name = font_name
    p.font.size = Pt(10)
    p.font.color.rgb = colors["text_muted"]
    return embedded


def _set_cell_borders(
    cell,
    *,
    top_hex: str | None = None,
    top_pt: float = 0,
    bottom_hex: str | None = None,
    bottom_pt: float = 0,
) -> None:
    """为 PowerPoint 表格单元格精确设置学术三线表边框（仅保留上下线，隐藏左右竖线）。"""
    tc_pr = cell._tc.get_or_add_tcPr()
    for side in ("lnL", "lnR", "lnT", "lnB"):
        existing = tc_pr.find(f"{{http://schemas.openxmlformats.org/drawingml/2006/main}}{side}")
        if existing is not None:
            tc_pr.remove(existing)

    def _make_ln(tag: str, color_hex: str | None, pt_val: float):
        ln = OxmlElement(f"a:{tag}")
        if color_hex and pt_val > 0:
            ln.set("w", str(int(pt_val * 12700)))
            solid = OxmlElement("a:solidFill")
            srgb = OxmlElement("a:srgbClr")
            srgb.set("val", color_hex.lstrip("#").upper())
            solid.append(srgb)
            ln.append(solid)
        else:
            ln.append(OxmlElement("a:noFill"))
        return ln

    tc_pr.append(_make_ln("lnL", None, 0))
    tc_pr.append(_make_ln("lnR", None, 0))
    tc_pr.append(_make_ln("lnT", top_hex, top_pt))
    tc_pr.append(_make_ln("lnB", bottom_hex, bottom_pt))


def _add_three_line_table(
    slide,
    rows: list[CrossPaperComparisonRow],
    colors: dict[str, RGBColor],
    font_heading: str,
    font_body: str,
    left: float,
    top: float,
    width: float,
    height: float,
) -> None:
    """在幻灯片中绘制标准中文学术三线表（可编辑原生 PowerPoint Table）。"""
    if not rows or not rows[0].entries:
        return
    num_papers = len(rows[0].entries)
    n_rows = 1 + len(rows)
    n_cols = 1 + num_papers

    table_shape = slide.shapes.add_table(
        n_rows, n_cols, Inches(left), Inches(top), Inches(width), Inches(height)
    )
    table = table_shape.table

    dim_col_w = 2.15
    paper_col_w = (width - dim_col_w) / max(num_papers, 1)
    table.columns[0].width = Inches(dim_col_w)
    for c_idx in range(1, n_cols):
        table.columns[c_idx].width = Inches(paper_col_w)

    # 表头行
    headers = ["对比维度"] + [entry.paper_short_name for entry in rows[0].entries]
    for c_idx, h_text in enumerate(headers):
        cell = table.cell(0, c_idx)
        cell.fill.solid()
        cell.fill.fore_color.rgb = RGBColor(235, 242, 249)
        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
        _set_cell_borders(
            cell,
            top_hex="#1B365D",
            top_pt=2.25,
            bottom_hex="#1B365D",
            bottom_pt=1.25,
        )
        p = cell.text_frame.paragraphs[0]
        p.text = h_text
        p.alignment = PP_ALIGN.CENTER if c_idx > 0 else PP_ALIGN.LEFT
        p.font.name = font_heading
        p.font.size = Pt(13)
        p.font.bold = True
        p.font.color.rgb = colors["primary_navy"]

    # 数据行
    for r_idx, row in enumerate(rows, start=1):
        is_last = r_idx == len(rows)
        row_bg = RGBColor(255, 255, 255) if r_idx % 2 == 1 else RGBColor(248, 250, 252)

        dim_cell = table.cell(r_idx, 0)
        dim_cell.fill.solid()
        dim_cell.fill.fore_color.rgb = row_bg
        dim_cell.vertical_anchor = MSO_ANCHOR.MIDDLE
        _set_cell_borders(
            dim_cell,
            bottom_hex="#1B365D" if is_last else "#D9E2EC",
            bottom_pt=2.25 if is_last else 0.6,
        )
        dp = dim_cell.text_frame.paragraphs[0]
        dp.text = row.dimension
        dp.font.name = font_heading
        dp.font.size = Pt(12)
        dp.font.bold = True
        dp.font.color.rgb = colors["primary_navy"]

        for c_idx, entry in enumerate(row.entries[:num_papers], start=1):
            cell = table.cell(r_idx, c_idx)
            cell.fill.solid()
            cell.fill.fore_color.rgb = row_bg
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            _set_cell_borders(
                cell,
                bottom_hex="#1B365D" if is_last else "#D9E2EC",
                bottom_pt=2.25 if is_last else 0.6,
            )
            tf = cell.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            p.text = f"{entry.summary} {entry.citation.label}"
            p.font.name = font_body
            p.font.size = Pt(11)
            p.font.color.rgb = colors["text_dark"]


def _add_bullets_block(
    slide,
    bullets: list[str],
    colors: dict[str, RGBColor],
    font_name: str,
    left: float,
    top: float,
    width: float,
    height: float,
    font_size_pt: int = 16,
) -> None:
    box = slide.shapes.add_textbox(
        Inches(left), Inches(top), Inches(width), Inches(height)
    )
    tf = box.text_frame
    tf.word_wrap = True

    for idx, bullet in enumerate(bullets):
        p = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        p.text = f"▪  {bullet}"
        p.space_after = Pt(12)
        p.line_spacing = 1.25
        p.font.name = font_name
        p.font.size = Pt(font_size_pt)
        p.font.color.rgb = colors["text_dark"]


def _add_header_and_footer(
    slide,
    item: SlideItem,
    deck_title: str,
    total_slides: int,
    colors: dict[str, RGBColor],
    font_heading: str,
    font_body: str,
) -> None:
    # 顶部细装饰条
    bar = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), Inches(13.333), Inches(0.1)
    )
    bar.fill.solid()
    bar.fill.fore_color.rgb = colors["primary_navy"]
    bar.line.fill.background()

    # 章节胶囊徽标
    badge = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(0.55),
        Inches(0.32),
        Inches(1.85),
        Inches(0.36),
    )
    badge.fill.solid()
    badge.fill.fore_color.rgb = colors["secondary_teal"]
    badge.line.fill.background()
    btf = badge.text_frame
    btf.vertical_anchor = MSO_ANCHOR.MIDDLE
    bp = btf.paragraphs[0]
    bp.alignment = PP_ALIGN.CENTER
    bp.text = item.section_tag
    bp.font.name = font_heading
    bp.font.size = Pt(11)
    bp.font.bold = True
    bp.font.color.rgb = RGBColor(255, 255, 255)

    # 主标题
    title_box = slide.shapes.add_textbox(
        Inches(2.55), Inches(0.24), Inches(10.2), Inches(0.6)
    )
    ttf = title_box.text_frame
    ttf.word_wrap = True
    tp = ttf.paragraphs[0]
    tp.text = item.title
    tp.font.name = font_heading
    tp.font.size = Pt(24)
    tp.font.bold = True
    tp.font.color.rgb = colors["primary_navy"]

    # 分隔线
    sep = slide.shapes.add_shape(
        MSO_SHAPE.RECTANGLE, Inches(0.55), Inches(0.95), Inches(12.23), Inches(0.025)
    )
    sep.fill.solid()
    sep.fill.fore_color.rgb = colors["border_gray"]
    sep.line.fill.background()

    # 页脚：溯源标签 + 页码
    citation_labels = " ".join(c.label for c in item.citations[:2])
    footer_box = slide.shapes.add_textbox(
        Inches(0.55), Inches(7.02), Inches(10.5), Inches(0.35)
    )
    ftf = footer_box.text_frame
    fp = ftf.paragraphs[0]
    fp.text = f"{deck_title}  |  溯源: {citation_labels}"
    fp.font.name = font_body
    fp.font.size = Pt(9.5)
    fp.font.color.rgb = colors["text_muted"]

    page_box = slide.shapes.add_textbox(
        Inches(11.6), Inches(7.02), Inches(1.2), Inches(0.35)
    )
    ptf = page_box.text_frame
    pp = ptf.paragraphs[0]
    pp.alignment = PP_ALIGN.RIGHT
    pp.text = f"{item.slide_index} / {total_slides}"
    pp.font.name = font_heading
    pp.font.size = Pt(10)
    pp.font.bold = True
    pp.font.color.rgb = colors["primary_navy"]


def render_slide_deck_fallback(
    plan: SlideDeckPlan,
    output_path: Path,
    project_root: Path,
    theme_path: Path | None = None,
) -> dict[str, Any]:
    """将 SlideDeckPlan 渲染为完全可编辑的中文学术答辩 .pptx。

    Returns:
        包含输出路径、页数、成功嵌入原图数量的字典摘要。
    """
    theme = _load_theme(theme_path)
    colors = {k: _hex_to_rgb(v) for k, v in theme["colors"].items()}
    font_heading = theme["fonts"]["heading"]
    font_body = theme["fonts"]["body"]
    font_caption = theme["fonts"]["caption"]

    prs = Presentation()
    prs.slide_width = Inches(float(theme["slide_width_inches"]))
    prs.slide_height = Inches(float(theme["slide_height_inches"]))
    blank_layout = prs.slide_layouts[6]

    total_slides = len(plan.slides)
    embedded_assets_count = 0

    for item in plan.slides:
        slide = prs.slides.add_slide(blank_layout)

        if item.layout_type == "title" and item.slide_index == 1:
            _set_slide_background(slide, colors["primary_navy"])
            accent = slide.shapes.add_shape(
                MSO_SHAPE.RECTANGLE, Inches(0.75), Inches(2.15), Inches(0.14), Inches(2.6)
            )
            accent.fill.solid()
            accent.fill.fore_color.rgb = colors["accent_gold"]
            accent.line.fill.background()

            tbox = slide.shapes.add_textbox(
                Inches(1.15), Inches(2.1), Inches(11.3), Inches(1.5)
            )
            ttf = tbox.text_frame
            ttf.word_wrap = True
            tp = ttf.paragraphs[0]
            tp.text = plan.deck_title
            tp.font.name = font_heading
            tp.font.size = Pt(36)
            tp.font.bold = True
            tp.font.color.rgb = RGBColor(255, 255, 255)

            sbox = slide.shapes.add_textbox(
                Inches(1.15), Inches(3.75), Inches(11.0), Inches(1.0)
            )
            stf = sbox.text_frame
            stf.word_wrap = True
            sp = stf.paragraphs[0]
            sp.text = (
                f"{plan.subtitle}  ·  预计答辩时长 {plan.total_duration_minutes} 分钟"
                f"  ·  共 {total_slides} 页"
            )
            sp.font.name = font_body
            sp.font.size = Pt(18)
            sp.font.color.rgb = RGBColor(217, 226, 236)

            if item.bullets:
                mbox = slide.shapes.add_textbox(
                    Inches(1.15), Inches(5.05), Inches(11.0), Inches(1.4)
                )
                mtf = mbox.text_frame
                mtf.word_wrap = True
                for b_idx, b_text in enumerate(item.bullets[:3]):
                    mp = mtf.paragraphs[0] if b_idx == 0 else mtf.add_paragraph()
                    mp.text = f"• {b_text}"
                    mp.space_after = Pt(6)
                    mp.font.name = font_body
                    mp.font.size = Pt(14)
                    mp.font.color.rgb = RGBColor(188, 204, 220)
        else:
            _set_slide_background(slide, colors["bg_light"])
            _add_header_and_footer(
                slide,
                item=item,
                deck_title=plan.deck_title,
                total_slides=total_slides,
                colors=colors,
                font_heading=font_heading,
                font_body=font_body,
            )

            assets = item.assets
            if item.comparison_table:
                # 跨论文横向对比专页：顶部精炼导语 + 标准学术三线表
                _add_bullets_block(
                    slide,
                    bullets=item.bullets[:2],
                    colors=colors,
                    font_name=font_body,
                    left=0.6,
                    top=1.08,
                    width=12.1,
                    height=1.15,
                    font_size_pt=13,
                )
                _add_three_line_table(
                    slide,
                    rows=item.comparison_table,
                    colors=colors,
                    font_heading=font_heading,
                    font_body=font_body,
                    left=0.6,
                    top=2.3,
                    width=12.13,
                    height=4.45,
                )
            elif len(assets) >= 2:
                # 顶部要点 + 下方双原图卡片
                _add_bullets_block(
                    slide,
                    bullets=item.bullets[:3],
                    colors=colors,
                    font_name=font_body,
                    left=0.6,
                    top=1.12,
                    width=12.1,
                    height=1.65,
                    font_size_pt=14,
                )
                for a_idx, asset in enumerate(assets[:2]):
                    ok = _add_asset_card(
                        slide,
                        asset=asset,
                        project_root=project_root,
                        colors=colors,
                        font_name=font_caption,
                        left=0.6 + a_idx * 6.18,
                        top=2.85,
                        width=5.95,
                        height=3.95,
                    )
                    if ok:
                        embedded_assets_count += 1
            elif len(assets) == 1:
                # 经典学术左文右图布局
                _add_bullets_block(
                    slide,
                    bullets=item.bullets,
                    colors=colors,
                    font_name=font_body,
                    left=0.6,
                    top=1.22,
                    width=5.65,
                    height=5.55,
                    font_size_pt=15,
                )
                ok = _add_asset_card(
                    slide,
                    asset=assets[0],
                    project_root=project_root,
                    colors=colors,
                    font_name=font_caption,
                    left=6.45,
                    top=1.18,
                    width=6.3,
                    height=5.62,
                )
                if ok:
                    embedded_assets_count += 1
            else:
                # 纯要点卡片布局
                panel = slide.shapes.add_shape(
                    MSO_SHAPE.ROUNDED_RECTANGLE,
                    Inches(0.6),
                    Inches(1.22),
                    Inches(12.13),
                    Inches(5.55),
                )
                panel.fill.solid()
                panel.fill.fore_color.rgb = colors["card_bg"]
                panel.line.color.rgb = colors["border_gray"]
                panel.line.width = Pt(1.0)
                _add_bullets_block(
                    slide,
                    bullets=item.bullets,
                    colors=colors,
                    font_name=font_body,
                    left=0.95,
                    top=1.55,
                    width=11.4,
                    height=4.95,
                    font_size_pt=17,
                )

        # 强制写入备注区（包含 [论文名, 章节/页码] 角标与时间分配提示）
        notes_slide = slide.notes_slide
        notes_tf = notes_slide.notes_text_frame
        notes_tf.text = (
            f"[建议时长: {item.estimated_seconds}秒]\n"
            f"{item.speaker_notes}"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
    return {
        "ppt_local_path": str(output_path),
        "slide_count": total_slides,
        "embedded_assets_count": embedded_assets_count,
    }
