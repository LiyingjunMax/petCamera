"""RTSP 前置环形缓冲、FFmpeg 管道无声 H.264 导出与非阻塞流水线单元测试。"""

from __future__ import annotations

import json
from pathlib import Path
import threading
import time

import cv2
import numpy as np
import pytest

from petvision.clips import (
    ClipRecorder,
    FrameRingBuffer,
    verify_clip_decodable,
)
from petvision.config import ClipsConfig, PetVisionConfig, RetentionConfig
from petvision.detector import ReplayDetector, ReplayTrackSpan
from petvision.pipeline import PetVisionPipeline
from petvision.retention import RetentionManager
from petvision.telemetry import ResidentMonitor


def _make_colored_textured_frame(
    width: int,
    height: int,
    bgr: tuple[int, int, int],
    marker_idx: int,
) -> np.ndarray:
    """生成带高对比度纹理与唯一颜色标记的测试帧，便于校验首帧归属及亮度/方差。"""
    frame = np.full((height, width, 3), bgr, dtype=np.uint8)
    # 添加棋盘纹理块，使 JPEG 压缩大小真实可测且方差明确非灰屏
    step = 24
    for y in range(0, height, step * 2):
        for x in range(0, width, step * 2):
            cv2.rectangle(frame, (x, y), (min(width - 1, x + step), min(height - 1, y + step)), (240, 240, 240), -1)
    # 中心醒目色块用于校验帧内容顺序（前置/确认/后置）
    cv2.rectangle(frame, (width // 4, height // 4), (3 * width // 4, 3 * height // 4), bgr, -1)
    cv2.putText(
        frame,
        f"F{marker_idx:03d}",
        (width // 3, height // 2),
        cv2.FONT_HERSHEY_SIMPLEX,
        1.2,
        (255, 255, 255),
        2,
        cv2.LINE_AA,
    )
    return frame


def test_ring_buffer_eviction_by_duration_frame_count_and_memory_cap() -> None:
    # 1. 按时长淘汰（max_duration_s=2.0s，5fps 写入 0.0..4.0s 共 21 帧）
    rb = FrameRingBuffer(
        max_duration_s=2.0,
        target_fps=5.0,
        max_width=320,
        jpeg_quality=75,
        max_bytes=4 * 1024 * 1024,
    )
    for i in range(21):
        ts = round(i * 0.2, 3)
        frm = _make_colored_textured_frame(640, 360, (40, 120, 200), i)
        assert rb.push(frm, timestamp_s=ts) is True

    st = rb.stats()
    snaps = rb.snapshot_frames()
    assert st.pushed_frames == 21
    assert st.evicted_frames >= 9
    assert st.span_s <= 2.01
    assert snaps[0].timestamp_s >= 1.99
    assert snaps[-1].timestamp_s == pytest.approx(4.0, abs=1e-3)
    # 校验自动降采样至 max_width=320
    assert snaps[0].width == 320
    assert snaps[0].height == 180

    # 2. 按帧数上限淘汰（max_frames=4）
    rb_count = FrameRingBuffer(
        max_duration_s=30.0,
        target_fps=5.0,
        max_width=320,
        jpeg_quality=75,
        max_bytes=4 * 1024 * 1024,
        max_frames=4,
    )
    for i in range(10):
        rb_count.push(_make_colored_textured_frame(320, 180, (20, 180, 60), i), timestamp_s=i * 0.2)
    st_count = rb_count.stats()
    assert st_count.frame_count == 4
    assert st_count.evicted_frames == 6

    # 3. 按字节硬上限淘汰（max_bytes 仅能容纳约 2~3 帧）
    probe_frame = _make_colored_textured_frame(320, 180, (200, 50, 50), 0)
    ok, enc = cv2.imencode(".jpg", probe_frame, [int(cv2.IMWRITE_JPEG_QUALITY), 80])
    assert ok
    single_size = len(enc.tobytes())
    cap_bytes = int(single_size * 2.5)

    rb_mem = FrameRingBuffer(
        max_duration_s=60.0,
        target_fps=5.0,
        max_width=320,
        jpeg_quality=80,
        max_bytes=cap_bytes,
    )
    for i in range(12):
        rb_mem.push(_make_colored_textured_frame(320, 180, (200, 50, 50), i), timestamp_s=i * 0.2)
    st_mem = rb_mem.stats()
    assert st_mem.total_bytes <= cap_bytes
    assert st_mem.peak_bytes <= cap_bytes
    assert st_mem.frame_count <= 2
    assert st_mem.evicted_frames >= 10

    # 4. 单帧超过 max_bytes 时安全拒绝，不破坏总字节数上限
    rb_tiny = FrameRingBuffer(max_duration_s=10.0, target_fps=5.0, max_width=320, jpeg_quality=80, max_bytes=100)
    assert rb_tiny.push(probe_frame, timestamp_s=0.0) is False
    assert rb_tiny.stats().frame_count == 0
    assert rb_tiny.stats().total_bytes == 0


def test_ring_buffer_preroll_plus_postroll_export_h264_yuv420p_silent_mp4(tmp_path: Path) -> None:
    """验证前置帧 + 后台续接后置帧无缝拼接，经 ffmpeg image2pipe 导出无声 H.264 yuv420p MP4。"""
    rb = FrameRingBuffer(
        max_duration_s=12.0,
        target_fps=5.0,
        max_width=640,
        jpeg_quality=85,
        max_bytes=8 * 1024 * 1024,
    )

    # 0.0~4.8s 写入前置帧：0.0~1.8s 蓝色(进入前)，2.0~4.8s 绿色(在食盆确认过程)
    for i in range(25):
        ts = round(i * 0.2, 3)
        bgr = (220, 40, 40) if ts < 2.0 else (40, 210, 40)
        assert rb.push(_make_colored_textured_frame(640, 360, bgr, i), timestamp_s=ts)

    # 模拟事件于 first_seen_s=2.0s 首次命中、4.8s 确认，pre_roll_s=2.0s -> target_start_s=0.0s, duration_s=8.0s
    session = rb.open_clip_session(start_s=0.0, duration_s=8.0)

    collected: list = []

    def _waiter() -> None:
        collected.extend(session.wait_frames(timeout_s=5.0))

    t = threading.Thread(target=_waiter, daemon=True)
    t.start()

    # 模拟后续 5.0~8.4s 后置帧（红色）继续流入主采集循环
    for i in range(25, 43):
        ts = round(i * 0.2, 3)
        rb.push(_make_colored_textured_frame(640, 360, (40, 40, 220), i), timestamp_s=ts)

    t.join(timeout=5.0)
    assert not t.is_alive()
    assert len(collected) >= 38
    assert collected[0].timestamp_s == pytest.approx(0.0, abs=1e-3)
    assert collected[-1].timestamp_s >= 7.8

    clips_cfg = ClipsConfig(
        enabled=True,
        dir="data/clips",
        duration_s=8.0,
        pre_roll_s=2.0,
        disable_audio=True,
        max_width=1280,
        preset="ultrafast",
        crf=26,
        ring_buffer_fps=5.0,
    )
    retention = RetentionManager(tmp_path, "data/clips", RetentionConfig(max_days=7, max_total_mb=100.0))
    recorder = ClipRecorder(project_root=tmp_path, config=clips_cfg, retention=retention)

    rel_path = recorder.capture_clip_from_frames(
        event_id="ev_ring_001",
        frames=collected,
        target_duration_s=8.0,
        target_fps=5.0,
    )
    assert rel_path == "data/clips/ev_ring_001.mp4"

    clip_abs = tmp_path / rel_path
    ver = verify_clip_decodable(clip_abs)
    assert ver.ok is True, f"短片校验失败: {ver}"
    assert ver.codec_name == "h264"
    assert ver.pix_fmt == "yuv420p"
    assert ver.width == 640
    assert ver.height == 360
    assert ver.audio_streams == 0
    assert ver.nb_frames >= 35
    assert 7.0 <= ver.duration_s <= 9.0

    # 校验导出短片首帧确为前置蓝色帧（中心区域 B >> R 且非灰屏），尾帧为后置红色帧（R >> B）
    cap = cv2.VideoCapture(str(clip_abs))
    assert cap.isOpened()
    ok0, first_frame = cap.read()
    assert ok0 and first_frame is not None
    last_frame = first_frame
    while True:
        ok_n, fn = cap.read()
        if not ok_n or fn is None:
            break
        last_frame = fn
    cap.release()

    h, w = first_frame.shape[:2]
    first_center = first_frame[h // 3 : 2 * h // 3, w // 3 : 2 * w // 3]
    last_center = last_frame[h // 3 : 2 * h // 3, w // 3 : 2 * w // 3]
    # BGR: 首帧蓝色分量明显大于红色，尾帧红色分量明显大于蓝色
    assert float(first_center[:, :, 0].mean()) > float(first_center[:, :, 2].mean()) + 80.0
    assert float(last_center[:, :, 2].mean()) > float(last_center[:, :, 0].mean()) + 80.0

    # 校验 RetentionManager 已登记该受管短片
    manifest = json.loads((tmp_path / "data" / "clips" / ".petvision_manifest.json").read_text(encoding="utf-8"))
    assert any(item["rel_path"] == rel_path for item in manifest)

    # 边界：帧数 < 2 返回空字符串且不留残余文件
    assert recorder.capture_clip_from_frames("ev_too_short", collected[:1]) == ""
    assert not (tmp_path / "data" / "clips" / "ev_too_short.mp4").exists()


class _FakeHighFpsRtspCapture:
    """模拟 5fps RTSP 实时流，支持首帧前 HEVC 空帧宽限与分阶段画面颜色变化。"""

    def __init__(
        self,
        clock_ref: list[float],
        total_frames: int,
        step_s: float = 0.2,
        leading_empty: int = 3,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._clock_ref = clock_ref
        self._total = total_frames
        self._step_s = step_s
        self._leading_empty = leading_empty
        self._stop_event = stop_event
        self._emitted = 0
        self._opened = True

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray | None]:
        if not self._opened:
            return False, None
        if self._leading_empty > 0:
            self._leading_empty -= 1
            self._clock_ref[0] += 0.1
            return False, None
        if self._emitted >= self._total:
            if self._stop_event is not None:
                self._stop_event.set()
            return False, None
        idx = self._emitted
        self._emitted += 1
        self._clock_ref[0] += self._step_s
        # 前 2.5s 蓝色(进入前)，2.5~6.0s 绿色(短停留 3.5s)，6.0s 后红色(离开后)
        if idx < 12:
            bgr = (220, 50, 50)
        elif idx < 30:
            bgr = (50, 210, 50)
        else:
            bgr = (50, 50, 220)
        return True, _make_colored_textured_frame(640, 360, bgr, idx)

    def get(self, prop_id: int) -> float:
        if prop_id == cv2.CAP_PROP_FPS:
            return 1.0 / self._step_s
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            return 640.0
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 360.0
        return 0.0

    def release(self) -> None:
        self._opened = False


def test_rtsp_pipeline_ring_buffer_async_export_covers_short_visit_without_blocking(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 PetVisionPipeline 在 RTSP 模式下通过前置环形缓冲覆盖 3.5s 短停留的进入瞬间，且绝不新开 RTSP ffmpeg。"""
    clock_now = [1000.0]

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "rtsp://127.0.0.1:8554/petcam"
    cfg.source.sample_fps = 2.0
    cfg.source.analysis_max_width = 640
    cfg.source.hevc_keyframe_grace_s = 5.0
    cfg.source.stall_timeout_s = 8.0
    cfg.source.max_reconnect_attempts = 1
    cfg.zone.camera_shift.enabled = False
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 4.0
    cfg.clips.enabled = True
    cfg.clips.duration_s = 8.0
    cfg.clips.pre_roll_s = 2.0
    cfg.clips.ring_buffer_enabled = True
    cfg.clips.ring_buffer_seconds = 10.0
    cfg.clips.ring_buffer_fps = 5.0
    cfg.clips.ring_buffer_max_width = 640
    cfg.clips.ring_buffer_max_mb = 16.0

    # 猫在相对时间 2.4s ~ 6.1s（3.7s 短停留）进入食盆，5.5s 左右确认，10.0s 左右结算；提供充足帧数按 max_runtime_s 优雅停止
    detector = ReplayDetector(
        [
            ReplayTrackSpan(start_s=2.4, end_s=6.1, species="cat", norm_bbox=(0.35, 0.45, 0.65, 0.80)),
        ]
    )

    pipeline = PetVisionPipeline(
        config=cfg,
        detector=detector,
        capture_factory=lambda _k, _u, _t: _FakeHighFpsRtspCapture(clock_now, total_frames=80, step_s=0.2, leading_empty=3),
        clock=fake_clock,
        sleep_fn=fake_sleep,
        max_runtime_s=12.5,
    )

    # 断言绝不会走旧版 capture_clip (ffmpeg -i rtsp://...)
    def _forbid_legacy_rtsp_capture(*_args, **_kwargs):
        raise AssertionError("RTSP 环形缓冲模式下不应调用旧版 capture_clip 新开 RTSP ffmpeg")

    monkeypatch.setattr(pipeline.clip_recorder, "capture_clip", _forbid_legacy_rtsp_capture)

    result = pipeline.run()

    assert result.stream_stats.startup_skipped_frames == 3
    assert result.stream_stats.disconnect_count == 0
    assert len(result.events) == 1
    ev = result.events[0]
    assert ev.status == "completed"
    assert ev.species == "cat"
    assert ev.clip_path == f"data/clips/{ev.event_id}.mp4"

    # 校验导出的短片可解码、H.264 yuv420p、无音轨，且首帧为进入食盆前的蓝色前置帧
    clip_abs = cfg.resolve_path(ev.clip_path)
    ver = verify_clip_decodable(clip_abs)
    assert ver.ok is True, f"RTSP 缓冲短片校验失败: {ver}"
    assert ver.codec_name == "h264"
    assert ver.pix_fmt == "yuv420p"
    assert ver.audio_streams == 0
    assert ver.duration_s >= 7.0

    cap = cv2.VideoCapture(str(clip_abs))
    ok0, first_frame = cap.read()
    cap.release()
    assert ok0 and first_frame is not None
    h, w = first_frame.shape[:2]
    center = first_frame[h // 3 : 2 * h // 3, w // 3 : 2 * w // 3]
    assert float(center[:, :, 0].mean()) > float(center[:, :, 2].mean()) + 60.0

    # 校验 SQLite 与 JSONL 均已原子回填相对路径 clip_path
    stored = pipeline.store.get_event(ev.event_id)
    assert stored is not None
    assert stored.clip_path == ev.clip_path
    jsonl_lines = (tmp_path / "data" / "events.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(jsonl_lines) == 1
    assert json.loads(jsonl_lines[0])["clip_path"] == ev.clip_path
    assert pipeline.ring_buffer is not None
    assert pipeline.ring_buffer.stats().peak_bytes <= int(cfg.clips.ring_buffer_max_mb * 1024 * 1024)


def test_resident_monitor_rtsp_ring_buffer_shutdown_unblocks_and_backfills(tmp_path: Path) -> None:
    """验证 ResidentMonitor 在 RTSP 模式下提前停止时立即唤醒环形缓冲导出会话并回填 clip_path。"""
    clock_now = [2000.0]
    stop_event = threading.Event()

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "rtsp://127.0.0.1:8554/petcam"
    cfg.source.sample_fps = 2.0
    cfg.source.analysis_max_width = 640
    cfg.zone.camera_shift.enabled = False
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 10.0
    cfg.clips.enabled = True
    cfg.clips.duration_s = 10.0
    cfg.clips.pre_roll_s = 2.0
    cfg.clips.ring_buffer_enabled = True
    cfg.clips.ring_buffer_seconds = 12.0
    cfg.clips.ring_buffer_fps = 5.0
    cfg.clips.ring_buffer_max_width = 640

    # 狗从 1.0s 开始持续在食盆区；流在第 32 帧（约 6.4s，刚确认不久、未满 10s 后置窗口）即优雅停止
    detector = ReplayDetector(
        [
            ReplayTrackSpan(start_s=1.0, end_s=20.0, species="dog", norm_bbox=(0.35, 0.45, 0.65, 0.80)),
        ]
    )

    t0 = time.perf_counter()
    monitor = ResidentMonitor(
        config=cfg,
        duration_s=60.0,
        sample_interval_s=5.0,
        detector=detector,
        capture_factory=lambda _k, _u, _t: _FakeHighFpsRtspCapture(
            clock_now, total_frames=32, step_s=0.2, leading_empty=0, stop_event=stop_event
        ),
        clock=fake_clock,
        sleep_fn=fake_sleep,
        stop_event=stop_event,
        save_reports=False,
    )
    report = monitor.run()
    wall_elapsed = time.perf_counter() - t0

    # 必须迅速唤醒并完成导出（远小于 15s 等待超时）
    assert wall_elapsed < 8.0
    assert report.events_total == 1
    assert report.events_by_species.get("dog") == 1
    stored = monitor.store.list_events()
    assert len(stored) == 1
    assert stored[0].clip_path.startswith("data/clips/")
    ver = verify_clip_decodable(cfg.resolve_path(stored[0].clip_path))
    assert ver.ok is True
    assert ver.codec_name == "h264"
    assert ver.pix_fmt == "yuv420p"
    assert ver.audio_streams == 0


def test_ring_buffer_config_validation_rejects_invalid_values(tmp_path: Path) -> None:
    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.clips.ring_buffer_max_mb = 0.0
    with pytest.raises(ValueError, match="ring_buffer_max_mb"):
        cfg.validate()

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.clips.ring_buffer_jpeg_quality = 101
    with pytest.raises(ValueError, match="ring_buffer_jpeg_quality"):
        cfg.validate()

    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.clips.ring_buffer_fps = 0.0
    with pytest.raises(ValueError, match="ring_buffer_fps"):
        cfg.validate()
