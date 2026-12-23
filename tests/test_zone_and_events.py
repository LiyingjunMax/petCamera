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


def test_camera_shift_warmup_and_illumination_resilience() -> None:
    detector = CameraShiftDetector(
        CameraShiftConfig(
            enabled=True,
            pixel_diff_threshold=28.0,
            changed_ratio_threshold=0.45,
            consecutive_frames=2,
            warmup_frames=2,
            ignore_illumination_change=True,
            illumination_corr_threshold=0.70,
        )
    )
    # 构造带明显空间纹理的固定机位场景
    scene = np.full((180, 320, 3), 180, dtype=np.uint8)
    cv2.rectangle(scene, (0, 0), (140, 180), (110, 110, 110), -1)
    cv2.rectangle(scene, (180, 20), (300, 140), (230, 230, 230), -1)
    cv2.circle(scene, (70, 90), 35, (60, 60, 60), -1)

    # 启动前 2 帧模拟 HEVC 首个 IDR 前的灰屏/半解码过渡帧，预热期不应触发暂停
    corrupt_frame = np.full((180, 320, 3), 128, dtype=np.uint8)
    assert detector.update(corrupt_frame).paused is False
    assert detector.update(scene).paused is False
    assert detector.update(scene).paused is False

    # 模拟昼夜/开关灯切换（整体亮度大幅下降，但空间结构相关系数仍高）-> 不应误锁机位
    night_scene = np.clip(scene.astype(np.float32) * 0.45 - 10.0, 0, 255).astype(np.uint8)
    assert detector.update(night_scene).paused is False
    assert detector.update(night_scene).paused is False
    assert detector.is_paused is False

    # 模拟重连后的过渡损坏帧 -> on_stream_reconnected 跳过 warmup_frames 帧不误报
    detector.on_stream_reconnected()
    assert detector.update(corrupt_frame).paused is False
    assert detector.update(corrupt_frame).paused is False
    assert detector.update(night_scene).paused is False

    # 真实云台大幅转动（空间结构彻底反转/改变）-> 连续 2 帧必须暂停并告警
    panned = np.full((180, 320, 3), 210, dtype=np.uint8)
    cv2.rectangle(panned, (180, 0), (320, 180), (45, 45, 45), -1)
    cv2.circle(panned, (250, 90), 40, (160, 160, 160), -1)
    assert detector.update(panned).paused is False
    st_shift = detector.update(panned)
    assert st_shift.paused is True
    assert "重新划定食盆区域" in st_shift.message


def test_camera_shift_auto_recover_and_timestamp() -> None:
    detector = CameraShiftDetector(
        CameraShiftConfig(
            enabled=True,
            pixel_diff_threshold=28.0,
            changed_ratio_threshold=0.45,
            consecutive_frames=2,
            warmup_frames=0,
            ignore_illumination_change=True,
            illumination_corr_threshold=0.70,
            pause_on_shift=True,
            auto_recover_frames=2,
        )
    )
    scene = np.full((180, 320, 3), 180, dtype=np.uint8)
    cv2.rectangle(scene, (0, 0), (140, 180), (110, 110, 110), -1)
    cv2.circle(scene, (70, 90), 35, (60, 60, 60), -1)
    assert detector.update(scene, time_label="2026-12-21T01:00:00+08:00").paused is False

    # 发生剧烈偏移并进入暂停态，告警需携带时间戳
    panned = np.full((180, 320, 3), 210, dtype=np.uint8)
    cv2.rectangle(panned, (180, 0), (320, 180), (45, 45, 45), -1)
    assert detector.update(panned, time_label="2026-12-21T01:00:01+08:00").paused is False
    st_paused = detector.update(panned, time_label="2026-12-21T01:00:02+08:00")
    assert st_paused.paused is True
    assert "2026-12-21T01:00:02+08:00" in st_paused.message

    # 画面归位连续 2 帧 -> 自动解除暂停并输出恢复消息
    st_rec1 = detector.update(scene, time_label="2026-12-21T01:00:03+08:00")
    assert st_rec1.paused is True
    assert st_rec1.recovered is False
    st_rec2 = detector.update(scene, time_label="2026-12-21T01:00:04+08:00")
    assert st_rec2.paused is False
    assert st_rec2.recovered is True
    assert "2026-12-21T01:00:04+08:00" in st_rec2.message
    assert "自动恢复" in st_rec2.message


def test_camera_shift_warn_only_does_not_pause() -> None:
    detector = CameraShiftDetector(
        CameraShiftConfig(
            enabled=True,
            pixel_diff_threshold=28.0,
            changed_ratio_threshold=0.45,
            consecutive_frames=2,
            pause_on_shift=False,
        )
    )
    scene = np.full((180, 320, 3), 180, dtype=np.uint8)
    cv2.rectangle(scene, (0, 0), (140, 180), (110, 110, 110), -1)
    assert detector.update(scene, time_label="2026-12-21T01:01:00+08:00").shifted is False

    panned = np.full((180, 320, 3), 40, dtype=np.uint8)
    cv2.rectangle(panned, (180, 0), (320, 180), (210, 210, 210), -1)
    assert detector.update(panned, time_label="2026-12-21T01:01:01+08:00").shifted is False

    st_warn = detector.update(panned, time_label="2026-12-21T01:01:02+08:00")
    assert st_warn.shifted is True
    assert st_warn.paused is False
    assert "仅告警模式" in st_warn.message
    assert "2026-12-21T01:01:02+08:00" in st_warn.message

    # 同一偏移周期内后续帧不重复刷屏告警
    st_next = detector.update(panned, time_label="2026-12-21T01:01:03+08:00")
    assert st_next.shifted is False
    assert st_next.paused is False
    assert st_next.message == ""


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
