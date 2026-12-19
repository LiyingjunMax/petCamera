"""PV-04 目标检测层：支持真实轻量化 ONNX 猫狗检测器与带时间戳标注框回放检测器。

模型说明：
- 默认选用官方 Megvii YOLOX-tiny ONNX（v0.1.1rc0，Apache-2.0 协议，输入 416x416，COCO 80 类）。
- COCO 类别映射：15 -> cat，16 -> dog；当疑似动物置信度处于模糊区间或检测到其他动物类别时，
  在 keep_unknown=True 下保留为 unknown，便于人工复核。
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from petvision.config import DetectorConfig


# COCO 80 类中与猫狗和其他常见动物对应的类别编号
COCO_CAT_ID = 15
COCO_DOG_ID = 16
COCO_OTHER_ANIMAL_IDS = {14, 17, 18, 19, 20, 21, 22, 23}
COCO_ANIMAL_NAMES = {
    14: "bird",
    15: "cat",
    16: "dog",
    17: "horse",
    18: "sheep",
    19: "cow",
    20: "elephant",
    21: "bear",
    22: "zebra",
    23: "giraffe",
}


@dataclass
class Detection:
    """统一目标检测输出结构。"""

    species: str  # "cat" | "dog" | "unknown"
    confidence: float
    bbox: tuple[float, float, float, float]  # 像素坐标 (x1, y1, x2, y2)
    norm_bbox: tuple[float, float, float, float]  # 归一化坐标 (nx1, ny1, nx2, ny2)
    raw_label: str = ""


class BaseDetector(ABC):
    """检测器统一抽象接口，使真实模型与标注回放共享完全一致的下游逻辑。"""

    @abstractmethod
    def detect(self, frame: np.ndarray, timestamp_s: float = 0.0) -> list[Detection]:
        """对单帧 BGR 图像执行检测，返回 Detection 列表。"""


def _nms_numpy(boxes: np.ndarray, scores: np.ndarray, iou_threshold: float) -> list[int]:
    """轻量纯 NumPy 非极大值抑制（按置信度降序过滤重叠框）。"""
    if len(boxes) == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        xx1 = np.maximum(x1[i], x1[order[1:]])
        yy1 = np.maximum(y1[i], y1[order[1:]])
        xx2 = np.minimum(x2[i], x2[order[1:]])
        yy2 = np.minimum(y2[i], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[order[1:]] - inter + 1e-6
        iou = inter / union
        inds = np.where(iou <= iou_threshold)[0]
        order = order[inds + 1]
    return keep


class YoloxOnnxDetector(BaseDetector):
    """基于 ONNX Runtime CPU 的轻量 YOLOX-tiny 猫狗检测器。"""

    def __init__(self, config: DetectorConfig, model_abs_path: str | Path) -> None:
        import onnxruntime as ort

        self.config = config
        self.model_path = Path(model_abs_path)
        if not self.model_path.exists():
            raise FileNotFoundError(
                f"未找到 ONNX 模型文件: {self.model_path}，请先运行 scripts/download_model.py 下载。"
            )

        sess_options = ort.SessionOptions()
        sess_options.intra_op_num_threads = config.num_threads
        sess_options.inter_op_num_threads = 1
        sess_options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.session = ort.InferenceSession(
            str(self.model_path),
            sess_options=sess_options,
            providers=["CPUExecutionProvider"],
        )
        self.input_name = self.session.get_inputs()[0].name
        self.input_w, self.input_h = int(config.input_size[0]), int(config.input_size[1])
        self._grids, self._expanded_strides = self._build_grids(self.input_h, self.input_w)

    @staticmethod
    def _build_grids(input_h: int, input_w: int) -> tuple[np.ndarray, np.ndarray]:
        """预计算 YOLOX 多尺度特征图网格坐标与步长（strides = [8, 16, 32]）。"""
        strides = [8, 16, 32]
        grids = []
        expanded_strides = []
        for stride in strides:
            hs = input_h // stride
            ws = input_w // stride
            xv, yv = np.meshgrid(np.arange(ws), np.arange(hs))
            grid = np.stack((xv, yv), axis=2).reshape(1, -1, 2)
            grids.append(grid)
            expanded_strides.append(np.full((1, grid.shape[1], 1), stride, dtype=np.float32))
        return (
            np.concatenate(grids, axis=1).astype(np.float32),
            np.concatenate(expanded_strides, axis=1).astype(np.float32),
        )

    def _preprocess(self, frame: np.ndarray) -> tuple[np.ndarray, float]:
        """YOLOX 官方预处理：保持纵横比缩放并右/下填充灰边（114），输出 NCHW float32。"""
        orig_h, orig_w = frame.shape[:2]
        ratio = min(self.input_h / float(orig_h), self.input_w / float(orig_w))
        new_w = max(1, int(orig_w * ratio))
        new_h = max(1, int(orig_h * ratio))

        resized = cv2.resize(frame, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
        padded = np.full((self.input_h, self.input_w, 3), 114, dtype=np.uint8)
        padded[:new_h, :new_w] = resized

        # HWC BGR -> CHW float32（YOLOX 官方权重输入值域为 0~255，不做 /255 归一化）
        blob = np.transpose(padded, (2, 0, 1)).astype(np.float32)
        blob = np.ascontiguousarray(blob[None, :, :, :])
        return blob, ratio

    def detect(self, frame: np.ndarray, timestamp_s: float = 0.0) -> list[Detection]:
        if frame is None or frame.size == 0:
            return []

        orig_h, orig_w = frame.shape[:2]
        blob, ratio = self._preprocess(frame)
        outputs = self.session.run(None, {self.input_name: blob})[0]
        preds = outputs.copy()

        # 若输出维度匹配预计算网格，执行 YOLOX 网格解码
        if preds.shape[1] == self._grids.shape[1]:
            preds[..., :2] = (preds[..., :2] + self._grids) * self._expanded_strides
            preds[..., 2:4] = np.exp(preds[..., 2:4]) * self._expanded_strides

        pred = preds[0]  # (N, 85)
        boxes_cxcywh = pred[:, :4]
        obj_conf = pred[:, 4:5]
        cls_scores = pred[:, 5:]
        scores_all = obj_conf * cls_scores

        class_ids = np.argmax(scores_all, axis=1)
        max_scores = scores_all[np.arange(scores_all.shape[0]), class_ids]

        min_thresh = (
            self.config.unknown_threshold if self.config.keep_unknown else self.config.score_threshold
        )
        valid_mask = max_scores >= min_thresh
        if not np.any(valid_mask):
            return []

        boxes_sel = boxes_cxcywh[valid_mask]
        scores_sel = max_scores[valid_mask]
        cls_sel = class_ids[valid_mask]

        # 仅保留猫、狗及其他 COCO 动物候选，避免非动物干扰
        animal_mask = np.isin(cls_sel, [COCO_CAT_ID, COCO_DOG_ID, *COCO_OTHER_ANIMAL_IDS])
        if not np.any(animal_mask):
            return []

        boxes_sel = boxes_sel[animal_mask]
        scores_sel = scores_sel[animal_mask]
        cls_sel = cls_sel[animal_mask]

        # 还原到原图像素坐标 (x1, y1, x2, y2)
        cx, cy, bw, bh = boxes_sel[:, 0], boxes_sel[:, 1], boxes_sel[:, 2], boxes_sel[:, 3]
        x1 = np.clip((cx - bw * 0.5) / ratio, 0.0, float(orig_w))
        y1 = np.clip((cy - bh * 0.5) / ratio, 0.0, float(orig_h))
        x2 = np.clip((cx + bw * 0.5) / ratio, 0.0, float(orig_w))
        y2 = np.clip((cy + bh * 0.5) / ratio, 0.0, float(orig_h))
        xyxy = np.stack([x1, y1, x2, y2], axis=1)

        # 对动物候选框执行跨类别 NMS：
        # - 同一只宠物在相邻网格同时预测出 cat 与 dog 时，只保留置信度更高的类别，避免单宠双报；
        # - 猫与狗并排同框（IoU <= nms_threshold）时仍各自保留。
        keep_indices = _nms_numpy(xyxy, scores_sel, self.config.nms_threshold)
        detections: list[Detection] = []
        for idx in keep_indices:
            score = float(scores_sel[idx])
            cid = int(cls_sel[idx])
            raw_name = COCO_ANIMAL_NAMES.get(cid, str(cid))

            if cid == COCO_CAT_ID and score >= self.config.score_threshold:
                species = "cat"
            elif cid == COCO_DOG_ID and score >= self.config.score_threshold:
                species = "dog"
            elif self.config.keep_unknown and cid in (COCO_CAT_ID, COCO_DOG_ID) and score >= self.config.unknown_threshold:
                species = "unknown"
            elif self.config.keep_unknown and cid in COCO_OTHER_ANIMAL_IDS and score >= self.config.score_threshold:
                species = "unknown"
            else:
                continue

            bx1, by1, bx2, by2 = (float(xyxy[idx, 0]), float(xyxy[idx, 1]), float(xyxy[idx, 2]), float(xyxy[idx, 3]))
            norm = (
                round(bx1 / orig_w, 6),
                round(by1 / orig_h, 6),
                round(bx2 / orig_w, 6),
                round(by2 / orig_h, 6),
            )
            detections.append(
                Detection(
                    species=species,
                    confidence=round(score, 4),
                    bbox=(round(bx1, 2), round(by1, 2), round(bx2, 2), round(by2, 2)),
                    norm_bbox=norm,
                    raw_label=raw_name,
                )
            )

        return detections


@dataclass
class ReplayTrackSpan:
    """带时间戳区间的标注框，用于确定性回归测试与七类样本回放。"""

    start_s: float
    end_s: float
    species: str  # "cat" | "dog" | "unknown"
    norm_bbox: tuple[float, float, float, float]
    confidence: float = 0.95


class ReplayDetector(BaseDetector):
    """带时间戳标注框回放检测器（供 PV-04 确定性边界评测使用）。"""

    def __init__(self, spans: list[ReplayTrackSpan], epsilon_s: float = 1e-6) -> None:
        self.spans = list(spans)
        self.epsilon_s = epsilon_s

    @classmethod
    def from_json_file(cls, path: str | Path) -> "ReplayDetector":
        data: list[dict[str, Any]] = json.loads(Path(path).read_text(encoding="utf-8"))
        spans = [
            ReplayTrackSpan(
                start_s=float(item["start_s"]),
                end_s=float(item["end_s"]),
                species=str(item["species"]),
                norm_bbox=tuple(float(v) for v in item["norm_bbox"]),  # type: ignore[arg-type]
                confidence=float(item.get("confidence", 0.95)),
            )
            for item in data
        ]
        return cls(spans)

    def detect(self, frame: np.ndarray, timestamp_s: float = 0.0) -> list[Detection]:
        h, w = frame.shape[:2] if frame is not None and frame.ndim >= 2 else (720, 1280)
        results: list[Detection] = []
        for span in self.spans:
            if span.start_s - self.epsilon_s <= timestamp_s <= span.end_s + self.epsilon_s:
                nx1, ny1, nx2, ny2 = span.norm_bbox
                results.append(
                    Detection(
                        species=span.species,
                        confidence=span.confidence,
                        bbox=(nx1 * w, ny1 * h, nx2 * w, ny2 * h),
                        norm_bbox=span.norm_bbox,
                        raw_label=span.species,
                    )
                )
        return results
