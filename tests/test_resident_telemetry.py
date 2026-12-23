"""PV-06 常驻运行监控器 (`petvision resident-run`) 闭环、资源/磁盘增量、自动清理与优雅退出测试。"""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time

import cv2
import numpy as np
import yaml

from petvision.cli import main as cli_main
from petvision.config import PetVisionConfig
from petvision.detector import ReplayDetector, ReplayTrackSpan
from petvision.retention import RetentionManager
from petvision.telemetry import ResidentMonitor


def _create_offline_video(path: Path, fps: int = 4, duration_s: int = 20) -> None:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), float(fps), (320, 180))
    assert writer.isOpened()
    for i in range(fps * duration_s):
        frame = np.full((180, 320, 3), 120, dtype=np.uint8)
        cv2.rectangle(frame, (10 + (i % 20), 10), (40 + (i % 20), 40), (80, 160, 220), -1)
        writer.write(frame)
    writer.release()


def test_resident_run_full_loop_disk_delta_cleanup_and_reports(tmp_path: Path) -> None:
    vid = tmp_path / "demo.mp4"
    _create_offline_video(vid, fps=4, duration_s=20)

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "file"
    cfg.source.uri = str(vid)
    cfg.source.sample_fps = 2.0
    cfg.zone.camera_shift.enabled = False
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 6.0
    cfg.clips.enabled = True
    cfg.clips.duration_s = 2.0
    cfg.clips.pre_roll_s = 0.0
    cfg.retention.max_days = 7
    cfg.retention.max_total_mb = 50.0

    # 预先放入 1 个已过期的受管片段，验证 resident-run 自动清理能统计删除文件数与释放字节数
    clips_dir = tmp_path / "data" / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    stale_clip = clips_dir / "ev_stale_old.mp4"
    stale_payload = b"S" * 120_000
    stale_clip.write_bytes(stale_payload)
    pre_mgr = RetentionManager(tmp_path, "data/clips", cfg.retention)
    pre_mgr.register_clip("data/clips/ev_stale_old.mp4", created_at_epoch=time.time() - 15 * 86400)

    # 在 0~5s 放置一只猫，触发 1 次确认到访 + 切片 + 落盘
    detector = ReplayDetector(
        [
            ReplayTrackSpan(start_s=0.0, end_s=5.0, species="cat", norm_bbox=(0.4, 0.4, 0.6, 0.75)),
        ]
    )

    monitor = ResidentMonitor(
        config=cfg,
        duration_s=60.0,
        sample_interval_s=0.05,
        detector=detector,
        save_reports=True,
    )
    report = monitor.run()

    # 1. 事件、SQLite、JSONL 闭环完整
    assert report.events_total == 1
    assert report.events_completed == 1
    assert report.events_by_species.get("cat") == 1
    assert (tmp_path / "data" / "petvision.db").exists()
    assert (tmp_path / "data" / "events.jsonl").exists()

    # 2. 过期受管片段已被自动清理，释放字节数准确记录
    assert not stale_clip.exists()
    assert report.cleanup_deleted_files >= 1
    assert report.cleanup_freed_bytes >= len(stale_payload)
    assert report.cleanup_freed_mib > 0.0

    # 3. 资源与磁盘指标有效
    assert len(report.samples) >= 2
    assert report.rss_avg_mib > 0.0
    assert report.rss_peak_mib >= report.rss_avg_mib
    assert report.cpu_avg_pct >= 0.0
    assert report.clips_files_initial == 1
    assert report.clips_files_final >= 1  # 新生成的片段在，旧过期片段已删

    # 4. 脱敏 JSON 与中文 Markdown 报告已生成
    json_abs = tmp_path / report.json_report_path
    md_abs = tmp_path / report.markdown_report_path
    assert json_abs.exists()
    assert md_abs.exists()
    data = json.loads(json_abs.read_text(encoding="utf-8"))
    assert data["events"]["total"] == 1
    assert data["disk_and_retention"]["cleanup_deleted_files"] >= 1
    md_text = md_abs.read_text(encoding="utf-8")
    assert "PetVision PV-06 常驻运行负载与磁盘评估报告" in md_text
    assert "进程 RSS 均值 / 峰值" in md_text


class _EndlessRtspCapture:
    """模拟持续 RTSP 流，配合 stop_event 测试优雅中断收尾。"""

    def __init__(self, clock_ref: list[float], stop_event: threading.Event, stop_after_frames: int) -> None:
        self._clock_ref = clock_ref
        self._stop_event = stop_event
        self._stop_after = stop_after_frames
        self._emitted = 0
        self._opened = True
        self._frame = np.full((120, 160, 3), 100, dtype=np.uint8)

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray | None]:
        self._emitted += 1
        self._clock_ref[0] += 0.5
        if self._emitted >= self._stop_after:
            self._stop_event.set()
        return True, self._frame.copy()

    def get(self, prop_id: int) -> float:
        if prop_id == cv2.CAP_PROP_FPS:
            return 2.0
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            return 160.0
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 120.0
        return 0.0

    def release(self) -> None:
        self._opened = False


def test_resident_run_graceful_stop_finalizes_events_and_redacts_ip(tmp_path: Path) -> None:
    clock_now = [5000.0]
    stop_event = threading.Event()

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "rtsp://user:secret@192.168.0.188:8554/petcam"
    cfg.source.sample_fps = 2.0
    cfg.zone.camera_shift.enabled = False
    cfg.clips.enabled = False
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 10.0

    # 狗从 0~10s 持续在食盆区，运行到第 10 帧（5 秒）时触发优雅停止 -> 仍应将已确认事件结算落盘
    detector = ReplayDetector(
        [
            ReplayTrackSpan(start_s=0.0, end_s=20.0, species="dog", norm_bbox=(0.35, 0.45, 0.65, 0.80)),
        ]
    )

    monitor = ResidentMonitor(
        config=cfg,
        duration_s=86400.0,
        sample_interval_s=2.0,
        detector=detector,
        capture_factory=lambda _k, _u, _t: _EndlessRtspCapture(clock_now, stop_event, stop_after_frames=10),
        clock=fake_clock,
        sleep_fn=fake_sleep,
        stop_event=stop_event,
        save_reports=True,
    )
    report = monitor.run()

    assert report.exit_reason == "stop_requested"
    assert report.events_total == 1
    assert report.events_by_species.get("dog") == 1
    # 脱敏核验：报告文本与 JSON 中不得出现原始凭据或主机具体 IP
    assert report.source_redacted == "rtsp://***@192.168.0.x:8554/petcam"
    md_text = (tmp_path / report.markdown_report_path).read_text(encoding="utf-8")
    assert "secret" not in md_text
    assert "192.168.0.188" not in md_text
    assert "24 小时真机常驻试跑待验证" in report.evidence_level


def test_resident_run_cli_invocation(tmp_path: Path) -> None:
    model_src = Path(__file__).resolve().parents[1] / "models" / "yolox_tiny.onnx"
    if not model_src.exists():
        # 若环境无模型文件则跳过真实 CLI 模型启动测试
        return

    # 复制轻量配置并用离线小视频运行 CLI resident-run
    vid = tmp_path / "tiny.mp4"
    _create_offline_video(vid, fps=4, duration_s=4)

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    (models_dir / "yolox_tiny.onnx").symlink_to(model_src)

    cfg_path = tmp_path / "cfg.yaml"
    cfg_data = {
        "source": {"kind": "rtsp", "uri": "rtsp://127.0.0.1:8554/petcam", "sample_fps": 2.0},
        "detector": {"backend": "yolox_onnx", "model_path": "models/yolox_tiny.onnx", "num_threads": 2},
        "clips": {"enabled": False, "dir": "data/clips"},
        "storage": {"sqlite_path": "data/petvision.db", "jsonl_path": "data/events.jsonl"},
    }
    cfg_path.write_text(yaml.safe_dump(cfg_data, allow_unicode=True), encoding="utf-8")

    rc = cli_main(
        [
            "--project-root",
            str(tmp_path),
            "resident-run",
            "--config",
            str(cfg_path),
            "--source",
            str(vid),
            "--duration-s",
            "10",
            "--sample-interval-s",
            "1",
        ]
    )
    assert rc == 0
    assert len(list((tmp_path / "private" / "reports").glob("pv06_resident_*.json"))) == 1
    assert len(list((tmp_path / "private" / "reports").glob("pv06_resident_*.md"))) == 1


class _SlowAsyncClipRecorder:
    """模拟实时 RTSP 慢速切片（后台耗时录制），验证不阻塞主取流循环且可回填 clip_path。"""

    def __init__(self, release_gate: threading.Event, delay_s: float = 0.05) -> None:
        self.release_gate = release_gate
        self.delay_s = delay_s
        self.started = threading.Event()
        self.calls: list[str] = []

    def capture_clip(
        self,
        event_id: str,
        source_kind: str,
        source_uri: str,
        start_time_s: float = 0.0,
        rtsp_transport: str = "tcp",
    ) -> str:
        self.calls.append(event_id)
        self.started.set()
        self.release_gate.wait(timeout=5.0)
        time.sleep(self.delay_s)
        return f"data/clips/{event_id}.mp4"


def test_resident_run_rtsp_async_clip_does_not_stall_or_interrupt_event(tmp_path: Path) -> None:
    """回归测试：RTSP 实时流 10 秒切片必须在后台异步执行，不得阻塞主循环触发 stall/interrupted。"""
    clock_now = [1000.0]
    stop_event = threading.Event()
    clip_gate = threading.Event()

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "rtsp://127.0.0.1:8554/petcam"
    cfg.source.sample_fps = 2.0
    cfg.source.stall_timeout_s = 8.0
    cfg.zone.camera_shift.enabled = False
    cfg.clips.enabled = True
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 5.0

    # 猫在 0~10s 持续进食，10~18s 离开并正常结算；36 帧（18s）后停止
    detector = ReplayDetector(
        [
            ReplayTrackSpan(start_s=0.0, end_s=10.0, species="cat", norm_bbox=(0.35, 0.45, 0.65, 0.80)),
        ]
    )
    slow_recorder = _SlowAsyncClipRecorder(release_gate=clip_gate, delay_s=0.02)

    class _GatedRtspCapture(_EndlessRtspCapture):
        def read(self) -> tuple[bool, np.ndarray | None]:
            ok, frm = super().read()
            # 在事件已确认并结算之后（第 34 帧，17s）才放行后台切片完成，验证迟到回填 SQLite/JSONL
            if self._emitted == 34:
                clip_gate.set()
            return ok, frm

    monitor = ResidentMonitor(
        config=cfg,
        duration_s=60.0,
        sample_interval_s=5.0,
        detector=detector,
        clip_recorder=slow_recorder,  # type: ignore[arg-type]
        capture_factory=lambda _k, _u, _t: _GatedRtspCapture(clock_now, stop_event, stop_after_frames=36),
        clock=fake_clock,
        sleep_fn=fake_sleep,
        stop_event=stop_event,
        save_reports=False,
    )
    report = monitor.run()

    # 必须是一次完整的 completed 事件，绝不能被切片阻塞拆分为多条 interrupted
    assert report.disconnect_count == 0
    assert report.events_total == 1
    assert report.events_completed == 1
    assert report.events_interrupted == 0
    assert len(slow_recorder.calls) == 1

    # 验证异步迟到完成的 clip_path 已正确回填到 SQLite 与 JSONL
    stored = monitor.store.list_events()
    assert len(stored) == 1
    assert stored[0].status == "completed"
    assert stored[0].duration_s >= 9.0
    assert stored[0].clip_path == f"data/clips/{stored[0].event_id}.mp4"
    jsonl_lines = (tmp_path / "data" / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(jsonl_lines) == 1
    assert json.loads(jsonl_lines[0])["clip_path"] == stored[0].clip_path
