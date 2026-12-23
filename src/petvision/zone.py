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
    recovered: bool = False
    corr: float = 1.0


class CameraShiftDetector:
    """固定机位大幅移动检测器。

    当检测到背景全局发生剧烈变化（如云台被转动、摄像头被碰歪），
    连续达到 consecutive_frames 帧后输出带时间戳的告警消息：
    - pause_on_shift=True 时进入暂停状态，阻止错误的区域统计；若配置了
      auto_recover_frames > 0 且画面连续归位则自动恢复统计。
    - pause_on_shift=False 时仅告警不暂停统计（适合昼夜光照/反光复杂场景先采集核验）。
    """

    def __init__(self, config: CameraShiftConfig, work_size: tuple[int, int] = (160, 90)) -> None:
        self.config = config
        self.work_size = work_size
        self._ref_gray: np.ndarray | None = None
        self._consecutive_hits = 0
        self._paused = False
        self._warmup_remaining = max(0, int(config.warmup_frames))
        self._skip_remaining = 0
        self._illum_hits = 0
        self._recover_hits = 0
        self._alert_active = False

    @property
    def is_paused(self) -> bool:
        return self._paused

    def reset(self, frame: np.ndarray | None = None) -> None:
        """用户重新核对/划定区域后重置参考背景并恢复统计。"""
        self._consecutive_hits = 0
        self._paused = False
        self._warmup_remaining = 0
        self._skip_remaining = 0
        self._illum_hits = 0
        self._recover_hits = 0
        self._alert_active = False
        self._ref_gray = self._preprocess(frame) if frame is not None else None

    def on_stream_reconnected(self) -> None:
        """RTSP 重连恢复时跳过前若干过渡解码帧，保留原参考背景以防漏报真实机位偏移。"""
        self._skip_remaining = max(0, int(self.config.warmup_frames))
        self._consecutive_hits = 0
        self._illum_hits = 0
        self._recover_hits = 0

    @staticmethod
    def _structural_correlation(ref: np.ndarray, cur: np.ndarray) -> float:
        """计算两幅灰度图的结构相关系数（对整体亮度/对比度/红外切换保持高相关）。"""
        ref_zero = ref - float(np.mean(ref))
        cur_zero = cur - float(np.mean(cur))
        denom = float(np.linalg.norm(ref_zero) * np.linalg.norm(cur_zero))
        if denom < 1e-6:
            return 0.0
        return float(np.sum(ref_zero * cur_zero) / denom)

    def _preprocess(self, frame: np.ndarray) -> np.ndarray:
        if frame.ndim == 3:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        else:
            gray = frame
        resized = cv2.resize(gray, self.work_size, interpolation=cv2.INTER_AREA)
        blurred = cv2.GaussianBlur(resized, (5, 5), 0)
        return blurred.astype(np.float32)

    def update(self, frame: np.ndarray, time_label: str = "") -> CameraShiftStatus:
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
        if self._warmup_remaining > 0:
            self._warmup_remaining -= 1
            self._ref_gray = cur
            return CameraShiftStatus(
                shifted=False,
                changed_ratio=0.0,
                border_changed_ratio=0.0,
                consecutive_hits=0,
                paused=False,
            )

        if self._ref_gray is None:
            self._ref_gray = cur
            return CameraShiftStatus(
                shifted=False,
                changed_ratio=0.0,
                border_changed_ratio=0.0,
                consecutive_hits=0,
                paused=False,
            )

        if self._skip_remaining > 0:
            self._skip_remaining -= 1
            return CameraShiftStatus(
                shifted=self._paused,
                changed_ratio=0.0,
                border_changed_ratio=0.0,
                consecutive_hits=self._consecutive_hits,
                paused=self._paused,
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
        corr = self._structural_correlation(self._ref_gray, cur)
        ts_prefix = f"[{time_label}] " if time_label else ""

        # 暂停态下的归位自动恢复（需显式配置 auto_recover_frames > 0）
        if self._paused:
            recover_threshold = int(self.config.auto_recover_frames)
            illum_recovered = (
                self.config.ignore_illumination_change
                and corr >= float(self.config.illumination_corr_threshold)
            )
            if recover_threshold > 0 and (not frame_shifted or illum_recovered):
                self._recover_hits += 1
                if self._recover_hits >= recover_threshold:
                    self._paused = False
                    self._consecutive_hits = 0
                    self._recover_hits = 0
                    self._alert_active = False
                    if illum_recovered and frame_shifted:
                        self._ref_gray = cur
                    msg = (
                        f"{ts_prefix}恢复：摄像头画面已连续 {recover_threshold} 帧与参考机位一致"
                        f"（变化率 {changed_ratio:.1%}，结构相关 {corr:.2f}），已自动恢复食盆区域统计。"
                    )
                    return CameraShiftStatus(
                        shifted=False,
                        changed_ratio=round(changed_ratio, 4),
                        border_changed_ratio=round(border_changed_ratio, 4),
                        consecutive_hits=0,
                        paused=False,
                        message=msg,
                        recovered=True,
                        corr=round(corr, 4),
                    )
            else:
                self._recover_hits = 0

            msg = (
                f"{ts_prefix}告警：检测到摄像头机位发生大幅移动（全局变化率 "
                f"{changed_ratio:.1%}，结构相关 {corr:.2f}），已自动暂停食盆区域统计，请检查镜头角度并重新划定食盆区域。"
            )
            return CameraShiftStatus(
                shifted=True,
                changed_ratio=round(changed_ratio, 4),
                border_changed_ratio=round(border_changed_ratio, 4),
                consecutive_hits=self._consecutive_hits,
                paused=True,
                message=msg,
                recovered=False,
                corr=round(corr, 4),
            )

        # 可选昼夜/开关灯光照切换识别：像素亮度全局跳变但场景空间结构仍高度相关时，不误锁机位
        if frame_shifted and self.config.ignore_illumination_change:
            if corr >= float(self.config.illumination_corr_threshold):
                self._consecutive_hits = 0
                self._illum_hits += 1
                if self._illum_hits >= 2:
                    self._ref_gray = cur
                    self._illum_hits = 0
                frame_shifted = False
            else:
                self._illum_hits = 0
        else:
            self._illum_hits = 0

        if frame_shifted:
            self._consecutive_hits += 1
        else:
            self._consecutive_hits = 0
            self._alert_active = False
            # 场景稳定时极其缓慢地自适应环境光变化（不吞噬剧烈偏移）
            if changed_ratio < 0.15:
                self._ref_gray = 0.98 * self._ref_gray + 0.02 * cur

        newly_triggered = False
        if self._consecutive_hits >= self.config.consecutive_frames:
            if self.config.pause_on_shift:
                if not self._paused:
                    self._paused = True
                    self._recover_hits = 0
                    self._alert_active = True
                    newly_triggered = True
            elif not self._alert_active:
                self._alert_active = True
                newly_triggered = True

        msg = ""
        if self._paused:
            msg = (
                f"{ts_prefix}告警：检测到摄像头机位发生大幅移动（全局变化率 "
                f"{changed_ratio:.1%}，结构相关 {corr:.2f}），已自动暂停食盆区域统计，请检查镜头角度并重新划定食盆区域。"
            )
        elif newly_triggered:
            msg = (
                f"{ts_prefix}提示：检测到画面全局大幅变化（全局变化率 "
                f"{changed_ratio:.1%}，结构相关 {corr:.2f}）；当前为仅告警模式（pause_on_shift=false），继续统计并请核查机位/光照。"
            )

        return CameraShiftStatus(
            shifted=newly_triggered or self._paused,
            changed_ratio=round(changed_ratio, 4),
            border_changed_ratio=round(border_changed_ratio, 4),
            consecutive_hits=self._consecutive_hits,
            paused=self._paused,
            message=msg,
            recovered=False,
            corr=round(corr, 4),
        )
