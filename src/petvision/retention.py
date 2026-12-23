"""片段保留期限与容量上限清理管理器。

安全红线：
- 只管理清单文件（.petvision_manifest.json）中明确登记的、由 PetVision 自身生成的片段文件。
- 绝不遍历或删除 clips 目录之外的文件，也不误删任何未登记的外部文件。
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from petvision.config import RetentionConfig, ensure_relative_path


@dataclass
class CleanupSummary:
    """清理执行结果摘要。"""

    deleted_expired: list[str]
    deleted_over_quota: list[str]
    remaining_files: int
    remaining_bytes: int
    freed_bytes: int = 0


class RetentionManager:
    """仅管理清单内项目片段文件的保留与自动清理器。"""

    def __init__(self, project_root: Path, clips_rel_dir: str, config: RetentionConfig) -> None:
        self.project_root = project_root.resolve()
        self.clips_rel_dir = ensure_relative_path(clips_rel_dir, self.project_root)
        self.clips_abs_dir = (self.project_root / self.clips_rel_dir).resolve()
        self.config = config
        self.manifest_path = self.clips_abs_dir / config.manifest_name
        self.cumulative_deleted_files: int = 0
        self.cumulative_freed_bytes: int = 0
        self._lock = threading.RLock()

    def _load_manifest(self) -> list[dict[str, Any]]:
        if not self.manifest_path.exists():
            return []
        try:
            data = json.loads(self.manifest_path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except json.JSONDecodeError:
            return []
        return []

    def _save_manifest(self, entries: list[dict[str, Any]]) -> None:
        self.clips_abs_dir.mkdir(parents=True, exist_ok=True)
        tmp_path = self.manifest_path.with_name(f"{self.manifest_path.name}.tmp")
        tmp_path.write_text(
            json.dumps(entries, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.manifest_path)

    def _is_inside_clips_dir(self, rel_path: str) -> Path | None:
        try:
            safe_rel = ensure_relative_path(rel_path, self.project_root)
        except ValueError:
            return None
        abs_path = (self.project_root / safe_rel).resolve()
        try:
            abs_path.relative_to(self.clips_abs_dir)
        except ValueError:
            return None
        if abs_path == self.manifest_path:
            return None
        return abs_path

    def register_clip(self, rel_path: str, created_at_epoch: float | None = None) -> None:
        """登记一个由 PetVision 新生成的视频片段文件。"""
        safe_rel = ensure_relative_path(rel_path, self.project_root)
        abs_path = self._is_inside_clips_dir(safe_rel)
        if abs_path is None:
            raise ValueError(f"片段路径必须位于受管片段目录 {self.clips_rel_dir} 内: {rel_path}")

        with self._lock:
            entries = self._load_manifest()
            ts = float(created_at_epoch if created_at_epoch is not None else time.time())
            size_bytes = abs_path.stat().st_size if abs_path.exists() else 0

            # 去重更新
            entries = [e for e in entries if e.get("rel_path") != safe_rel]
            entries.append(
                {
                    "rel_path": safe_rel,
                    "created_at_epoch": ts,
                    "size_bytes": size_bytes,
                }
            )
            self._save_manifest(entries)

    def cleanup(self, now_epoch: float | None = None) -> CleanupSummary:
        """按保留天数与总容量上限清理过期/超容片段，绝不触碰未登记文件。"""
        now = float(now_epoch if now_epoch is not None else time.time())
        max_age_s = self.config.max_days * 86400.0
        max_bytes = int(self.config.max_total_mb * 1024 * 1024)

        with self._lock:
            entries = self._load_manifest()
            live_entries: list[dict[str, Any]] = []
            deleted_expired: list[str] = []
            deleted_over_quota: list[str] = []
            freed_bytes = 0

            # 按创建时间升序处理（最旧优先清理）
            entries.sort(key=lambda e: float(e.get("created_at_epoch", 0.0)))

            for entry in entries:
                rel_path = str(entry.get("rel_path", ""))
                abs_path = self._is_inside_clips_dir(rel_path)
                if abs_path is None or not abs_path.exists():
                    continue

                created_ts = float(entry.get("created_at_epoch", abs_path.stat().st_mtime))
                age_s = now - created_ts
                file_size = abs_path.stat().st_size
                if self.config.max_days > 0 and age_s > max_age_s:
                    abs_path.unlink(missing_ok=True)
                    deleted_expired.append(rel_path)
                    freed_bytes += file_size
                else:
                    entry["size_bytes"] = file_size
                    live_entries.append(entry)

            # 容量超限时继续删除最旧的受管片段
            total_bytes = sum(int(e["size_bytes"]) for e in live_entries)
            kept_entries: list[dict[str, Any]] = []
            for entry in live_entries:
                if total_bytes > max_bytes:
                    rel_path = str(entry["rel_path"])
                    abs_path = self._is_inside_clips_dir(rel_path)
                    size_to_free = int(entry["size_bytes"])
                    if abs_path is not None and abs_path.exists():
                        size_to_free = abs_path.stat().st_size
                        abs_path.unlink(missing_ok=True)
                    deleted_over_quota.append(rel_path)
                    freed_bytes += size_to_free
                    total_bytes -= int(entry["size_bytes"])
                else:
                    kept_entries.append(entry)

            self._save_manifest(kept_entries)
            self.cumulative_deleted_files += len(deleted_expired) + len(deleted_over_quota)
            self.cumulative_freed_bytes += freed_bytes
            return CleanupSummary(
                deleted_expired=deleted_expired,
                deleted_over_quota=deleted_over_quota,
                remaining_files=len(kept_entries),
                remaining_bytes=max(0, total_bytes),
                freed_bytes=freed_bytes,
            )
