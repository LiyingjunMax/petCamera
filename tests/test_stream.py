"""PV-03 视频输入采集器测试：离线文件正常退出、帧率抽样、模拟 RTSP 断流与自动重连统计。"""

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np

from petvision.config import SourceConfig
from petvision.stream import VideoStreamReader, default_capture_factory


def _create_test_video(path: Path, fps: int = 10, duration_s: int = 5) -> None:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), float(fps), (160, 120))
    assert writer.isOpened()
    for i in range(fps * duration_s):
        frame = np.full((120, 160, 3), (i * 4) % 255, dtype=np.uint8)
        writer.write(frame)
    writer.release()


def test_file_stream_sampling_and_clean_exit(tmp_path: Path) -> None:
    vid = tmp_path / "sample.mp4"
    _create_test_video(vid, fps=10, duration_s=5)  # 共 50 帧，5 秒

    cfg = SourceConfig(kind="file", uri=str(vid), sample_fps=2.0)
    reader = VideoStreamReader(cfg)
    events = list(reader.iter_events())

    assert reader.stats.completed_normally is True
    assert reader.stats.total_frames_read == 50
    # 5 秒按 2 fps 抽样 -> 0.0, 0.5, ..., 4.5 共 10 帧
    assert reader.stats.sampled_frames == 10
    assert len(events) == 10
    assert events[0].kind == "frame"
    assert events[0].time_label == "00:00:00.000"
    assert events[-1].time_label == "00:00:04.500"
    assert reader.stats.disconnect_count == 0


class _FlakyRtspCapture:
    """模拟 RTSP 采集句柄：先输出若干帧，然后断开。"""

    def __init__(self, frames_to_emit: int, clock_ref: list[float], step_s: float = 0.5, opened: bool = True) -> None:
        self._left = frames_to_emit
        self._clock_ref = clock_ref
        self._step_s = step_s
        self._opened = opened
        self._frame = np.zeros((120, 160, 3), dtype=np.uint8)

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray | None]:
        if not self._opened or self._left <= 0:
            return False, None
        self._left -= 1
        self._clock_ref[0] += self._step_s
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


def test_rtsp_disconnect_backoff_and_reconnect_metrics() -> None:
    clock_now = [100.0]
    sleeps: list[float] = []

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        sleeps.append(dt)
        clock_now[0] += dt

    # 第 1 次连接读 4 帧后断流；第 2 次重连失败（退避 1s -> 2s）；第 3 次重连成功读 3 帧后结束
    sessions = [
        _FlakyRtspCapture(4, clock_now, opened=True),
        _FlakyRtspCapture(0, clock_now, opened=False),
        _FlakyRtspCapture(3, clock_now, opened=True),
        _FlakyRtspCapture(0, clock_now, opened=False),
    ]
    idx = [0]

    def factory(_kind: str, _uri: str, _transport: str):
        cur = sessions[min(idx[0], len(sessions) - 1)]
        idx[0] += 1
        return cur

    cfg = SourceConfig(
        kind="rtsp",
        uri="rtsp://127.0.0.1:8554/petcam",
        sample_fps=2.0,
        timezone="Asia/Shanghai",
        reconnect_initial_delay_s=1.0,
        reconnect_max_delay_s=8.0,
        max_reconnect_attempts=3,
    )
    reader = VideoStreamReader(cfg, capture_factory=factory, clock=fake_clock, sleep_fn=fake_sleep)
    events = list(reader.iter_events())

    kinds = [e.kind for e in events]
    assert "interrupted" in kinds
    assert "reconnected" in kinds
    assert reader.stats.total_frames_read == 7
    assert reader.stats.sampled_frames == 7
    assert reader.stats.disconnect_count >= 1
    assert reader.stats.reconnect_count == 1
    # 第一次断开睡 1.0s，第二次打开失败睡 2.0s -> 恢复耗时 3.0s
    assert sleeps[:2] == [1.0, 2.0]
    assert reader.stats.reconnect_durations_s[0] == 3.0
    assert reader.stats.max_frame_gap_s >= 3.0
    # 实时流时间戳必须带 Asia/Shanghai (+08:00) 时区
    frame_events = [e for e in events if e.kind == "frame"]
    assert all("+08:00" in e.time_label for e in frame_events)


class _HevcMidstreamCapture:
    """模拟 HEVC 2960x1666 中途接入：首个 IDR 关键帧到达前短暂返回空帧，随后正常输出 500 万像素帧。"""

    def __init__(self, leading_empty: int, valid_frames: int, clock_ref: list[float]) -> None:
        self._leading_empty = leading_empty
        self._valid_left = valid_frames
        self._clock_ref = clock_ref
        self._opened = True
        self._frame = np.full((1666, 2960, 3), 128, dtype=np.uint8)

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray | None]:
        if not self._opened:
            return False, None
        if self._leading_empty > 0:
            self._leading_empty -= 1
            self._clock_ref[0] += 0.1
            return False, None
        if self._valid_left <= 0:
            return False, None
        self._valid_left -= 1
        self._clock_ref[0] += 0.5
        return True, self._frame

    def get(self, prop_id: int) -> float:
        if prop_id == cv2.CAP_PROP_FPS:
            return 10.6
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            return 2960.0
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 1666.0
        return 0.0

    def release(self) -> None:
        self._opened = False


def test_hevc_5mp_downsample_and_midstream_keyframe_grace() -> None:
    clock_now = [200.0]

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    cap = _HevcMidstreamCapture(leading_empty=5, valid_frames=4, clock_ref=clock_now)

    cfg = SourceConfig(
        kind="rtsp",
        uri="rtsp://127.0.0.1:8554/petcam",
        sample_fps=2.0,
        analysis_max_width=960,
        hevc_keyframe_grace_s=5.0,
        max_reconnect_attempts=1,
    )
    reader = VideoStreamReader(
        cfg,
        capture_factory=lambda _k, _u, _t: cap,
        clock=fake_clock,
        sleep_fn=fake_sleep,
        max_runtime_s=2.6,
    )
    events = list(reader.iter_events())
    frame_events = [e for e in events if e.kind == "frame"]

    # 首个 IDR 前 5 次空帧平滑等待，不误计为断流
    assert reader.stats.disconnect_count == 0
    assert reader.stats.startup_skipped_frames == 5
    assert not any(e.kind == "interrupted" for e in events)

    # 原始分辨率记录为 2960x1666，下游分析帧即时等比降采样至 960x540（内存占用直降 >9 倍）
    assert reader.stats.width == 2960
    assert reader.stats.height == 1666
    assert reader.stats.analysis_width == 960
    assert reader.stats.analysis_height == 540
    assert len(frame_events) >= 3
    for fe in frame_events:
        assert fe.packet is not None
        assert fe.packet.frame.shape == (540, 960, 3)
        assert fe.packet.frame.nbytes * 9 < (2960 * 1666 * 3)


def test_default_capture_factory_applies_decode_threads(tmp_path: Path) -> None:
    vid = tmp_path / "threads_check.mp4"
    _create_test_video(vid, fps=10, duration_s=1)

    cap = default_capture_factory("file", str(vid), decode_threads=2)
    try:
        assert cap.isOpened()
        if hasattr(cv2, "CAP_PROP_N_THREADS"):
            assert int(cap.get(cv2.CAP_PROP_N_THREADS)) == 2
    finally:
        cap.release()
