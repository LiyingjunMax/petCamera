#!/usr/bin/env python3
"""真实 ONNX 猫狗检测器 + 离线视频端到端闭环演示与验证脚本。

完整跑通：
  合成含真实猫狗素材的离线 MP4 视频
  -> VideoStreamReader (2 fps 抽帧)
  -> YoloxOnnxDetector (models/yolox_tiny.onnx 真实推理)
  -> ZoneChecker (归一化食盆区域底边中点判断)
  -> EventTracker (3s 确认 / 10s 离开 / max_count)
  -> ClipRecorder (FFmpeg 导出约 10s 无声片段 -an)
  -> ffprobe + ffmpeg 校验无音轨且可完整解码多帧
  -> EventStore (SQLite + JSONL 相对路径落盘)

用法：
  .venv/bin/python scripts/run_e2e_offline_demo.py
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import cv2
import numpy as np

from petvision.clips import verify_clip_decodable
from petvision.config import PetVisionConfig
from petvision.pipeline import PetVisionPipeline


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def build_real_pet_offline_video(
    output_video: Path,
    cats_img_path: Path,
    dogs_img_path: Path,
    fps: int = 4,
    size: tuple[int, int] = (640, 360),
) -> Path:
    """用公开免版权猫狗图片合成固定机位进出食盆区的离线测试视频（约 28 秒）。

    时间轴设计：
    - 0.0s ~ 2.0s  : 空食盆背景
    - 2.0s ~ 8.0s  : 两只真猫出现在食盆区域内（持续 6 秒 >= 3 秒）
    - 8.0s ~ 19.5s : 空食盆背景（离开 11.5 秒 >= 10 秒，猫到访结算关闭）
    - 19.5s ~ 25.5s: 两只真狗出现在食盆区域内（持续 6 秒 >= 3 秒）
    - 25.5s ~ 28.0s: 空食盆背景并正常结束
    """
    cats_img = cv2.imread(str(cats_img_path))
    dogs_img = cv2.imread(str(dogs_img_path))
    if cats_img is None or dogs_img is None:
        raise FileNotFoundError(f"缺少公开测试图片素材: {cats_img_path} / {dogs_img_path}")

    w, h = size
    # 构造固定室内地板与食盆区域背景（带柔和纹理，保证机位偏移检测不误报）
    bg = np.full((h, w, 3), (218, 214, 206), dtype=np.uint8)
    # 四周固定背景元素（墙踢脚线、柜角）
    cv2.rectangle(bg, (0, 0), (w, 55), (185, 180, 172), -1)
    cv2.rectangle(bg, (0, 55), (55, h), (195, 190, 182), -1)
    cv2.rectangle(bg, (w - 55, 55), (w, h), (195, 190, 182), -1)
    # 食盆区域可视化框（对应归一化 [0.15, 0.35] ~ [0.85, 0.96]）
    cv2.rectangle(bg, (int(w * 0.15), int(h * 0.35)), (int(w * 0.85), int(h * 0.96)), (90, 150, 90), 2)
    cv2.ellipse(bg, (w // 2, int(h * 0.88)), (48, 14), 0, 0, 360, (120, 120, 140), -1)

    # 缩放猫狗素材嵌入食盆区域中上部，使检测框底边中点稳定落入食盆区域，且不触动边缘防偏移区域
    patch_w, patch_h = 360, 210
    px1 = (w - patch_w) // 2
    py1 = 105
    cats_patch = cv2.resize(cats_img, (patch_w, patch_h), interpolation=cv2.INTER_AREA)
    dogs_patch = cv2.resize(dogs_img, (patch_w, patch_h), interpolation=cv2.INTER_AREA)

    output_video.parent.mkdir(parents=True, exist_ok=True)
    writer = cv2.VideoWriter(str(output_video), cv2.VideoWriter_fourcc(*"mp4v"), float(fps), (w, h))
    if not writer.isOpened():
        raise RuntimeError(f"无法创建离线测试视频: {output_video}")

    total_frames = int(28.0 * fps)
    for i in range(total_frames):
        t = i / float(fps)
        frame = bg.copy()
        if 2.0 <= t <= 8.0:
            frame[py1 : py1 + patch_h, px1 : px1 + patch_w] = cats_patch
        elif 19.5 <= t <= 25.5:
            frame[py1 : py1 + patch_h, px1 : px1 + patch_w] = dogs_patch
        writer.write(frame)
    writer.release()
    return output_video


def run_e2e_demo(work_root: Path | None = None) -> dict[str, object]:
    assets_dir = PROJECT_ROOT / "data" / "sample_assets"
    cats_img = assets_dir / "two_cats.png"
    dogs_img = assets_dir / "two_dogs.jpg"

    root = (work_root or PROJECT_ROOT).resolve()
    demo_video = root / "data" / "sample_assets" / "offline_e2e_demo.mp4"
    build_real_pet_offline_video(demo_video, cats_img, dogs_img)

    cfg = PetVisionConfig(project_root=root)
    cfg.source.kind = "file"
    cfg.source.uri = str(demo_video)
    cfg.source.sample_fps = 2.0
    cfg.detector.backend = "yolox_onnx"
    # 若在临时目录跑测试，直接引用工作区 models/yolox_tiny.onnx
    model_abs = PROJECT_ROOT / "models" / "yolox_tiny.onnx"
    cfg.detector.model_path = "models/yolox_tiny.onnx"
    cfg.zone.name = "food_bowl"
    cfg.zone.polygon = [(0.15, 0.35), (0.85, 0.35), (0.85, 0.96), (0.15, 0.96)]
    cfg.zone.camera_shift.enabled = True
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 10.0
    cfg.clips.enabled = True
    cfg.clips.duration_s = 10.0
    cfg.clips.disable_audio = True

    from petvision.detector import YoloxOnnxDetector

    detector = YoloxOnnxDetector(cfg.detector, model_abs)
    t0 = time.perf_counter()
    pipeline = PetVisionPipeline(cfg, detector=detector)
    result = pipeline.run()
    elapsed_s = round(time.perf_counter() - t0, 2)

    clip_checks = []
    for ev in result.events:
        clip_abs = cfg.resolve_path(ev.clip_path) if ev.clip_path else None
        ver = verify_clip_decodable(clip_abs) if clip_abs else None
        clip_checks.append(
            {
                "event_id": ev.event_id,
                "species": ev.species,
                "duration_s": ev.duration_s,
                "max_count": ev.max_count,
                "status": ev.status,
                "clip_path": ev.clip_path,
                "clip_ok": bool(ver and ver.ok),
                "clip_frames": ver.nb_frames if ver else 0,
                "clip_duration_s": ver.duration_s if ver else 0.0,
                "clip_audio_streams": ver.audio_streams if ver else -1,
            }
        )

    return {
        "elapsed_s": elapsed_s,
        "peak_rss_mb": result.peak_rss_mb,
        "stream_stats": result.stream_stats.to_dict(),
        "camera_shift_alerts": result.camera_shift_alerts,
        "events_count": len(result.events),
        "events": [e.to_dict() for e in result.events],
        "clip_checks": clip_checks,
        "sqlite_path": cfg.storage.sqlite_path,
        "jsonl_path": cfg.storage.jsonl_path,
    }


def main() -> int:
    summary = run_e2e_demo()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    all_clips_ok = bool(summary["clip_checks"]) and all(c["clip_ok"] for c in summary["clip_checks"])  # type: ignore[index]
    species_found = {e["species"] for e in summary["events"]}  # type: ignore[index]
    if not ({"cat", "dog"}.issubset(species_found) and all_clips_ok):
        print("端到端验证未满足预期（需检测到 cat 与 dog 且全部无声短片可解码）", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
