"""PV-04 到访事件合并状态机。

严格实现交接文档第 6 节规则：
1. 按 (zone, species) 独立追踪一次到访（猫、狗同框分别记录）。
2. 同类多宠同框按一次到访计，并记录 max_count（区内最大同时可见数量）。
3. 持续在区内 >= confirm_seconds（默认 3 秒）确认到访；不足 3 秒（如 2 秒路过）不记录。
4. 确认后短暂遮挡/漏检不拆分，连续离开 >= leave_seconds（默认 10 秒）才结算为 completed。
5. started_at 取首次有效命中时间，ended_at 取末次有效命中时间，duration_s = ended_at - started_at。
6. 视频断流/超时无画面时，绝不将无画面当作宠物离开，而是将进行中事件标记为 interrupted。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Iterable

from petvision.config import EventsConfig


@dataclass
class VisitEvent:
    """最小到访记录结构，与 SQLite / JSONL 字段一一对应。"""

    event_id: str
    source_kind: str
    zone: str
    species: str
    started_at: str
    ended_at: str
    duration_s: float
    max_count: int
    clip_path: str = ""
    status: str = "completed"  # completed | interrupted
    review_label: str = ""  # "" | 路过 | 停留 | 进食 | 看不清

    def to_dict(self) -> dict[str, object]:
        return {
            "event_id": self.event_id,
            "source_kind": self.source_kind,
            "zone": self.zone,
            "species": self.species,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_s": round(float(self.duration_s), 3),
            "max_count": int(self.max_count),
            "clip_path": self.clip_path,
            "status": self.status,
            "review_label": self.review_label,
        }


@dataclass
class ConfirmedNotice:
    """事件刚达到确认阈值（>= 3 秒）时发出的通知，用于触发 10 秒无声短片截取。"""

    event_id: str
    zone: str
    species: str
    first_seen_s: float
    confirmed_at_s: float
    started_at: str


@dataclass
class _TrackState:
    event_id: str
    zone: str
    species: str
    first_seen_s: float
    first_seen_label: str
    last_seen_s: float
    last_seen_label: str
    max_count: int
    confirmed: bool = False
    clip_path: str = ""


@dataclass
class StepOutcome:
    """单步更新后的输出：新确认通知列表 + 新结算事件列表。"""

    newly_confirmed: list[ConfirmedNotice] = field(default_factory=list)
    closed_events: list[VisitEvent] = field(default_factory=list)


class EventTracker:
    """按 (zone, species) 维护到访生命周期的状态机。"""

    def __init__(
        self,
        config: EventsConfig,
        source_kind: str,
        pre_confirm_gap_s: float = 1.0,
    ) -> None:
        self.config = config
        self.source_kind = source_kind
        # 确认前允许的极短暂单帧抖动间隔；超过该间隔视为前一次短暂路过已结束
        self.pre_confirm_gap_s = pre_confirm_gap_s
        self._tracks: dict[tuple[str, str], _TrackState] = {}
        self._closed_events: list[VisitEvent] = []

    @property
    def active_confirmed_count(self) -> int:
        return sum(1 for t in self._tracks.values() if t.confirmed)

    @property
    def closed_events(self) -> list[VisitEvent]:
        return list(self._closed_events)

    def active_tracks(self):
        return tuple(self._tracks.values())

    def checkpoints(self):
        return [self._make_event(t, "interrupted") for t in self._tracks.values() if t.confirmed]

    def discard_closed(self):
        self._closed_events.clear()

    def attach_clip_path(self, event_id: str, clip_rel_path: str) -> None:
        """为进行中或已结算的事件绑定相对片段路径。"""
        for track in self._tracks.values():
            if track.event_id == event_id:
                track.clip_path = clip_rel_path
                return
        for ev in self._closed_events:
            if ev.event_id == event_id:
                ev.clip_path = clip_rel_path
                return

    def _make_event(self, track: _TrackState, status: str) -> VisitEvent:
        duration_s = max(0.0, round(track.last_seen_s - track.first_seen_s, 3))
        return VisitEvent(
            event_id=track.event_id,
            source_kind=self.source_kind,
            zone=track.zone,
            species=track.species,
            started_at=track.first_seen_label,
            ended_at=track.last_seen_label,
            duration_s=duration_s,
            max_count=track.max_count,
            clip_path=track.clip_path,
            status=status,
            review_label="",
        )

    def update(
        self,
        timestamp_s: float,
        time_label: str,
        zone_species_counts: dict[tuple[str, str], int],
    ) -> StepOutcome:
        """输入当前抽样帧内各 (zone, species) 的可见数量，推进状态机。"""
        outcome = StepOutcome()
        eps = 1e-6

        # 1. 更新当前帧命中的 (zone, species)
        for key, count in zone_species_counts.items():
            if count <= 0:
                continue
            zone_name, species = key
            track = self._tracks.get(key)
            if track is None:
                track = _TrackState(
                    event_id=f"ev_{uuid.uuid4().hex[:12]}",
                    zone=zone_name,
                    species=species,
                    first_seen_s=timestamp_s,
                    first_seen_label=time_label,
                    last_seen_s=timestamp_s,
                    last_seen_label=time_label,
                    max_count=int(count),
                    confirmed=False,
                )
                self._tracks[key] = track
            else:
                # 若尚未确认且缺席已超过短暂抖动容忍窗口，则重新开始一次候选计数
                if not track.confirmed and (timestamp_s - track.last_seen_s) > self.pre_confirm_gap_s + eps:
                    track.first_seen_s = timestamp_s
                    track.first_seen_label = time_label
                    track.max_count = int(count)
                else:
                    track.max_count = max(track.max_count, int(count))
                track.last_seen_s = timestamp_s
                track.last_seen_label = time_label

            # 检查是否满足持续停留 >= confirm_seconds
            if not track.confirmed and (track.last_seen_s - track.first_seen_s) + eps >= self.config.confirm_seconds:
                track.confirmed = True
                outcome.newly_confirmed.append(
                    ConfirmedNotice(
                        event_id=track.event_id,
                        zone=track.zone,
                        species=track.species,
                        first_seen_s=track.first_seen_s,
                        confirmed_at_s=timestamp_s,
                        started_at=track.first_seen_label,
                    )
                )

        # 2. 检查未在当前帧出现的轨道是否超时离开或放弃候选
        keys_to_remove: list[tuple[str, str]] = []
        for key, track in self._tracks.items():
            if zone_species_counts.get(key, 0) > 0:
                continue
            absent_s = timestamp_s - track.last_seen_s
            if track.confirmed:
                if absent_s + eps >= self.config.leave_seconds:
                    ev = self._make_event(track, status="completed")
                    self._closed_events.append(ev)
                    outcome.closed_events.append(ev)
                    keys_to_remove.append(key)
            else:
                if absent_s > self.pre_confirm_gap_s + eps:
                    # 停留不足 confirm_seconds（如 2 秒路过），直接丢弃
                    keys_to_remove.append(key)

        for key in keys_to_remove:
            del self._tracks[key]

        return outcome

    def handle_stream_interrupted(self) -> list[VisitEvent]:
        """视频断流或超时无画面时调用：绝不视为宠物离开，全部进行中已确认事件标为 interrupted。"""
        interrupted_events: list[VisitEvent] = []
        for track in list(self._tracks.values()):
            if track.confirmed:
                ev = self._make_event(track, status="interrupted")
                self._closed_events.append(ev)
                interrupted_events.append(ev)
        self._tracks.clear()
        return interrupted_events

    def finalize_eof(self) -> list[VisitEvent]:
        """离线视频文件正常播放结束时调用：将进行中的已确认事件正常结算为 completed。"""
        finalized: list[VisitEvent] = []
        for track in list(self._tracks.values()):
            if track.confirmed:
                ev = self._make_event(track, status="completed")
                self._closed_events.append(ev)
                finalized.append(ev)
        self._tracks.clear()
        return finalized


def aggregate_zone_detections(
    zone_name: str,
    detections_in_zone: Iterable[str],
) -> dict[tuple[str, str], int]:
    """将区域内命中的物种列表聚合为 {(zone, species): count}。"""
    counts: dict[tuple[str, str], int] = {}
    for species in detections_in_zone:
        key = (zone_name, species)
        counts[key] = counts.get(key, 0) + 1
    return counts
