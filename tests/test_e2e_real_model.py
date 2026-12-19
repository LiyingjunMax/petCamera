"""真实 YOLOX-tiny ONNX 模型 + 离线视频端到端闭环集成测试。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def test_real_onnx_model_offline_video_end_to_end(tmp_path: Path) -> None:
    model_path = PROJECT_ROOT / "models" / "yolox_tiny.onnx"
    cats_img = PROJECT_ROOT / "data" / "sample_assets" / "two_cats.png"
    dogs_img = PROJECT_ROOT / "data" / "sample_assets" / "two_dogs.jpg"
    if not (model_path.exists() and cats_img.exists() and dogs_img.exists()):
        pytest.skip("缺少本地模型或公开测试图片素材，跳过真实模型端到端测试")

    spec = importlib.util.spec_from_file_location(
        "run_e2e_offline_demo", PROJECT_ROOT / "scripts" / "run_e2e_offline_demo.py"
    )
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    summary = mod.run_e2e_demo(work_root=tmp_path)

    # 1. 正常读完离线视频，无机位偏移误报
    assert summary["stream_stats"]["completed_normally"] is True
    assert summary["stream_stats"]["sampled_frames"] >= 50
    assert summary["camera_shift_alerts"] == []

    # 2. 真实 ONNX 模型准确识别出猫与狗各 1 次到访
    events = summary["events"]
    by_species = {e["species"]: e for e in events}
    assert "cat" in by_species, f"未检测到 cat 事件: {events}"
    assert "dog" in by_species, f"未检测到 dog 事件: {events}"
    assert by_species["cat"]["status"] == "completed"
    assert by_species["dog"]["status"] == "completed"
    assert by_species["cat"]["max_count"] >= 1
    assert by_species["dog"]["max_count"] >= 1

    # 3. 10 秒无声片段均已导出、路径为相对路径、无音轨且可完整重解码出多帧
    for chk in summary["clip_checks"]:
        assert chk["clip_path"].startswith("data/clips/")
        assert chk["clip_ok"] is True
        assert chk["clip_audio_streams"] == 0
        assert chk["clip_frames"] > 1

    # 4. SQLite 与 JSONL 落盘完整
    assert (tmp_path / "data" / "petvision.db").exists()
    jsonl_file = tmp_path / "data" / "events.jsonl"
    assert jsonl_file.exists()
    assert len([line for line in jsonl_file.read_text(encoding="utf-8").splitlines() if line.strip()]) == len(events)

    # 5. 峰值内存符合 NAS 低内存纪律（< 512 MiB）
    assert summary["peak_rss_mb"] < 512.0
