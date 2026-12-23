"""配置加载校验、相对路径红线与 PV-01 环境检查脱敏测试。"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from petvision.config import ensure_relative_path, load_config
from petvision.env_check import collect_environment_report, format_environment_report_zh


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_load_example_config_and_defaults() -> None:
    cfg = load_config(PROJECT_ROOT / "configs" / "petvision.example.yaml", project_root=PROJECT_ROOT)
    assert cfg.source.kind == "rtsp"
    assert cfg.source.rtsp_transport == "tcp"
    assert cfg.source.sample_fps == 2.0
    assert cfg.source.analysis_max_width == 960
    assert cfg.source.decode_threads == 2
    assert cfg.source.hevc_keyframe_grace_s == 5.0
    cfg.source.decode_threads = -1
    with pytest.raises(ValueError, match="decode_threads"):
        cfg.validate()
    cfg.source.decode_threads = 2
    assert cfg.events.confirm_seconds == 3.0
    assert cfg.events.leave_seconds == 10.0
    assert cfg.clips.duration_s == 10.0
    assert cfg.clips.disable_audio is True
    assert cfg.clips.max_width == 1280
    assert cfg.clips.preset == "ultrafast"
    assert cfg.clips.crf == 26
    assert cfg.clips.ring_buffer_enabled is True
    assert cfg.clips.ring_buffer_seconds == 12.0
    assert cfg.clips.ring_buffer_fps == 5.0
    assert cfg.clips.ring_buffer_max_width == 960
    assert cfg.clips.ring_buffer_jpeg_quality == 80
    assert cfg.clips.ring_buffer_max_mb == 24.0
    assert cfg.review_web.host == "127.0.0.1"


def test_ensure_relative_path_rejects_absolute_and_traversal() -> None:
    assert ensure_relative_path("data/clips/ev_1.mp4") == "data/clips/ev_1.mp4"
    assert ensure_relative_path("./data/petvision.db") == "data/petvision.db"
    assert ensure_relative_path("") == ""

    with pytest.raises(ValueError):
        ensure_relative_path("/etc/passwd")
    with pytest.raises(ValueError):
        ensure_relative_path("../outside/clip.mp4")
    with pytest.raises(ValueError):
        ensure_relative_path("data/../../escape.mp4")


def test_env_check_redacts_lan_ip() -> None:
    report = collect_environment_report(project_root=PROJECT_ROOT)
    text = format_environment_report_zh(report)
    assert "PetVision PV-01" in text
    assert report["ffmpeg"]["ffmpeg_found"] is True
    assert report["ffmpeg"]["h264_supported"] is True
    assert report["ffmpeg"]["hevc_supported"] is True
    # 核验不会泄露具体 192.168.x.<具体主机位> 地址
    assert not re.search(r"192\.168\.\d+\.\d+", text)
    for iface in report["network"]["lan_interfaces_redacted"]:
        assert iface["subnet_redacted"].endswith(".x/24") or ".x/" in iface["subnet_redacted"]
