"""Open Notebook 知识对齐与跨文献 Baseline 检索适配器。

遵循松耦合红线：
- 严禁修改 Open Notebook 上游源码，仅通过 HTTP API (:5055) 对接。
- 当 :5055 未启动或不可达时，平滑降级为本地多文档结构化索引与关键词对齐器，
  保证学术拆解与跨文献对比链路不中断。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx

from orchestrator.config import Settings
from orchestrator.schemas import ParseResult, TextChunk

METRIC_HINT_RE = re.compile(
    r"(?:accuracy|error|f1|bleu|rouge|auc|top-1|top-5|params|flops|cifar|imagenet|svhn|sota|baseline|ablation|\d+(?:\.\d+)?%)",
    re.IGNORECASE,
)


@dataclass
class AlignmentContext:
    """Open Notebook 或本地索引器返回的对齐上下文。"""

    open_notebook_synced: bool
    notebook_id: str | None
    summary_context: str
    highlighted_chunks: list[TextChunk]
    metric_chunks: list[TextChunk]
    limitation_chunks: list[TextChunk]
    degraded_reason: str | None = None


class OpenNotebookAdapter:
    """对接外部 Open Notebook (:5055) API，提供离线本地索引平滑降级。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    async def _probe_api(self) -> bool:
        base = self.settings.open_notebook_api_url.rstrip("/")
        for suffix in ("/health", "/api/notebooks", "/"):
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(1.5, connect=0.8),
                    trust_env=False,
                ) as client:
                    resp = await client.get(f"{base}{suffix}")
                    if resp.status_code < 500:
                        return True
            except Exception:
                continue
        return False

    async def sync_and_retrieve(self, parse_result: ParseResult) -> AlignmentContext:
        """将解析后的结构化论文写入 Open Notebook 并提取对齐上下文。"""
        base = self.settings.open_notebook_api_url.rstrip("/")
        notebook_id: str | None = None
        synced = False
        degraded_reason: str | None = None

        if await self._probe_api():
            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(30.0, connect=3.0),
                    trust_env=False,
                ) as client:
                    nb_resp = await client.post(
                        f"{base}/api/notebooks",
                        json={
                            "name": f"ScholarDefense-{parse_result.task_id}",
                            "description": ", ".join(p.title for p in parse_result.papers),
                        },
                    )
                    if nb_resp.status_code in {200, 201}:
                        data = nb_resp.json()
                        notebook_id = str(data.get("id") or data.get("notebook_id") or "")
                        for paper in parse_result.papers:
                            paper_text = "\n\n".join(
                                c.content
                                for c in parse_result.chunks
                                if c.paper_name == paper.paper_name
                            )
                            await client.post(
                                f"{base}/api/sources",
                                json={
                                    "notebook_id": notebook_id,
                                    "title": paper.title,
                                    "content": paper_text[:60000],
                                },
                            )
                        synced = True
            except Exception as exc:
                degraded_reason = (
                    f"Open Notebook ({base}) 写入失败，已平滑切换本地学术分段对齐器: {type(exc).__name__}"
                )
        else:
            degraded_reason = (
                f"Open Notebook ({base}) 未启动，已自动切换本地多文档知识对齐兜底引擎"
            )

        # 无论是否同步至远端，均基于真实 ParseResult.chunks 构建结构化定位索引
        metric_chunks: list[TextChunk] = []
        limitation_chunks: list[TextChunk] = []
        highlighted_chunks: list[TextChunk] = []

        for chunk in parse_result.chunks:
            lower_sec = chunk.section.lower()
            lower_txt = chunk.content.lower()

            if METRIC_HINT_RE.search(chunk.content) or any(
                k in lower_sec for k in ("experiment", "result", "evaluation", "table", "实验", "结果")
            ):
                metric_chunks.append(chunk)

            if any(
                k in lower_txt or k in lower_sec
                for k in (
                    "limitation",
                    "discussion",
                    "conclusion",
                    "memory",
                    "ablation",
                    "future",
                    "weakness",
                    "overhead",
                    "局限",
                    "讨论",
                    "消融",
                )
            ):
                limitation_chunks.append(chunk)

            if len(highlighted_chunks) < 12:
                highlighted_chunks.append(chunk)

        if not metric_chunks:
            metric_chunks = parse_result.chunks[:4]
        if not limitation_chunks:
            limitation_chunks = parse_result.chunks[-4:]

        summary_context = "\n\n".join(
            f"[{c.chunk_id} | {c.paper_name} | {c.section} | p.{c.page_number}]\n{c.content[:700]}"
            for c in (highlighted_chunks[:8] + metric_chunks[:4] + limitation_chunks[:4])
        )

        return AlignmentContext(
            open_notebook_synced=synced,
            notebook_id=notebook_id,
            summary_context=summary_context,
            highlighted_chunks=highlighted_chunks,
            metric_chunks=metric_chunks,
            limitation_chunks=limitation_chunks,
            degraded_reason=degraded_reason,
        )
