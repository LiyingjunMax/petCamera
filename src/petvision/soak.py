"""PV-02 连续取流稳定性、主动重启重连与断流自动恢复验证模块 (`petvision soak-test`)。

严格遵循交接文档 5.2 节验收与证据纪律：
1. 连续读取指定时长（默认 1800 秒 / 30 分钟），统计总帧数、抽样帧数、平均帧率与最长无帧间隔 max_frame_gap_s。
2. 支持 --verify-restart：在取流中途主动关闭并重建一次本项目的采集连接，验证重新取流并记录 restart_reconnect_s。
3. 仅当运行期间实际发生过异常断流并完成自动恢复（disconnect_count > 0 且 reconnect_count > 0 且恢复后收到有效帧）时，
   才将 auto_reconnect_verified 标记为 True；否则明确标记为 False（“未发生断流，自动重连待实测”）。
4. 输出脱敏中文摘要与 JSON 报告（保存至 private/reports/，绝不泄露凭据或家庭局域网具体 IP）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import ipaddress
import json
from pathlib import Path
import re
import signal
import threading
import time
from typing import Any, Callable
from zoneinfo import ZoneInfo

from petvision.config import SourceConfig, ensure_relative_path
from petvision.stream import CaptureLike, VideoStreamReader


_IPV4_RE = re.compile(r"\b(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})\b")
_CRED_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://)([^/@\s]+)@")


def redact_source_uri(source: str, project_root: Path | None = None) -> str:
    """对 RTSP 凭据、非回环 IPv4 地址及工作区外绝对路径进行脱敏。"""
    raw = (source or "").strip()
    if not raw:
        return ""

    # RTSP / HTTP URL 脱敏
    if "://" in raw:
        masked = _CRED_RE.sub(r"\1***@", raw)

        def _mask_ip(match: re.Match[str]) -> str:
            ip_text = match.group(1)
            try:
                ip_obj = ipaddress.IPv4Address(ip_text)
            except ValueError:
                return ip_text
            if ip_obj.is_loopback:
                return ip_text
            parts = ip_text.split(".")
            return f"{parts[0]}.{parts[1]}.{parts[2]}.x"

        return _IPV4_RE.sub(_mask_ip, masked)

    # 本地文件路径脱敏：项目内保留相对路径，项目外仅保留文件名
    p = Path(raw)
    if project_root is not None:
        try:
            return p.resolve().relative_to(project_root.resolve()).as_posix()
        except ValueError:
            pass
    if p.is_absolute():
        return f"<local_file>/{p.name}"
    return raw.replace("\\", "/")


def infer_source_kind(source: str, explicit_kind: str = "auto") -> str:
    """自动识别输入源类型（rtsp / file）。"""
    kind = (explicit_kind or "auto").strip().lower()
    if kind in ("rtsp", "file"):
        return kind
    lower = (source or "").strip().lower()
    if lower.startswith(("rtsp://", "rtsps://")):
        return "rtsp"
    return "file"


@dataclass
class SoakTestConfig:
    """PV-02 连续取流压测参数。"""

    source: str
    source_kind: str = "auto"  # "auto" | "rtsp" | "file"
    duration_s: float = 1800.0
    verify_restart: bool = False
    restart_at_s: float | None = None
    sample_fps: float = 2.0
    rtsp_transport: str = "tcp"
    timezone: str = "Asia/Shanghai"
    stall_timeout_s: float = 8.0
    reconnect_initial_delay_s: float = 1.0
    reconnect_max_delay_s: float = 30.0
    max_reconnect_attempts: int = 0
    report_dir: str = "private/reports"


@dataclass
class SoakTestReport:
    """PV-02 连续取流、重启与断流重连验证脱敏报告。"""

    started_at: str
    ended_at: str
    source_kind: str
    source_redacted: str
    target_duration_s: float
    elapsed_s: float
    total_frames_read: int
    sampled_frames: int
    avg_read_fps: float
    avg_sampled_fps: float
    max_frame_gap_s: float
    width: int
    height: int
    disconnect_count: int
    reconnect_count: int
    reconnect_durations_s: list[float] = field(default_factory=list)
    frames_after_reconnect: int = 0
    auto_reconnect_verified: bool = False
    auto_reconnect_note: str = "未发生断流，自动重连待实测"
    verify_restart_requested: bool = False
    restart_verified: bool | None = None
    restart_reconnect_s: float | None = None
    completed_normally: bool = True
    exit_reason: str = "duration_elapsed"
    evidence_note: str = ""
    report_path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "source_kind": self.source_kind,
            "source_redacted": self.source_redacted,
            "target_duration_s": round(self.target_duration_s, 3),
            "elapsed_s": round(self.elapsed_s, 3),
            "total_frames_read": self.total_frames_read,
            "sampled_frames": self.sampled_frames,
            "avg_read_fps": round(self.avg_read_fps, 3),
            "avg_sampled_fps": round(self.avg_sampled_fps, 3),
            "max_frame_gap_s": round(self.max_frame_gap_s, 3),
            "width": self.width,
            "height": self.height,
            "disconnect_count": self.disconnect_count,
            "reconnect_count": self.reconnect_count,
            "reconnect_durations_s": [round(x, 3) for x in self.reconnect_durations_s],
            "frames_after_reconnect": self.frames_after_reconnect,
            "auto_reconnect_verified": self.auto_reconnect_verified,
            "auto_reconnect_note": self.auto_reconnect_note,
            "verify_restart_requested": self.verify_restart_requested,
            "restart_verified": self.restart_verified,
            "restart_reconnect_s": round(self.restart_reconnect_s, 3) if self.restart_reconnect_s is not None else None,
            "completed_normally": self.completed_normally,
            "exit_reason": self.exit_reason,
            "evidence_note": self.evidence_note,
            "report_path": self.report_path,
        }

    def format_summary_zh(self) -> str:
        """生成可安全复制的脱敏中文验收摘要。"""
        if not self.verify_restart_requested:
            restart_desc = "未启用（可加 --verify-restart 执行主动重启重连验证）"
        elif self.restart_verified:
            restart_desc = f"通过（重连耗时 {self.restart_reconnect_s:.3f}s）"
        else:
            restart_desc = "未通过（重启采集连接后未收到有效帧）"

        auto_desc = (
            f"自动重连通过（断流 {self.disconnect_count} 次，恢复 {self.reconnect_count} 次，恢复后收到 {self.frames_after_reconnect} 抽样帧）"
            if self.auto_reconnect_verified
            else f"未验证（{self.auto_reconnect_note}）"
        )
        lines = [
            "=== PetVision PV-02 连续取流稳定性验证报告（脱敏） ===",
            f"输入类型 / 来源  : {self.source_kind} / {self.source_redacted}",
            f"起止时间         : {self.started_at} ~ {self.ended_at}",
            f"目标时长 / 实测  : {self.target_duration_s:.1f}s / {self.elapsed_s:.2f}s（退出原因: {self.exit_reason}）",
            f"分辨率           : {self.width}x{self.height}",
            f"总读取帧 / 抽样  : {self.total_frames_read} 帧 / {self.sampled_frames} 抽样帧",
            f"平均帧率         : 读取 {self.avg_read_fps:.2f} fps | 抽样 {self.avg_sampled_fps:.2f} fps",
            f"最长无帧间隔     : {self.max_frame_gap_s:.3f}s",
            f"主动重启验证     : {restart_desc}",
            f"异常断流与重连   : 断流 {self.disconnect_count} 次 / 恢复 {self.reconnect_count} 次 -> {auto_desc}",
            f"证据说明         : {self.evidence_note}",
        ]
        if self.report_path:
            lines.append(f"脱敏 JSON 报告   : {self.report_path}")
        return "\n".join(lines)


def _build_evidence_note(source_kind: str, source_redacted: str, elapsed_s: float) -> str:
    if source_kind == "file":
        return "离线视频文件验证（不等同于小米 MJSXJ15CM 真机 RTSP 稳定性）"
    if "127.0.0.1" in source_redacted and elapsed_s < 1800.0:
        return "本机 RTSP 流短时验证（未满 30 分钟，真机长稳待进一步实测）"
    if "127.0.0.1" in source_redacted:
        return "本机 RTSP 30 分钟连续取流验证完成（请结合设备型号核对是否为实机 petcam）"
    return "RTSP 实时流验证记录"


def run_soak_test(
    config: SoakTestConfig,
    project_root: str | Path | None = None,
    capture_factory: Callable[[str, str, str], CaptureLike] | None = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    stop_event: threading.Event | None = None,
    save_report: bool = True,
) -> SoakTestReport:
    """执行 PV-02 连续取流、可选主动重启验证与断流重连统计。"""
    if config.duration_s <= 0:
        raise ValueError("duration_s 必须大于 0")
    if not config.source:
        raise ValueError("必须提供 --source 视频文件或 RTSP 地址")

    root = Path(project_root).resolve() if project_root else Path.cwd().resolve()
    tz = ZoneInfo(config.timezone)
    clk = clock or time.monotonic
    kind = infer_source_kind(config.source, config.source_kind)
    redacted = redact_source_uri(config.source, project_root=root)

    started_iso = datetime.now(tz).isoformat(timespec="seconds")
    run_start_c = clk()

    local_stop = stop_event or threading.Event()
    exit_reason = "duration_elapsed"

    # 仅在主线程注册信号处理器，避免单元测试子线程触发 ValueError
    prev_sigint = None
    prev_sigterm = None
    installed_signals = False
    if threading.current_thread() is threading.main_thread():
        def _handle_sig(signum: int, _frame: Any) -> None:
            nonlocal exit_reason
            sig_name = signal.Signals(signum).name
            exit_reason = f"signal_{sig_name}"
            local_stop.set()

        prev_sigint = signal.getsignal(signal.SIGINT)
        prev_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
        installed_signals = True

    total_frames_read = 0
    sampled_frames = 0
    max_frame_gap_s = 0.0
    width = 0
    height = 0
    disconnect_count = 0
    reconnect_count = 0
    reconnect_durations_s: list[float] = []
    frames_after_reconnect = 0
    completed_normally = True

    restart_verified: bool | None = None
    restart_reconnect_s: float | None = None

    def _make_reader(phase_duration_s: float) -> VideoStreamReader:
        src_cfg = SourceConfig(
            kind=kind,
            uri=config.source,
            rtsp_transport=config.rtsp_transport,
            sample_fps=config.sample_fps,
            timezone=config.timezone,
            stall_timeout_s=config.stall_timeout_s,
            reconnect_initial_delay_s=config.reconnect_initial_delay_s,
            reconnect_max_delay_s=config.reconnect_max_delay_s,
            max_reconnect_attempts=config.max_reconnect_attempts,
        )
        return VideoStreamReader(
            config=src_cfg,
            capture_factory=capture_factory,
            clock=clk,
            sleep_fn=sleep_fn,
            max_runtime_s=phase_duration_s,
        )

    def _run_phase(
        phase_duration_s: float,
        is_post_restart: bool = False,
        restart_started_c: float | None = None,
    ) -> None:
        nonlocal total_frames_read, sampled_frames, max_frame_gap_s, width, height
        nonlocal disconnect_count, reconnect_count, frames_after_reconnect
        nonlocal restart_verified, restart_reconnect_s, exit_reason, completed_normally

        reader = _make_reader(phase_duration_s)
        saw_reconnect_in_phase = False
        got_frame_in_phase = False
        phase_start_c = clk()
        gen = reader.iter_events()
        try:
            for ev in gen:
                if local_stop.is_set():
                    if exit_reason == "duration_elapsed":
                        exit_reason = "stop_requested"
                    break

                if ev.kind == "reconnected":
                    saw_reconnect_in_phase = True
                elif ev.kind == "frame":
                    got_frame_in_phase = True
                    if saw_reconnect_in_phase:
                        frames_after_reconnect += 1
                    if is_post_restart and restart_verified is None:
                        restart_verified = True
                        if restart_started_c is not None:
                            restart_reconnect_s = max(0.0, clk() - restart_started_c)
                    # 离线文件模式下按视频时间戳控制分段时长，便于验证主动重启
                    if kind == "file" and ev.timestamp_s + 1e-6 >= phase_duration_s:
                        break

                if kind == "rtsp" and (clk() - phase_start_c) >= phase_duration_s:
                    break
        finally:
            gen.close()

        st = reader.stats
        total_frames_read += st.total_frames_read
        sampled_frames += st.sampled_frames
        max_frame_gap_s = max(max_frame_gap_s, st.max_frame_gap_s)
        if st.width > 0:
            width = st.width
        if st.height > 0:
            height = st.height
        disconnect_count += st.disconnect_count
        reconnect_count += st.reconnect_count
        reconnect_durations_s.extend(st.reconnect_durations_s)
        if not st.completed_normally and not local_stop.is_set() and kind == "rtsp":
            completed_normally = False
        if is_post_restart and not got_frame_in_phase:
            restart_verified = False

    try:
        if config.verify_restart:
            split_s = (
                float(config.restart_at_s)
                if config.restart_at_s is not None
                else max(0.5, config.duration_s * 0.5)
            )
            split_s = min(max(0.2, split_s), max(0.2, config.duration_s - 0.2)) if config.duration_s > 0.4 else config.duration_s * 0.5
            phase2_s = max(0.2, config.duration_s - split_s)

            # 第一阶段：连续读取至主动重启时间点，随后彻底关闭采集连接
            _run_phase(split_s, is_post_restart=False)

            if not local_stop.is_set():
                # 主动重建全新的 VideoStreamReader 连接，记录重连耗时
                restart_started_c = clk()
                _run_phase(phase2_s, is_post_restart=True, restart_started_c=restart_started_c)
            else:
                restart_verified = False
        else:
            _run_phase(config.duration_s, is_post_restart=False)
    finally:
        if installed_signals:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    elapsed_s = max(0.0, clk() - run_start_c)
    ended_iso = datetime.now(tz).isoformat(timespec="seconds")

    if kind == "file" and exit_reason == "duration_elapsed" and elapsed_s < config.duration_s:
        exit_reason = "source_eof"

    # 严格遵守证据纪律：只有实际发生过异常断流并自动恢复后继续收到有效帧，才标记为 True
    if disconnect_count > 0 and reconnect_count > 0 and frames_after_reconnect > 0:
        auto_reconnect_verified = True
        auto_reconnect_note = "已实测发生异常断流并完成自动重连恢复取流"
    elif disconnect_count > 0:
        auto_reconnect_verified = False
        auto_reconnect_note = "运行期间发生断流，但未完成自动恢复或恢复后未收到有效帧"
    else:
        auto_reconnect_verified = False
        auto_reconnect_note = "未发生断流，自动重连待实测"

    avg_read_fps = (total_frames_read / elapsed_s) if elapsed_s > 0 else 0.0
    avg_sampled_fps = (sampled_frames / elapsed_s) if elapsed_s > 0 else 0.0

    report = SoakTestReport(
        started_at=started_iso,
        ended_at=ended_iso,
        source_kind=kind,
        source_redacted=redacted,
        target_duration_s=config.duration_s,
        elapsed_s=elapsed_s,
        total_frames_read=total_frames_read,
        sampled_frames=sampled_frames,
        avg_read_fps=avg_read_fps,
        avg_sampled_fps=avg_sampled_fps,
        max_frame_gap_s=max_frame_gap_s,
        width=width,
        height=height,
        disconnect_count=disconnect_count,
        reconnect_count=reconnect_count,
        reconnect_durations_s=reconnect_durations_s,
        frames_after_reconnect=frames_after_reconnect,
        auto_reconnect_verified=auto_reconnect_verified,
        auto_reconnect_note=auto_reconnect_note,
        verify_restart_requested=config.verify_restart,
        restart_verified=restart_verified,
        restart_reconnect_s=restart_reconnect_s,
        completed_normally=completed_normally,
        exit_reason=exit_reason,
        evidence_note=_build_evidence_note(kind, redacted, elapsed_s),
    )

    if save_report:
        safe_dir = ensure_relative_path(config.report_dir or "private/reports", root)
        out_dir = (root / safe_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        ts_slug = datetime.now(tz).strftime("%Y%m%d_%H%M%S")
        filename = f"soak_{ts_slug}.json"
        out_abs = out_dir / filename
        report.report_path = ensure_relative_path(f"{safe_dir}/{filename}", root)
        out_abs.write_text(
            json.dumps(report.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return report
