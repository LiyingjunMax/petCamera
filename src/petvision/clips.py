"""10 秒无声复核片段截取与可解码性校验模块。

隐私红线：
- 所有截取命令默认强制追加 `-an`，剥离所有音频轨道，不保存家庭录音。
- 返回的路径严格为相对工作区路径，并自动向 RetentionManager 登记。
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from petvision.config import ClipsConfig, ensure_relative_path
from petvision.retention import RetentionManager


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
