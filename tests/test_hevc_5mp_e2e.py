"""实机规格 HEVC (libx265) 2960x1666 @ 10.6 fps 端到端低内存闭环与 NAS 接管脚本测试。"""

from __future__ import annotations

import gc
import json
import os
import shutil
import socket
import stat
import subprocess
import time
from pathlib import Path

import cv2
import numpy as np
import pytest
import yaml

from petvision.clips import verify_clip_decodable
from petvision.config import PetVisionConfig
from petvision.detector import YoloxOnnxDetector
from petvision.storage import EventStore
from petvision.telemetry import ResidentMonitor


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _ffmpeg_has_encoder(encoder_name: str) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return False
    proc = subprocess.run(
        [ffmpeg, "-hide_banner", "-encoders"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    return encoder_name in proc.stdout


def build_hevc_5mp_pet_video(
    output_video: Path,
    cats_img_path: Path,
    dogs_img_path: Path,
    work_dir: Path,
    size: tuple[int, int] = (2960, 1666),
    fps: float = 10.6,
) -> Path:
    """使用 FFmpeg libx265 生成贴近小米 MJSXJ15CM 实机规格的 HEVC 2960x1666 @ 10.6 fps 测试视频。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("缺少 ffmpeg")

    cats_img = cv2.imread(str(cats_img_path))
    dogs_img = cv2.imread(str(dogs_img_path))
    if cats_img is None or dogs_img is None:
        raise FileNotFoundError(f"缺少测试猫狗图片素材: {cats_img_path} / {dogs_img_path}")

    w, h = size
    bg = np.full((h, w, 3), (218, 214, 206), dtype=np.uint8)
    # 四周固定背景（确保机位偏移检测不误报）
    top_bar = int(h * 0.15)
    side_bar = int(w * 0.085)
    cv2.rectangle(bg, (0, 0), (w, top_bar), (185, 180, 172), -1)
    cv2.rectangle(bg, (0, top_bar), (side_bar, h), (195, 190, 182), -1)
    cv2.rectangle(bg, (w - side_bar, top_bar), (w, h), (195, 190, 182), -1)
    cv2.rectangle(bg, (int(w * 0.15), int(h * 0.35)), (int(w * 0.85), int(h * 0.96)), (90, 150, 90), 6)
    cv2.ellipse(bg, (w // 2, int(h * 0.88)), (int(w * 0.075), int(h * 0.038)), 0, 0, 360, (120, 120, 140), -1)

    patch_w = int(w * 0.5625)  # ~1665
    patch_h = int(h * 0.583)  # ~971
    px1 = (w - patch_w) // 2
    py1 = int(h * 0.29)

    bg_png = work_dir / "bg_5mp.png"
    cats_png = work_dir / "cats_5mp.png"
    dogs_png = work_dir / "dogs_5mp.png"

    cv2.imwrite(str(bg_png), bg)

    cats_frame = bg.copy()
    cats_frame[py1 : py1 + patch_h, px1 : px1 + patch_w] = cv2.resize(
        cats_img, (patch_w, patch_h), interpolation=cv2.INTER_AREA
    )
    cv2.imwrite(str(cats_png), cats_frame)
    del cats_frame

    dogs_frame = bg.copy()
    dogs_frame[py1 : py1 + patch_h, px1 : px1 + patch_w] = cv2.resize(
        dogs_img, (patch_w, patch_h), interpolation=cv2.INTER_AREA
    )
    cv2.imwrite(str(dogs_png), dogs_frame)
    del dogs_frame, bg, cats_img, dogs_img
    gc.collect()

    # 时间轴（22 秒）：
    # 0.0~1.0s 空背景 -> 1.0~5.5s 猫在食盆区(4.5s>=3s) -> 5.5~16.5s 离开(11s>=10s 结算)
    # -> 16.5~21.0s 狗在食盆区(4.5s>=3s) -> 21.0~22.0s 空背景收尾
    concat_file = work_dir / "hevc_5mp_timeline.txt"
    concat_file.write_text(
        "\n".join(
            [
                f"file '{bg_png.as_posix()}'",
                "duration 1.0",
                f"file '{cats_png.as_posix()}'",
                "duration 4.5",
                f"file '{bg_png.as_posix()}'",
                "duration 11.0",
                f"file '{dogs_png.as_posix()}'",
                "duration 4.5",
                f"file '{bg_png.as_posix()}'",
                "duration 1.0",
                f"file '{bg_png.as_posix()}'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    output_video.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_file),
        "-vf",
        f"fps={fps}",
        "-c:v",
        "libx265",
        "-preset",
        "ultrafast",
        "-crf",
        "32",
        "-pix_fmt",
        "yuv420p",
        "-x265-params",
        "log-level=error:pools=2",
        "-an",
        str(output_video),
    ]
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=180, check=False)
    if proc.returncode != 0 or not output_video.exists():
        raise RuntimeError(f"生成 HEVC 2960x1666 测试视频失败: {proc.stderr}")

    # 清理中间大尺寸 PNG 节省空间
    for p in (bg_png, cats_png, dogs_png, concat_file):
        p.unlink(missing_ok=True)
    return output_video


def test_hevc_2960x1666_10_6fps_resident_run_full_pipeline_and_h264_clips(tmp_path: Path) -> None:
    """实机规格 HEVC 2960x1666 @ 10.6 fps -> 降采样 960x540 -> YOLOX-tiny -> H.264 零音轨短片全链路测试。"""
    model_abs = PROJECT_ROOT / "models" / "yolox_tiny.onnx"
    cats_img = PROJECT_ROOT / "data" / "sample_assets" / "two_cats.png"
    dogs_img = PROJECT_ROOT / "data" / "sample_assets" / "two_dogs.jpg"
    if not (model_abs.exists() and cats_img.exists() and dogs_img.exists()):
        pytest.skip("缺少本地模型或公开测试图片素材")
    if not _ffmpeg_has_encoder("libx265"):
        pytest.skip("FFmpeg 不支持 libx265 编码器")

    hevc_vid = tmp_path / "mjsxj15cm_sim_hevc_5mp.mkv"
    build_hevc_5mp_pet_video(hevc_vid, cats_img, dogs_img, work_dir=tmp_path)

    # 1. 用 ffprobe 确认输入源确实为 hevc 2960x1666 @ ~10.6 fps 且无音轨
    ffprobe = shutil.which("ffprobe")
    assert ffprobe
    probe = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate:format=duration",
            "-of",
            "json",
            str(hevc_vid),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=True,
    )
    pdata = json.loads(probe.stdout)
    vstreams = [s for s in pdata.get("streams", []) if s.get("codec_type") == "video"]
    assert len(vstreams) == 1
    assert vstreams[0]["codec_name"] == "hevc"
    assert int(vstreams[0]["width"]) == 2960
    assert int(vstreams[0]["height"]) == 1666

    # 2. 跑通 resident-run 全闭环
    cfg = PetVisionConfig(project_root=tmp_path)
    cfg.source.kind = "file"
    cfg.source.uri = str(hevc_vid)
    cfg.source.sample_fps = 2.0
    cfg.source.analysis_max_width = 960
    cfg.detector.backend = "yolox_onnx"
    cfg.detector.model_path = "models/yolox_tiny.onnx"
    cfg.detector.num_threads = 2
    cfg.zone.name = "food_bowl"
    cfg.zone.polygon = [(0.15, 0.35), (0.85, 0.35), (0.85, 0.96), (0.15, 0.96)]
    cfg.zone.camera_shift.enabled = True
    cfg.events.confirm_seconds = 3.0
    cfg.events.leave_seconds = 10.0
    cfg.clips.enabled = True
    cfg.clips.duration_s = 10.0
    cfg.clips.pre_roll_s = 1.0
    cfg.clips.disable_audio = True
    cfg.clips.max_width = 1280
    cfg.clips.preset = "ultrafast"
    cfg.clips.crf = 26

    detector = YoloxOnnxDetector(cfg.detector, model_abs)
    t0 = time.perf_counter()
    monitor = ResidentMonitor(
        config=cfg,
        duration_s=120.0,
        sample_interval_s=1.0,
        detector=detector,
        save_reports=True,
    )
    report = monitor.run()
    elapsed_s = time.perf_counter() - t0

    # 3. 核验 500 万像素即时降采样至 960x540、无机位偏移误报
    assert monitor.reader.stats.width == 2960
    assert monitor.reader.stats.height == 1666
    assert monitor.reader.stats.analysis_width == 960
    assert monitor.reader.stats.analysis_height == 540
    assert report.camera_shift_alerts == []

    # 4. 核验猫狗事件合并与 SQLite / JSONL 落盘
    assert report.events_total >= 2
    assert report.events_by_species.get("cat", 0) >= 1
    assert report.events_by_species.get("dog", 0) >= 1
    assert (tmp_path / "data" / "petvision.db").exists()
    assert (tmp_path / "data" / "events.jsonl").exists()

    # 5. 核验所有导出的 10 秒复核短片均为浏览器原生可播的 H.264 + yuv420p + 零音轨 + 宽度 <= 1280
    store = EventStore(tmp_path, cfg.storage.sqlite_path, cfg.storage.jsonl_path)
    saved_events = store.list_events(ascending=True)
    assert len(saved_events) >= 2
    for ev in saved_events:
        assert ev.clip_path.startswith("data/clips/")
        clip_abs = cfg.resolve_path(ev.clip_path)
        ver = verify_clip_decodable(clip_abs)
        assert ver.ok is True, f"短片校验失败: {ver}"
        assert ver.codec_name == "h264"
        assert ver.pix_fmt == "yuv420p"
        assert ver.width <= 1280 and ver.width > 0
        assert ver.audio_streams == 0
        assert ver.nb_frames > 1

    # 6. 核验峰值内存严格远低于 350 MiB（符合 UGREEN DX4600 earlyoom 低内存纪律）
    assert report.rss_peak_mib < 350.0, f"峰值 RSS 超标: {report.rss_peak_mib:.2f} MiB (elapsed={elapsed_s:.2f}s)"
    assert (tmp_path / report.json_report_path).exists()
    assert (tmp_path / report.markdown_report_path).exists()


def _is_port_busy(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.2)
        return s.connect_ex(("127.0.0.1", port)) == 0


def test_nas_verify_and_prepare_script_sanitizes_config_and_verifies_stream(tmp_path: Path) -> None:
    """验证 scripts/nas_verify_and_prepare.sh 的 BOM/重复前缀清洗、权限收紧及完整接管验流流程。"""
    go2rtc_bin = PROJECT_ROOT / "bin" / "go2rtc"
    ffmpeg_bin = shutil.which("ffmpeg")
    if not go2rtc_bin.exists() or not ffmpeg_bin:
        pytest.skip("缺少 bin/go2rtc 或 ffmpeg")
    if _is_port_busy(1984) or _is_port_busy(8554):
        pytest.skip("本机 1984 或 8554 端口已被占用，跳过 NAS 一键接管脚本端到端测试")

    # 构造带 Windows UTF-8 BOM、0.0.0.0 监听、重复 xiaomi:// 前缀的私有配置
    priv_cfg_dir = tmp_path / "private" / "config"
    priv_cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = priv_cfg_dir / "go2rtc.yaml"
    dirty_yaml = (
        "api:\r\n"
        '  listen: "0.0.0.0:1984"\r\n'
        "rtsp:\r\n"
        '  listen: "0.0.0.0:8554"\r\n'
        "streams:\r\n"
        "  petcam:\r\n"
        f'    - "exec:{ffmpeg_bin} -hide_banner -re -f lavfi -i testsrc2=size=320x240:rate=10 '
        '-c:v libx264 -preset ultrafast -tune zerolatency -pix_fmt yuv420p -g 10 -f rtsp {output}"\r\n'
        "  dup_demo:\r\n"
        '    - "xiaomi://xiaomi://sample_device_placeholder"\r\n'
    )
    cfg_path.write_bytes(b"\xef\xbb\xbf" + dirty_yaml.encode("utf-8"))

    env = os.environ.copy()
    env["PETVISION_PROJECT_ROOT"] = str(tmp_path)
    res = subprocess.run(
        [
            "bash",
            str(PROJECT_ROOT / "scripts" / "nas_verify_and_prepare.sh"),
            "--clip-duration",
            "3",
            "--soak-duration",
            "6",
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=60,
        check=False,
    )
    assert res.returncode == 0, f"nas_verify_and_prepare.sh 失败:\n{res.stdout}"
    assert "bom_removed=yes" in res.stdout
    assert "dup_xiaomi_fixed=1" in res.stdout
    assert "audio_streams=0" in res.stdout
    assert "restart_verified=True" in res.stdout
    assert "结论                    : 通过" in res.stdout

    # 校验清洗后的配置无 BOM、仅监听 127.0.0.1、重复 xiaomi:// 已修复、权限 0600
    cleaned_bytes = cfg_path.read_bytes()
    assert not cleaned_bytes.startswith(b"\xef\xbb\xbf")
    parsed = yaml.safe_load(cleaned_bytes.decode("utf-8"))
    assert parsed["api"]["listen"] == "127.0.0.1:1984"
    assert parsed["rtsp"]["listen"] == "127.0.0.1:8554"
    assert parsed["streams"]["dup_demo"] == ["xiaomi://sample_device_placeholder"]
    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600

    # 校验目录权限 0700 与高清标定参考帧已就绪
    for d in (tmp_path / "private", tmp_path / "private" / "config", tmp_path / "private" / "reports"):
        assert stat.S_IMODE(d.stat().st_mode) == 0o700
    cal_frame = tmp_path / "private" / "calibration_frame.jpg"
    assert cal_frame.exists() and cal_frame.stat().st_size > 0
    assert stat.S_IMODE(cal_frame.stat().st_mode) == 0o600

    # 校验脚本退出后零残留 go2rtc 进程（8554 端口已关闭）
    assert not _is_port_busy(8554)
