"""PetVision 配置加载、校验与相对路径约束。"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml


VALID_SOURCE_KINDS = {"file", "rtsp"}
VALID_DETECTOR_BACKENDS = {"yolox_onnx", "replay"}
VALID_REVIEW_LABELS = ("路过", "停留", "进食", "看不清")


def ensure_relative_path(path_value: str | Path, base_dir: Path | None = None) -> str:
    """确保路径为安全的相对路径（POSIX 分隔符），禁止绝对路径或目录穿越。

    若传入的是位于 base_dir 内部的绝对路径，会自动转换为相对 base_dir 的路径；
    否则若仍为绝对路径或包含 `..` 穿越，抛出 ValueError。
    """
    if path_value is None:
        return ""
    raw = str(path_value).strip()
    if not raw:
        return ""

    # 统一分隔符以便跨 Windows / Linux 检查
    normalized = raw.replace("\\", "/")
    p = Path(normalized)

    if p.is_absolute():
        if base_dir is not None:
            try:
                rel = p.resolve().relative_to(base_dir.resolve())
                normalized = rel.as_posix()
            except ValueError as exc:
                raise ValueError(f"路径必须位于项目目录内并保存为相对路径，拒绝绝对路径: {raw}") from exc
        else:
            raise ValueError(f"只允许保存相对路径，拒绝绝对路径: {raw}")

    posix_path = PurePosixPath(normalized)
    if posix_path.is_absolute() or ".." in posix_path.parts:
        raise ValueError(f"非法的相对路径（禁止绝对路径或 '..' 目录穿越）: {raw}")

    # 去掉前导 "./"
    cleaned = posix_path.as_posix()
    if cleaned == ".":
        return ""
    return cleaned


@dataclass
class SourceConfig:
    kind: str = "file"
    uri: str = ""
    rtsp_transport: str = "tcp"
    sample_fps: float = 2.0
    timezone: str = "Asia/Shanghai"
    stall_timeout_s: float = 8.0
    reconnect_initial_delay_s: float = 1.0
    reconnect_max_delay_s: float = 30.0
    max_reconnect_attempts: int = 0
    analysis_max_width: int = 960
    decode_threads: int = 2
    hevc_keyframe_grace_s: float = 5.0
    hevc_startup_max_empty_reads: int = 30


@dataclass
class DetectorConfig:
    backend: str = "yolox_onnx"
    model_path: str = "models/yolox_tiny.onnx"
    input_size: tuple[int, int] = (416, 416)
    score_threshold: float = 0.35
    unknown_threshold: float = 0.22
    nms_threshold: float = 0.45
    num_threads: int = 2
    keep_unknown: bool = True


@dataclass
class CameraShiftConfig:
    enabled: bool = True
    pixel_diff_threshold: float = 30.0
    changed_ratio_threshold: float = 0.45
    consecutive_frames: int = 2
    warmup_frames: int = 0
    ignore_illumination_change: bool = False
    illumination_corr_threshold: float = 0.70
    pause_on_shift: bool = True
    auto_recover_frames: int = 0


@dataclass
class ZoneConfig:
    name: str = "food_bowl"
    polygon: list[tuple[float, float]] = field(
        default_factory=lambda: [
            (0.20, 0.45),
            (0.80, 0.45),
            (0.80, 0.95),
            (0.20, 0.95),
        ]
    )
    camera_shift: CameraShiftConfig = field(default_factory=CameraShiftConfig)
    bowl_center: tuple[float, float] | None = None


@dataclass
class EventsConfig:
    confirm_seconds: float = 3.0
    leave_seconds: float = 10.0


@dataclass
class ClipsConfig:
    enabled: bool = True
    dir: str = "data/clips"
    duration_s: float = 10.0
    pre_roll_s: float = 2.0
    disable_audio: bool = True
    max_width: int = 1280
    preset: str = "ultrafast"
    crf: int = 26
    ring_buffer_enabled: bool = True
    ring_buffer_seconds: float = 12.0
    ring_buffer_fps: float = 5.0
    ring_buffer_max_width: int = 960
    ring_buffer_jpeg_quality: int = 80
    ring_buffer_max_mb: float = 24.0


@dataclass
class RetentionConfig:
    max_days: int = 7
    max_total_mb: float = 500.0
    manifest_name: str = ".petvision_manifest.json"


@dataclass
class StorageConfig:
    sqlite_path: str = "data/petvision.db"
    jsonl_path: str = "data/events.jsonl"


@dataclass
class ReviewWebConfig:
    host: str = "127.0.0.1"
    port: int = 8765


@dataclass
class PetVisionConfig:
    project_root: Path = field(default_factory=lambda: Path.cwd().resolve())
    source: SourceConfig = field(default_factory=SourceConfig)
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    zone: ZoneConfig = field(default_factory=ZoneConfig)
    events: EventsConfig = field(default_factory=EventsConfig)
    clips: ClipsConfig = field(default_factory=ClipsConfig)
    retention: RetentionConfig = field(default_factory=RetentionConfig)
    storage: StorageConfig = field(default_factory=StorageConfig)
    review_web: ReviewWebConfig = field(default_factory=ReviewWebConfig)

    def resolve_path(self, rel_path: str) -> Path:
        """将相对配置路径解析为工作区内的绝对路径。"""
        safe_rel = ensure_relative_path(rel_path, self.project_root)
        return (self.project_root / safe_rel).resolve()

    def validate(self) -> None:
        """校验关键参数范围与安全红线。"""
        if self.source.kind not in VALID_SOURCE_KINDS:
            raise ValueError(f"不支持的 source.kind: {self.source.kind}，可选: {sorted(VALID_SOURCE_KINDS)}")
        if self.source.sample_fps <= 0:
            raise ValueError("source.sample_fps 必须大于 0")
        if self.source.stall_timeout_s <= 0:
            raise ValueError("source.stall_timeout_s 必须大于 0")
        if self.source.reconnect_initial_delay_s <= 0 or self.source.reconnect_max_delay_s < self.source.reconnect_initial_delay_s:
            raise ValueError("重连退避时间参数无效")
        if self.source.analysis_max_width < 0:
            raise ValueError("source.analysis_max_width 不能小于 0")
        if self.source.decode_threads < 0:
            raise ValueError("source.decode_threads 不能小于 0")
        if self.source.hevc_keyframe_grace_s < 0:
            raise ValueError("source.hevc_keyframe_grace_s 不能小于 0")
        if self.source.hevc_startup_max_empty_reads < 0:
            raise ValueError("source.hevc_startup_max_empty_reads 不能小于 0")

        if self.detector.backend not in VALID_DETECTOR_BACKENDS:
            raise ValueError(f"不支持的 detector.backend: {self.detector.backend}")
        if not (0.0 < self.detector.score_threshold <= 1.0):
            raise ValueError("detector.score_threshold 必须在 (0, 1] 之间")
        if not (0.0 <= self.detector.unknown_threshold <= self.detector.score_threshold):
            raise ValueError("detector.unknown_threshold 必须在 [0, score_threshold] 之间")
        if self.detector.num_threads < 1:
            raise ValueError("detector.num_threads 必须 >= 1")

        if len(self.zone.polygon) < 3:
            raise ValueError("zone.polygon 至少需要 3 个归一化顶点")
        for idx, (x, y) in enumerate(self.zone.polygon):
            if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
                raise ValueError(f"zone.polygon 第 {idx} 个顶点 ({x}, {y}) 超出归一化范围 [0.0, 1.0]")
        if self.zone.camera_shift.warmup_frames < 0:
            raise ValueError("zone.camera_shift.warmup_frames 不能小于 0")
        if self.zone.camera_shift.auto_recover_frames < 0:
            raise ValueError("zone.camera_shift.auto_recover_frames 不能小于 0")
        if not (0.0 <= self.zone.camera_shift.illumination_corr_threshold <= 1.0):
            raise ValueError("zone.camera_shift.illumination_corr_threshold 必须在 [0.0, 1.0] 之间")

        if self.events.confirm_seconds <= 0:
            raise ValueError("events.confirm_seconds 必须大于 0")
        if self.events.leave_seconds <= 0:
            raise ValueError("events.leave_seconds 必须大于 0")

        if self.clips.duration_s <= 0:
            raise ValueError("clips.duration_s 必须大于 0")
        if self.clips.pre_roll_s < 0:
            raise ValueError("clips.pre_roll_s 不能小于 0")
        if self.clips.max_width < 0:
            raise ValueError("clips.max_width 不能小于 0")
        if not (0 <= self.clips.crf <= 51):
            raise ValueError("clips.crf 必须在 [0, 51] 之间")
        if self.clips.ring_buffer_seconds <= 0:
            raise ValueError("clips.ring_buffer_seconds 必须大于 0")
        if self.clips.ring_buffer_fps <= 0:
            raise ValueError("clips.ring_buffer_fps 必须大于 0")
        if self.clips.ring_buffer_max_width < 0:
            raise ValueError("clips.ring_buffer_max_width 不能小于 0")
        if not (1 <= self.clips.ring_buffer_jpeg_quality <= 100):
            raise ValueError("clips.ring_buffer_jpeg_quality 必须在 [1, 100] 之间")
        if self.clips.ring_buffer_max_mb <= 0:
            raise ValueError("clips.ring_buffer_max_mb 必须大于 0")
        if self.retention.max_days < 0 or self.retention.max_total_mb <= 0:
            raise ValueError("retention 参数无效")

        # 强制内部数据、模型、片段与存储使用相对路径
        self.clips.dir = ensure_relative_path(self.clips.dir, self.project_root)
        self.storage.sqlite_path = ensure_relative_path(self.storage.sqlite_path, self.project_root)
        self.storage.jsonl_path = ensure_relative_path(self.storage.jsonl_path, self.project_root)
        if self.detector.model_path:
            self.detector.model_path = ensure_relative_path(self.detector.model_path, self.project_root)


def _merge_dataclass(instance: Any, data: dict[str, Any] | None) -> Any:
    if not data:
        return instance
    for key, value in data.items():
        if hasattr(instance, key):
            setattr(instance, key, value)
    return instance


def load_config(
    config_path: str | Path | None = None,
    project_root: str | Path | None = None,
) -> PetVisionConfig:
    """加载 YAML 配置文件并返回经过校验的 PetVisionConfig。"""
    root = Path(project_root).resolve() if project_root else Path.cwd().resolve()
    cfg = PetVisionConfig(project_root=root)

    if config_path is not None:
        path = Path(config_path)
        if not path.exists():
            raise FileNotFoundError(f"配置文件不存在: {path}")
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}

        _merge_dataclass(cfg.source, raw.get("source"))
        det_raw = dict(raw.get("detector") or {})
        if "input_size" in det_raw:
            sz = det_raw["input_size"]
            det_raw["input_size"] = (int(sz[0]), int(sz[1]))
        _merge_dataclass(cfg.detector, det_raw)

        zone_raw = dict(raw.get("zone") or {})
        shift_raw = zone_raw.pop("camera_shift", None)
        if "polygon" in zone_raw:
            zone_raw["polygon"] = [(float(pt[0]), float(pt[1])) for pt in zone_raw["polygon"]]
        _merge_dataclass(cfg.zone, zone_raw)
        _merge_dataclass(cfg.zone.camera_shift, shift_raw)

        _merge_dataclass(cfg.events, raw.get("events"))
        _merge_dataclass(cfg.clips, raw.get("clips"))
        _merge_dataclass(cfg.retention, raw.get("retention"))
        _merge_dataclass(cfg.storage, raw.get("storage"))
        _merge_dataclass(cfg.review_web, raw.get("review_web"))

    cfg.validate()
    return cfg
