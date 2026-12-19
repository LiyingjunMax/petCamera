"""PV-04 区域底边中点判定、机位大幅偏移告警与七类带标注验证样本测试。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import cv2
import numpy as np

from petvision.config import CameraShiftConfig, ZoneConfig
from petvision.zone import CameraShiftDetector, ZoneChecker, detection_bottom_center


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_zone_bottom_center_check() -> None:
    checker = ZoneChecker(
        ZoneConfig(
            name="food_bowl",
            polygon=[(0.2, 0.5), (0.8, 0.5), (0.8, 0.9), (0.2, 0.9)],
        )
    )
    # 框体大部在区域上方，但底边中点 (0.5, 0.6) 落入食盆区域 -> 应判为进入
    assert detection_bottom_center((0.4, 0.1, 0.6, 0.6)) == (0.5, 0.6)
    assert checker.contains_bbox((0.4, 0.1, 0.6, 0.6)) is True

    # 框体底边中点 (0.1, 0.7) 在区域左侧外 -> 应判为未进入
    assert checker.contains_bbox((0.05, 0.4, 0.15, 0.7)) is False


def test_camera_shift_ignores_local_pet_and_pauses_on_global_shift() -> None:
    detector = CameraShiftDetector(
        CameraShiftConfig(
            enabled=True,
            pixel_diff_threshold=28.0,
            changed_ratio_threshold=0.45,
            consecutive_frames=2,
        )
    )
    bg = np.full((180, 320, 3), 210, dtype=np.uint8)
    cv2.rectangle(bg, (0, 0), (120, 180), (170, 170, 170), -1)

    # 初始化背景
    assert detector.update(bg).paused is False

    # 仅在食盆中心局部出现一只宠物（变化面积 < 15%，边缘无变化）-> 不应误报机位移动
    with_pet = bg.copy()
    cv2.rectangle(with_pet, (130, 95), (195, 155), (40, 60, 90), -1)
    st_pet = detector.update(with_pet)
    assert st_pet.paused is False

    # 云台大幅转动，整帧场景剧烈变化（连续 2 帧）-> 自动暂停并输出告警
    panned = np.full((180, 320, 3), 40, dtype=np.uint8)
    cv2.rectangle(panned, (200, 0), (320, 180), (110, 110, 110), -1)
    assert detector.update(panned).paused is False  # 第 1 帧尚未达 consecutive_frames=2
    st_shift = detector.update(panned)
    assert st_shift.paused is True
    assert "重新划定食盆区域" in st_shift.message

    # 重置参考背景后恢复正常
    detector.reset(panned)
    assert detector.is_paused is False


def test_seven_annotated_samples_and_shift_via_evaluator() -> None:
    spec = importlib.util.spec_from_file_location(
        "evaluate_samples", PROJECT_ROOT / "scripts" / "evaluate_samples.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)

    report = mod.run_all_samples()
    summary = report["summary"]
    assert summary["samples_total"] == 7
    assert summary["samples_passed"] == 7
    assert summary["false_negatives"] == 0
    assert summary["false_positives"] == 0
    assert summary["duplicate_splits"] == 0
    assert summary["camera_shift_check_passed"] is True
