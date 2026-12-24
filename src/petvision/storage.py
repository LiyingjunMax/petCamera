"""PV-05 到访记录本地存储层（SQLite + JSONL 双写，强制相对路径）。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import tempfile
from contextlib import closing
from pathlib import Path

from petvision.config import VALID_REVIEW_LABELS, ensure_relative_path
from petvision.events import VisitEvent


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY,
    source_kind TEXT NOT NULL,
    zone TEXT NOT NULL,
    species TEXT NOT NULL,
    started_at TEXT NOT NULL,
    ended_at TEXT NOT NULL,
    duration_s REAL NOT NULL,
    max_count INTEGER NOT NULL,
    clip_path TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    review_label TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_events_started_at ON events(started_at);
"""


class EventStore:
    """使用 SQLite 与 JSONL 持久化最小到访记录，严格校验相对路径与复核标签。"""

    def __init__(
        self,
        project_root: Path,
        sqlite_rel_path: str = "data/petvision.db",
        jsonl_rel_path: str = "data/events.jsonl",
    ) -> None:
        self.project_root = project_root.resolve()
        self.sqlite_rel_path = ensure_relative_path(sqlite_rel_path, self.project_root)
        self.jsonl_rel_path = ensure_relative_path(jsonl_rel_path, self.project_root)
        self.sqlite_abs_path = (self.project_root / self.sqlite_rel_path).resolve()
        self.jsonl_abs_path = (self.project_root / self.jsonl_rel_path).resolve()
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self.sqlite_abs_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.sqlite_abs_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(SCHEMA_SQL)

    def _sanitize_event(self, event: VisitEvent) -> VisitEvent:
        # 强制 clip_path 必须为相对路径（拒绝绝对路径或 .. 目录穿越）
        safe_clip = ensure_relative_path(event.clip_path) if event.clip_path else ""
        if event.review_label and event.review_label not in VALID_REVIEW_LABELS:
            raise ValueError(f"无效的复核标签 '{event.review_label}'，允许值: {VALID_REVIEW_LABELS}")
        return VisitEvent(
            event_id=event.event_id,
            source_kind=event.source_kind,
            zone=event.zone,
            species=event.species,
            started_at=event.started_at,
            ended_at=event.ended_at,
            duration_s=round(float(event.duration_s), 3),
            max_count=int(event.max_count),
            clip_path=safe_clip,
            status=event.status,
            review_label=event.review_label,
        )

    def _sync_jsonl(self) -> None:
        """将当前数据库记录原子同步写入 JSONL 文件（按 started_at 升序），保证双端一致。"""
        # Serialize export snapshots across the review and capture processes.
        # A crash between SQL commit and export is repaired at capture startup.
        dest = self.jsonl_abs_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=dest.parent,
                                             prefix=".events-", delete=False) as f:
                temp = Path(f.name)
                try:
                    for row in conn.execute("SELECT * FROM events ORDER BY started_at,rowid"):
                        f.write(json.dumps(self._row_to_event(row).to_dict(), ensure_ascii=False) + "\n")
                    f.close()
                    os.replace(temp, dest)
                finally:
                    temp.unlink(missing_ok=True)
            conn.commit()

    def save_event(self, event: VisitEvent) -> VisitEvent:
        """保存或更新单条到访记录，同步更新 SQLite 与 JSONL。"""
        clean = self._sanitize_event(event)
        with self._lock:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO events (
                        event_id, source_kind, zone, species,
                        started_at, ended_at, duration_s, max_count,
                        clip_path, status, review_label
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(event_id) DO UPDATE SET
                        source_kind=excluded.source_kind,
                        zone=excluded.zone,
                        species=excluded.species,
                        started_at=excluded.started_at,
                        ended_at=excluded.ended_at,
                        duration_s=excluded.duration_s,
                        max_count=excluded.max_count,
                        clip_path=CASE WHEN excluded.clip_path != '' THEN excluded.clip_path ELSE events.clip_path END,
                        status=excluded.status,
                        review_label=CASE WHEN events.review_label != '' THEN events.review_label ELSE excluded.review_label END
                    """,
                    (
                        clean.event_id,
                        clean.source_kind,
                        clean.zone,
                        clean.species,
                        clean.started_at,
                        clean.ended_at,
                        clean.duration_s,
                        clean.max_count,
                        clean.clip_path,
                        clean.status,
                        clean.review_label,
                    ),
                )
            self._sync_jsonl()
        return clean

    def update_clip_path(self, event_id: str, clip_path: str) -> bool:
        """异步切片完成后为已落盘事件回填相对片段路径，同步更新 SQLite 与 JSONL。"""
        safe_clip = ensure_relative_path(clip_path) if clip_path else ""
        if not safe_clip:
            return False
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE events SET clip_path = ? WHERE event_id = ?",
                    (safe_clip, event_id),
                )
                updated = cur.rowcount > 0
            if updated:
                self._sync_jsonl()
            return updated

    def _row_to_event(self, row: sqlite3.Row) -> VisitEvent:
        return VisitEvent(
            event_id=str(row["event_id"]),
            source_kind=str(row["source_kind"]),
            zone=str(row["zone"]),
            species=str(row["species"]),
            started_at=str(row["started_at"]),
            ended_at=str(row["ended_at"]),
            duration_s=float(row["duration_s"]),
            max_count=int(row["max_count"]),
            clip_path=str(row["clip_path"]),
            status=str(row["status"]),
            review_label=str(row["review_label"]),
        )

    def get_event(self, event_id: str) -> VisitEvent | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE event_id = ?", (event_id,)).fetchone()
        return self._row_to_event(row) if row else None

    def list_events(
        self,
        species: str | None = None,
        status: str | None = None,
        review_label: str | None = None,
        limit: int | None = None,
        ascending: bool = False,
    ) -> list[VisitEvent]:
        clauses: list[str] = []
        params: list[object] = []
        if species:
            clauses.append("species = ?")
            params.append(species)
        if status:
            clauses.append("status = ?")
            params.append(status)
        if review_label is not None:
            clauses.append("review_label = ?")
            params.append(review_label)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        order_sql = "ASC" if ascending else "DESC"
        limit_sql = f"LIMIT {int(limit)}" if limit is not None and limit > 0 else ""

        query = f"SELECT * FROM events {where_sql} ORDER BY started_at {order_sql}, rowid {order_sql} {limit_sql}"
        with self._connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_event(r) for r in rows]

    def update_review_label(self, event_id: str, label: str) -> VisitEvent:
        """为指定事件打人工复核标签（路过 / 停留 / 进食 / 看不清）。"""
        if label not in VALID_REVIEW_LABELS:
            raise ValueError(f"无效的复核标签 '{label}'，允许值: {', '.join(VALID_REVIEW_LABELS)}")
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "UPDATE events SET review_label = ? WHERE event_id = ?",
                    (label, event_id),
                )
                if cur.rowcount == 0:
                    raise KeyError(f"未找到事件: {event_id}")
            self._sync_jsonl()
            updated = self.get_event(event_id)
            assert updated is not None
            return updated
