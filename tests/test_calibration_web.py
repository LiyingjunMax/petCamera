"""可视化食盆区域标定页与后端 API 自动化测试（图片/视频抽首帧、归一化多边形校验、私有配置保存、单帧检测落点预览）。"""

from __future__ import annotations

import base64
import json
from pathlib import Path
import shutil
import subprocess
import threading
import urllib.error
import urllib.request

import cv2
import numpy as np
import pytest
import yaml

from petvision import review_web
from petvision.config import PetVisionConfig
from petvision.detector import BaseDetector, Detection, YoloxOnnxDetector
from petvision.review_web import create_review_server
from petvision.storage import EventStore


PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _FixedBoxDetector(BaseDetector):
    """确定性检测桩：精确测试底边中点 ((x1+x2)/2, y2) 落点判定。"""

    def detect(self, frame: np.ndarray, timestamp_s: float = 0.0) -> list[Detection]:
        h, w = frame.shape[:2]
        return [
            # cat: 底边中点 (0.50, 0.70) -> 落在食盆区内
            Detection(
                species="cat",
                confidence=0.88,
                bbox=(0.40 * w, 0.30 * h, 0.60 * w, 0.70 * h),
                norm_bbox=(0.40, 0.30, 0.60, 0.70),
                raw_label="cat",
            ),
            # dog: 框体上半部接近区域但底边中点 (0.10, 0.80) 在食盆区左侧外 -> 应判区外
            Detection(
                species="dog",
                confidence=0.79,
                bbox=(0.05 * w, 0.40 * h, 0.15 * w, 0.80 * h),
                norm_bbox=(0.05, 0.40, 0.15, 0.80),
                raw_label="dog",
            ),
            # unknown: 底边中点 (0.55, 0.85) -> 落在食盆区内
            Detection(
                species="unknown",
                confidence=0.28,
                bbox=(0.45 * w, 0.55 * h, 0.65 * w, 0.85 * h),
                norm_bbox=(0.45, 0.55, 0.65, 0.85),
                raw_label="cat",
            ),
        ]


def _post_json(url: str, payload: dict) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _make_sample_video(path: Path) -> None:
    writer = cv2.VideoWriter(str(path), cv2.VideoWriter_fourcc(*"mp4v"), 5.0, (320, 240))
    assert writer.isOpened()
    for i in range(10):
        frame = np.full((240, 320, 3), 60 + i * 10, dtype=np.uint8)
        cv2.rectangle(frame, (80, 60), (240, 200), (30, 180, 90), -1)
        writer.write(frame)
    writer.release()


def test_calibration_web_image_video_polygon_save_and_preview(tmp_path: Path) -> None:
    # 准备示例配置（验证绝不被污染）
    configs_dir = tmp_path / "configs"
    configs_dir.mkdir(parents=True, exist_ok=True)
    example_yaml = configs_dir / "petvision.example.yaml"
    example_original = (PROJECT_ROOT / "configs" / "petvision.example.yaml").read_text(encoding="utf-8")
    example_yaml.write_text(example_original, encoding="utf-8")

    # 准备参考图片与本地视频（含 mp4 与 mkv）
    assets_dir = tmp_path / "data" / "sample_assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    img_path = assets_dir / "frame.jpg"
    sample_img = np.full((240, 320, 3), 180, dtype=np.uint8)
    cv2.imwrite(str(img_path), sample_img)

    mp4_path = assets_dir / "sample.mp4"
    _make_sample_video(mp4_path)

    mkv_path = assets_dir / "sample.mkv"
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg:
        res = subprocess.run(
            [ffmpeg, "-nostdin", "-y", "-v", "error", "-i", str(mp4_path), "-c:v", "copy", "-an", str(mkv_path)],
            check=False,
        )
        assert res.returncode == 0

    store = EventStore(tmp_path, "data/petvision.db", "data/events.jsonl")
    cfg = PetVisionConfig(project_root=tmp_path)
    server = create_review_server(
        store,
        clips_dir="data/clips",
        host="127.0.0.1",
        port=0,
        config=cfg,
        detector=_FixedBoxDetector(),
    )
    host, port = server.server_address
    base = f"http://{host}:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # 1. 访问标定 HTML 页面
        with urllib.request.urlopen(f"{base}/calibrate", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "食盆区域标定" in html
            assert "底边中点" in html

        # 2. 列出工作区参考素材（尚未存在 private/calibration_frame.jpg 时 default_source 为 None）
        with urllib.request.urlopen(f"{base}/api/calibration/sources", timeout=5) as resp:
            sources_payload = json.loads(resp.read().decode("utf-8"))
            sources = sources_payload["sources"]
            paths = {item["path"] for item in sources}
            assert "data/sample_assets/frame.jpg" in paths
            assert "data/sample_assets/sample.mp4" in paths
            assert sources_payload["default_source"] is None

        for value in (-1, 2**31, True, 1.5, "1.0", None, []):
            with pytest.raises(urllib.error.HTTPError) as err:
                _post_json(f"{base}/api/calibration/load-frame", {"path": img_path.relative_to(tmp_path).as_posix(), "frame_index": value})
            assert err.value.code == 400

        # 2b. 当 private/calibration_frame.jpg 存在时，自动置顶并返回 default_source
        private_dir = tmp_path / "private"
        private_dir.mkdir(parents=True, exist_ok=True)
        cal_frame = private_dir / "calibration_frame.jpg"
        cv2.imwrite(str(cal_frame), sample_img)
        with urllib.request.urlopen(f"{base}/api/calibration/sources", timeout=5) as resp:
            sources_payload2 = json.loads(resp.read().decode("utf-8"))
            assert sources_payload2["default_source"] == "private/calibration_frame.jpg"
            assert sources_payload2["sources"][0]["path"] == "private/calibration_frame.jpg"
        assert "private/calibration_frame.jpg" in html and "loadFrameByPath" in html

        # 3. 通过相对路径加载静态图片
        st, img_data = _post_json(f"{base}/api/calibration/load-frame", {"path": "data/sample_assets/frame.jpg"})
        assert st == 200
        assert img_data["source_type"] == "image"
        assert img_data["width"] == 320
        assert img_data["height"] == 240
        assert img_data["image_data_url"].startswith("data:image/jpeg;base64,")

        # 4. 通过相对路径从视频抽取首帧（mp4）
        st, vid_data = _post_json(f"{base}/api/calibration/load-frame", {"path": "data/sample_assets/sample.mp4"})
        assert st == 200
        assert vid_data["source_type"] == "video"
        assert vid_data["width"] == 320
        assert vid_data["height"] == 240

        # 验证可通过 frame URL 直接读取 JPEG
        with urllib.request.urlopen(f"{base}{vid_data['image_url']}", timeout=5) as resp:
            assert resp.status == 200
            assert resp.headers.get("Content-Type") == "image/jpeg"
            assert len(resp.read()) > 100

        # 5. 通过 Base64 上传本地视频（如 Windows 的 sample.mkv）自动抽首帧
        upload_src = mkv_path if mkv_path.exists() else mp4_path
        b64 = base64.b64encode(upload_src.read_bytes()).decode("ascii")
        st, up_data = _post_json(
            f"{base}/api/calibration/load-frame",
            {"filename": upload_src.name, "data_base64": b64},
        )
        assert st == 200
        assert up_data["source_type"] == "video"
        assert up_data["width"] == 320 and up_data["height"] == 240

        # 6. 一键单帧检测与底边中点命中预览
        polygon = [[0.25, 0.50], [0.75, 0.50], [0.75, 0.92], [0.25, 0.92]]
        st, preview = _post_json(
            f"{base}/api/calibration/preview-detect",
            {"frame_id": up_data["frame_id"], "zone_name": "food_bowl", "polygon": polygon},
        )
        assert st == 200
        assert preview["total_detections"] == 3
        assert preview["in_zone_count"] == 2
        by_sp = {d["species"]: d for d in preview["detections"]}
        assert by_sp["cat"]["bottom_center"] == [0.5, 0.7]
        assert by_sp["cat"]["in_zone"] is True
        assert by_sp["dog"]["bottom_center"] == [0.1, 0.8]
        assert by_sp["dog"]["in_zone"] is False
        assert by_sp["unknown"]["in_zone"] is True

        # 7. 非法归一化坐标（顶点数 < 3 或超出 [0, 1]）返回 400
        for bad_poly in ([[0.1, 0.2], [0.5, 0.5]], [[0.1, 0.2], [1.2, 0.3], [0.5, 0.8]]):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                _post_json(
                    f"{base}/api/calibration/save-zone",
                    {"zone_name": "food_bowl", "polygon": bad_poly},
                )
            assert exc_info.value.code == 400

        # 8. 拒绝覆盖示例配置 configs/petvision.example.yaml 或越权写入 private/ 之外
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            _post_json(
                f"{base}/api/calibration/save-zone",
                {
                    "zone_name": "food_bowl",
                    "polygon": polygon,
                    "target_path": "configs/petvision.example.yaml",
                },
            )
        assert exc_info.value.code == 400

        # 9. 正常保存到 private/petvision.local.yaml，并验证不污染示例配置
        st, saved = _post_json(
            f"{base}/api/calibration/save-zone",
            {"zone_name": "cat_bowl", "polygon": polygon},
        )
        assert st == 200
        assert saved["saved_path"] == "private/petvision.local.yaml"
        assert 'name: "cat_bowl"' in saved["yaml_snippet"]

        local_file = tmp_path / "private" / "petvision.local.yaml"
        assert local_file.exists()
        saved_yaml = yaml.safe_load(local_file.read_text(encoding="utf-8"))
        assert saved_yaml["zone"]["name"] == "cat_bowl"
        assert saved_yaml["zone"]["polygon"] == polygon
        # 示例配置文件原封不动
        assert example_yaml.read_text(encoding="utf-8") == example_original

        # 10. GET /api/calibration/zone 能正确回读私有配置中的已保存区域
        with urllib.request.urlopen(f"{base}/api/calibration/zone", timeout=5) as resp:
            zone_info = json.loads(resp.read().decode("utf-8"))
            assert zone_info["exists_local"] is True
            assert zone_info["zone_name"] == "cat_bowl"
            assert zone_info["polygon"] == polygon
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)


def test_calibration_preview_detect_with_real_yolox_model(tmp_path: Path) -> None:
    model_path = PROJECT_ROOT / "models" / "yolox_tiny.onnx"
    cats_img = PROJECT_ROOT / "data" / "sample_assets" / "two_cats.png"
    if not (model_path.exists() and cats_img.exists()):
        pytest.skip("缺少本地 YOLOX-tiny 模型或猫样本图，跳过真实模型标定预览测试")

    cfg = PetVisionConfig(project_root=tmp_path)
    detector = YoloxOnnxDetector(cfg.detector, model_path)
    store = EventStore(tmp_path, "data/petvision.db", "data/events.jsonl")

    server = create_review_server(
        store,
        clips_dir="data/clips",
        host="127.0.0.1",
        port=0,
        config=cfg,
        detector=detector,
    )
    host, port = server.server_address
    base = f"http://{host}:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        b64 = base64.b64encode(cats_img.read_bytes()).decode("ascii")
        st, loaded = _post_json(
            f"{base}/api/calibration/load-frame",
            {"filename": "two_cats.png", "data_base64": b64},
        )
        assert st == 200
        # 全画面多边形确保检出的猫底边中点全部命中
        full_poly = [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
        st, preview = _post_json(
            f"{base}/api/calibration/preview-detect",
            {"frame_id": loaded["frame_id"], "polygon": full_poly},
        )
        assert st == 200
        assert preview["total_detections"] >= 1
        assert preview["in_zone_count"] >= 1
        assert any(d["species"] == "cat" and d["in_zone"] is True for d in preview["detections"])
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)


def test_calibration_directory_boundaries(tmp_path: Path) -> None:
    store = EventStore(tmp_path, "data/petvision.db", "data/events.jsonl")
    other = tmp_path / "other"
    other.mkdir()
    (other / "frame.jpg").touch()
    (tmp_path / "data" / "sample_assets").symlink_to(other)
    private = tmp_path / "private"
    private.symlink_to(other)
    with create_review_server(store, "data/clips", port=0) as server:
        assert server.list_calibration_sources() == []
        with pytest.raises(ValueError):
            review_web.validate_private_config_target(tmp_path, "private/zone.yml")
        private.unlink()
        nested = private / "相机 1"
        nested.mkdir(parents=True)
        frame = nested / "frame.JPG"
        frame.touch()
        (private / "linked.jpg").symlink_to(other / "frame.jpg")
        (private / "alias").symlink_to(other)
        assert server.list_calibration_sources() == [{"path": "private/相机 1/frame.JPG", "kind": "image"}]
        assert server.calibration_file("private/相机 1/frame.JPG") == frame
        for name in ("other/frame.jpg", "private/linked.jpg", "private/alias/frame.jpg", "private/missing.jpg"):
            with pytest.raises(FileNotFoundError):
                server.calibration_file(name)
        for name in (str(frame), "../other", r"private\..\other", "C:/frame.jpg", "private/a\x00.jpg"):
            with pytest.raises(ValueError):
                review_web._web_relative_path(name)
        config = nested / "custom.yml"
        config.write_text("source: {sample_fps: 3}\n")
        (private / "copy.yml").hardlink_to(config)
        for target in ("private/alias/config.yml", "private/copy.yml", "private/config.txt"):
            with pytest.raises(ValueError):
                review_web.validate_private_config_target(tmp_path, target)
        (private / "copy.yml").unlink()
        server.save_zone_to_private_config("bowl", [(0, 0), (1, 0), (1, 1)], "private/相机 1/custom.yml")
        assert yaml.safe_load(config.read_text())["source"] == {"sample_fps": 3}


def test_upload_ffmpeg_arguments(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = []

    def run(cmd, **kwargs):
        path = Path(cmd[cmd.index("-i") + 1])
        assert path.is_absolute() and path.name == "input.mkv"
        assert path.read_bytes() == b"video"
        assert cmd[cmd.index("-protocol_whitelist") + 1] == "file"
        assert cmd[cmd.index("-vf") + 1] == r"select=gte(n\,3)"
        assert not kwargs.get("shell")
        calls.append(path)
        return subprocess.CompletedProcess(cmd, 1, stdout=b"")

    monkeypatch.setattr(review_web.shutil, "which", lambda _: "/usr/bin/ffmpeg")
    monkeypatch.setattr(review_web.subprocess, "run", run)
    empty_capture = cv2.VideoCapture()
    monkeypatch.setattr(cv2, "VideoCapture", lambda _: empty_capture)
    with pytest.raises(ValueError, match="不支持"):
        review_web.extract_reference_frame_from_bytes("invalid.txt", b"video")
    with pytest.raises(ValueError, match="无法从视频"):
        review_web.extract_reference_frame_from_bytes("folder/家庭 录像.MKV", b"video", 3)
    assert len(calls) == 1 and not calls[0].exists()


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="缺少 FFmpeg")
def test_ffmpeg_frame_selection(tmp_path: Path) -> None:
    video = tmp_path / "sample video.mp4"
    _make_sample_video(video)
    frame = review_web._extract_first_frame_ffmpeg(video, 2)
    assert frame is not None and frame.shape == (240, 320, 3)
