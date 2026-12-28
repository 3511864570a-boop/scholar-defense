"""基于 SHA-256 的本地缓存管理器与跨平台 UTF-8 读写工具。

用于缓存同一篇（或多篇组合）PDF 的各阶段 Pydantic 产物及切片原图，
确保二次运行秒级命中，并在比赛断网演示模式下提供零中断容灾支撑。
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


def compute_file_sha256(file_path: Path) -> str:
    """流式计算单个文件的 SHA-256 十六进制摘要。"""
    hasher = hashlib.sha256()
    with file_path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def compute_combined_sha256(file_paths: list[Path]) -> str:
    """计算单篇或多篇 PDF 的确定性联合 SHA-256 哈希。

    单篇时直接返回该文件 SHA-256；多篇时对各文件 SHA-256 排序后求联合 SHA-256。
    """
    if not file_paths:
        raise ValueError("file_paths 不能为空")
    digests = sorted(compute_file_sha256(path) for path in file_paths)
    if len(digests) == 1:
        return digests[0]
    joined = "|".join(digests).encode("utf-8")
    return hashlib.sha256(joined).hexdigest()


def atomic_write_text(target_path: Path, content: str) -> None:
    """以 UTF-8 编码原子写入文本文件，防止中断导致 JSON 损坏。"""
    target_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target_path.with_suffix(target_path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    tmp_path.replace(target_path)


class CacheManager:
    """按 combined_sha256 管理四阶段 JSON 缓存与原图切片复用。"""

    def __init__(self, cache_root: Path) -> None:
        self.cache_root = cache_root
        self.sha_root = self.cache_root / "sha256_cache"
        self.sha_root.mkdir(parents=True, exist_ok=True)

    def entry_dir(self, combined_sha256: str) -> Path:
        """获取指定哈希对应的缓存目录。"""
        return self.sha_root / combined_sha256

    def stage_file(self, combined_sha256: str, stage_name: str) -> Path:
        """获取某阶段 JSON 缓存路径。"""
        return self.entry_dir(combined_sha256) / f"{stage_name}.json"

    def save_model(self, combined_sha256: str, stage_name: str, model: BaseModel) -> Path:
        """将 Pydantic 模型序列化为 UTF-8 JSON 写入本地缓存。"""
        target = self.stage_file(combined_sha256, stage_name)
        payload = model.model_dump_json(indent=2)
        atomic_write_text(target, payload)
        return target

    def load_model(
        self, combined_sha256: str, stage_name: str, model_cls: type[T]
    ) -> T | None:
        """从本地缓存读取并按 Pydantic v2 Schema 反序列化校验。"""
        target = self.stage_file(combined_sha256, stage_name)
        if not target.exists():
            return None
        raw = target.read_text(encoding="utf-8")
        return model_cls.model_validate_json(raw)

    def save_raw_json(self, combined_sha256: str, name: str, data: dict) -> Path:
        """保存扩展元数据 JSON。"""
        target = self.entry_dir(combined_sha256) / f"{name}.json"
        atomic_write_text(target, json.dumps(data, ensure_ascii=False, indent=2))
        return target

    def copy_assets_to_cache(self, combined_sha256: str, source_assets_dir: Path) -> Path:
        """将任务目录下的切片原图复制到哈希缓存目录，支持后续跨任务复用。"""
        dest = self.entry_dir(combined_sha256) / "assets"
        dest.mkdir(parents=True, exist_ok=True)
        if source_assets_dir.exists():
            for file_path in source_assets_dir.iterdir():
                if file_path.is_file() and file_path.suffix.lower() in {
                    ".png",
                    ".jpg",
                    ".jpeg",
                    ".webp",
                    ".svg",
                    ".md",
                }:
                    shutil.copy2(file_path, dest / file_path.name)
        return dest

    def restore_assets_from_cache(self, combined_sha256: str, target_task_dir: Path) -> bool:
        """从哈希缓存目录恢复切片原图至当前任务目录。"""
        src = self.entry_dir(combined_sha256) / "assets"
        if not src.exists():
            return False
        target_task_dir.mkdir(parents=True, exist_ok=True)
        copied = False
        for file_path in src.iterdir():
            if file_path.is_file():
                shutil.copy2(file_path, target_task_dir / file_path.name)
                copied = True
        return copied
