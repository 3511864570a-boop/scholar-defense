"""Docling 高精度学术论文解析与原图零失真切片适配器。

核心能力：
1. 按单篇/多篇 PDF 的联合 SHA-256 自动命中本地缓存，二次运行秒级返回。
2. 优先探测独立外部 Docling 服务（超时 >= 600s）；未启动时直接调用本机原生
   docling SDK 解析双栏布局、数学公式、三线表并导出 2x 原图/表格 PNG 切片。
3. 当 docling 不可用时平滑降级为 pypdf 轻量提取器，保证流程不中断。
4. 全链路严格遵循 orchestrator/schemas.py 冻结的 ParseResult 与 AssetRef 字段。
"""

from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path
from typing import Awaitable, Callable

import httpx
from PIL import Image
from pypdf import PdfReader

from orchestrator.cache import CacheManager, atomic_write_text, compute_combined_sha256, compute_file_sha256
from orchestrator.config import Settings
from orchestrator.schemas import AssetRef, ParsedPaperMeta, ParseResult, TextChunk

ProgressCallback = Callable[[str], Awaitable[None]]

HEADING_PATTERN = re.compile(r"^\s*(?:#{1,4}\s+|(?:\d+(?:\.\d+)*)\s+[A-Z\u4e00-\u9fff])")
CAPTION_PATTERN = re.compile(r"(?:Figure|Fig\.|Table|图|表)\s*\d+[:.\s][^\n]{5,200}", re.IGNORECASE)


def _rewrite_result_for_task(
    cached: ParseResult,
    task_id: str,
    cache_dir_name: str = "assets_cache",
) -> ParseResult:
    """将缓存命中的 ParseResult 路径映射更新到当前 task_id 目录。"""
    new_papers: list[ParsedPaperMeta] = []
    for p in cached.papers:
        md_name = Path(p.markdown_path).name
        new_papers.append(
            p.model_copy(update={"markdown_path": f"{cache_dir_name}/{task_id}/{md_name}"})
        )

    new_assets: list[AssetRef] = []
    for a in cached.assets:
        fname = Path(a.local_path).name
        new_assets.append(
            a.model_copy(
                update={
                    "local_path": f"{cache_dir_name}/{task_id}/{fname}",
                    "preview_url": f"/assets/{task_id}/{fname}",
                }
            )
        )

    return cached.model_copy(
        update={
            "task_id": task_id,
            "papers": new_papers,
            "assets": new_assets,
        }
    )


def _parse_single_pdf_with_docling_sdk(
    paper_idx: int,
    paper_name: str,
    pdf_path: Path,
    task_id: str,
    task_dir: Path,
    project_root: Path,
    id_prefix: str = "p",
) -> tuple[ParsedPaperMeta, list[TextChunk], list[AssetRef]]:
    """使用原生 docling SDK 解析双栏 PDF、导出 Markdown、分节原文块与原图/表格切片。"""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    pipeline_options = PdfPipelineOptions(
        do_ocr=False,
        do_table_structure=True,
        generate_page_images=True,
        generate_picture_images=True,
        generate_table_images=True,
        images_scale=2.0,
    )
    converter = DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pipeline_options)
        }
    )

    conv_res = converter.convert(str(pdf_path))
    doc = conv_res.document

    paper_id = f"{id_prefix}{paper_idx}"
    sha256 = compute_file_sha256(pdf_path)

    # 读取真实页数
    reader = PdfReader(str(pdf_path))
    page_count = max(len(reader.pages), 1)

    # 导出结构化 Markdown
    markdown_text = doc.export_to_markdown()
    md_filename = f"{paper_id}.md"
    md_abs_path = task_dir / md_filename
    atomic_write_text(md_abs_path, markdown_text)
    md_rel_path = md_abs_path.relative_to(project_root).as_posix()

    # 提取标题、分节原文 TextChunk（维护 current_section 供角标溯源）
    title = Path(paper_name).stem
    chunks: list[TextChunk] = []
    current_section = "Abstract & Introduction"
    buffer_texts: list[str] = []
    buffer_page = 1
    chunk_seq = 0

    def flush_chunk() -> None:
        nonlocal chunk_seq, buffer_texts
        merged = "\n".join(t for t in buffer_texts if t.strip()).strip()
        if not merged:
            buffer_texts = []
            return
        chunk_seq += 1
        chunks.append(
            TextChunk(
                chunk_id=f"{paper_id}_c_{chunk_seq:03d}",
                paper_name=paper_name,
                section=current_section,
                page_number=max(buffer_page, 1),
                content=merged,
            )
        )
        buffer_texts = []

    item_section_by_page: dict[int, str] = {}

    for item, _level in doc.iterate_items():
        label_raw = getattr(item, "label", "")
        label_str = str(label_raw.value if hasattr(label_raw, "value") else label_raw).lower()
        text_val = getattr(item, "text", None)
        prov = getattr(item, "prov", None) or []
        page_no = int(getattr(prov[0], "page_no", 1)) if prov else 1

        if text_val and isinstance(text_val, str) and text_val.strip():
            cleaned = text_val.strip()
            if label_str == "title" and title == Path(paper_name).stem:
                title = cleaned[:200]
            if label_str in {"section_header", "title"}:
                flush_chunk()
                current_section = cleaned[:120]
                item_section_by_page[page_no] = current_section
                buffer_page = page_no
                buffer_texts.append(f"## {cleaned}")
            else:
                if not buffer_texts:
                    buffer_page = page_no
                item_section_by_page.setdefault(page_no, current_section)
                buffer_texts.append(cleaned)
                if sum(len(x) for x in buffer_texts) >= 750:
                    flush_chunk()

    flush_chunk()

    # 若 iterate_items 未产生足够文本块，回退按 Markdown 分段兜底
    if not chunks:
        paragraphs = [p.strip() for p in markdown_text.split("\n\n") if p.strip()]
        for idx, para in enumerate(paragraphs[:40], start=1):
            chunks.append(
                TextChunk(
                    chunk_id=f"{paper_id}_c_{idx:03d}",
                    paper_name=paper_name,
                    section="Main Content",
                    page_number=min(idx, page_count),
                    content=para[:1200],
                )
            )

    # 提取原图切片 (pictures) 与关键表格切片 (tables)
    assets: list[AssetRef] = []
    fig_seq = 0
    for pic in getattr(doc, "pictures", []) or []:
        pil_img: Image.Image | None = None
        try:
            pil_img = pic.get_image(doc)
        except Exception:
            pil_img = None
        if pil_img is None:
            img_ref = getattr(pic, "image", None)
            pil_img = getattr(img_ref, "pil_image", None) if img_ref else None
        if pil_img is None:
            continue
        # 过滤极小装饰性图标（如 20x20 符号）
        if pil_img.width < 80 or pil_img.height < 60:
            continue

        fig_seq += 1
        asset_id = f"{paper_id}_fig_{fig_seq:02d}"
        filename = f"{asset_id}.png"
        out_path = task_dir / filename
        pil_img.save(out_path, format="PNG")

        prov = getattr(pic, "prov", None) or []
        page_no = int(getattr(prov[0], "page_no", 1)) if prov else 1
        caption_str = ""
        try:
            caption_str = (pic.caption_text(doc) or "").strip()
        except Exception:
            caption_str = ""
        if not caption_str:
            caption_str = f"Figure {fig_seq} extracted from {paper_name} (Page {page_no})"

        assets.append(
            AssetRef(
                asset_id=asset_id,
                asset_type="figure",
                local_path=out_path.relative_to(project_root).as_posix(),
                preview_url=f"/assets/{task_id}/{filename}",
                caption=caption_str[:300],
                paper_name=paper_name,
                page_number=max(page_no, 1),
                section=item_section_by_page.get(page_no, "Figures & Results"),
            )
        )

    tbl_seq = 0
    for tbl in getattr(doc, "tables", []) or []:
        pil_img = None
        try:
            pil_img = tbl.get_image(doc)
        except Exception:
            pil_img = None
        if pil_img is None:
            img_ref = getattr(tbl, "image", None)
            pil_img = getattr(img_ref, "pil_image", None) if img_ref else None
        if pil_img is None:
            continue
        if pil_img.width < 80 or pil_img.height < 40:
            continue

        tbl_seq += 1
        asset_id = f"{paper_id}_tbl_{tbl_seq:02d}"
        filename = f"{asset_id}.png"
        out_path = task_dir / filename
        pil_img.save(out_path, format="PNG")

        prov = getattr(tbl, "prov", None) or []
        page_no = int(getattr(prov[0], "page_no", 1)) if prov else 1
        caption_str = ""
        try:
            caption_str = (tbl.caption_text(doc) or "").strip()
        except Exception:
            caption_str = ""
        if not caption_str:
            caption_str = f"Table {tbl_seq} extracted from {paper_name} (Page {page_no})"

        assets.append(
            AssetRef(
                asset_id=asset_id,
                asset_type="table",
                local_path=out_path.relative_to(project_root).as_posix(),
                preview_url=f"/assets/{task_id}/{filename}",
                caption=caption_str[:300],
                paper_name=paper_name,
                page_number=max(page_no, 1),
                section=item_section_by_page.get(page_no, "Experiments & Tables"),
            )
        )

    paper_meta = ParsedPaperMeta(
        paper_id=paper_id,
        paper_name=paper_name,
        sha256=sha256,
        page_count=page_count,
        title=title,
        authors=[],
        markdown_path=md_rel_path,
    )
    return paper_meta, chunks, assets


def _parse_single_pdf_with_pypdf_fallback(
    paper_idx: int,
    paper_name: str,
    pdf_path: Path,
    task_id: str,
    task_dir: Path,
    project_root: Path,
    id_prefix: str = "p",
) -> tuple[ParsedPaperMeta, list[TextChunk], list[AssetRef]]:
    """当 Docling 外部服务与本地 SDK 均不可用时的应急轻量提取器。"""
    reader = PdfReader(str(pdf_path))
    paper_id = f"{id_prefix}{paper_idx}"
    sha256 = compute_file_sha256(pdf_path)
    page_count = max(len(reader.pages), 1)

    md_lines: list[str] = []
    chunks: list[TextChunk] = []
    assets: list[AssetRef] = []
    title = Path(paper_name).stem
    current_section = "Introduction"
    chunk_seq = 0
    fig_seq = 0

    for page_idx, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if page_idx == 1 and text:
            first_line = text.splitlines()[0].strip()
            if 6 <= len(first_line) <= 180:
                title = first_line

        captions_on_page = CAPTION_PATTERN.findall(text)
        md_lines.append(f"\n<!-- Page {page_idx} -->\n{text}")

        for line in text.splitlines():
            if HEADING_PATTERN.match(line.strip()) and len(line.strip()) <= 90:
                current_section = line.strip().lstrip("# ").strip()
                break

        if text:
            # 每页切分为最多 2 块，便于精准溯源定位
            step = 1100
            for start in range(0, len(text), step):
                part = text[start : start + step].strip()
                if not part:
                    continue
                chunk_seq += 1
                chunks.append(
                    TextChunk(
                        chunk_id=f"{paper_id}_c_{chunk_seq:03d}",
                        paper_name=paper_name,
                        section=current_section,
                        page_number=page_idx,
                        content=part,
                    )
                )

        # 提取 PDF 页面内嵌原始图像对象
        for img_idx, image_file in enumerate(getattr(page, "images", []) or []):
            try:
                pil_img = Image.open(io.BytesIO(image_file.data))
                if pil_img.width < 80 or pil_img.height < 60:
                    continue
                fig_seq += 1
                asset_id = f"{paper_id}_fig_{fig_seq:02d}"
                filename = f"{asset_id}.png"
                out_path = task_dir / filename
                pil_img.save(out_path, format="PNG")
                caption = (
                    captions_on_page[img_idx]
                    if img_idx < len(captions_on_page)
                    else f"Figure {fig_seq} from {paper_name} (Page {page_idx})"
                )
                assets.append(
                    AssetRef(
                        asset_id=asset_id,
                        asset_type="figure",
                        local_path=out_path.relative_to(project_root).as_posix(),
                        preview_url=f"/assets/{task_id}/{filename}",
                        caption=caption[:300],
                        paper_name=paper_name,
                        page_number=page_idx,
                        section=current_section,
                    )
                )
            except Exception:
                continue

    if not chunks:
        chunks.append(
            TextChunk(
                chunk_id=f"{paper_id}_c_001",
                paper_name=paper_name,
                section="Document",
                page_number=1,
                content=f"Extracted document {paper_name}",
            )
        )

    md_abs_path = task_dir / f"{paper_id}.md"
    atomic_write_text(md_abs_path, "\n".join(md_lines))
    paper_meta = ParsedPaperMeta(
        paper_id=paper_id,
        paper_name=paper_name,
        sha256=sha256,
        page_count=page_count,
        title=title,
        authors=[],
        markdown_path=md_abs_path.relative_to(project_root).as_posix(),
    )
    return paper_meta, chunks, assets


class DoclingAdapter:
    """统一学术论文解析适配器（SHA-256 缓存 -> 外部 Docling -> 本地 SDK -> pypdf 兜底）。"""

    def __init__(self, settings: Settings, cache_manager: CacheManager) -> None:
        self.settings = settings
        self.cache = cache_manager

    async def _try_remote_docling(
        self,
        task_id: str,
        pdf_entries: list[tuple[str, Path]],
    ) -> ParseResult | None:
        """若独立外部 Docling 服务在线则通过 HTTP 调度（超时 >= 600s）。"""
        base = self.settings.docling_service_url.rstrip("/")
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(1.5, connect=0.8),
                trust_env=False,
            ) as probe:
                r = await probe.get(f"{base}/health")
                if r.status_code != 200:
                    return None
        except Exception:
            return None

        # 外部服务可达时按长耗时超时 >= 600s 发起解析请求
        try:
            files = [
                ("files", (name, path.read_bytes(), "application/pdf"))
                for name, path in pdf_entries
            ]
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(
                    float(self.settings.long_call_timeout_seconds), connect=10.0
                ),
                trust_env=False,
            ) as client:
                resp = await client.post(
                    f"{base}/parse",
                    data={"task_id": task_id},
                    files=files,
                )
                if resp.status_code == 200:
                    return ParseResult.model_validate(resp.json())
        except Exception:
            return None
        return None

    async def parse_papers(
        self,
        task_id: str,
        pdf_entries: list[tuple[str, Path]],
        use_cache: bool = True,
        on_progress: ProgressCallback | None = None,
    ) -> ParseResult:
        """解析 1 篇或多篇学术论文 PDF 并输出锁死契约的 ParseResult。"""
        if not pdf_entries:
            raise ValueError("至少需要提供 1 篇 PDF 论文")

        pdf_paths = [path for _, path in pdf_entries]
        combined_sha = compute_combined_sha256(pdf_paths)
        task_dir = self.settings.cache_root_path / task_id
        task_dir.mkdir(parents=True, exist_ok=True)

        # 1. 优先命中同 SHA-256 本地缓存（秒级返回）
        if use_cache:
            cached = self.cache.load_model(combined_sha, "parse_result", ParseResult)
            if cached is not None:
                self.cache.restore_assets_from_cache(combined_sha, task_dir)
                rewritten = _rewrite_result_for_task(
                    cached, task_id=task_id, cache_dir_name=self.settings.cache_root_path.name
                )
                if on_progress:
                    await on_progress(
                        f"命中本地 SHA-256 缓存 ({combined_sha[:12]}...)，已瞬时恢复 {len(rewritten.assets)} 张原图切片"
                    )
                return rewritten

        # 2. 尝试外部独立 Docling 服务
        remote_result = await self._try_remote_docling(task_id, pdf_entries)
        if remote_result is not None:
            self.cache.save_model(combined_sha, "parse_result", remote_result)
            self.cache.copy_assets_to_cache(combined_sha, task_dir)
            return remote_result

        # 3. 使用本机原生 docling SDK（放到后台线程，配合心跳回调防断连）
        # 多论文模式统一采用 doc1_ / doc2_ 前缀，彻底避免跨文献图表编号冲突
        id_prefix = "doc" if len(pdf_entries) >= 2 else "p"
        papers: list[ParsedPaperMeta] = []
        chunks: list[TextChunk] = []
        assets: list[AssetRef] = []
        degraded = False
        degraded_reason: str | None = None

        for idx, (paper_name, pdf_path) in enumerate(pdf_entries, start=1):
            if on_progress:
                await on_progress(
                    f"正在使用 Docling 高精度解析第 {idx}/{len(pdf_entries)} 篇论文 ({id_prefix}{idx}): {paper_name}..."
                )
            try:
                meta, p_chunks, p_assets = await asyncio.wait_for(
                    asyncio.to_thread(
                        _parse_single_pdf_with_docling_sdk,
                        idx,
                        paper_name,
                        pdf_path,
                        task_id,
                        task_dir,
                        self.settings.project_root,
                        id_prefix,
                    ),
                    timeout=float(self.settings.long_call_timeout_seconds),
                )
            except Exception as exc:
                degraded = True
                degraded_reason = f"Docling SDK 解析异常，已自动切换 pypdf 轻量提取兜底: {type(exc).__name__}: {exc}"
                if on_progress:
                    await on_progress(degraded_reason)
                meta, p_chunks, p_assets = await asyncio.to_thread(
                    _parse_single_pdf_with_pypdf_fallback,
                    idx,
                    paper_name,
                    pdf_path,
                    task_id,
                    task_dir,
                    self.settings.project_root,
                    id_prefix,
                )

            papers.append(meta)
            chunks.extend(p_chunks)
            assets.extend(p_assets)

        result = ParseResult(
            task_id=task_id,
            combined_sha256=combined_sha,
            papers=papers,
            chunks=chunks,
            assets=assets,
            degraded=degraded,
            degraded_reason=degraded_reason,
        )

        # 仅将高质量非降级结果落盘至永久 SHA-256 缓存，避免降级结果污染正式缓存
        if not degraded:
            self.cache.save_model(combined_sha, "parse_result", result)
            self.cache.copy_assets_to_cache(combined_sha, task_dir)
        if on_progress:
            await on_progress(
                f"解析完成（degraded={degraded}）：共提取 {len(chunks)} 段原文溯源块、{len(assets)} 张原图/表格切片"
            )
        return result
