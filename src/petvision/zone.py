"""PV-04 食盆区域判定与固定机位大幅移动检测模块。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import cv2
import numpy as np

from petvision.config import CameraShiftConfig, ZoneConfig


def detection_bottom_center(norm_bbox: tuple[float, float, float, float]) -> tuple[float, float]:
    """计算目标检测框的归一化底边中点 ((x1 + x2) / 2, y2)。"""
    x1, _y1, x2, y2 = norm_bbox
    cx = min(max((x1 + x2) * 0.5, 0.0), 1.0)
    by = min(max(y2, 0.0), 1.0)
    return (cx, by)


def point_in_polygon(point: tuple[float, float], polygon: Sequence[tuple[float, float]]) -> bool:
    """判断点是否位于多边形内部或边界上（归一化坐标）。"""
    if len(polygon) < 3:
        return False
    contour = np.array(polygon, dtype=np.float32).reshape((-1, 1, 2))
    # pointPolygonTest >= 0 表示点在多边形内或边界上
    dist = cv2.pointPolygonTest(contour, (float(point[0]), float(point[1])), False)
    return dist >= 0.0


class ZoneChecker:
    """固定食盆区域判断器，基于检测框底边中点判断是否进入区域。"""

    def __init__(self, config: ZoneConfig) -> None:
        self.name = config.name
        self.polygon = list(config.polygon)

    def contains_bbox(self, norm_bbox: tuple[float, float, float, float]) -> bool:
        """判断归一化边界框的底边中点是否落入食盆区域。"""
        anchor = detection_bottom_center(norm_bbox)
        return point_in_polygon(anchor, self.polygon)


@dataclass
class CameraShiftStatus:
    """机位移动检测单帧结果。"""

    shifted: bool
    changed_ratio: float
    border_changed_ratio: float
    consecutive_hits: int
    paused: bool
    message: str = ""


class CameraShiftDetector:
    """固定机位大幅移动检测器。

    当检测到背景全局发生剧烈变化（如云台被转动、摄像头被碰歪），
    连续达到 consecutive_frames 帧后进入暂停状态，阻止错误的区域统计，
    并输出提示用户重新划定食盆区域的告警消息。
    """

    def __init__(self, config: CameraShiftConfig, work_size: tuple[int, int] = (160, 90)) -> None:
        self.config = config
        self.work_size = work_size
        self._ref_gray: np.ndarray | None = None
        self._consecutive_hits = 0
        self._paused = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    def reset(self, frame: np.ndarray | None = None) -> None:
        """用户重新核对/划定区域后重置参考背景并恢复统计。"""
        self._consecutive_hits = 0
        self._paused = False
        self._ref_gray = self._preprocess(frame) if frame is not None else None

    def _preprocess(self, frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        else:
            gray = frame
        resized = cv2.resize(gray, self.work_size, interpolation=cv2.INTER_AREA)
        blurred = cv2.GaussianBlur(resized, (5, 5), 0)
        return blurred.astype(np.float32)

    def update(self, frame: np.ndarray) -> CameraShiftStatus:
        """输入当前帧并检测是否发生机位大幅偏移。"""
        if not self.config.enabled:
            return CameraShiftStatus(
                shifted=False,
                changed_ratio=0.0,
                border_changed_ratio=0.0,
                consecutive_hits=0,
                paused=False,
            )

        cur = self._preprocess(frame)
        if self._ref_gray is None:
            self._ref_gray = cur
            return CameraShiftStatus(
                shifted=False,
                changed_ratio=0.0,
                border_changed_ratio=0.0,
                consecutive_hits=0,
                paused=False,
            )

        diff = np.abs(cur - self._ref_gray)
        changed_mask = diff >= float(self.config.pixel_diff_threshold)
        changed_ratio = float(np.mean(changed_mask))

        # 同时考察画面四周边缘区域（占 20% 边宽），避免画面中心出现单只大宠物触发误报
        h, w = changed_mask.shape
        bh = max(1, int(h * 0.2))
        bw = max(1, int(w * 0.2))
        border_mask = np.zeros_like(changed_mask, dtype=bool)
        border_mask[:bh, :] = True
        border_mask[h - bh :, :] = True
        border_mask[:, :bw] = True
        border_mask[:, w - bw :] = True
        border_changed_ratio = float(np.mean(changed_mask[border_mask]))

        frame_shifted = (
            changed_ratio >= float(self.config.changed_ratio_threshold)
            and border_changed_ratio >= float(self.config.changed_ratio_threshold) * 0.8
        )

        if frame_shifted:
            self._consecutive_hits += 1
        else:
            self._consecutive_hits = 0
            # 场景稳定时极其缓慢地自适应环境光变化（不吞噬剧烈偏移）
            if not self._paused and changed_ratio < 0.15:
                self._ref_gray = 0.98 * self._ref_gray + 0.02 * cur

        newly_paused = False
        if self._consecutive_hits >= self.config.consecutive_frames and not self._paused:
            self._paused = True
            newly_paused = True

        msg = ""
        if self._paused:
            msg = (
                "告警：检测到摄像头机位发生大幅移动（全局变化率 "
                f"{changed_ratio:.1%}），已自动暂停食盆区域统计，请检查镜头角度并重新划定食盆区域。"
            )

        return CameraShiftStatus(
            shifted=newly_paused or self._paused,
            changed_ratio=round(changed_ratio, 4),
            border_changed_ratio=round(border_changed_ratio, 4),
            consecutive_hits=self._consecutive_hits,
            paused=self._paused,
            message=msg,
        )
