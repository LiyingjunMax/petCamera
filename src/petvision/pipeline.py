"""PetVision 端到端流水线编排：采集 -> 机位偏移检测 -> 猫狗检测 -> 区域判断 -> 事件合并 -> 10 秒无声片段 -> 落盘。"""

from __future__ import annotations

import resource
import sys
from dataclasses import dataclass, field
from typing import Callable

from petvision.clips import ClipRecorder
from petvision.config import PetVisionConfig
from petvision.detector import BaseDetector, YoloxOnnxDetector
from petvision.events import EventTracker, VisitEvent, aggregate_zone_detections
from petvision.retention import RetentionManager
from petvision.storage import EventStore
from petvision.stream import CaptureLike, StreamStats, VideoStreamReader
from petvision.zone import CameraShiftDetector, ZoneChecker


def get_peak_rss_mb() -> float:
    """读取当前进程峰值常驻内存（RSS，单位 MiB）。"""
    ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # Linux 下 ru_maxrss 单位为 KiB，macOS 为 Bytes
    if sys.platform == "darwin":
        return round(ru / (1024.0 * 1024.0), 2)
    return round(ru / 1024.0, 2)


@dataclass
class PipelineResult:
    """流水线运行结果汇总。"""

    stream_stats: StreamStats
    events: list[VisitEvent]
    camera_shift_alerts: list[str] = field(default_factory=list)
    peak_rss_mb: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "stream_stats": self.stream_stats.to_dict(),
            "events_count": len(self.events),
            "events": [ev.to_dict() for ev in self.events],
            "camera_shift_alerts": list(self.camera_shift_alerts),
            "peak_rss_mb": self.peak_rss_mb,
        }


class PetVisionPipeline:
    """将 PV-03、PV-04、PV-05 串联运行的单进程低内存流水线。"""

    def __init__(
        self,
        config: PetVisionConfig,
        detector: BaseDetector | None = None,
        store: EventStore | None = None,
        clip_recorder: ClipRecorder | None = None,
        capture_factory: Callable[[str, str, str], CaptureLike] | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        max_runtime_s: float | None = None,
    ) -> None:
        self.config = config
        self.config.validate()

        self.detector = detector or self._build_detector()
        self.zone_checker = ZoneChecker(config.zone)
        self.shift_detector = CameraShiftDetector(config.zone.camera_shift)
        self.tracker = EventTracker(config.events, source_kind=config.source.kind)

        self.retention = RetentionManager(
            project_root=config.project_root,
            clips_rel_dir=config.clips.dir,
            config=config.retention,
        )
        self.clip_recorder = clip_recorder or ClipRecorder(
            project_root=config.project_root,
            config=config.clips,
            retention=self.retention,
        )
        self.store = store or EventStore(
            project_root=config.project_root,
            sqlite_rel_path=config.storage.sqlite_path,
            jsonl_rel_path=config.storage.jsonl_path,
        )
        self.reader = VideoStreamReader(
            config=config.source,
            capture_factory=capture_factory,
            clock=clock,
            sleep_fn=sleep_fn,
            max_runtime_s=max_runtime_s,
        )

    def _build_detector(self) -> BaseDetector:
        if self.config.detector.backend == "yolox_onnx":
            model_abs = self.config.resolve_path(self.config.detector.model_path)
            return YoloxOnnxDetector(self.config.detector, model_abs)
        raise ValueError(
            f"需要显式传入 detector 实例以使用 backend='{self.config.detector.backend}'"
        )

    def run(self) -> PipelineResult:
        """执行完整采集、检测、事件合并与存储流程。"""
        alerts: list[str] = []
        shift_alert_recorded = False

        for stream_event in self.reader.iter_events():
            if stream_event.kind == "interrupted":
                # 断流绝不视作宠物离开，进行中已确认事件标为 interrupted 并立即落盘
                interrupted = self.tracker.handle_stream_interrupted()
                for ev in interrupted:
                    self.store.save_event(ev)
                continue

            if stream_event.kind != "frame" or stream_event.packet is None:
                continue

            pkt = stream_event.packet
            shift_status = self.shift_detector.update(pkt.frame)
            if shift_status.paused:
                if not shift_alert_recorded:
                    alerts.append(shift_status.message)
                    shift_alert_recorded = True
                # 机位大幅偏移后暂停区域统计，将未结算事件标记为中断并落盘
                paused_events = self.tracker.handle_stream_interrupted()
                for ev in paused_events:
                    self.store.save_event(ev)
                continue

            detections = self.detector.detect(pkt.frame, timestamp_s=pkt.timestamp_s)
            in_zone_species = [
                det.species
                for det in detections
                if self.zone_checker.contains_bbox(det.norm_bbox)
            ]
            counts = aggregate_zone_detections(self.zone_checker.name, in_zone_species)

            outcome = self.tracker.update(
                timestamp_s=pkt.timestamp_s,
                time_label=pkt.time_label,
                zone_species_counts=counts,
            )

            # 事件刚达到 >= 3 秒确认阈值时，截取约 10 秒无声复核片段
            for notice in outcome.newly_confirmed:
                clip_rel = self.clip_recorder.capture_clip(
                    event_id=notice.event_id,
                    source_kind=self.config.source.kind,
                    source_uri=self.config.source.uri,
                    start_time_s=notice.first_seen_s,
                    rtsp_transport=self.config.source.rtsp_transport,
                )
                if clip_rel:
                    self.tracker.attach_clip_path(notice.event_id, clip_rel)

            for ev in outcome.closed_events:
                self.store.save_event(ev)

        # 离线视频正常结束，结算未离开的已确认事件
        if self.config.source.kind == "file":
            for ev in self.tracker.finalize_eof():
                self.store.save_event(ev)
        else:
            # 实时流在有限测试时长退出时，同样结算当前已确认事件
            for ev in self.tracker.finalize_eof():
                self.store.save_event(ev)

        return PipelineResult(
            stream_stats=self.reader.stats,
            events=self.tracker.closed_events,
            camera_shift_alerts=alerts,
            peak_rss_mb=get_peak_rss_mb(),
        )
