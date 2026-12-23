"""PV-06 绿联 NAS 常驻运行监控与 24 小时试跑评估器 (`petvision resident-run`)。

功能目标（对齐交接文档第 4 节 PV-06）：
1. 驱动完整低内存单进程闭环：采集 -> 机位偏移检测 -> 猫狗检测 -> 食盆区域判定 -> 事件合并
   -> 10 秒无声片段截取 -> SQLite/JSONL 落盘 -> 过期/超容受管片段自动清理。
2. 周期性轻量采集系统与进程指标（零额外重依赖，仅读 /proc 与标准库）：
   - 当前进程 RSS 均值与峰值（MiB）
   - 进程 CPU 占用率估算（%）
   - 主机 loadavg（1m/5m/15m）与可用内存（MiB）
   - 项目 clips/ 目录文件数变化、磁盘空间净增量（MiB）及自动清理释放文件数/字节数
   - 最长无帧间隔、断流/重连次数、各物种事件统计
3. 到时或收到 SIGINT/SIGTERM 时优雅收尾，在 private/reports/ 下生成脱敏 JSON 与中文 Markdown 报告。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
import json
import os
from pathlib import Path
import platform
import re
import signal
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

from petvision.clips import ClipCaptureSession, ClipRecorder, FrameRingBuffer
from petvision.config import PetVisionConfig, ensure_relative_path
from petvision.detector import BaseDetector, YoloxOnnxDetector
from petvision.env_check import _read_cpu_model, _read_memory_info
from petvision.events import EventTracker, VisitEvent, aggregate_zone_detections
from petvision.pipeline import get_peak_rss_mb
from petvision.retention import RetentionManager
from petvision.soak import redact_source_uri
from petvision.storage import EventStore
from petvision.stream import CaptureLike, VideoStreamReader
from petvision.zone import CameraShiftDetector, ZoneChecker


def get_current_rss_mib() -> float:
    """读取当前进程实时常驻内存（VmRSS，单位 MiB），非 Linux 回退至峰值 RSS。"""
    status_path = Path("/proc/self/status")
    if status_path.exists():
        try:
            for line in status_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if line.startswith("VmRSS:"):
                    m = re.search(r"(\d+)\s+kB", line)
                    if m:
                        return round(int(m.group(1)) / 1024.0, 2)
        except OSError:
            pass
    return get_peak_rss_mb()


def get_host_loadavg() -> tuple[float, float, float]:
    """读取主机 1m / 5m / 15m 平均负载（Windows 等不支持平台返回全 0）。"""
    try:
        l1, l5, l15 = os.getloadavg()
        return (round(float(l1), 3), round(float(l5), 3), round(float(l15), 3))
    except (AttributeError, OSError):
        return (0.0, 0.0, 0.0)


def measure_clips_dir(clips_abs_dir: Path, manifest_name: str = ".petvision_manifest.json") -> tuple[int, int]:
    """统计受管片段目录中的文件数量与总占用字节数（不含清单文件）。"""
    if not clips_abs_dir.exists() or not clips_abs_dir.is_dir():
        return (0, 0)
    count = 0
    total_bytes = 0
    for p in clips_abs_dir.iterdir():
        if not p.is_file() or p.name == manifest_name:
            continue
        try:
            total_bytes += p.stat().st_size
            count += 1
        except OSError:
            continue
    return (count, total_bytes)


@dataclass
class TelemetrySample:
    """单次轻量资源与磁盘快照。"""

    timestamp: str
    elapsed_s: float
    rss_mib: float
    cpu_pct: float
    loadavg_1m: float
    loadavg_5m: float
    loadavg_15m: float
    host_mem_available_mib: float
    clips_file_count: int
    clips_total_bytes: int
    cleanup_deleted_files: int
    cleanup_freed_bytes: int
    total_frames_read: int
    sampled_frames: int
    events_closed: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp": self.timestamp,
            "elapsed_s": round(self.elapsed_s, 3),
            "rss_mib": round(self.rss_mib, 2),
            "cpu_pct": round(self.cpu_pct, 2),
            "loadavg_1m": round(self.loadavg_1m, 3),
            "loadavg_5m": round(self.loadavg_5m, 3),
            "loadavg_15m": round(self.loadavg_15m, 3),
            "host_mem_available_mib": round(self.host_mem_available_mib, 1),
            "clips_file_count": self.clips_file_count,
            "clips_total_bytes": self.clips_total_bytes,
            "cleanup_deleted_files": self.cleanup_deleted_files,
            "cleanup_freed_bytes": self.cleanup_freed_bytes,
            "total_frames_read": self.total_frames_read,
            "sampled_frames": self.sampled_frames,
            "events_closed": self.events_closed,
        }


@dataclass
class ResidentRunReport:
    """PV-06 常驻试跑脱敏评估报告。"""

    started_at: str
    ended_at: str
    exit_reason: str
    evidence_level: str
    source_kind: str
    source_redacted: str
    target_duration_s: float
    elapsed_s: float
    sample_interval_s: float
    host: dict[str, Any]
    rss_avg_mib: float
    rss_peak_mib: float
    cpu_avg_pct: float
    cpu_peak_pct: float
    loadavg_1m_avg: float
    loadavg_1m_max: float
    loadavg_last: list[float]
    host_mem_available_min_mib: float
    host_mem_available_avg_mib: float
    host_mem_available_last_mib: float
    clips_files_initial: int
    clips_files_final: int
    clips_files_delta: int
    clips_bytes_initial: int
    clips_bytes_final: int
    clips_disk_net_delta_bytes: int
    clips_disk_net_delta_mib: float
    cleanup_deleted_files: int
    cleanup_freed_bytes: int
    cleanup_freed_mib: float
    total_frames_read: int
    sampled_frames: int
    max_frame_gap_s: float
    disconnect_count: int
    reconnect_count: int
    auto_reconnect_verified: bool
    events_total: int
    events_completed: int
    events_interrupted: int
    events_by_species: dict[str, int] = field(default_factory=dict)
    camera_shift_alerts: list[str] = field(default_factory=list)
    samples: list[TelemetrySample] = field(default_factory=list)
    json_report_path: str = ""
    markdown_report_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "exit_reason": self.exit_reason,
            "evidence_level": self.evidence_level,
            "source_kind": self.source_kind,
            "source_redacted": self.source_redacted,
            "target_duration_s": round(self.target_duration_s, 3),
            "elapsed_s": round(self.elapsed_s, 3),
            "sample_interval_s": round(self.sample_interval_s, 3),
            "host": self.host,
            "process_and_host_load": {
                "rss_avg_mib": round(self.rss_avg_mib, 2),
                "rss_peak_mib": round(self.rss_peak_mib, 2),
                "cpu_avg_pct": round(self.cpu_avg_pct, 2),
                "cpu_peak_pct": round(self.cpu_peak_pct, 2),
                "loadavg_1m_avg": round(self.loadavg_1m_avg, 3),
                "loadavg_1m_max": round(self.loadavg_1m_max, 3),
                "loadavg_last": [round(x, 3) for x in self.loadavg_last],
                "host_mem_available_min_mib": round(self.host_mem_available_min_mib, 1),
                "host_mem_available_avg_mib": round(self.host_mem_available_avg_mib, 1),
                "host_mem_available_last_mib": round(self.host_mem_available_last_mib, 1),
            },
            "disk_and_retention": {
                "clips_files_initial": self.clips_files_initial,
                "clips_files_final": self.clips_files_final,
                "clips_files_delta": self.clips_files_delta,
                "clips_bytes_initial": self.clips_bytes_initial,
                "clips_bytes_final": self.clips_bytes_final,
                "clips_disk_net_delta_bytes": self.clips_disk_net_delta_bytes,
                "clips_disk_net_delta_mib": round(self.clips_disk_net_delta_mib, 3),
                "cleanup_deleted_files": self.cleanup_deleted_files,
                "cleanup_freed_bytes": self.cleanup_freed_bytes,
                "cleanup_freed_mib": round(self.cleanup_freed_mib, 3),
            },
            "stream": {
                "total_frames_read": self.total_frames_read,
                "sampled_frames": self.sampled_frames,
                "max_frame_gap_s": round(self.max_frame_gap_s, 3),
                "disconnect_count": self.disconnect_count,
                "reconnect_count": self.reconnect_count,
                "auto_reconnect_verified": self.auto_reconnect_verified,
            },
            "events": {
                "total": self.events_total,
                "completed": self.events_completed,
                "interrupted": self.events_interrupted,
                "by_species": dict(self.events_by_species),
            },
            "camera_shift_alerts": list(self.camera_shift_alerts),
            "sample_count": len(self.samples),
            "samples": [s.to_dict() for s in self.samples],
            "json_report_path": self.json_report_path,
            "markdown_report_path": self.markdown_report_path,
        }

    def format_summary_zh(self) -> str:
        species_text = ", ".join(f"{k}={v}" for k, v in sorted(self.events_by_species.items())) or "无"
        lines = [
            "=== PetVision PV-06 常驻运行负载与磁盘评估摘要（脱敏） ===",
            f"证据级别         : {self.evidence_level}",
            f"输入来源（脱敏） : {self.source_kind} / {self.source_redacted}",
            f"运行时长 / 退出  : {self.elapsed_s:.2f}s / 目标 {self.target_duration_s:.1f}s（{self.exit_reason}）",
            f"进程内存 RSS     : 均值 {self.rss_avg_mib:.2f} MiB | 峰值 {self.rss_peak_mib:.2f} MiB",
            f"进程 CPU 估算    : 均值 {self.cpu_avg_pct:.1f}% | 峰值 {self.cpu_peak_pct:.1f}%",
            f"主机负载与内存   : loadavg(1m) 均值 {self.loadavg_1m_avg:.2f} / 峰值 {self.loadavg_1m_max:.2f} | 可用内存最低 {self.host_mem_available_min_mib:.1f} MiB",
            f"clips/ 磁盘增量  : 文件 {self.clips_files_initial} -> {self.clips_files_final} (净变 {self.clips_files_delta:+d}) | 净增量 {self.clips_disk_net_delta_mib:+.3f} MiB",
            f"自动清理释放     : 删除 {self.cleanup_deleted_files} 个受管片段，释放 {self.cleanup_freed_mib:.3f} MiB",
            f"取流稳定性       : 读取 {self.total_frames_read} 帧 / 抽样 {self.sampled_frames} 帧 | 最长无帧间隔 {self.max_frame_gap_s:.3f}s | 断流 {self.disconnect_count} / 重连 {self.reconnect_count}",
            f"到访事件统计     : 共 {self.events_total} 条（completed={self.events_completed}, interrupted={self.events_interrupted}）| 物种: {species_text}",
        ]
        if self.json_report_path:
            lines.append(f"JSON 报告路径    : {self.json_report_path}")
        if self.markdown_report_path:
            lines.append(f"Markdown 报告    : {self.markdown_report_path}")
        return "\n".join(lines)

    def format_markdown_zh(self) -> str:
        """生成可归档与复查的 PV-06 中文 Markdown 评估报告（完全脱敏）。"""
        species_rows = "\n".join(
            f"| `{sp}` | {cnt} |" for sp, cnt in sorted(self.events_by_species.items())
        ) or "| （本次试跑无确认事件） | 0 |"

        alert_section = (
            "\n".join(f"- {a}" for a in self.camera_shift_alerts)
            if self.camera_shift_alerts
            else "- 无机位大幅偏移告警。"
        )
        reconnect_desc = (
            "已实测发生断流并自动恢复"
            if self.auto_reconnect_verified
            else ("发生断流但未完成自动恢复" if self.disconnect_count > 0 else "未发生断流，自动重连待实测")
        )
        return (
            "# PetVision PV-06 常驻运行负载与磁盘评估报告（脱敏）\n\n"
            f"- **证据级别**：{self.evidence_level}\n"
            f"- **起止时间**：`{self.started_at}` ~ `{self.ended_at}`\n"
            f"- **目标 / 实测时长**：`{self.target_duration_s:.1f}s` / `{self.elapsed_s:.2f}s`（退出原因：`{self.exit_reason}`）\n"
            f"- **输入来源（脱敏）**：`{self.source_kind}` / `{self.source_redacted}`\n"
            f"- **主机环境**：`{self.host.get('hostname', '')}` | `{self.host.get('system', '')} {self.host.get('release', '')}` ({self.host.get('architecture', '')}) | `{self.host.get('cpu_model', '')}` ({self.host.get('cpu_cores', 1)} 核) | 总内存 `{self.host.get('mem_total_mib', 0)} MiB`\n\n"
            "## 1. 进程与主机负载指标\n\n"
            "| 指标 | 数值 |\n"
            "|---|---|\n"
            f"| 进程 RSS 均值 / 峰值 | `{self.rss_avg_mib:.2f} MiB` / `{self.rss_peak_mib:.2f} MiB` |\n"
            f"| 进程 CPU 占用率均值 / 峰值 | `{self.cpu_avg_pct:.1f}%` / `{self.cpu_peak_pct:.1f}%` |\n"
            f"| 主机 loadavg(1m) 均值 / 峰值 | `{self.loadavg_1m_avg:.2f}` / `{self.loadavg_1m_max:.2f}`（末次 `{self.loadavg_last}`） |\n"
            f"| 主机可用内存最低 / 均值 / 末次 | `{self.host_mem_available_min_mib:.1f}` / `{self.host_mem_available_avg_mib:.1f}` / `{self.host_mem_available_last_mib:.1f} MiB` |\n"
            f"| 遥测采样次数 / 间隔 | `{len(self.samples)}` 次 / 每 `{self.sample_interval_s:.1f}s` |\n\n"
            "## 2. 磁盘增量与自动清理统计\n\n"
            "| 指标 | 数值 |\n"
            "|---|---|\n"
            f"| `clips/` 片段文件数变化 | `{self.clips_files_initial}` → `{self.clips_files_final}`（净变 `{self.clips_files_delta:+d}`） |\n"
            f"| `clips/` 磁盘占用净增量 | `{self.clips_disk_net_delta_mib:+.3f} MiB`（`{self.clips_disk_net_delta_bytes:+d} bytes`） |\n"
            f"| 自动清理释放文件数 / 空间 | `{self.cleanup_deleted_files}` 个 / `{self.cleanup_freed_mib:.3f} MiB`（`{self.cleanup_freed_bytes} bytes`） |\n\n"
            "## 3. 取流稳定性与事件统计\n\n"
            "| 指标 | 数值 |\n"
            "|---|---|\n"
            f"| 总读取帧 / 抽样帧 | `{self.total_frames_read}` / `{self.sampled_frames}` |\n"
            f"| 最长无帧间隔 (`max_frame_gap_s`) | `{self.max_frame_gap_s:.3f}s` |\n"
            f"| 断流 / 重连次数 | `{self.disconnect_count}` / `{self.reconnect_count}`（{reconnect_desc}） |\n"
            f"| 确认到访事件数 | 共 `{self.events_total}` 条（`completed={self.events_completed}`, `interrupted={self.events_interrupted}`） |\n\n"
            "### 各物种事件分布\n\n"
            "| 物种 | 确认事件数 |\n"
            "|---|---:|\n"
            f"{species_rows}\n\n"
            "## 4. 机位偏移告警\n\n"
            f"{alert_section}\n"
        )


def _classify_evidence_level(source_kind: str, elapsed_s: float) -> str:
    if source_kind == "file":
        return "离线视频闭环通过（非 24 小时真机常驻试跑）"
    if elapsed_s >= 86400.0:
        return "24 小时实时流常驻试跑完成（请核对是否为真机 petcam）"
    return "实时流短时试跑（24 小时真机常驻试跑待验证）"


class ResidentMonitor:
    """PV-06 常驻运行闭环监控器，驱动全链路流水线并周期性采集资源与磁盘增量。"""

    def __init__(
        self,
        config: PetVisionConfig,
        duration_s: float = 86400.0,
        sample_interval_s: float = 30.0,
        report_dir: str = "private/reports",
        detector: BaseDetector | None = None,
        store: EventStore | None = None,
        clip_recorder: ClipRecorder | None = None,
        capture_factory: Callable[[str, str, str], CaptureLike] | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        stop_event: threading.Event | None = None,
        save_reports: bool = True,
    ) -> None:
        if duration_s <= 0:
            raise ValueError("duration_s 必须大于 0")
        if sample_interval_s <= 0:
            raise ValueError("sample_interval_s 必须大于 0")

        self.config = config
        self.config.validate()
        self.duration_s = float(duration_s)
        self.sample_interval_s = float(sample_interval_s)
        self.report_dir = report_dir
        self._clock = clock or time.monotonic
        self._stop_event = stop_event or threading.Event()
        self._save_reports = save_reports
        self._tz = ZoneInfo(config.source.timezone)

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
        self.ring_buffer: FrameRingBuffer | None = None
        if (
            config.source.kind == "rtsp"
            and config.clips.enabled
            and config.clips.ring_buffer_enabled
            and hasattr(self.clip_recorder, "capture_clip_from_frames")
        ):
            self.ring_buffer = FrameRingBuffer(
                max_duration_s=config.clips.ring_buffer_seconds,
                target_fps=config.clips.ring_buffer_fps,
                max_width=config.clips.ring_buffer_max_width,
                jpeg_quality=config.clips.ring_buffer_jpeg_quality,
                max_bytes=int(config.clips.ring_buffer_max_mb * 1024 * 1024),
            )
        self.reader = VideoStreamReader(
            config=config.source,
            capture_factory=capture_factory,
            clock=self._clock,
            sleep_fn=sleep_fn,
            max_runtime_s=self.duration_s,
            frame_buffer_callback=self.ring_buffer.push if self.ring_buffer is not None else None,
            frame_buffer_fps=config.clips.ring_buffer_fps if self.ring_buffer is not None else None,
            frame_buffer_max_width=config.clips.ring_buffer_max_width if self.ring_buffer is not None else None,
        )

    def _build_detector(self) -> BaseDetector:
        if self.config.detector.backend == "yolox_onnx":
            model_abs = self.config.resolve_path(self.config.detector.model_path)
            return YoloxOnnxDetector(self.config.detector, model_abs)
        raise ValueError(
            f"需要显式传入 detector 实例以使用 backend='{self.config.detector.backend}'"
        )

    def _now_iso(self) -> str:
        return datetime.now(self._tz).isoformat(timespec="seconds")

    def run(self) -> ResidentRunReport:
        """运行常驻闭环监控，在到时或收到 SIGINT/SIGTERM 时优雅收尾并输出脱敏报告。"""
        clips_abs = self.config.resolve_path(self.config.clips.dir)
        manifest_name = self.config.retention.manifest_name
        init_files, init_bytes = measure_clips_dir(clips_abs, manifest_name=manifest_name)

        mem_init = _read_memory_info()
        host_info = {
            "hostname": platform.node(),
            "system": platform.system(),
            "release": platform.release(),
            "architecture": platform.machine(),
            "cpu_model": _read_cpu_model(),
            "cpu_cores": os.cpu_count() or 1,
            "mem_total_mib": mem_init["mem_total_mib"],
        }

        started_iso = self._now_iso()
        run_start_c = self._clock()
        last_sample_c = run_start_c
        last_proc_cpu = time.process_time()

        samples: list[TelemetrySample] = []
        alerts: list[str] = []
        shift_alert_recorded = False
        exit_reason = "duration_elapsed"
        saw_reconnect = False
        frames_after_reconnect = 0

        def _take_sample(run_cleanup: bool = False) -> None:
            nonlocal last_sample_c, last_proc_cpu
            if run_cleanup:
                self.retention.cleanup()
            now_c = self._clock()
            now_cpu = time.process_time()
            wall_dt = max(1e-6, now_c - last_sample_c)
            cpu_dt = max(0.0, now_cpu - last_proc_cpu)
            cpu_pct = (cpu_dt / wall_dt) * 100.0 if samples else 0.0
            last_sample_c = now_c
            last_proc_cpu = now_cpu

            mem_now = _read_memory_info()
            l1, l5, l15 = get_host_loadavg()
            c_files, c_bytes = measure_clips_dir(clips_abs, manifest_name=manifest_name)
            samples.append(
                TelemetrySample(
                    timestamp=self._now_iso(),
                    elapsed_s=max(0.0, now_c - run_start_c),
                    rss_mib=get_current_rss_mib(),
                    cpu_pct=round(cpu_pct, 2),
                    loadavg_1m=l1,
                    loadavg_5m=l5,
                    loadavg_15m=l15,
                    host_mem_available_mib=mem_now["mem_available_mib"],
                    clips_file_count=c_files,
                    clips_total_bytes=c_bytes,
                    cleanup_deleted_files=self.retention.cumulative_deleted_files,
                    cleanup_freed_bytes=self.retention.cumulative_freed_bytes,
                    total_frames_read=self.reader.stats.total_frames_read,
                    sampled_frames=self.reader.stats.sampled_frames,
                    events_closed=len(self.tracker.closed_events),
                )
            )

        # 仅主线程安装 SIGINT/SIGTERM 信号处理，退出时恢复原处理器
        prev_sigint = None
        prev_sigterm = None
        installed_signals = False
        if threading.current_thread() is threading.main_thread():
            def _on_signal(signum: int, _frame: Any) -> None:
                nonlocal exit_reason
                exit_reason = f"signal_{signal.Signals(signum).name}"
                self._stop_event.set()

            prev_sigint = signal.getsignal(signal.SIGINT)
            prev_sigterm = signal.getsignal(signal.SIGTERM)
            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGTERM, _on_signal)
            installed_signals = True

        # 记录初始基线快照
        _take_sample(run_cleanup=False)

        event_lock = threading.Lock()
        use_async_clips = self.config.source.kind == "rtsp" and self.config.clips.enabled
        clip_executor = (
            ThreadPoolExecutor(max_workers=2, thread_name_prefix="petvision-clip")
            if use_async_clips
            else None
        )

        def _capture_and_attach(event_id: str, first_seen_s: float) -> None:
            try:
                clip_rel = self.clip_recorder.capture_clip(
                    event_id=event_id,
                    source_kind=self.config.source.kind,
                    source_uri=self.config.source.uri,
                    start_time_s=first_seen_s,
                    rtsp_transport=self.config.source.rtsp_transport,
                )
            except Exception:
                return
            if clip_rel:
                with event_lock:
                    self.tracker.attach_clip_path(event_id, clip_rel)
                    self.store.update_clip_path(event_id, clip_rel)

        def _capture_buffered_and_attach(event_id: str, session: ClipCaptureSession) -> None:
            try:
                wait_timeout = max(5.0, float(self.config.clips.duration_s) + 5.0)
                frames = session.wait_frames(timeout_s=wait_timeout)
                clip_rel = self.clip_recorder.capture_clip_from_frames(
                    event_id=event_id,
                    frames=frames,
                    target_duration_s=float(self.config.clips.duration_s),
                    target_fps=float(self.config.clips.ring_buffer_fps),
                )
            except Exception:
                return
            if clip_rel:
                with event_lock:
                    self.tracker.attach_clip_path(event_id, clip_rel)
                    self.store.update_clip_path(event_id, clip_rel)

        gen = self.reader.iter_events()
        try:
            for stream_event in gen:
                if self._stop_event.is_set():
                    if exit_reason == "duration_elapsed":
                        exit_reason = "stop_requested"
                    break

                if (self._clock() - run_start_c) >= self.duration_s:
                    exit_reason = "duration_elapsed"
                    break

                if stream_event.kind == "interrupted":
                    with event_lock:
                        for ev in self.tracker.handle_stream_interrupted():
                            self.store.save_event(ev)
                elif stream_event.kind == "reconnected":
                    saw_reconnect = True
                    self.shift_detector.on_stream_reconnected()
                elif stream_event.kind == "frame" and stream_event.packet is not None:
                    if saw_reconnect:
                        frames_after_reconnect += 1
                    pkt = stream_event.packet
                    shift_status = self.shift_detector.update(pkt.frame, time_label=pkt.time_label)
                    if shift_status.recovered and shift_status.message:
                        alerts.append(shift_status.message)
                        shift_alert_recorded = False
                    elif shift_status.shifted and shift_status.message:
                        if not shift_alert_recorded or not shift_status.paused:
                            alerts.append(shift_status.message)
                            shift_alert_recorded = True

                    if shift_status.paused:
                        with event_lock:
                            for ev in self.tracker.handle_stream_interrupted():
                                self.store.save_event(ev)
                    else:
                        detections = self.detector.detect(pkt.frame, timestamp_s=pkt.timestamp_s)
                        in_zone_species = [
                            det.species
                            for det in detections
                            if self.zone_checker.contains_bbox(det.norm_bbox)
                        ]
                        counts = aggregate_zone_detections(self.zone_checker.name, in_zone_species)
                        with event_lock:
                            outcome = self.tracker.update(
                                timestamp_s=pkt.timestamp_s,
                                time_label=pkt.time_label,
                                zone_species_counts=counts,
                            )
                        for notice in outcome.newly_confirmed:
                            if self.ring_buffer is not None and clip_executor is not None:
                                target_start_s = max(
                                    0.0,
                                    float(notice.first_seen_s) - float(self.config.clips.pre_roll_s),
                                )
                                session = self.ring_buffer.open_clip_session(
                                    start_s=target_start_s,
                                    duration_s=float(self.config.clips.duration_s),
                                )
                                clip_executor.submit(_capture_buffered_and_attach, notice.event_id, session)
                            elif clip_executor is not None:
                                clip_executor.submit(_capture_and_attach, notice.event_id, notice.first_seen_s)
                            else:
                                _capture_and_attach(notice.event_id, notice.first_seen_s)
                        if outcome.closed_events:
                            with event_lock:
                                for ev in outcome.closed_events:
                                    self.store.save_event(ev)

                if (self._clock() - last_sample_c) >= self.sample_interval_s:
                    _take_sample(run_cleanup=True)
            else:
                if self.config.source.kind == "file" and exit_reason == "duration_elapsed":
                    exit_reason = "source_eof"
        finally:
            gen.close()
            if self.ring_buffer is not None:
                self.ring_buffer.close()
            # 优雅结算当前已确认事件并持久化至 SQLite / JSONL
            with event_lock:
                for ev in self.tracker.finalize_eof():
                    self.store.save_event(ev)
            # 等待进行中的异步切片线程收尾并回填 clip_path
            if clip_executor is not None:
                clip_executor.shutdown(wait=True)
            # 末尾再做一次受管清理与最终资源采样
            _take_sample(run_cleanup=True)
            if installed_signals:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)

        elapsed_s = max(0.0, self._clock() - run_start_c)
        ended_iso = self._now_iso()

        final_files, final_bytes = measure_clips_dir(clips_abs, manifest_name=manifest_name)
        net_delta_bytes = final_bytes - init_bytes

        rss_values = [s.rss_mib for s in samples] or [get_current_rss_mib()]
        cpu_values = [s.cpu_pct for s in samples[1:]] if len(samples) > 1 else [0.0]
        load1_values = [s.loadavg_1m for s in samples] or [0.0]
        mem_avail_values = [s.host_mem_available_mib for s in samples] or [0.0]

        closed_events: list[VisitEvent] = self.tracker.closed_events
        events_by_species: dict[str, int] = {}
        completed_cnt = 0
        interrupted_cnt = 0
        for ev in closed_events:
            events_by_species[ev.species] = events_by_species.get(ev.species, 0) + 1
            if ev.status == "interrupted":
                interrupted_cnt += 1
            else:
                completed_cnt += 1

        st = self.reader.stats
        auto_reconnect_verified = bool(
            st.disconnect_count > 0 and st.reconnect_count > 0 and frames_after_reconnect > 0
        )

        # 峰值 RSS 同时参考采样快照与内核 ru_maxrss
        rss_peak_mib = max(max(rss_values), get_peak_rss_mb())
        last_sample = samples[-1]
        redacted_src = redact_source_uri(self.config.source.uri, project_root=self.config.project_root)

        report = ResidentRunReport(
            started_at=started_iso,
            ended_at=ended_iso,
            exit_reason=exit_reason,
            evidence_level=_classify_evidence_level(self.config.source.kind, elapsed_s),
            source_kind=self.config.source.kind,
            source_redacted=redacted_src,
            target_duration_s=self.duration_s,
            elapsed_s=elapsed_s,
            sample_interval_s=self.sample_interval_s,
            host=host_info,
            rss_avg_mib=round(sum(rss_values) / len(rss_values), 2),
            rss_peak_mib=round(rss_peak_mib, 2),
            cpu_avg_pct=round(sum(cpu_values) / len(cpu_values), 2),
            cpu_peak_pct=round(max(cpu_values), 2),
            loadavg_1m_avg=round(sum(load1_values) / len(load1_values), 3),
            loadavg_1m_max=round(max(load1_values), 3),
            loadavg_last=[last_sample.loadavg_1m, last_sample.loadavg_5m, last_sample.loadavg_15m],
            host_mem_available_min_mib=round(min(mem_avail_values), 1),
            host_mem_available_avg_mib=round(sum(mem_avail_values) / len(mem_avail_values), 1),
            host_mem_available_last_mib=round(last_sample.host_mem_available_mib, 1),
            clips_files_initial=init_files,
            clips_files_final=final_files,
            clips_files_delta=final_files - init_files,
            clips_bytes_initial=init_bytes,
            clips_bytes_final=final_bytes,
            clips_disk_net_delta_bytes=net_delta_bytes,
            clips_disk_net_delta_mib=round(net_delta_bytes / (1024.0 * 1024.0), 3),
            cleanup_deleted_files=self.retention.cumulative_deleted_files,
            cleanup_freed_bytes=self.retention.cumulative_freed_bytes,
            cleanup_freed_mib=round(self.retention.cumulative_freed_bytes / (1024.0 * 1024.0), 3),
            total_frames_read=st.total_frames_read,
            sampled_frames=st.sampled_frames,
            max_frame_gap_s=st.max_frame_gap_s,
            disconnect_count=st.disconnect_count,
            reconnect_count=st.reconnect_count,
            auto_reconnect_verified=auto_reconnect_verified,
            events_total=len(closed_events),
            events_completed=completed_cnt,
            events_interrupted=interrupted_cnt,
            events_by_species=events_by_species,
            camera_shift_alerts=alerts,
            samples=samples,
        )

        if self._save_reports:
            safe_dir = ensure_relative_path(self.report_dir or "private/reports", self.config.project_root)
            out_dir = (self.config.project_root / safe_dir).resolve()
            out_dir.mkdir(parents=True, exist_ok=True)
            ts_slug = datetime.now(self._tz).strftime("%Y%m%d_%H%M%S")
            json_name = f"pv06_resident_{ts_slug}.json"
            md_name = f"pv06_resident_{ts_slug}.md"
            report.json_report_path = ensure_relative_path(f"{safe_dir}/{json_name}", self.config.project_root)
            report.markdown_report_path = ensure_relative_path(f"{safe_dir}/{md_name}", self.config.project_root)
            (out_dir / json_name).write_text(
                json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            (out_dir / md_name).write_text(
                report.format_markdown_zh(),
                encoding="utf-8",
            )

        return report
