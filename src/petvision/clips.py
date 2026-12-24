"""10 秒无声复核片段截取、轻量前置环形缓冲与可解码性校验模块。

隐私红线：
- 所有截取与导出命令默认强制追加 `-an`，剥离所有音频轨道，不保存家庭录音。
- 返回的路径严格为相对工作区路径，并自动向 RetentionManager 登记。
"""

from __future__ import annotations

from collections import deque
import json
import math
import os
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

import cv2
import numpy as np

from petvision.config import ClipsConfig, ensure_relative_path
from petvision.retention import RetentionManager
from petvision.stream import downsample_frame_for_analysis


@dataclass(frozen=True)
class BufferedFrame:
    """环形缓冲中的单帧轻量 JPEG 记录（不可变，便于主缓冲与导出会话零拷贝共享）。"""

    timestamp_s: float
    jpeg_bytes: bytes
    width: int
    height: int


@dataclass
class RingBufferStats:
    """前置环形缓冲实时状态与内存水位快照。"""

    frame_count: int
    total_bytes: int
    max_bytes: int
    max_frames: int
    peak_bytes: int
    pushed_frames: int
    evicted_frames: int
    span_s: float


class ClipCaptureSession:
    """绑定于 FrameRingBuffer 的单次事件短片采集会话（前置快照 + 异步后置续接）。"""

    def __init__(
        self,
        ring_buffer: FrameRingBuffer,
        start_s: float,
        end_s: float,
        initial_frames: list[BufferedFrame],
        max_frames: int,
        max_bytes: int,
        done: bool,
    ) -> None:
        self._buffer = ring_buffer
        self._start_s = float(start_s)
        self._end_s = float(end_s)
        self._frames = initial_frames
        self._total_bytes = sum(len(f.jpeg_bytes) for f in initial_frames)
        self._max_frames = max(2, int(max_frames))
        self._max_bytes = max(1, int(max_bytes))
        self._done = done

    def _on_frame_locked(self, frame: BufferedFrame) -> bool:
        """在持有 FrameRingBuffer 锁时追加后续帧；返回 True 表示会话已满足结束条件。"""
        if self._done:
            return True
        if frame.timestamp_s < self._start_s - 1e-6:
            return False

        frame_size = len(frame.jpeg_bytes)
        can_append = (
            frame.timestamp_s <= self._end_s + 1e-6
            and len(self._frames) < self._max_frames
            and (self._total_bytes + frame_size) <= self._max_bytes
        )
        if can_append and (not self._frames or frame is not self._frames[-1]):
            self._frames.append(frame)
            self._total_bytes += frame_size

        reached_end = (
            frame.timestamp_s >= self._end_s - 1e-6
            or len(self._frames) >= self._max_frames
            or (self._total_bytes + frame_size) > self._max_bytes
        )
        if reached_end:
            self._done = True
            return True
        return False

    def wait_frames(self, timeout_s: float = 15.0) -> list[BufferedFrame]:
        """在后台线程等待后置帧收集完成、缓冲关闭或超时后返回完整帧序列。"""
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        with self._buffer._cond:
            while not self._done and not self._buffer._closed:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    break
                self._buffer._cond.wait(timeout=remaining)
            self._done = True
            self._buffer._detach_session_locked(self)
            return list(self._frames)


class FrameRingBuffer:
    """线程安全的轻量 RTSP 前置环形缓冲（JPEG 压缩帧 + 时长/帧数/字节数三重硬上限）。"""

    def __init__(
        self,
        max_duration_s: float = 12.0,
        target_fps: float = 5.0,
        max_width: int = 960,
        jpeg_quality: int = 80,
        max_bytes: int = 24 * 1024 * 1024,
        max_frames: int | None = None,
    ) -> None:
        if max_duration_s <= 0:
            raise ValueError("max_duration_s 必须大于 0")
        if target_fps <= 0:
            raise ValueError("target_fps 必须大于 0")
        if max_width < 0:
            raise ValueError("max_width 不能小于 0")
        if not (1 <= jpeg_quality <= 100):
            raise ValueError("jpeg_quality 必须在 [1, 100] 之间")
        if max_bytes <= 0:
            raise ValueError("max_bytes 必须大于 0")

        self.max_duration_s = float(max_duration_s)
        self.target_fps = float(target_fps)
        self.max_width = int(max_width)
        self.jpeg_quality = int(jpeg_quality)
        self.max_bytes = int(max_bytes)
        computed_max_frames = max(2, int(math.ceil(self.max_duration_s * self.target_fps)) + 2)
        self.max_frames = max(2, int(max_frames)) if max_frames is not None else computed_max_frames

        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._frames: deque[BufferedFrame] = deque()
        self._total_bytes: int = 0
        self._peak_bytes: int = 0
        self._pushed_frames: int = 0
        self._evicted_frames: int = 0
        self._closed: bool = False
        self._active_sessions: list[ClipCaptureSession] = []

    def push(self, frame: np.ndarray, timestamp_s: float) -> bool:
        """将主采集循环已正常解码的帧按需降采样并压缩为 JPEG 写入环形缓冲。"""
        if frame is None or getattr(frame, "ndim", 0) < 2 or getattr(frame, "size", 0) == 0:
            return False

        small = downsample_frame_for_analysis(frame, self.max_width)
        ok, encoded = cv2.imencode(
            ".jpg",
            small,
            [int(cv2.IMWRITE_JPEG_QUALITY), self.jpeg_quality],
        )
        if not ok or encoded is None:
            return False
        jpeg_bytes = encoded.tobytes()
        frame_size = len(jpeg_bytes)
        if frame_size == 0 or frame_size > self.max_bytes:
            return False

        bf = BufferedFrame(
            timestamp_s=float(timestamp_s),
            jpeg_bytes=jpeg_bytes,
            width=int(small.shape[1]),
            height=int(small.shape[0]),
        )

        with self._cond:
            if self._closed:
                return False

            self._frames.append(bf)
            self._total_bytes += frame_size
            self._pushed_frames += 1

            # 时长、帧数、总字节数三重淘汰，严格保证内存峰值可控
            while len(self._frames) > 1 and (bf.timestamp_s - self._frames[0].timestamp_s) > self.max_duration_s + 1e-6:
                old = self._frames.popleft()
                self._total_bytes -= len(old.jpeg_bytes)
                self._evicted_frames += 1
            while len(self._frames) > self.max_frames:
                old = self._frames.popleft()
                self._total_bytes -= len(old.jpeg_bytes)
                self._evicted_frames += 1
            while self._total_bytes > self.max_bytes and self._frames:
                old = self._frames.popleft()
                self._total_bytes -= len(old.jpeg_bytes)
                self._evicted_frames += 1

            if self._total_bytes > self._peak_bytes:
                self._peak_bytes = self._total_bytes

            any_finished = False
            still_active: list[ClipCaptureSession] = []
            for session in self._active_sessions:
                if session._on_frame_locked(bf):
                    any_finished = True
                else:
                    still_active.append(session)
            self._active_sessions = still_active
            if any_finished:
                self._cond.notify_all()

        return True

    def open_clip_session(
        self,
        start_s: float,
        duration_s: float,
    ) -> ClipCaptureSession:
        """在主循环确认事件瞬间以 O(N) 浅拷贝锁定前置帧，并订阅后续帧直到凑足目标时长。"""
        req_start = max(0.0, float(start_s))
        req_duration = max(0.1, float(duration_s))
        session_max_frames = max(2, int(math.ceil(max(req_duration, 1.0) * self.target_fps)) + 4)

        with self._cond:
            pre_frames = [f for f in self._frames if f.timestamp_s >= req_start - 1e-6]
            if pre_frames:
                effective_start = pre_frames[0].timestamp_s
                effective_end_s = max(req_start + req_duration, effective_start + req_duration)
                pre_frames = [f for f in pre_frames if f.timestamp_s <= effective_end_s + 1e-6]
            else:
                effective_end_s = req_start + req_duration

            # 保护会话自身的帧数与字节上限
            trimmed: list[BufferedFrame] = []
            acc_bytes = 0
            for f in pre_frames:
                if len(trimmed) >= session_max_frames:
                    break
                if acc_bytes + len(f.jpeg_bytes) > self.max_bytes:
                    break
                trimmed.append(f)
                acc_bytes += len(f.jpeg_bytes)

            already_done = (
                self._closed
                or len(trimmed) >= session_max_frames
                or (bool(trimmed) and trimmed[-1].timestamp_s >= effective_end_s - 1e-6)
            )
            session = ClipCaptureSession(
                ring_buffer=self,
                start_s=req_start,
                end_s=effective_end_s,
                initial_frames=trimmed,
                max_frames=session_max_frames,
                max_bytes=self.max_bytes,
                done=already_done,
            )
            if not already_done:
                self._active_sessions.append(session)
            return session

    def _detach_session_locked(self, session: ClipCaptureSession) -> None:
        if session in self._active_sessions:
            self._active_sessions.remove(session)

    def reset(self):
        """Drop pre-roll at a stream boundary."""
        with self._cond:
            self._frames.clear()
            self._total_bytes = 0

    def snapshot_frames(self, start_s: float | None = None, end_s: float | None = None) -> list[BufferedFrame]:
        """返回当前缓冲中位于 [start_s, end_s] 区间内的帧快照。"""
        with self._cond:
            result: list[BufferedFrame] = []
            for f in self._frames:
                if start_s is not None and f.timestamp_s < start_s - 1e-6:
                    continue
                if end_s is not None and f.timestamp_s > end_s + 1e-6:
                    continue
                result.append(f)
            return result

    def close(self) -> None:
        """通知缓冲关闭，立即唤醒所有等待后置帧的后台导出会话。"""
        with self._cond:
            self._closed = True
            for session in self._active_sessions:
                session._done = True
            self._active_sessions.clear()
            self._cond.notify_all()

    def stats(self) -> RingBufferStats:
        with self._cond:
            span_s = 0.0
            if len(self._frames) >= 2:
                span_s = max(0.0, self._frames[-1].timestamp_s - self._frames[0].timestamp_s)
            return RingBufferStats(
                frame_count=len(self._frames),
                total_bytes=self._total_bytes,
                max_bytes=self.max_bytes,
                max_frames=self.max_frames,
                peak_bytes=self._peak_bytes,
                pushed_frames=self._pushed_frames,
                evicted_frames=self._evicted_frames,
                span_s=round(span_s, 3),
            )


def _pace_buffered_frames(
    frames: Sequence[BufferedFrame],
    out_fps: float,
    max_duration_s: float,
) -> list[bytes]:
    """按帧时间戳进行零阶保持节拍对齐，确保导出的定帧率 MP4 播放速度与真实时长一致。"""
    if len(frames) < 2:
        return []
    fps = max(1.0, float(out_fps))
    t0 = frames[0].timestamp_s
    t_last = frames[-1].timestamp_s
    span_s = max(0.0, t_last - t0)
    if span_s <= 0.05:
        return [f.jpeg_bytes for f in frames]

    dt = 1.0 / fps
    cap_duration = max(float(max_duration_s), dt)
    target_span = min(span_s, cap_duration)
    max_out_frames = int(math.ceil(max(cap_duration, 1.0) * fps)) + 2
    total_steps = min(max_out_frames, max(2, int(round(target_span * fps)) + 1))

    paced: list[bytes] = []
    idx = 0
    n = len(frames)
    for k in range(total_steps):
        sample_t = t0 + k * dt
        while idx + 1 < n and frames[idx + 1].timestamp_s <= sample_t + 1e-6:
            idx += 1
        paced.append(frames[idx].jpeg_bytes)
    return paced


@dataclass
class ClipVerification:
    """片段完整重解码与无音轨校验结果。"""

    ok: bool
    codec_name: str
    width: int
    height: int
    nb_frames: int
    duration_s: float
    audio_streams: int
    file_size_bytes: int
    error: str = ""
    pix_fmt: str = ""


def verify_clip_decodable(clip_path: str | Path) -> ClipVerification:
    """调用 ffprobe 与 ffmpeg 校验视频片段可完整重解码、含多帧且无音轨。"""
    path = Path(clip_path)
    if not path.exists():
        return ClipVerification(
            ok=False,
            codec_name="",
            width=0,
            height=0,
            nb_frames=0,
            duration_s=0.0,
            audio_streams=0,
            file_size_bytes=0,
            error=f"片段文件不存在: {path}",
        )

    ffprobe = shutil.which("ffprobe")
    ffmpeg = shutil.which("ffmpeg")
    if not ffprobe or not ffmpeg:
        return ClipVerification(
            ok=False,
            codec_name="",
            width=0,
            height=0,
            nb_frames=0,
            duration_s=0.0,
            audio_streams=0,
            file_size_bytes=path.stat().st_size,
            error="缺少 ffmpeg 或 ffprobe",
        )

    # 1. ffprobe 读取视频流、像素格式、音频流数量、帧数和时长
    probe_cmd = [
        ffprobe,
        "-v",
        "error",
        "-count_frames",
        "-show_entries",
        "stream=codec_type,codec_name,pix_fmt,width,height,nb_read_frames:format=duration",
        "-of",
        "json",
        str(path),
    ]
    probe_proc = subprocess.run(probe_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if probe_proc.returncode != 0:
        return ClipVerification(
            ok=False,
            codec_name="",
            width=0,
            height=0,
            nb_frames=0,
            duration_s=0.0,
            audio_streams=0,
            file_size_bytes=path.stat().st_size,
            error=f"ffprobe 失败: {probe_proc.stderr.strip()}",
        )

    data = json.loads(probe_proc.stdout or "{}")
    streams = data.get("streams", [])
    video_streams = [s for s in streams if s.get("codec_type") == "video"]
    audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
    duration_s = float((data.get("format") or {}).get("duration") or 0.0)

    if not video_streams:
        return ClipVerification(
            ok=False,
            codec_name="",
            width=0,
            height=0,
            nb_frames=0,
            duration_s=duration_s,
            audio_streams=len(audio_streams),
            file_size_bytes=path.stat().st_size,
            error="未检测到视频轨",
        )

    v0 = video_streams[0]
    codec_name = str(v0.get("codec_name", ""))
    pix_fmt = str(v0.get("pix_fmt", ""))
    width = int(v0.get("width") or 0)
    height = int(v0.get("height") or 0)
    nb_frames = int(v0.get("nb_read_frames") or 0)

    # 2. 用 ffmpeg 完整重解码一次确认没有坏帧
    decode_cmd = [
        ffmpeg,
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-i",
        str(path),
        "-map",
        "0:v:0",
        "-f",
        "null",
        "-",
    ]
    decode_proc = subprocess.run(decode_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    if decode_proc.returncode != 0:
        return ClipVerification(
            ok=False,
            codec_name=codec_name,
            width=width,
            height=height,
            nb_frames=nb_frames,
            duration_s=duration_s,
            audio_streams=len(audio_streams),
            file_size_bytes=path.stat().st_size,
            error=f"ffmpeg 重解码校验失败: {decode_proc.stderr.strip()}",
            pix_fmt=pix_fmt,
        )

    ok = width > 0 and height > 0 and nb_frames > 1 and duration_s > 0.0 and len(audio_streams) == 0
    err = ""
    if len(audio_streams) > 0:
        err = "检测到非预期音轨（必须为无声片段）"
    elif nb_frames <= 1:
        err = "解码帧数不足（<=1 帧）"

    return ClipVerification(
        ok=ok,
        codec_name=codec_name,
        width=width,
        height=height,
        nb_frames=nb_frames,
        duration_s=round(duration_s, 3),
        audio_streams=len(audio_streams),
        file_size_bytes=path.stat().st_size,
        error=err,
        pix_fmt=pix_fmt,
    )


class ClipRecorder:
    """事件确认时截取约 10 秒无声复核片段的录制器。"""

    def __init__(
        self,
        project_root: Path,
        config: ClipsConfig,
        retention: RetentionManager | None = None,
    ) -> None:
        self.project_root = project_root.resolve()
        self.config = config
        self.clips_rel_dir = ensure_relative_path(config.dir, self.project_root)
        self.clips_abs_dir = (self.project_root / self.clips_rel_dir).resolve()
        self.retention = retention

    def capture_clip(
        self,
        event_id: str,
        source_kind: str,
        source_uri: str,
        start_time_s: float = 0.0,
        rtsp_transport: str = "tcp",
    ) -> str:
        """截取无声复核短片并返回相对工作区路径；失败时返回空字符串。"""
        if not self.config.enabled:
            return ""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or not source_uri:
            return ""

        self.clips_abs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{event_id}.mp4"
        out_abs = self.clips_abs_dir / filename
        out_rel = ensure_relative_path(f"{self.clips_rel_dir}/{filename}", self.project_root)

        duration = float(self.config.duration_s)
        seek_s = max(0.0, float(start_time_s) - float(self.config.pre_roll_s))

        cmd: list[str] = [ffmpeg, "-nostdin", "-y", "-v", "error"]
        if source_kind == "rtsp":
            cmd.extend(
                [
                    "-rtsp_transport",
                    rtsp_transport,
                    "-analyzeduration",
                    "5000000",
                    "-probesize",
                    "5000000",
                    "-i",
                    source_uri,
                ]
            )
        else:
            cmd.extend(["-ss", f"{seek_s:.3f}", "-i", source_uri])

        # 强制仅映射视频轨并加 -an，确保无音频；转码为通用 H.264 + yuv420p MP4（限制宽度 <= max_width），
        # 避免原始 HEVC 500 万像素在 Chrome/Web 复核台黑屏并控制 N5105 编码耗时与体积
        cmd.extend(["-map", "0:v:0", "-t", f"{duration:.3f}"])
        max_w = int(getattr(self.config, "max_width", 1280) or 0)
        if max_w > 0:
            cmd.extend(["-vf", f"scale='trunc(min({max_w},iw)/2)*2':-2"])
        preset = str(getattr(self.config, "preset", "ultrafast") or "ultrafast")
        crf = int(getattr(self.config, "crf", 26))
        cmd.extend(
            [
                "-c:v",
                "libx264",
                "-preset",
                preset,
                "-crf",
                str(crf),
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                "-threads",
                "2",
            ]
        )
        if self.config.disable_audio:
            cmd.append("-an")
        cmd.append(str(out_abs))

        try:
            proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, check=False)
        except subprocess.TimeoutExpired:
            out_abs.unlink(missing_ok=True)
            return ""
        if proc.returncode != 0 or not out_abs.exists() or out_abs.stat().st_size == 0:
            out_abs.unlink(missing_ok=True)
            return ""

        if self.retention is not None:
            self.retention.register_clip(out_rel)
            self.retention.cleanup()

        return out_rel

    def capture_clip_from_frames(
        self,
        event_id: str,
        frames: Sequence[BufferedFrame],
        target_duration_s: float | None = None,
        target_fps: float | None = None,
    ) -> str:
        """从前置环形缓冲采集的已解码 JPEG 帧序列经 FFmpeg 管道导出浏览器可播无声 H.264 MP4。"""
        if not self.config.enabled:
            return ""
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg or len(frames) < 2:
            return ""

        out_fps = max(1.0, float(target_fps if target_fps is not None else self.config.ring_buffer_fps))
        duration = float(target_duration_s if target_duration_s is not None else self.config.duration_s)
        paced_jpegs = _pace_buffered_frames(frames, out_fps=out_fps, max_duration_s=duration)
        if len(paced_jpegs) < 2:
            return ""

        self.clips_abs_dir.mkdir(parents=True, exist_ok=True)
        filename = f"{event_id}.mp4"
        out_abs = self.clips_abs_dir / filename
        tmp_abs = self.clips_abs_dir / f".{event_id}.tmp.mp4"
        out_rel = ensure_relative_path(f"{self.clips_rel_dir}/{filename}", self.project_root)

        w0 = max(2, int(frames[0].width))
        h0 = max(2, int(frames[0].height))
        max_w = int(getattr(self.config, "max_width", 1280) or 0)
        if max_w > 0 and w0 > max_w:
            out_w = max(2, (max_w // 2) * 2)
            out_h = max(2, (int(round(h0 * (out_w / float(w0)))) // 2) * 2)
        else:
            out_w = max(2, (w0 // 2) * 2)
            out_h = max(2, (h0 // 2) * 2)

        preset = str(getattr(self.config, "preset", "ultrafast") or "ultrafast")
        crf = int(getattr(self.config, "crf", 26))
        cmd: list[str] = [
            ffmpeg,
            "-y",
            "-v",
            "error",
            "-f",
            "image2pipe",
            "-vcodec",
            "mjpeg",
            "-framerate",
            f"{out_fps:.3f}",
            "-i",
            "pipe:0",
            "-vf",
            f"scale={out_w}:{out_h}",
            "-c:v",
            "libx264",
            "-preset",
            preset,
            "-crf",
            str(crf),
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            "-threads",
            "2",
        ]
        if self.config.disable_audio:
            cmd.append("-an")
        cmd.append(str(tmp_abs))

        try:
            with tempfile.TemporaryFile() as stderr_file:
                proc = subprocess.Popen(
                    cmd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                )
                try:
                    assert proc.stdin is not None
                    for jpeg_bytes in paced_jpegs:
                        proc.stdin.write(jpeg_bytes)
                    proc.stdin.close()
                    proc.wait(timeout=60)
                except BrokenPipeError:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
                    tmp_abs.unlink(missing_ok=True)
                    return ""
                finally:
                    if proc.stdin is not None and not proc.stdin.closed:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
        except OSError:
            tmp_abs.unlink(missing_ok=True)
            return ""

        if proc.returncode != 0 or not tmp_abs.exists() or tmp_abs.stat().st_size == 0:
            tmp_abs.unlink(missing_ok=True)
            return ""

        os.replace(tmp_abs, out_abs)

        if self.retention is not None:
            self.retention.register_clip(out_rel)
            self.retention.cleanup()

        return out_rel
