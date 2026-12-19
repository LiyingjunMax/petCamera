#!/usr/bin/env python3
"""PV-04 七类带标注验证样本 + 机位偏移告警评测脚本。

严格覆盖交接文档第 6 节与首轮验收要求的全部 7 类核心样本：
  1. 空画面 -> 预期 0 条
  2. 短暂路过（停留 2 秒不记）-> 预期 0 条
  3. 单宠正常停留 >= 3 秒 -> 预期 1 条（含 10 秒无声片段可解码校验）
  4. 遮挡后重现（遮挡 5 秒仍合并为 1 条）-> 预期 1 条（0 重复拆分）
  5. 离开再进入（离开 12 秒后再次停留形成 2 条）-> 预期 2 条
  6. 猫狗同框 + 同类双猫同框 -> 预期猫 1 条(max_count=2) + 狗 1 条(max_count=1)
  7. 视频断流（到访进行中断流）-> 预期 1 条(status='interrupted')，绝不误判为正常离开
  附加：机位大幅偏移 -> 自动暂停区域统计并输出告警

用法：
  .venv/bin/python scripts/evaluate_samples.py [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from petvision.clips import verify_clip_decodable
from petvision.config import PetVisionConfig
from petvision.detector import ReplayDetector, ReplayTrackSpan
from petvision.pipeline import PetVisionPipeline


# 食盆区域归一化多边形：x in [0.20, 0.80], y in [0.45, 0.95]
IN_ZONE_BOX_1 = (0.35, 0.50, 0.55, 0.85)  # 底边中点 (0.45, 0.85) -> 在区域内
IN_ZONE_BOX_2 = (0.55, 0.52, 0.72, 0.88)  # 底边中点 (0.635, 0.88) -> 在区域内
IN_ZONE_DOG = (0.25, 0.48, 0.45, 0.90)  # 底边中点 (0.35, 0.90) -> 在区域内


def _make_blank_video(path: Path, duration_s: float, fps: int = 4, size: tuple[int, int] = (320, 180)) -> None:
    """生成轻量静态背景离线视频文件（用于样本回放与片段截取验证）。"""
    w, h = size
    fourcc = cv2.VideoWriter_fourcc(*"mp4v")
    writer = cv2.VideoWriter(str(path), fourcc, float(fps), (w, h))
    if not writer.isOpened():
        raise RuntimeError(f"无法创建合成视频: {path}")
    # 绘制固定网格背景（含食盆框线），避免全黑帧导致测试不直观
    base = np.full((h, w, 3), 210, dtype=np.uint8)
    cv2.rectangle(base, (int(w * 0.2), int(h * 0.45)), (int(w * 0.8), int(h * 0.95)), (80, 140, 80), 2)
    total_frames = int(round(duration_s * fps))
    for i in range(total_frames):
        frame = base.copy()
        cv2.putText(frame, f"t={i / fps:.1f}s", (10, 24), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (40, 40, 40), 1)
        writer.write(frame)
    writer.release()


class _InterruptingRtspStub:
    """模拟实时流：先正常输出 frames_before_drop 帧，随后发生断流。"""

    def __init__(self, frames_before_drop: int, step_s: float, clock_state: list[float]) -> None:
        self._remaining = frames_before_drop
        self._step_s = step_s
        self._clock_state = clock_state
        self._opened = True
        self._base = np.full((180, 320, 3), 205, dtype=np.uint8)

    def isOpened(self) -> bool:
        return self._opened

    def read(self) -> tuple[bool, np.ndarray | None]:
        if self._remaining <= 0:
            return False, None
        self._remaining -= 1
        self._clock_state[0] += self._step_s
        return True, self._base.copy()

    def get(self, prop_id: int) -> float:
        if prop_id == cv2.CAP_PROP_FPS:
            return 2.0
        if prop_id == cv2.CAP_PROP_FRAME_WIDTH:
            return 320.0
        if prop_id == cv2.CAP_PROP_FRAME_HEIGHT:
            return 180.0
        return 0.0

    def release(self) -> None:
        self._opened = False


@dataclass
class SampleEvalRow:
    sample_id: int
    name: str
    expected_count: int
    actual_count: int
    correct: int
    false_negative: int
    false_positive: int
    duplicate_splits: int
    passed: bool
    detail: str


def run_all_samples() -> dict[str, Any]:
    """执行全部 7 类带标注样本 + 机位大幅偏移附加样本评测。"""
    rows: list[SampleEvalRow] = []

    with tempfile.TemporaryDirectory(prefix="petvision_eval_") as tmp:
        root = Path(tmp)

        def run_file_case(
            case_name: str,
            duration_s: float,
            spans: list[ReplayTrackSpan],
            enable_clips: bool = False,
        ):
            vid = root / f"{case_name}.mp4"
            _make_blank_video(vid, duration_s=duration_s, fps=4)
            cfg = PetVisionConfig(project_root=root / case_name)
            cfg.project_root.mkdir(parents=True, exist_ok=True)
            cfg.source.kind = "file"
            cfg.source.uri = str(vid)
            cfg.source.sample_fps = 2.0
            cfg.clips.enabled = enable_clips
            cfg.clips.duration_s = 10.0
            cfg.zone.camera_shift.enabled = True
            pipeline = PetVisionPipeline(cfg, detector=ReplayDetector(spans))
            return pipeline.run(), cfg

        # 样本 1：空画面（预期 0 条）
        res1, _ = run_file_case("s1_empty", duration_s=15.0, spans=[])
        actual1 = len(res1.events)
        rows.append(
            SampleEvalRow(
                sample_id=1,
                name="空画面",
                expected_count=0,
                actual_count=actual1,
                correct=1 if actual1 == 0 else 0,
                false_negative=0,
                false_positive=actual1,
                duplicate_splits=0,
                passed=(actual1 == 0),
                detail="预期 0 条，无误报",
            )
        )

        # 样本 2：短暂路过（停留 2 秒不记，预期 0 条）
        res2, _ = run_file_case(
            "s2_passby_2s",
            duration_s=18.0,
            spans=[ReplayTrackSpan(start_s=2.0, end_s=4.0, species="cat", norm_bbox=IN_ZONE_BOX_1)],
        )
        actual2 = len(res2.events)
        rows.append(
            SampleEvalRow(
                sample_id=2,
                name="短暂路过(停留2秒不记)",
                expected_count=0,
                actual_count=actual2,
                correct=1 if actual2 == 0 else 0,
                false_negative=0,
                false_positive=actual2,
                duplicate_splits=0,
                passed=(actual2 == 0),
                detail="猫停留 2.0s < 3.0s 确认阈值，预期 0 条",
            )
        )

        # 样本 3：单宠正常停留 >= 3 秒（含 10 秒无声片段验证）
        res3, cfg3 = run_file_case(
            "s3_normal_stay",
            duration_s=22.0,
            spans=[ReplayTrackSpan(start_s=3.0, end_s=9.0, species="cat", norm_bbox=IN_ZONE_BOX_1)],
            enable_clips=True,
        )
        actual3 = len(res3.events)
        clip_ok = False
        detail3 = ""
        if actual3 == 1:
            ev = res3.events[0]
            clip_abs = cfg3.resolve_path(ev.clip_path) if ev.clip_path else None
            ver = verify_clip_decodable(clip_abs) if clip_abs else None
            clip_ok = bool(ver and ver.ok and ver.audio_streams == 0 and ver.nb_frames > 1)
            ok3 = (
                ev.species == "cat"
                and abs(ev.duration_s - 6.0) <= 0.5
                and ev.status == "completed"
                and clip_ok
            )
            detail3 = (
                f"起止 {ev.started_at}~{ev.ended_at}, 时长 {ev.duration_s:.1f}s, "
                f"无声短片={ev.clip_path} (可解码={clip_ok}, 帧数={ver.nb_frames if ver else 0}, 音轨={ver.audio_streams if ver else -1})"
            )
        else:
            ok3 = False
            detail3 = f"事件数不符: {actual3}"
        rows.append(
            SampleEvalRow(
                sample_id=3,
                name="单宠正常停留(>=3秒+无声短片)",
                expected_count=1,
                actual_count=actual3,
                correct=1 if ok3 else 0,
                false_negative=max(0, 1 - actual3),
                false_positive=max(0, actual3 - 1),
                duplicate_splits=max(0, actual3 - 1),
                passed=ok3,
                detail=detail3,
            )
        )

        # 样本 4：遮挡后重现（遮挡 5 秒仍合并为 1 条，0 重复拆分）
        res4, _ = run_file_case(
            "s4_occlusion_5s",
            duration_s=32.0,
            spans=[
                ReplayTrackSpan(start_s=2.0, end_s=6.0, species="cat", norm_bbox=IN_ZONE_BOX_1),
                # 遮挡区间 6.0 ~ 11.0（共 5.0 秒 < 10 秒离开阈值）
                ReplayTrackSpan(start_s=11.0, end_s=16.0, species="cat", norm_bbox=IN_ZONE_BOX_1),
            ],
        )
        actual4 = len(res4.events)
        ok4 = (
            actual4 == 1
            and res4.events[0].species == "cat"
            and abs(res4.events[0].duration_s - 14.0) <= 0.5
            and res4.events[0].status == "completed"
        )
        rows.append(
            SampleEvalRow(
                sample_id=4,
                name="遮挡后重现(遮挡5秒合并为1条)",
                expected_count=1,
                actual_count=actual4,
                correct=1 if ok4 else 0,
                false_negative=max(0, 1 - actual4),
                false_positive=0,
                duplicate_splits=max(0, actual4 - 1),
                passed=ok4,
                detail=f"实际 {actual4} 条，总时长 {res4.events[0].duration_s:.1f}s" if actual4 else "漏报",
            )
        )

        # 样本 5：离开再进入（离开 12 秒后再次停留形成 2 条）
        res5, _ = run_file_case(
            "s5_leave_12s_reenter",
            duration_s=45.0,
            spans=[
                ReplayTrackSpan(start_s=2.0, end_s=7.0, species="dog", norm_bbox=IN_ZONE_DOG),
                # 离开 12 秒（7.0 ~ 19.0 >= 10 秒），再次停留 19.0 ~ 25.0
                ReplayTrackSpan(start_s=19.0, end_s=25.0, species="dog", norm_bbox=IN_ZONE_DOG),
            ],
        )
        actual5 = len(res5.events)
        ok5 = actual5 == 2 and all(e.species == "dog" and e.status == "completed" for e in res5.events)
        rows.append(
            SampleEvalRow(
                sample_id=5,
                name="离开再进入(离开12秒形成2条)",
                expected_count=2,
                actual_count=actual5,
                correct=2 if ok5 else min(actual5, 2),
                false_negative=max(0, 2 - actual5),
                false_positive=max(0, actual5 - 2),
                duplicate_splits=max(0, actual5 - 2),
                passed=ok5,
                detail=f"实际 {actual5} 条（第1次 {res5.events[0].duration_s:.1f}s，第2次 {res5.events[1].duration_s:.1f}s）"
                if actual5 == 2
                else f"实际 {actual5} 条",
            )
        )

        # 样本 6：猫狗同框 + 同类双猫同框（预期猫 1 条 max_count=2，狗 1 条 max_count=1）
        res6, _ = run_file_case(
            "s6_multi_pet",
            duration_s=26.0,
            spans=[
                ReplayTrackSpan(start_s=2.0, end_s=10.0, species="cat", norm_bbox=IN_ZONE_BOX_1),
                ReplayTrackSpan(start_s=4.0, end_s=8.0, species="cat", norm_bbox=IN_ZONE_BOX_2),
                ReplayTrackSpan(start_s=3.0, end_s=9.0, species="dog", norm_bbox=IN_ZONE_DOG),
            ],
        )
        actual6 = len(res6.events)
        by_sp = {e.species: e for e in res6.events}
        ok6 = (
            actual6 == 2
            and "cat" in by_sp
            and "dog" in by_sp
            and by_sp["cat"].max_count == 2
            and by_sp["dog"].max_count == 1
        )
        rows.append(
            SampleEvalRow(
                sample_id=6,
                name="猫狗同框+双猫同框",
                expected_count=2,
                actual_count=actual6,
                correct=2 if ok6 else 0,
                false_negative=max(0, 2 - actual6),
                false_positive=max(0, actual6 - 2),
                duplicate_splits=max(0, actual6 - 2),
                passed=ok6,
                detail=(
                    f"cat max_count={by_sp['cat'].max_count}, dog max_count={by_sp['dog'].max_count}"
                    if ok6
                    else f"结果异常: {[e.to_dict() for e in res6.events]}"
                ),
            )
        )

        # 样本 7：视频断流（到访进行中断流 -> 1 条且 status='interrupted'）
        clock_state = [0.0]

        def fake_clock() -> float:
            return clock_state[0]

        def fake_sleep(dt: float) -> None:
            clock_state[0] += dt

        created = [0]

        def stub_factory(_kind: str, _uri: str, _transport: str):
            created[0] += 1
            if created[0] == 1:
                # 0.5s * 12 帧 = 6.0 秒后断流（猫从 0.5s~6.0s 在区内已确认）
                return _InterruptingRtspStub(frames_before_drop=12, step_s=0.5, clock_state=clock_state)
            # 重连失败，达到 max_reconnect_attempts 后退出
            return _InterruptingRtspStub(frames_before_drop=0, step_s=0.5, clock_state=clock_state)

        cfg7 = PetVisionConfig(project_root=root / "s7_interrupt")
        cfg7.project_root.mkdir(parents=True, exist_ok=True)
        cfg7.source.kind = "rtsp"
        cfg7.source.uri = "rtsp://127.0.0.1:8554/petcam"
        cfg7.source.sample_fps = 2.0
        cfg7.source.reconnect_initial_delay_s = 1.0
        cfg7.source.max_reconnect_attempts = 1
        cfg7.clips.enabled = False
        spans7 = [ReplayTrackSpan(start_s=0.0, end_s=10.0, species="cat", norm_bbox=IN_ZONE_BOX_1)]
        pipe7 = PetVisionPipeline(
            cfg7,
            detector=ReplayDetector(spans7),
            capture_factory=stub_factory,
            clock=fake_clock,
            sleep_fn=fake_sleep,
        )
        res7 = pipe7.run()
        actual7 = len(res7.events)
        ok7 = (
            actual7 == 1
            and res7.events[0].status == "interrupted"
            and res7.stream_stats.disconnect_count >= 1
        )
        rows.append(
            SampleEvalRow(
                sample_id=7,
                name="视频断流(标记中断不误判离开)",
                expected_count=1,
                actual_count=actual7,
                correct=1 if ok7 else 0,
                false_negative=max(0, 1 - actual7),
                false_positive=max(0, actual7 - 1),
                duplicate_splits=0,
                passed=ok7,
                detail=(
                    f"status={res7.events[0].status}, 断流次数={res7.stream_stats.disconnect_count}"
                    if actual7 == 1
                    else f"事件数不符: {actual7}"
                ),
            )
        )

        # 附加检查：机位大幅偏移自动暂停区域统计并告警
        shift_vid = root / "s8_camera_shift.mp4"
        fourcc = cv2.VideoWriter_fourcc(*"mp4v")
        writer = cv2.VideoWriter(str(shift_vid), fourcc, 4.0, (320, 180))
        scene_a = np.full((180, 320, 3), 220, dtype=np.uint8)
        cv2.rectangle(scene_a, (0, 0), (160, 180), (180, 180, 180), -1)
        scene_b = np.full((180, 320, 3), 35, dtype=np.uint8)
        cv2.rectangle(scene_b, (160, 0), (320, 180), (90, 90, 90), -1)
        for idx in range(40):  # 10 秒：前 2 秒场景 A，后 8 秒机位大幅偏移到场景 B
            writer.write(scene_a if idx < 8 else scene_b)
        writer.release()

        cfg_shift = PetVisionConfig(project_root=root / "s8_shift")
        cfg_shift.project_root.mkdir(parents=True, exist_ok=True)
        cfg_shift.source.kind = "file"
        cfg_shift.source.uri = str(shift_vid)
        cfg_shift.clips.enabled = False
        # 场景 B 中即使标注了猫，也应因机位偏移暂停区域统计而不记为正常到访
        pipe_shift = PetVisionPipeline(
            cfg_shift,
            detector=ReplayDetector([ReplayTrackSpan(start_s=3.0, end_s=9.0, species="cat", norm_bbox=IN_ZONE_BOX_1)]),
        )
        res_shift = pipe_shift.run()
        shift_passed = len(res_shift.camera_shift_alerts) >= 1 and len(res_shift.events) == 0

    totals = {
        "samples_total": len(rows),
        "samples_passed": sum(1 for r in rows if r.passed),
        "expected_events": sum(r.expected_count for r in rows),
        "actual_events": sum(r.actual_count for r in rows),
        "correct_events": sum(r.correct for r in rows if r.expected_count > 0),
        "false_negatives": sum(r.false_negative for r in rows),
        "false_positives": sum(r.false_positive for r in rows),
        "duplicate_splits": sum(r.duplicate_splits for r in rows),
        "camera_shift_check_passed": shift_passed,
        "camera_shift_alert": res_shift.camera_shift_alerts[0] if res_shift.camera_shift_alerts else "",
    }
    return {
        "samples": [r.__dict__ for r in rows],
        "summary": totals,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 PetVision PV-04 七类带标注验证样本评测")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式结果")
    args = parser.parse_args()

    result = run_all_samples()
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print("=== PetVision PV-04 七类带标注样本评测报告（证据级别：模拟输入/标注回放） ===")
        print(f"{'编号':<4} {'样本名称':<26} {'预期':<4} {'实际':<4} {'漏报':<4} {'误报':<4} {'重复':<4} {'结论':<6} 说明")
        print("-" * 100)
        for row in result["samples"]:
            status_txt = "通过" if row["passed"] else "失败"
            print(
                f"{row['sample_id']:<4} {row['name']:<24} {row['expected_count']:<4} "
                f"{row['actual_count']:<4} {row['false_negative']:<4} {row['false_positive']:<4} "
                f"{row['duplicate_splits']:<4} {status_txt:<6} {row['detail']}"
            )
        s = result["summary"]
        print("-" * 100)
        print(
            f"汇总：7 类样本通过 {s['samples_passed']}/{s['samples_total']} | "
            f"事件正确数={s['correct_events']}/{s['expected_events']} | "
            f"漏报={s['false_negatives']} | 误报={s['false_positives']} | 重复拆分={s['duplicate_splits']}"
        )
        print(
            f"附加项（机位大幅偏移暂停告警）：{'通过' if s['camera_shift_check_passed'] else '失败'}"
            + (f" — {s['camera_shift_alert']}" if s["camera_shift_alert"] else "")
        )

    all_ok = (
        result["summary"]["samples_passed"] == result["summary"]["samples_total"]
        and result["summary"]["camera_shift_check_passed"]
    )
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
