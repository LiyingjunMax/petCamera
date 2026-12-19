"""PV-02 连续取流压测、主动重启重连与断流自动恢复证据真实性测试 (`petvision soak-test`)。"""

from __future__ import annotations

import json
from pathlib import Path
import re

import cv2
import numpy as np

from petvision.cli import main as cli_main
from petvision.soak import SoakTestConfig, redact_source_uri, run_soak_test


class _MockCapture:
    """可控 RTSP 采集桩：支持自定义帧数、帧间隔、断流及释放追踪。"""

    def __init__(
        self,
        frames_to_emit: int,
        clock_ref: list[float],
        step_s: float = 0.5,
        opened: bool = True,
        open_delay_s: float = 0.0,
        released_log: list[int] | None = None,
        session_id: int = 0,
    ) -> None:
        self._left = frames_to_emit
        self._clock_ref = clock_ref
        self._step_s = step_s
        self._opened = opened
        self._released_log = released_log
        self._session_id = session_id
        self._frame = np.zeros((180, 320, 3), dtype=np.uint8)
        if open_delay_s > 0:
            self._clock_ref[0] += open_delay_s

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
            return 320.0
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 180.0
        return 0.0

    def release(self) -> None:
        if self._opened and self._released_log is not None:
            self._released_log.append(self._session_id)
        self._opened = False


def test_soak_stable_stream_with_active_restart_keeps_auto_reconnect_false(tmp_path: Path) -> None:
    """无异常断流时即使完成 --verify-restart，auto_reconnect_verified 仍必须为 False。"""
    clock_now = [1000.0]
    released_sessions: list[int] = []
    created_count = [0]

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    def factory(_kind: str, _uri: str, _transport: str):
        sid = created_count[0]
        created_count[0] += 1
        # 第二次（主动重启后）模拟 0.3s 重连建链耗时
        open_delay = 0.3 if sid == 1 else 0.0
        return _MockCapture(
            frames_to_emit=50,
            clock_ref=clock_now,
            step_s=0.5,
            opened=True,
            open_delay_s=open_delay,
            released_log=released_sessions,
            session_id=sid,
        )

    cfg = SoakTestConfig(
        source="rtsp://admin:pass123@192.168.0.105:8554/petcam",
        duration_s=10.0,
        verify_restart=True,
        restart_at_s=5.0,
        sample_fps=2.0,
    )
    report = run_soak_test(
        cfg,
        project_root=tmp_path,
        capture_factory=factory,
        clock=fake_clock,
        sleep_fn=fake_sleep,
        save_report=True,
    )

    # 1. 两个阶段的连接均被创建与释放
    assert created_count[0] == 2
    assert released_sessions == [0, 1]
    assert report.total_frames_read >= 18
    assert report.sampled_frames >= 18
    assert report.max_frame_gap_s >= 0.5
    assert report.verify_restart_requested is True
    assert report.restart_verified is True
    assert report.restart_reconnect_s is not None and report.restart_reconnect_s >= 0.3

    # 2. 严格证据纪律：无异常断流 -> auto_reconnect_verified 必须为 False
    assert report.disconnect_count == 0
    assert report.reconnect_count == 0
    assert report.auto_reconnect_verified is False
    assert "未发生断流，自动重连待实测" in report.auto_reconnect_note

    # 3. 脱敏与报告落盘检查
    assert report.source_redacted == "rtsp://***@192.168.0.x:8554/petcam"
    summary = report.format_summary_zh()
    assert "pass123" not in summary
    assert not re.search(r"192\.168\.0\.105", summary)
    report_abs = tmp_path / report.report_path
    assert report_abs.exists()
    data = json.loads(report_abs.read_text(encoding="utf-8"))
    assert data["auto_reconnect_verified"] is False
    assert data["restart_verified"] is True


def test_soak_real_disconnect_and_recovery_marks_auto_reconnect_true(tmp_path: Path) -> None:
    """运行期间实际发生异常断流并自动恢复后继续收到有效帧时，auto_reconnect_verified 为 True。"""
    clock_now = [2000.0]

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    # 会话 1：读 4 帧后断流；会话 2：重连打开失败；会话 3：重连成功并继续稳定出帧
    sessions = [
        _MockCapture(4, clock_now, step_s=0.5, opened=True),
        _MockCapture(0, clock_now, step_s=0.5, opened=False),
        _MockCapture(20, clock_now, step_s=0.5, opened=True),
    ]
    idx = [0]

    def factory(_kind: str, _uri: str, _transport: str):
        cur = sessions[min(idx[0], len(sessions) - 1)]
        idx[0] += 1
        return cur

    cfg = SoakTestConfig(
        source="rtsp://127.0.0.1:8554/petcam",
        duration_s=10.0,
        verify_restart=False,
        sample_fps=2.0,
        reconnect_initial_delay_s=1.0,
        reconnect_max_delay_s=4.0,
    )
    report = run_soak_test(
        cfg,
        project_root=tmp_path,
        capture_factory=factory,
        clock=fake_clock,
        sleep_fn=fake_sleep,
        save_report=False,
    )

    assert report.disconnect_count >= 1
    assert report.reconnect_count >= 1
    assert report.frames_after_reconnect >= 1
    assert report.auto_reconnect_verified is True
    assert report.max_frame_gap_s >= 3.0
    assert "自动重连通过" in report.format_summary_zh()


def test_soak_disconnect_without_recovery_stays_false(tmp_path: Path) -> None:
    """发生断流但重连全部失败时，auto_reconnect_verified 必须保持 False。"""
    clock_now = [3000.0]

    def fake_clock() -> float:
        return clock_now[0]

    def fake_sleep(dt: float) -> None:
        clock_now[0] += dt

    sessions = [
        _MockCapture(3, clock_now, step_s=0.5, opened=True),
        _MockCapture(0, clock_now, step_s=0.5, opened=False),
        _MockCapture(0, clock_now, step_s=0.5, opened=False),
    ]
    idx = [0]

    def factory(_kind: str, _uri: str, _transport: str):
        cur = sessions[min(idx[0], len(sessions) - 1)]
        idx[0] += 1
        return cur

    cfg = SoakTestConfig(
        source="rtsp://127.0.0.1:8554/petcam",
        duration_s=30.0,
        max_reconnect_attempts=2,
        reconnect_initial_delay_s=1.0,
    )
    report = run_soak_test(
        cfg,
        project_root=tmp_path,
        capture_factory=factory,
        clock=fake_clock,
        sleep_fn=fake_sleep,
        save_report=False,
    )

    assert report.disconnect_count >= 1
    assert report.reconnect_count == 0
    assert report.auto_reconnect_verified is False


def test_soak_cli_with_local_video_file_and_redaction(tmp_path: Path) -> None:
    # 生成 4 秒离线测试视频，验证 CLI soak-test + --verify-restart + 脱敏
    vid = tmp_path / "sample.mp4"
    writer = cv2.VideoWriter(str(vid), cv2.VideoWriter_fourcc(*"mp4v"), 10.0, (160, 120))
    assert writer.isOpened()
    for i in range(40):
        writer.write(np.full((120, 160, 3), (i * 5) % 255, dtype=np.uint8))
    writer.release()

    assert redact_source_uri("rtsp://127.0.0.1:8554/petcam") == "rtsp://127.0.0.1:8554/petcam"
    assert redact_source_uri("rtsp://user:pw@192.168.1.88:554/live") == "rtsp://***@192.168.1.x:554/live"

    rc = cli_main(
        [
            "--project-root",
            str(tmp_path),
            "soak-test",
            "--source",
            str(vid),
            "--duration-s",
            "3",
            "--verify-restart",
            "--json",
        ]
    )
    assert rc == 0
    reports = list((tmp_path / "private" / "reports").glob("soak_*.json"))
    assert len(reports) == 1
    payload = json.loads(reports[0].read_text(encoding="utf-8"))
    assert payload["source_kind"] == "file"
    assert payload["restart_verified"] is True
    assert payload["auto_reconnect_verified"] is False
