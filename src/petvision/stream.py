"""PV-03 统一视频输入采集器（同一流程同时支持本地视频文件与 RTSP 流）。

核心能力：
1. 同一套 iter_events() 接口无缝处理本地视频文件（file）与实时流（rtsp，默认 TCP）。
2. 按配置帧率（默认 2 fps）抽样，降低 CPU 与内存占用。
3. 离线文件使用视频自身时间戳（HH:MM:SS.mmm），实时流使用带时区的 ISO-8601 时间（Asia/Shanghai）。
4. 精确统计总读取帧数、抽样帧数、最长无帧间隔、断流次数、重连恢复耗时。
5. 实时流断流时立即发出 interrupted 事件，按指数退避自动重连；本地文件读完正常退出。
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator, Protocol
from zoneinfo import ZoneInfo

import cv2
import numpy as np

from petvision.config import SourceConfig


def format_video_timestamp(seconds: float) -> str:
    """将离线视频秒数格式化为 HH:MM:SS.mmm 时间戳。"""
    sec = max(0.0, float(seconds))
    total_ms = int(round(sec * 1000))
    ms = total_ms % 1000
    total_s = total_ms // 1000
    s = total_s % 60
    total_m = total_s // 60
    m = total_m % 60
    h = total_m // 60
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def downsample_frame_for_analysis(frame: np.ndarray, max_width: int) -> np.ndarray:
    """按最大宽度等比降采样分析帧，降低 500 万像素（如 2960x1666）场景的内存与 CPU 占用。"""
    if max_width <= 0 or frame is None or frame.ndim < 2:
        return frame
    h, w = frame.shape[:2]
    if w <= max_width or w <= 0 or h <= 0:
        return frame
    new_w = int(max_width)
    new_h = max(2, int(round(h * (new_w / float(w)))))
    return cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_AREA)


class CaptureLike(Protocol):
    """兼容 cv2.VideoCapture 与测试桩的最小采集接口。"""

    def isOpened(self) -> bool: ...
    def read(self) -> tuple[bool, np.ndarray | None]: ...
    def get(self, prop_id: int) -> float: ...
    def release(self) -> None: ...


@dataclass
class FramePacket:
    """单帧抽样数据包。"""

    frame: np.ndarray
    timestamp_s: float
    time_label: str
    frame_index: int


@dataclass
class StreamEvent:
    """视频采集流事件：抽样帧 / 断流中断 / 重连恢复。"""

    kind: str  # "frame" | "interrupted" | "reconnected"
    timestamp_s: float
    time_label: str
    packet: FramePacket | None = None
    reason: str = ""
    downtime_s: float = 0.0


@dataclass
class StreamStats:
    """视频采集统计指标（PV-03 验收统计）。"""

    source_kind: str
    total_frames_read: int = 0
    sampled_frames: int = 0
    max_frame_gap_s: float = 0.0
    disconnect_count: int = 0
    reconnect_count: int = 0
    reconnect_durations_s: list[float] = field(default_factory=list)
    completed_normally: bool = False
    width: int = 0
    height: int = 0
    analysis_width: int = 0
    analysis_height: int = 0
    startup_skipped_frames: int = 0
    source_fps: float = 0.0

    @property
    def total_reconnect_time_s(self) -> float:
        return round(sum(self.reconnect_durations_s), 3)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "total_frames_read": self.total_frames_read,
            "sampled_frames": self.sampled_frames,
            "max_frame_gap_s": round(self.max_frame_gap_s, 3),
            "disconnect_count": self.disconnect_count,
            "reconnect_count": self.reconnect_count,
            "reconnect_durations_s": [round(x, 3) for x in self.reconnect_durations_s],
            "total_reconnect_time_s": self.total_reconnect_time_s,
            "completed_normally": self.completed_normally,
            "width": self.width,
            "height": self.height,
            "analysis_width": self.analysis_width,
            "analysis_height": self.analysis_height,
            "startup_skipped_frames": self.startup_skipped_frames,
            "source_fps": round(self.source_fps, 3),
        }


def default_capture_factory(
    source_kind: str,
    uri: str,
    rtsp_transport: str = "tcp",
    decode_threads: int = 2,
) -> CaptureLike:
    """默认 OpenCV 采集工厂，RTSP 模式强制通过 FFmpeg 后端使用 TCP 传输并限制解码线程数。"""
    params: list[int] = []
    n_threads_prop = getattr(cv2, "CAP_PROP_N_THREADS", None)
    if decode_threads > 0 and n_threads_prop is not None:
        params.extend([int(n_threads_prop), int(decode_threads)])

    if source_kind == "rtsp":
        params.extend([cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000])
        # OpenCV FFmpeg 后端通过环境变量设置 RTSP TCP 传输与超时（微秒）
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = f"rtsp_transport;{rtsp_transport}|stimeout;5000000"
        if params:
            return cv2.VideoCapture(uri, cv2.CAP_FFMPEG, params)
        return cv2.VideoCapture(uri, cv2.CAP_FFMPEG)

    if params:
        cap = cv2.VideoCapture(uri, cv2.CAP_FFMPEG, params)
        if cap.isOpened():
            return cap
        cap.release()
    return cv2.VideoCapture(uri)


class VideoStreamReader:
    """统一本地视频文件与 RTSP 流的采集器。"""

    def __init__(
        self,
        config: SourceConfig,
        capture_factory: Callable[[str, str, str], CaptureLike] | None = None,
        clock: Callable[[], float] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
        max_runtime_s: float | None = None,
        frame_buffer_callback: Callable[[np.ndarray, float], None] | None = None,
        frame_buffer_fps: float | None = None,
        frame_buffer_max_width: int | None = None,
    ) -> None:
        self.config = config
        self._capture_factory = capture_factory or default_capture_factory
        self._uses_default_factory = (capture_factory is None) or (capture_factory is default_capture_factory)
        self.stop_requested = lambda: False
        self._clock = clock or time.monotonic
        self._sleep = sleep_fn or time.sleep
        self._max_runtime_s = max_runtime_s
        self._frame_buffer_callback = frame_buffer_callback
        self._frame_buffer_fps = frame_buffer_fps
        self._frame_buffer_max_width = frame_buffer_max_width
        self._tz = ZoneInfo(config.timezone)
        self.stats = StreamStats(source_kind=config.kind)

    def _now_iso_tz(self) -> str:
        return datetime.now(self._tz).isoformat(timespec="milliseconds")

    def iter_events(self) -> Iterator[StreamEvent]:
        """根据 source.kind 分派至文件模式或 RTSP 实时流模式。"""
        if self.config.kind == "file":
            yield from self._iter_file_events()
        elif self.config.kind == "rtsp":
            yield from self._iter_rtsp_events()
        else:
            raise ValueError(f"不支持的输入类型: {self.config.kind}")

    def _open_capture(self, source_kind: str, uri: str, rtsp_transport: str) -> CaptureLike:
        if self._uses_default_factory:
            return default_capture_factory(
                source_kind,
                uri,
                rtsp_transport,
                decode_threads=self.config.decode_threads,
            )
        return self._capture_factory(source_kind, uri, rtsp_transport)

    def _iter_file_events(self) -> Iterator[StreamEvent]:
        if not self.config.uri:
            raise ValueError("离线文件模式必须提供 source.uri")
        # 仅当使用默认工厂时检查文件存在性，方便单元测试注入自定义桩
        if self._uses_default_factory and not Path(self.config.uri).exists():
            raise FileNotFoundError(f"本地视频文件不存在: {self.config.uri}")

        cap = self._open_capture("file", self.config.uri, self.config.rtsp_transport)
        if not cap.isOpened():
            cap.release()
            raise RuntimeError(f"无法打开本地视频文件: {self.config.uri}")

        try:
            src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
            if src_fps <= 0.0 or src_fps > 240.0:
                src_fps = 25.0
            self.stats.source_fps = src_fps
            self.stats.width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
            self.stats.height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)

            sample_interval = 1.0 / self.config.sample_fps
            next_sample_s = 0.0
            last_read_ts: float | None = None
            frame_idx = 0

            while True:
                ok, frame = cap.read()
                if not ok or frame is None:
                    self.stats.completed_normally = True
                    break

                if self.stats.width == 0 and frame.ndim >= 2:
                    self.stats.height, self.stats.width = frame.shape[:2]

                ts_s = frame_idx / src_fps
                self.stats.total_frames_read += 1

                if last_read_ts is not None:
                    gap = max(0.0, ts_s - last_read_ts)
                    if gap > self.stats.max_frame_gap_s:
                        self.stats.max_frame_gap_s = gap
                last_read_ts = ts_s

                if ts_s + 1e-6 >= next_sample_s:
                    self.stats.sampled_frames += 1
                    label = format_video_timestamp(ts_s)
                    analysis_frame = downsample_frame_for_analysis(frame, self.config.analysis_max_width)
                    if analysis_frame.ndim >= 2:
                        self.stats.analysis_height, self.stats.analysis_width = analysis_frame.shape[:2]
                    pkt = FramePacket(
                        frame=analysis_frame,
                        timestamp_s=round(ts_s, 6),
                        time_label=label,
                        frame_index=frame_idx,
                    )
                    del frame
                    yield StreamEvent(
                        kind="frame",
                        timestamp_s=pkt.timestamp_s,
                        time_label=label,
                        packet=pkt,
                    )
                    next_sample_s = ts_s + sample_interval

                frame_idx += 1
        finally:
            cap.release()

    def _iter_rtsp_events(self) -> Iterator[StreamEvent]:
        if not self.config.uri:
            raise ValueError("RTSP 模式必须提供 source.uri")

        sample_interval = 1.0 / self.config.sample_fps
        buffer_interval = (
            1.0 / float(self._frame_buffer_fps)
            if (self._frame_buffer_fps is not None and self._frame_buffer_fps > 0.0)
            else 0.0
        )
        buffer_max_w = (
            int(self._frame_buffer_max_width)
            if self._frame_buffer_max_width is not None
            else int(self.config.analysis_max_width)
        )
        start_clock = self._clock()
        last_frame_clock: float | None = None
        last_sampled_clock: float | None = None
        last_buffered_clock: float | None = None
        disconnect_started_clock: float | None = None
        backoff_s = self.config.reconnect_initial_delay_s
        attempts = 0
        frame_idx = 0
        cap: CaptureLike | None = None
        session_opened_clock = start_clock
        session_got_valid_frame = False
        startup_empty_reads = 0

        def _runtime_exceeded() -> bool:
            if self.stop_requested():
                return True
            if self._max_runtime_s is None:
                return False
            return (self._clock() - start_clock) >= self._max_runtime_s

        try:
            while not _runtime_exceeded():
                if cap is None:
                    cap = self._open_capture("rtsp", self.config.uri, self.config.rtsp_transport)
                    if not cap.isOpened():
                        cap.release()
                        cap = None
                        now_c = self._clock()
                        if disconnect_started_clock is None:
                            disconnect_started_clock = now_c
                            self.stats.disconnect_count += 1
                            yield StreamEvent(
                                kind="interrupted",
                                timestamp_s=round(now_c - start_clock, 3),
                                time_label=self._now_iso_tz(),
                                reason="RTSP 连接建立失败",
                            )
                        attempts += 1
                        if self.config.max_reconnect_attempts > 0 and attempts > self.config.max_reconnect_attempts:
                            break
                        self._sleep(backoff_s)
                        backoff_s = min(backoff_s * 2.0, self.config.reconnect_max_delay_s)
                        continue

                    # 连接成功
                    session_opened_clock = self._clock()
                    session_got_valid_frame = False
                    startup_empty_reads = 0
                    self.stats.source_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
                    self.stats.width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
                    self.stats.height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
                    if disconnect_started_clock is not None:
                        now_c = self._clock()
                        downtime = max(0.0, now_c - disconnect_started_clock)
                        self.stats.reconnect_count += 1
                        self.stats.reconnect_durations_s.append(downtime)
                        if downtime > self.stats.max_frame_gap_s:
                            self.stats.max_frame_gap_s = downtime
                        disconnect_started_clock = None
                        yield StreamEvent(
                            kind="reconnected",
                            timestamp_s=round(now_c - start_clock, 3),
                            time_label=self._now_iso_tz(),
                            downtime_s=round(downtime, 3),
                        )

                ok, frame = cap.read()
                now_c = self._clock()

                is_empty_frame = (not ok) or (frame is None) or (getattr(frame, "size", 0) == 0)
                if is_empty_frame:
                    # HEVC 中途接入在首个 IDR 关键帧到达前可能短暂返回空帧/过渡失败，平滑等待不误计断流
                    grace_s = float(self.config.hevc_keyframe_grace_s)
                    max_empty = int(self.config.hevc_startup_max_empty_reads)
                    elapsed_open = max(0.0, now_c - session_opened_clock)
                    if (
                        not session_got_valid_frame
                        and grace_s > 0.0
                        and startup_empty_reads < max_empty
                        and elapsed_open < grace_s
                    ):
                        startup_empty_reads += 1
                        self.stats.startup_skipped_frames += 1
                        wait_step = min(0.05, max(0.01, grace_s - elapsed_open))
                        self._sleep(wait_step)
                        continue

                    # 发生断流：立即释放句柄、通知状态机中断、进入退避重连
                    cap.release()
                    cap = None
                    if disconnect_started_clock is None:
                        disconnect_started_clock = now_c
                        self.stats.disconnect_count += 1
                        yield StreamEvent(
                            kind="interrupted",
                            timestamp_s=round(now_c - start_clock, 3),
                            time_label=self._now_iso_tz(),
                            reason="RTSP 读取帧失败或流已断开",
                        )
                    attempts += 1
                    if self.config.max_reconnect_attempts > 0 and attempts > self.config.max_reconnect_attempts:
                        break
                    self._sleep(backoff_s)
                    backoff_s = min(backoff_s * 2.0, self.config.reconnect_max_delay_s)
                    continue

                backoff_s = self.config.reconnect_initial_delay_s
                session_got_valid_frame = True
                startup_empty_reads = 0

                # 有效帧到达，更新无帧间隔并检查是否超过断流超时阈值
                if last_frame_clock is not None:
                    gap = max(0.0, now_c - last_frame_clock)
                    if gap > self.stats.max_frame_gap_s:
                        self.stats.max_frame_gap_s = gap
                    if gap >= self.config.stall_timeout_s:
                        self.stats.disconnect_count += 1
                        yield StreamEvent(
                            kind="interrupted",
                            timestamp_s=round(now_c - start_clock, 3),
                            time_label=self._now_iso_tz(),
                            reason=f"连续无画面间隔 {gap:.2f}s 超过超时阈值 {self.config.stall_timeout_s:.2f}s",
                        )
                last_frame_clock = now_c

                if self.stats.width == 0 and frame.ndim >= 2:
                    self.stats.height, self.stats.width = frame.shape[:2]

                self.stats.total_frames_read += 1

                ts_rel = round(now_c - start_clock, 6)
                should_sample = (
                    last_sampled_clock is None
                    or (now_c - last_sampled_clock) + 1e-6 >= sample_interval
                )
                should_buffer = (
                    self._frame_buffer_callback is not None
                    and (
                        last_buffered_clock is None
                        or buffer_interval <= 0.0
                        or (now_c - last_buffered_clock) + 1e-6 >= buffer_interval
                    )
                )

                analysis_frame: np.ndarray | None = None
                if should_sample:
                    analysis_frame = downsample_frame_for_analysis(frame, self.config.analysis_max_width)
                    if analysis_frame.ndim >= 2:
                        self.stats.analysis_height, self.stats.analysis_width = analysis_frame.shape[:2]

                if should_buffer and self._frame_buffer_callback is not None:
                    if analysis_frame is not None and (
                        buffer_max_w == self.config.analysis_max_width
                        or (
                            buffer_max_w > 0
                            and self.config.analysis_max_width > 0
                            and buffer_max_w < self.config.analysis_max_width
                        )
                    ):
                        buf_frame = (
                            analysis_frame
                            if buffer_max_w == self.config.analysis_max_width
                            else downsample_frame_for_analysis(analysis_frame, buffer_max_w)
                        )
                    else:
                        buf_frame = downsample_frame_for_analysis(frame, buffer_max_w)
                    self._frame_buffer_callback(buf_frame, ts_rel)
                    last_buffered_clock = now_c

                if should_sample and analysis_frame is not None:
                    self.stats.sampled_frames += 1
                    last_sampled_clock = now_c
                    label = self._now_iso_tz()
                    pkt = FramePacket(
                        frame=analysis_frame,
                        timestamp_s=ts_rel,
                        time_label=label,
                        frame_index=frame_idx,
                    )
                    del frame
                    yield StreamEvent(
                        kind="frame",
                        timestamp_s=ts_rel,
                        time_label=label,
                        packet=pkt,
                    )
                else:
                    del frame

                frame_idx += 1

            self.stats.completed_normally = True
        finally:
            if cap is not None:
                cap.release()
