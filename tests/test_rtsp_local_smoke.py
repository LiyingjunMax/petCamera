"""本地模拟 RTSP 流端到端冒烟测试（验证 verify_stream.sh 与 VideoStreamReader RTSP TCP 代码路径）。

说明：
- 本测试仅使用本机 127.0.0.1 随机空闲端口与本地 bin/go2rtc + ffmpeg 合成测试源，
  证明 RTSP TCP 取流脚本与采集器参数本身无缺陷（证据级别：模拟输入/本地测试流通过）。
- 小米 MJSXJ15CM 实机流仍保持“真机待验证”。
- 测试结束后通过 finally 强制清理子进程，不留驻任何后台进程。
"""

from __future__ import annotations

import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from petvision.config import SourceConfig
from petvision.stream import VideoStreamReader


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _alloc_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_port_open(port: int, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.2)
            if s.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.1)
    return False


def test_local_go2rtc_rtsp_tcp_verify_script_and_reader(tmp_path: Path) -> None:
    go2rtc_bin = PROJECT_ROOT / "bin" / "go2rtc"
    ffmpeg_bin = shutil.which("ffmpeg")
    if not go2rtc_bin.exists() or not ffmpeg_bin:
        pytest.skip("缺少本地 bin/go2rtc 或 ffmpeg，跳过本地 RTSP 冒烟测试")

    api_port = _alloc_free_port()
    rtsp_port = _alloc_free_port()
    cfg_file = tmp_path / "go2rtc_test.yaml"
    cfg_file.write_text(
        (
            f'api:\n  listen: "127.0.0.1:{api_port}"\n'
            f'rtsp:\n  listen: "127.0.0.1:{rtsp_port}"\n'
            "streams:\n"
            "  petcam:\n"
            f'    - "exec:{ffmpeg_bin} -hide_banner -re -f lavfi -i testsrc2=size=320x240:rate=10 '
            '-c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p -g 10 -f rtsp {output}"\n'
        ),
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [str(go2rtc_bin), "-config", str(cfg_file)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert _wait_port_open(rtsp_port, timeout_s=6.0), "本地测试 go2rtc RTSP 端口未就绪"
        stream_uri = f"rtsp://127.0.0.1:{rtsp_port}/petcam"

        # 1. 验证 scripts/verify_stream.sh（录制 3 秒无声 sample.mkv 并完整重解码校验）
        res = subprocess.run(
            ["bash", str(PROJECT_ROOT / "scripts" / "verify_stream.sh"), stream_uri, "3"],
            cwd=str(PROJECT_ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=30,
            check=False,
        )
        assert res.returncode == 0, f"verify_stream.sh 失败:\n{res.stdout}"
        assert "音轨数量      : 0" in res.stdout
        assert "结论          : 通过" in res.stdout

        # 2. 验证 VideoStreamReader(kind="rtsp") 通过 RTSP TCP 读取本地实时流
        reader = VideoStreamReader(
            SourceConfig(
                kind="rtsp",
                uri=stream_uri,
                rtsp_transport="tcp",
                sample_fps=2.0,
                timezone="Asia/Shanghai",
                max_reconnect_attempts=1,
            ),
            max_runtime_s=6.0,
        )
        events = list(reader.iter_events())
        frame_events = [e for e in events if e.kind == "frame"]
        assert len(frame_events) >= 2
        assert reader.stats.width == 320
        assert reader.stats.height == 240
        assert all("+08:00" in e.time_label for e in frame_events)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=5)
        # 清理本次测试在 private/tests/ 产生的临时验收目录（保持工作区整洁）
        private_tests = PROJECT_ROOT / "private" / "tests"
        if private_tests.exists():
            shutil.rmtree(private_tests, ignore_errors=True)
