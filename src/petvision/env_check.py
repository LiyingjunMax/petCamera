"""PV-01 开发环境、局域网与硬件解码能力一键核查模块。"""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def _run_quick(cmd: list[str], timeout: float = 5.0) -> tuple[int, str]:
    """执行只读探测命令，返回 (退出码, 输出文本)。"""
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, "timeout"
    except Exception as exc:  # pragma: no cover - 防御性分支
        return 1, str(exc)


def _redact_ipv4(ip_str: str) -> str:
    """对局域网 IPv4 地址脱敏（如 192.168.0.x），不泄露具体主机位。"""
    try:
        ip_obj = ipaddress.IPv4Address(ip_str)
        parts = ip_str.split(".")
        if ip_obj.is_loopback:
            return ip_str
        return f"{parts[0]}.{parts[1]}.{parts[2]}.x"
    except ValueError:
        return "redacted"


def _read_cpu_model() -> str:
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.exists():
        for line in cpuinfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.lower().startswith("model name"):
                return line.split(":", 1)[1].strip()
    return platform.processor() or "unknown"


def _read_memory_info() -> dict[str, float]:
    meminfo = Path("/proc/meminfo")
    values_kb: dict[str, int] = {}
    if meminfo.exists():
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            match = re.match(r"^(\w+):\s+(\d+)\s+kB", line)
            if match:
                values_kb[match.group(1)] = int(match.group(2))
    return {
        "mem_total_mib": round(values_kb.get("MemTotal", 0) / 1024.0, 1),
        "mem_available_mib": round(values_kb.get("MemAvailable", 0) / 1024.0, 1),
        "swap_total_mib": round(values_kb.get("SwapTotal", 0) / 1024.0, 1),
        "swap_free_mib": round(values_kb.get("SwapFree", 0) / 1024.0, 1),
    }


def _check_dri() -> dict[str, Any]:
    dri_dir = Path("/dev/dri")
    if not dri_dir.exists():
        return {"present": False, "devices": [], "render_readable": False}
    devices = sorted(p.name for p in dri_dir.iterdir() if p.name.startswith(("card", "render")))
    render_node = dri_dir / "renderD128"
    return {
        "present": bool(devices),
        "devices": devices,
        "render_readable": bool(render_node.exists() and os.access(render_node, os.R_OK | os.W_OK)),
    }


def _check_ffmpeg() -> dict[str, Any]:
    ffmpeg_path = shutil.which("ffmpeg")
    ffprobe_path = shutil.which("ffprobe")
    version_line = ""
    decoders: list[str] = []
    hwaccels: list[str] = []

    if ffmpeg_path:
        rc, out = _run_quick([ffmpeg_path, "-version"])
        if rc == 0 and out:
            version_line = out.splitlines()[0]
        rc_dec, out_dec = _run_quick([ffmpeg_path, "-hide_banner", "-decoders"])
        if rc_dec == 0:
            for name in ("h264", "hevc", "h264_qsv", "hevc_qsv", "h264_v4l2m2m", "hevc_v4l2m2m"):
                if re.search(rf"\b{name}\b", out_dec):
                    decoders.append(name)
        rc_hw, out_hw = _run_quick([ffmpeg_path, "-hide_banner", "-hwaccels"])
        if rc_hw == 0:
            in_list = False
            for line in out_hw.splitlines():
                token = line.strip()
                if token.lower().startswith("hardware acceleration methods"):
                    in_list = True
                    continue
                if in_list and token:
                    hwaccels.append(token)

    return {
        "ffmpeg_found": bool(ffmpeg_path),
        "ffmpeg_path": ffmpeg_path or "",
        "ffprobe_found": bool(ffprobe_path),
        "ffprobe_path": ffprobe_path or "",
        "version": version_line,
        "video_decoders": decoders,
        "hevc_supported": "hevc" in decoders,
        "h264_supported": "h264" in decoders,
        "hwaccels": hwaccels,
    }


def _check_go2rtc(project_root: Path) -> dict[str, Any]:
    local_bin = project_root / "bin" / "go2rtc"
    system_bin = shutil.which("go2rtc")
    chosen: str | None = None
    source = "missing"
    if local_bin.exists() and os.access(local_bin, os.X_OK):
        chosen = str(local_bin)
        source = "workspace_bin"
    elif system_bin:
        chosen = system_bin
        source = "system_path"

    version_text = ""
    if chosen:
        rc, out = _run_quick([chosen, "-version"])
        if rc == 0:
            version_text = out.splitlines()[0] if out else ""
    return {
        "found": chosen is not None,
        "source": source,
        "path": str(Path(chosen).relative_to(project_root)) if chosen and source == "workspace_bin" else (chosen or ""),
        "version": version_text,
    }


def _check_docker() -> dict[str, Any]:
    docker_path = shutil.which("docker")
    if not docker_path:
        return {"cli_found": False, "version": "", "daemon_accessible": False, "note": "未安装 docker CLI"}
    _, ver = _run_quick([docker_path, "--version"])
    rc_info, info_out = _run_quick([docker_path, "info", "--format", "{{.ServerVersion}}"])
    accessible = rc_info == 0
    note = f"Docker Daemon {info_out}" if accessible else "当前非 root 用户无 /var/run/docker.sock 访问权限"
    return {
        "cli_found": True,
        "version": ver,
        "daemon_accessible": accessible,
        "note": note,
    }


def _check_lan() -> dict[str, Any]:
    rc, out = _run_quick(["ip", "-4", "-o", "addr", "show"])
    interfaces: list[dict[str, str]] = []
    home_lan_detected = False
    if rc == 0:
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4:
                iface = parts[1]
                cidr = parts[3]
                ip_part = cidr.split("/")[0]
                prefix = cidr.split("/")[1] if "/" in cidr else "32"
                try:
                    ip_obj = ipaddress.IPv4Address(ip_part)
                except ValueError:
                    continue
                if ip_obj.is_loopback:
                    continue
                # 仅记录物理或主要私有局域网网段，脱敏展示
                if iface.startswith(("eth", "en", "wl", "bond", "br0")):
                    redacted = f"{_redact_ipv4(ip_part)}/{prefix}"
                    interfaces.append({"interface": iface, "subnet_redacted": redacted})
                    if ip_obj.is_private:
                        home_lan_detected = True
    return {
        "home_lan_detected": home_lan_detected,
        "lan_interfaces_redacted": interfaces,
    }


def _check_python_deps(project_root: Path) -> dict[str, Any]:
    pkgs: dict[str, str] = {}
    for mod_name in ("cv2", "onnxruntime", "numpy", "yaml", "pytest"):
        try:
            mod = __import__(mod_name)
            pkgs[mod_name] = getattr(mod, "__version__", "installed")
        except ImportError:
            pkgs[mod_name] = "missing"
    model_file = project_root / "models" / "yolox_tiny.onnx"
    return {
        "python_version": platform.python_version(),
        "executable": sys.executable,
        "in_venv": sys.prefix != sys.base_prefix,
        "packages": pkgs,
        "default_model_present": model_file.exists(),
        "default_model_path": "models/yolox_tiny.onnx",
    }


def collect_environment_report(project_root: str | Path | None = None) -> dict[str, Any]:
    """收集 PV-01 全量环境检查报告（已脱敏，不含敏感 IP 或凭据）。"""
    root = Path(project_root).resolve() if project_root else Path.cwd().resolve()
    disk = shutil.disk_usage(root)
    top_entries = sorted(p.name for p in root.iterdir()) if root.exists() else []

    return {
        "workspace": {
            "entries_count": len(top_entries),
            "top_entries": top_entries,
            "has_git_dir": (root / ".git").exists(),
        },
        "host": {
            "hostname": platform.node(),
            "system": platform.system(),
            "release": platform.release(),
            "architecture": platform.machine(),
            "cpu_model": _read_cpu_model(),
            "cpu_cores": os.cpu_count() or 1,
            "memory": _read_memory_info(),
            "disk": {
                "total_gib": round(disk.total / (1024**3), 1),
                "free_gib": round(disk.free / (1024**3), 1),
            },
        },
        "hardware_decode": _check_dri(),
        "python": _check_python_deps(root),
        "ffmpeg": _check_ffmpeg(),
        "go2rtc": _check_go2rtc(root),
        "docker": _check_docker(),
        "network": _check_lan(),
    }


def format_environment_report_zh(report: dict[str, Any]) -> str:
    """将环境报告格式化为中文可读文本。"""
    host = report["host"]
    mem = host["memory"]
    disk = host["disk"]
    dri = report["hardware_decode"]
    py = report["python"]
    ff = report["ffmpeg"]
    go2rtc = report["go2rtc"]
    docker = report["docker"]
    net = report["network"]

    lan_desc = (
        ", ".join(f"{i['interface']}({i['subnet_redacted']})" for i in net["lan_interfaces_redacted"])
        if net["lan_interfaces_redacted"]
        else "未检测到物理局域网网卡"
    )
    pkgs_desc = ", ".join(f"{k}={v}" for k, v in py["packages"].items())

    lines = [
        "=== PetVision PV-01 环境核查报告 ===",
        f"主机与系统  : {host['hostname']} | {host['system']} {host['release']} ({host['architecture']})",
        f"CPU         : {host['cpu_model']} ({host['cpu_cores']} 核)",
        f"内存与交换  : 总内存 {mem['mem_total_mib']} MiB (可用 {mem['mem_available_mib']} MiB) | Swap {mem['swap_total_mib']} MiB (空闲 {mem['swap_free_mib']} MiB)",
        f"磁盘空间    : 可用 {disk['free_gib']} GiB / 总计 {disk['total_gib']} GiB",
        f"局域网状态  : {'已在家庭私网' if net['home_lan_detected'] else '未确认家庭私网'} ({lan_desc})",
        f"硬件编解码  : /dev/dri={'存在 ' + ','.join(dri['devices']) if dri['present'] else '无'} | 当前用户可读renderD128={'是' if dri['render_readable'] else '否（容器/赋权后可用）'}",
        f"Docker      : {docker['version'] if docker['cli_found'] else '未安装'} | 当前用户可用={'是' if docker['daemon_accessible'] else '否'} ({docker['note']})",
        f"Python 环境 : {py['python_version']} ({'虚拟环境' if py['in_venv'] else '系统环境'}) | 依赖: {pkgs_desc}",
        f"默认模型    : {'已就绪' if py['default_model_present'] else '未下载'} ({py['default_model_path']})",
        f"FFmpeg      : {'已安装' if ff['ffmpeg_found'] else '缺失'} | {ff['version'] or 'N/A'}",
        f"视频解码器  : H264={'支持' if ff['h264_supported'] else '不支持'} | HEVC={'支持' if ff['hevc_supported'] else '不支持'} | 硬件后端: {', '.join(ff['hwaccels']) or '无'}",
        f"go2rtc      : {'已就绪' if go2rtc['found'] else '缺失'} ({go2rtc['source']} | {go2rtc['version'] or 'N/A'})",
    ]
    return "\n".join(lines)


def main_check_env(as_json: bool = False, project_root: str | Path | None = None) -> int:
    report = collect_environment_report(project_root=project_root)
    if as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_environment_report_zh(report))
    return 0
