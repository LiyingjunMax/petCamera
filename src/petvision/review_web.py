"""PV-05 & PV-04 轻量本地 Web 服务（零额外重依赖，基于 Python 标准库 http.server）。

默认仅监听 127.0.0.1:8765，提供：
- GET  /                                 中文单页到访复核台（事件时间轴、10 秒无声片段播放、一键打标）
- GET  /calibrate                        可视化食盆区域标定页（加载截图/视频抽首帧、绘制区域、单帧检测落点预览、保存私有配置）
- GET  /api/events                       按时间返回到访记录 JSON（支持 species/status/review_label 过滤）
- POST /api/events/<id>/review           人工打标（路过 / 停留 / 进食 / 看不清）
- GET  /clips/<filename>                 安全提供受管片段播放（支持 Range 请求，防止路径穿越）
- GET  /api/calibration/sources          列出工作区可用参考截图与视频素材（仅限安全目录）
- GET  /api/calibration/zone             读取当前食盆区域归一化配置与 YAML 片段
- POST /api/calibration/load-frame       加载本地图片或从本地视频自动抽取首帧（支持项目内相对路径或 Base64 上传）
- GET  /api/calibration/frame/<id>.jpg   获取已加载参考帧的 JPEG 图像
- POST /api/calibration/preview-detect   一键单帧检测并高亮底边中点 ((x1+x2)/2, y2) 是否命中食盆区域
- POST /api/calibration/save-zone        将归一化食盆区域安全保存至 private/ 私有配置（绝不污染示例配置）
"""

from __future__ import annotations

import base64
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass
import json
import mimetypes
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

import cv2
import numpy as np
import yaml

from petvision.config import PetVisionConfig, VALID_REVIEW_LABELS, ensure_relative_path
from petvision.detector import BaseDetector, YoloxOnnxDetector
from petvision.storage import EventStore
from petvision.zone import detection_bottom_center, point_in_polygon


IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}
VIDEO_EXTENSIONS = {".mp4", ".mkv", ".avi", ".mov", ".ts", ".webm"}
MAX_JSON_BODY_BYTES = 65536
MAX_UPLOAD_BODY_BYTES = 32 * 1024 * 1024  # 允许上传 10 秒短视频片段（如 sample.mkv）
MAX_CACHED_FRAMES = 4
DEFAULT_LOCAL_CONFIG_REL = "private/petvision.local.yaml"


@dataclass
class _LoadedReferenceFrame:
    frame_id: str
    bgr: np.ndarray
    jpeg_bytes: bytes
    width: int
    height: int
    source_type: str  # "image" | "video"
    source_name: str


def validate_normalized_polygon(raw_polygon: Any) -> list[tuple[float, float]]:
    """校验归一化多边形顶点列表（>= 3 个点，坐标均在 [0.0, 1.0] 内）。"""
    if not isinstance(raw_polygon, (list, tuple)) or len(raw_polygon) < 3:
        raise ValueError("食盆区域 polygon 至少需要 3 个归一化顶点")
    points: list[tuple[float, float]] = []
    for idx, pt in enumerate(raw_polygon):
        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
            raise ValueError(f"第 {idx} 个顶点格式无效，必须为 [x, y]")
        try:
            x = float(pt[0])
            y = float(pt[1])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"第 {idx} 个顶点包含非数值坐标: {pt}") from exc
        if not (0.0 <= x <= 1.0 and 0.0 <= y <= 1.0):
            raise ValueError(f"第 {idx} 个顶点 ({x}, {y}) 超出归一化范围 [0.0, 1.0]")
        points.append((round(x, 4), round(y, 4)))
    return points


def format_zone_yaml_snippet(zone_name: str, polygon: list[tuple[float, float]]) -> str:
    """将食盆区域配置格式化为可直接复制粘贴的 YAML 片段。"""
    safe_name = zone_name.strip() or "food_bowl"
    lines = [
        "zone:",
        f'  name: "{safe_name}"',
        "  polygon:",
    ]
    for x, y in polygon:
        lines.append(f"    - [{x:.4f}, {y:.4f}]")
    return "\n".join(lines) + "\n"


def _web_relative_path(raw: str) -> str:
    """在访问文件系统前仅按相对路径语法校验 HTTP 输入。"""
    path = PurePosixPath(raw.strip().replace("\\", "/"))
    if not path.parts or path.is_absolute() or ".." in path.parts or ":" in raw or "\x00" in raw:
        raise ValueError("请提供合法的项目相对路径")
    return path.as_posix()


def _frame_index(value: object) -> int:
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
    if type(value) is not int or not 0 <= value <= 2**31 - 1:
        raise ValueError("frame_index 必须为非负 32 位有符号整数")
    return value


def validate_private_config_target(project_root: Path, target_rel: str) -> tuple[str, Path]:
    """确保标定结果仅允许写入工作区 private/ 下的 YAML 文件，绝不污染示例配置。"""
    raw = (target_rel or DEFAULT_LOCAL_CONFIG_REL).strip()
    safe_rel = _web_relative_path(raw or DEFAULT_LOCAL_CONFIG_REL)
    posix = PurePosixPath(safe_rel)
    if posix.parts[0] != "private":
        raise ValueError(
            f"为保护示例配置与隐私安全，仅允许保存到 private/ 目录下的私有配置文件，拒绝写入: {safe_rel}"
        )
    if posix.suffix.lower() not in (".yaml", ".yml"):
        raise ValueError(f"目标配置文件必须为 .yaml 或 .yml 后缀: {safe_rel}")
    abs_path = project_root
    for part in posix.parts:
        abs_path = abs_path / part
        if abs_path.is_symlink():
            raise ValueError("私有配置路径不能包含符号链接")
    if abs_path.resolve() != abs_path.absolute():
        raise ValueError("拒绝重定向的私有配置路径")
    if abs_path.exists() and (not abs_path.is_file() or abs_path.stat().st_nlink != 1):
        raise ValueError("目标配置必须为独立的普通文件")
    return safe_rel, abs_path


def _extract_first_frame_ffmpeg(video_path: Path, frame_index: int = 0) -> np.ndarray | None:
    """当 OpenCV 无法直接解码视频（如部分 HEVC MKV）时，使用 FFmpeg 抽取单帧。"""
    frame_index = _frame_index(frame_index)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        return None
    cmd = [
        ffmpeg_bin,
        "-nostdin",
        "-v",
        "error",
        "-protocol_whitelist",
        "file",
        "-format_whitelist",
        "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts",
        "-i",
        str(video_path.resolve(strict=True)),
        "-map",
        "0:v:0",
    ]
    if frame_index > 0:
        cmd.extend(["-vf", f"select=gte(n\\,{int(frame_index)})"])
    cmd.extend(["-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"])
    proc = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False)
    if proc.returncode != 0 or not proc.stdout:
        return None
    arr = np.frombuffer(proc.stdout, dtype=np.uint8)
    return cv2.imdecode(arr, cv2.IMREAD_COLOR)


def extract_reference_frame_from_path(file_path: Path, frame_index: int = 0) -> tuple[np.ndarray, str]:
    """从本地图片或视频文件读取一帧 BGR 图像，返回 (frame_bgr, source_type)。"""
    if not file_path.exists() or not file_path.is_file():
        raise FileNotFoundError(f"文件不存在: {file_path.name}")

    suffix = file_path.suffix.lower()
    if suffix in IMAGE_EXTENSIONS:
        raw_bytes = file_path.read_bytes()
        arr = np.frombuffer(raw_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None or frame.size == 0:
            raise ValueError(f"无法解码图片文件: {file_path.name}")
        return frame, "image"

    if suffix in VIDEO_EXTENSIONS:
        frame: np.ndarray | None = None
        cap = cv2.VideoCapture(str(file_path))
        try:
            if cap.isOpened():
                if frame_index > 0:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, float(frame_index))
                ok, read_frame = cap.read()
                if ok and read_frame is not None and read_frame.size > 0:
                    frame = read_frame
        finally:
            cap.release()

        if frame is None:
            frame = _extract_first_frame_ffmpeg(file_path, frame_index=frame_index)
        if frame is None or frame.size == 0:
            raise ValueError(f"无法从视频中抽取有效画面: {file_path.name}")
        return frame, "video"

    raise ValueError(
        f"不支持的文件类型 '{suffix}'，仅支持图片 ({', '.join(sorted(IMAGE_EXTENSIONS))}) "
        f"或视频 ({', '.join(sorted(VIDEO_EXTENSIONS))})"
    )


def extract_reference_frame_from_bytes(
    filename: str,
    raw_bytes: bytes,
    frame_index: int = 0,
) -> tuple[np.ndarray, str]:
    """从上传的图片或视频字节流读取一帧 BGR 图像，临时文件读取后立即清理。"""
    clean_name = Path(filename or "upload.jpg").name
    suffix = Path(clean_name).suffix.lower() or ".jpg"
    if suffix in IMAGE_EXTENSIONS:
        arr = np.frombuffer(raw_bytes, dtype=np.uint8)
        frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
        if frame is None or frame.size == 0:
            raise ValueError(f"无法解码上传的图片: {clean_name}")
        return frame, "image"

    for extension in VIDEO_EXTENSIONS:
        if suffix != extension:
            continue
        with tempfile.TemporaryDirectory(prefix="petvision_cal_") as tmp_dir:
            tmp_file = Path(tmp_dir) / f"input{extension}"
            tmp_file.write_bytes(raw_bytes)
            return extract_reference_frame_from_path(tmp_file, frame_index=frame_index)

    raise ValueError(f"不支持的上传文件后缀 '{suffix}'")


REVIEW_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PetVision 本地到访复核台</title>
  <style>
    :root {
      --bg: #f6f7f9; --card: #ffffff; --ink: #1f2937; --muted: #6b7280;
      --accent: #2563eb; --ok: #059669; --warn: #d97706; --border: #e5e7eb;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--ink); }
    header { background: var(--card); border-bottom: 1px solid var(--border); padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
    header h1 { margin: 0; font-size: 18px; }
    nav { display: flex; gap: 10px; align-items: center; }
    nav a { text-decoration: none; font-size: 13px; padding: 6px 12px; border-radius: 6px; color: var(--ink); border: 1px solid var(--border); background: #fff; }
    nav a.active { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }
    header .meta { font-size: 13px; color: var(--muted); }
    main { max-width: 1200px; margin: 18px auto; padding: 0 16px; display: grid; grid-template-columns: 1.45fr 1fr; gap: 16px; }
    @media (max-width: 900px) { main { grid-template-columns: 1fr; } }
    .panel { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
    .filters { display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px; align-items: center; }
    select, button { padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; background: #fff; font-size: 13px; cursor: pointer; }
    button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    table { width: 100%; border-collapse: collapse; font-size: 13px; }
    th, td { text-align: left; padding: 8px 6px; border-bottom: 1px solid var(--border); }
    tr.row { cursor: pointer; }
    tr.row:hover { background: #f3f4f6; }
    tr.row.active { background: #eff6ff; }
    .badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 12px; background: #e5e7eb; }
    .badge.cat { background: #fef3c7; color: #92400e; }
    .badge.dog { background: #dbeafe; color: #1e40af; }
    .badge.unknown { background: #f3e8ff; color: #6b21a8; }
    .badge.interrupted { background: #fee2e2; color: #991b1b; }
    .badge.completed { background: #d1fae5; color: #065f46; }
    video { width: 100%; max-height: 320px; background: #111; border-radius: 8px; margin: 10px 0; }
    .label-bar { display: flex; gap: 8px; flex-wrap: wrap; margin-top: 10px; }
    .label-btn { flex: 1; min-width: 72px; padding: 8px 10px; font-weight: 600; }
    .label-btn.selected { background: var(--ok); color: #fff; border-color: var(--ok); }
    .muted { color: var(--muted); font-size: 13px; }
    .toast { margin-top: 8px; font-size: 13px; color: var(--ok); min-height: 20px; }
  </style>
</head>
<body>
  <header>
    <h1>PetVision · 食盆到访复核台</h1>
    <nav>
      <a href="/" class="active">到访复核台</a>
      <a href="/calibrate">食盆区域标定</a>
    </nav>
    <div class="meta">仅限本机访问 (127.0.0.1) · 默认无声短片 · 人工快速核对</div>
  </header>
  <main>
    <section class="panel">
      <div class="filters">
        <label class="muted">物种</label>
        <select id="f-species">
          <option value="">全部</option>
          <option value="cat">猫 (cat)</option>
          <option value="dog">狗 (dog)</option>
          <option value="unknown">未知 (unknown)</option>
        </select>
        <label class="muted">状态</label>
        <select id="f-status">
          <option value="">全部</option>
          <option value="completed">正常结束 (completed)</option>
          <option value="interrupted">记录中断 (interrupted)</option>
        </select>
        <button id="btn-refresh" class="primary">刷新列表</button>
        <span id="count-info" class="muted"></span>
      </div>
      <table>
        <thead>
          <tr>
            <th>开始时间</th>
            <th>物种</th>
            <th>停留(秒)</th>
            <th>同框数</th>
            <th>状态</th>
            <th>人工标签</th>
          </tr>
        </thead>
        <tbody id="event-tbody"></tbody>
      </table>
    </section>

    <section class="panel" id="detail-panel">
      <h3 style="margin-top:0;">片段复核与打标</h3>
      <div id="detail-empty" class="muted">请从左侧选择一条到访记录查看详情并播放 10 秒无声片段。</div>
      <div id="detail-content" style="display:none;">
        <div id="detail-meta" class="muted"></div>
        <video id="clip-player" controls muted playsinline></video>
        <div id="no-clip-tip" class="muted" style="display:none;">该记录未关联本地视频片段。</div>
        <div class="label-bar">
          <button class="label-btn" data-label="路过">路过</button>
          <button class="label-btn" data-label="停留">停留</button>
          <button class="label-btn" data-label="进食">进食</button>
          <button class="label-btn" data-label="看不清">看不清</button>
        </div>
        <div id="toast" class="toast"></div>
      </div>
    </section>
  </main>

  <script>
    let allEvents = [];
    let selectedId = null;

    async function loadEvents() {
      const sp = document.getElementById('f-species').value;
      const st = document.getElementById('f-status').value;
      const params = new URLSearchParams();
      if (sp) params.set('species', sp);
      if (st) params.set('status', st);
      const res = await fetch('/api/events?' + params.toString());
      const data = await res.json();
      allEvents = data.events || [];
      document.getElementById('count-info').textContent = `共 ${allEvents.length} 条记录`;
      renderTable();
      if (selectedId) {
        const cur = allEvents.find(e => e.event_id === selectedId);
        if (cur) renderDetail(cur);
      } else if (allEvents.length > 0) {
        selectEvent(allEvents[0].event_id);
      }
    }

    function renderTable() {
      const tbody = document.getElementById('event-tbody');
      tbody.innerHTML = '';
      for (const ev of allEvents) {
        const tr = document.createElement('tr');
        tr.className = 'row' + (ev.event_id === selectedId ? ' active' : '');
        tr.onclick = () => selectEvent(ev.event_id);
        tr.innerHTML = `
          <td>${ev.started_at}</td>
          <td><span class="badge ${ev.species}">${ev.species}</span></td>
          <td>${Number(ev.duration_s).toFixed(1)}</td>
          <td>${ev.max_count}</td>
          <td><span class="badge ${ev.status}">${ev.status}</span></td>
          <td>${ev.review_label || '<span class="muted">未复核</span>'}</td>
        `;
        tbody.appendChild(tr);
      }
    }

    function selectEvent(eventId) {
      selectedId = eventId;
      renderTable();
      const ev = allEvents.find(e => e.event_id === eventId);
      if (ev) renderDetail(ev);
    }

    function renderDetail(ev) {
      document.getElementById('detail-empty').style.display = 'none';
      document.getElementById('detail-content').style.display = 'block';
      document.getElementById('toast').textContent = '';
      document.getElementById('detail-meta').innerHTML = `
        <div><strong>事件编号：</strong>${ev.event_id} (${ev.source_kind})</div>
        <div><strong>区域 / 物种：</strong>${ev.zone} / ${ev.species}（最大同框 ${ev.max_count}）</div>
        <div><strong>时间段：</strong>${ev.started_at} ~ ${ev.ended_at}（${Number(ev.duration_s).toFixed(1)} 秒）</div>
        <div><strong>状态：</strong>${ev.status}</div>
      `;
      const video = document.getElementById('clip-player');
      const noClip = document.getElementById('no-clip-tip');
      if (ev.clip_path) {
        const name = ev.clip_path.split('/').pop();
        video.style.display = 'block';
        noClip.style.display = 'none';
        video.src = '/clips/' + encodeURIComponent(name);
      } else {
        video.style.display = 'none';
        video.removeAttribute('src');
        noClip.style.display = 'block';
      }
      document.querySelectorAll('.label-btn').forEach(btn => {
        btn.classList.toggle('selected', btn.dataset.label === ev.review_label);
      });
    }

    async function submitReview(label) {
      if (!selectedId) return;
      const res = await fetch('/api/events/' + encodeURIComponent(selectedId) + '/review', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({review_label: label})
      });
      const data = await res.json();
      if (!res.ok) {
        document.getElementById('toast').textContent = '保存失败：' + (data.error || res.status);
        return;
      }
      document.getElementById('toast').textContent = `已标记为「${label}」并写入本地记录。`;
      await loadEvents();
    }

    document.getElementById('btn-refresh').onclick = loadEvents;
    document.getElementById('f-species').onchange = loadEvents;
    document.getElementById('f-status').onchange = loadEvents;
    document.querySelectorAll('.label-btn').forEach(btn => {
      btn.onclick = () => submitReview(btn.dataset.label);
    });
    loadEvents();
  </script>
</body>
</html>
"""


CALIBRATE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>PetVision · 可视化食盆区域标定</title>
  <style>
    :root {
      --bg: #f6f7f9; --card: #ffffff; --ink: #1f2937; --muted: #6b7280;
      --accent: #2563eb; --ok: #059669; --warn: #d97706; --err: #dc2626; --border: #e5e7eb;
    }
    * { box-sizing: border-box; }
    body { margin: 0; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", sans-serif; background: var(--bg); color: var(--ink); }
    header { background: var(--card); border-bottom: 1px solid var(--border); padding: 14px 24px; display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
    header h1 { margin: 0; font-size: 18px; }
    nav { display: flex; gap: 10px; align-items: center; }
    nav a { text-decoration: none; font-size: 13px; padding: 6px 12px; border-radius: 6px; color: var(--ink); border: 1px solid var(--border); background: #fff; }
    nav a.active { background: var(--accent); color: #fff; border-color: var(--accent); font-weight: 600; }
    header .meta { font-size: 13px; color: var(--muted); }
    main { max-width: 1320px; margin: 18px auto; padding: 0 16px; display: grid; grid-template-columns: 1.55fr 1fr; gap: 16px; }
    @media (max-width: 980px) { main { grid-template-columns: 1fr; } }
    .panel { background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 16px; }
    .row-bar { display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px; }
    select, input[type="text"], button { padding: 6px 10px; border: 1px solid var(--border); border-radius: 6px; background: #fff; font-size: 13px; }
    button { cursor: pointer; }
    button.primary { background: var(--accent); color: #fff; border-color: var(--accent); }
    button.ok { background: var(--ok); color: #fff; border-color: var(--ok); }
    button.mode-active { background: #1d4ed8; color: #fff; border-color: #1d4ed8; }
    .canvas-wrap { position: relative; background: #111827; border-radius: 8px; overflow: hidden; min-height: 360px; display: flex; align-items: center; justify-content: center; }
    canvas { max-width: 100%; height: auto; display: block; cursor: crosshair; }
    .placeholder { color: #9ca3af; font-size: 14px; padding: 24px; text-align: center; }
    pre { background: #0f172a; color: #e2e8f0; padding: 12px; border-radius: 8px; font-size: 12px; overflow-x: auto; margin: 8px 0; }
    table { width: 100%; border-collapse: collapse; font-size: 12px; margin-top: 8px; }
    th, td { text-align: left; padding: 6px; border-bottom: 1px solid var(--border); }
    .badge { display: inline-block; padding: 2px 7px; border-radius: 999px; font-size: 11px; font-weight: 600; }
    .badge.hit { background: #d1fae5; color: #065f46; }
    .badge.miss { background: #fee2e2; color: #991b1b; }
    .badge.cat { background: #fef3c7; color: #92400e; }
    .badge.dog { background: #dbeafe; color: #1e40af; }
    .badge.unknown { background: #f3e8ff; color: #6b21a8; }
    .muted { color: var(--muted); font-size: 12px; }
    .toast { margin-top: 8px; font-size: 13px; min-height: 20px; }
    .toast.ok { color: var(--ok); }
    .toast.err { color: var(--err); }
  </style>
</head>
<body>
  <header>
    <h1>PetVision · 可视化食盆区域标定</h1>
    <nav>
      <a href="/">到访复核台</a>
      <a href="/calibrate" class="active">食盆区域标定</a>
    </nav>
    <div class="meta">归一化坐标 [0.0 ~ 1.0] · 底边中点落点预览 · 保存至 private/petvision.local.yaml</div>
  </header>
  <main>
    <section class="panel">
      <div class="row-bar">
        <label class="muted">项目素材/视频</label>
        <select id="src-select" style="min-width: 240px;"></select>
        <button id="btn-load-path" class="primary">加载参考帧</button>
        <label class="muted" style="margin-left:6px;">或本地上传截图/录像：</label>
        <input id="file-upload" type="file" accept="image/*,video/*,.mkv,.mp4,.avi,.mov" />
      </div>
      <div class="row-bar">
        <span class="muted">绘制模式：</span>
        <button id="mode-polygon" class="mode-active">多边形 (>=3 点)</button>
        <button id="mode-rect">矩形 (拖拽框选)</button>
        <button id="btn-undo">撤销一点</button>
        <button id="btn-clear">清空重画</button>
        <button id="btn-reset-saved">载入当前配置</button>
        <button id="btn-preview-detect" class="ok">一键单帧检测落点预览</button>
      </div>
      <div class="canvas-wrap" id="canvas-wrap">
        <div id="canvas-placeholder" class="placeholder">
          请从上方选择项目内截图/录像（如 PV-02 产出的 frame.jpg 或 sample.mkv），或直接上传本地文件。
        </div>
        <canvas id="cal-canvas" style="display:none;"></canvas>
      </div>
      <div id="frame-info" class="muted" style="margin-top:8px;">尚未加载参考帧。提示：以目标检测框底边中点 ((x1+x2)/2, y2) 是否落入食盆区域作为进区依据。</div>
    </section>

    <section class="panel">
      <h3 style="margin-top:0;">食盆区域参数与保存</h3>
      <div class="row-bar">
        <label class="muted">区域名称</label>
        <input id="zone-name" type="text" value="food_bowl" style="width:150px;" />
        <button id="btn-save-zone" class="primary">保存到 private/petvision.local.yaml</button>
        <button id="btn-copy-yaml">复制 YAML</button>
      </div>
      <div id="toast" class="toast"></div>

      <h4 style="margin:12px 0 4px;">实时归一化坐标与 YAML 片段</h4>
      <pre id="yaml-preview"></pre>

      <h4 style="margin:12px 0 4px;">单帧检测落点预览结果</h4>
      <div id="detect-summary" class="muted">点击「一键单帧检测落点预览」调用本地检测器查看猫/狗边框与底边中点命中状态。</div>
      <table>
        <thead>
          <tr>
            <th>物种</th>
            <th>置信度</th>
            <th>底边中点 (nx, ny)</th>
            <th>食盆区判定</th>
          </tr>
        </thead>
        <tbody id="detect-tbody"></tbody>
      </table>
    </section>
  </main>

  <script>
    const canvas = document.getElementById('cal-canvas');
    const ctx = canvas.getContext('2d');
    const imgObj = new Image();

    let currentFrameId = null;
    let frameWidth = 0;
    let frameHeight = 0;
    let drawMode = 'polygon'; // 'polygon' | 'rect'
    let polygon = []; // [[nx, ny], ...]
    let detections = [];
    let rectStart = null;
    let rectDraft = null;

    function setToast(msg, isError = false) {
      const el = document.getElementById('toast');
      el.textContent = msg;
      el.className = 'toast ' + (isError ? 'err' : 'ok');
    }

    function updateYamlPreview() {
      const name = (document.getElementById('zone-name').value || 'food_bowl').trim();
      const lines = ['zone:', `  name: "${name}"`, '  polygon:'];
      for (const [x, y] of polygon) {
        lines.push(`    - [${Number(x).toFixed(4)}, ${Number(y).toFixed(4)}]`);
      }
      document.getElementById('yaml-preview').textContent = lines.join('\\n');
    }

    function redraw() {
      if (!currentFrameId || !imgObj.complete) return;
      canvas.width = frameWidth;
      canvas.height = frameHeight;
      ctx.clearRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(imgObj, 0, 0, canvas.width, canvas.height);

      // 绘制已选多边形或矩形
      const pts = rectDraft || polygon;
      if (pts.length > 0) {
        ctx.save();
        ctx.beginPath();
        pts.forEach(([nx, ny], idx) => {
          const px = nx * canvas.width;
          const py = ny * canvas.height;
          if (idx === 0) ctx.moveTo(px, py);
          else ctx.lineTo(px, py);
        });
        if (pts.length >= 3) ctx.closePath();
        ctx.fillStyle = 'rgba(37, 99, 235, 0.22)';
        ctx.fill();
        ctx.lineWidth = Math.max(2, canvas.width / 320);
        ctx.strokeStyle = '#2563eb';
        ctx.stroke();

        pts.forEach(([nx, ny], idx) => {
          const px = nx * canvas.width;
          const py = ny * canvas.height;
          ctx.beginPath();
          ctx.arc(px, py, 5, 0, Math.PI * 2);
          ctx.fillStyle = '#ffffff';
          ctx.fill();
          ctx.lineWidth = 2;
          ctx.strokeStyle = '#1d4ed8';
          ctx.stroke();
          ctx.fillStyle = '#1d4ed8';
          ctx.font = 'bold 12px sans-serif';
          ctx.fillText('P' + (idx + 1), px + 7, py - 5);
        });
        ctx.restore();
      }

      // 绘制检测框与底边中点落点
      const colorMap = { cat: '#f59e0b', dog: '#3b82f6', unknown: '#a855f7' };
      for (const det of detections) {
        const [x1, y1, x2, y2] = det.bbox;
        const [bcx, bcy] = det.bottom_center_px;
        const col = colorMap[det.species] || '#10b981';

        ctx.save();
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = col;
        ctx.strokeRect(x1, y1, x2 - x1, y2 - y1);

        const label = `${det.species} ${(det.confidence * 100).toFixed(0)}% ${det.in_zone ? '[命中]' : '[区外]'}`;
        ctx.font = 'bold 13px sans-serif';
        const tw = ctx.measureText(label).width;
        ctx.fillStyle = det.in_zone ? '#059669' : '#4b5563';
        ctx.fillRect(x1, Math.max(0, y1 - 20), tw + 10, 20);
        ctx.fillStyle = '#ffffff';
        ctx.fillText(label, x1 + 5, Math.max(14, y1 - 6));

        // 突出高亮底边中点 ((x1+x2)/2, y2)
        ctx.beginPath();
        ctx.arc(bcx, bcy, 7, 0, Math.PI * 2);
        ctx.fillStyle = det.in_zone ? '#10b981' : '#ef4444';
        ctx.fill();
        ctx.lineWidth = 2;
        ctx.strokeStyle = '#ffffff';
        ctx.stroke();
        ctx.restore();
      }
    }

    function eventToNorm(evt) {
      const rect = canvas.getBoundingClientRect();
      const nx = Math.min(1, Math.max(0, (evt.clientX - rect.left) / rect.width));
      const ny = Math.min(1, Math.max(0, (evt.clientY - rect.top) / rect.height));
      return [Number(nx.toFixed(4)), Number(ny.toFixed(4))];
    }

    canvas.addEventListener('mousedown', (evt) => {
      if (!currentFrameId) return;
      const pt = eventToNorm(evt);
      if (drawMode === 'polygon') {
        polygon.push(pt);
        detections = [];
        updateYamlPreview();
        redraw();
      } else {
        rectStart = pt;
        rectDraft = [pt, pt, pt, pt];
      }
    });

    canvas.addEventListener('mousemove', (evt) => {
      if (drawMode !== 'rect' || !rectStart) return;
      const [x2, y2] = eventToNorm(evt);
      const [x1, y1] = rectStart;
      const minX = Math.min(x1, x2), maxX = Math.max(x1, x2);
      const minY = Math.min(y1, y2), maxY = Math.max(y1, y2);
      rectDraft = [[minX, minY], [maxX, minY], [maxX, maxY], [minX, maxY]];
      redraw();
    });

    window.addEventListener('mouseup', () => {
      if (drawMode === 'rect' && rectStart && rectDraft) {
        const dx = Math.abs(rectDraft[1][0] - rectDraft[0][0]);
        const dy = Math.abs(rectDraft[2][1] - rectDraft[0][1]);
        if (dx > 0.005 && dy > 0.005) {
          polygon = rectDraft;
          detections = [];
          updateYamlPreview();
        }
        rectStart = null;
        rectDraft = null;
        redraw();
      }
    });

    async function loadFrameByPath(path) {
      if (!path) return setToast('请先选择项目文件或上传本地图片/视频。', true);
      const res = await fetch('/api/calibration/load-frame', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({path})
      });
      const data = await res.json();
      if (!res.ok) return setToast(data.error || '加载失败', true);
      applyLoadedFrame(data);
    }

    async function loadSources() {
      const res = await fetch('/api/calibration/sources');
      const data = await res.json();
      const sel = document.getElementById('src-select');
      sel.innerHTML = '';
      const sources = data.sources || [];
      for (const item of sources) {
        const opt = document.createElement('option');
        opt.value = item.path;
        opt.textContent = `${item.path} (${item.kind === 'video' ? '视频抽首帧' : '图片'})`;
        sel.appendChild(opt);
      }
      if (!sel.options.length) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = '（工作区暂无素材，请点击右侧上传本地文件）';
        sel.appendChild(opt);
        return null;
      }
      const preferred = data.default_source || (sources.some(s => s.path === 'private/calibration_frame.jpg') ? 'private/calibration_frame.jpg' : null);
      if (preferred) {
        sel.value = preferred;
      }
      return preferred;
    }

    async function loadSavedZone() {
      const res = await fetch('/api/calibration/zone');
      const data = await res.json();
      document.getElementById('zone-name').value = data.zone_name || 'food_bowl';
      polygon = data.polygon || [];
      updateYamlPreview();
      redraw();
    }

    function applyLoadedFrame(data) {
      currentFrameId = data.frame_id;
      frameWidth = data.width;
      frameHeight = data.height;
      detections = [];
      document.getElementById('detect-tbody').innerHTML = '';
      document.getElementById('canvas-placeholder').style.display = 'none';
      canvas.style.display = 'block';
      imgObj.onload = () => redraw();
      imgObj.src = data.image_data_url;
      document.getElementById('frame-info').textContent =
        `已加载参考帧：${data.source_name}（${data.source_type === 'video' ? '视频首帧' : '静态图片'}，${data.width}×${data.height}）`;
      setToast('参考帧加载成功，请在画布上绘制食盆区域。');
    }

    document.getElementById('btn-load-path').onclick = async () => {
      const path = document.getElementById('src-select').value;
      await loadFrameByPath(path);
    };

    document.getElementById('file-upload').onchange = async (evt) => {
      const file = evt.target.files && evt.target.files[0];
      if (!file) return;
      const reader = new FileReader();
      reader.onload = async () => {
        const b64 = String(reader.result || '').split(',').pop() || '';
        const res = await fetch('/api/calibration/load-frame', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({filename: file.name, data_base64: b64})
        });
        const data = await res.json();
        if (!res.ok) return setToast(data.error || '上传解析失败', true);
        applyLoadedFrame(data);
      };
      reader.readAsDataURL(file);
    };

    document.getElementById('btn-preview-detect').onclick = async () => {
      if (!currentFrameId) return setToast('请先加载参考帧。', true);
      if (polygon.length < 3) return setToast('请先绘制至少 3 个顶点的食盆区域。', true);
      setToast('正在运行本地检测器...');
      const res = await fetch('/api/calibration/preview-detect', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          frame_id: currentFrameId,
          zone_name: document.getElementById('zone-name').value || 'food_bowl',
          polygon
        })
      });
      const data = await res.json();
      if (!res.ok) return setToast(data.error || '检测预览失败', true);
      detections = data.detections || [];
      redraw();
      document.getElementById('detect-summary').textContent =
        `共检出 ${data.total_detections} 个目标，其中 ${data.in_zone_count} 个底边中点命中食盆区域。`;
      const tbody = document.getElementById('detect-tbody');
      tbody.innerHTML = '';
      for (const det of detections) {
        const tr = document.createElement('tr');
        tr.innerHTML = `
          <td><span class="badge ${det.species}">${det.species}</span></td>
          <td>${(det.confidence * 100).toFixed(1)}%</td>
          <td>(${det.bottom_center[0].toFixed(4)}, ${det.bottom_center[1].toFixed(4)})</td>
          <td><span class="badge ${det.in_zone ? 'hit' : 'miss'}">${det.in_zone ? '命中食盆区' : '在区域外'}</span></td>
        `;
        tbody.appendChild(tr);
      }
      setToast('单帧检测与底边中点预览已完成。');
    };

    document.getElementById('btn-save-zone').onclick = async () => {
      if (polygon.length < 3) return setToast('保存失败：食盆区域至少需要 3 个顶点。', true);
      const res = await fetch('/api/calibration/save-zone', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({
          zone_name: document.getElementById('zone-name').value || 'food_bowl',
          polygon
        })
      });
      const data = await res.json();
      if (!res.ok) return setToast(data.error || '保存失败', true);
      document.getElementById('yaml-preview').textContent = data.yaml_snippet;
      setToast(`已安全保存至 ${data.saved_path}（不修改示例配置）。`);
    };

    document.getElementById('btn-copy-yaml').onclick = async () => {
      try {
        await navigator.clipboard.writeText(document.getElementById('yaml-preview').textContent);
        setToast('已复制 YAML 片段到剪贴板。');
      } catch (_e) {
        setToast('浏览器未开放剪贴板权限，请手动选中上方 YAML 片段复制。', true);
      }
    };

    document.getElementById('mode-polygon').onclick = () => {
      drawMode = 'polygon';
      document.getElementById('mode-polygon').classList.add('mode-active');
      document.getElementById('mode-rect').classList.remove('mode-active');
    };
    document.getElementById('mode-rect').onclick = () => {
      drawMode = 'rect';
      document.getElementById('mode-rect').classList.add('mode-active');
      document.getElementById('mode-polygon').classList.remove('mode-active');
    };
    document.getElementById('btn-undo').onclick = () => { polygon.pop(); updateYamlPreview(); redraw(); };
    document.getElementById('btn-clear').onclick = () => { polygon = []; detections = []; updateYamlPreview(); redraw(); };
    document.getElementById('btn-reset-saved').onclick = loadSavedZone;
    document.getElementById('zone-name').oninput = updateYamlPreview;

    (async () => {
      const defaultPath = await loadSources();
      await loadSavedZone();
      if (defaultPath) {
        await loadFrameByPath(defaultPath);
      }
    })();
  </script>
</body>
</html>
"""


class ReviewHTTPServer(ThreadingHTTPServer):
    """携带 EventStore、受管片段目录与标定状态上下文的本地 HTTP 服务。"""

    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        store: EventStore,
        clips_abs_dir: Path,
        config: PetVisionConfig | None = None,
        detector: BaseDetector | None = None,
        local_config_rel_path: str = DEFAULT_LOCAL_CONFIG_REL,
    ) -> None:
        self.store = store
        self.project_root = store.project_root.resolve()
        self.clips_abs_dir = clips_abs_dir.resolve()
        self.config = config or PetVisionConfig(project_root=self.project_root)
        self.local_config_rel_path = ensure_relative_path(local_config_rel_path, self.project_root)
        self._detector: BaseDetector | None = detector
        self._detector_lock = threading.Lock()
        self._frames_lock = threading.Lock()
        self._frames: OrderedDict[str, _LoadedReferenceFrame] = OrderedDict()
        super().__init__(server_address, ReviewRequestHandler)

    def put_reference_frame(self, item: _LoadedReferenceFrame) -> None:
        with self._frames_lock:
            self._frames[item.frame_id] = item
            self._frames.move_to_end(item.frame_id)
            while len(self._frames) > MAX_CACHED_FRAMES:
                self._frames.popitem(last=False)

    def get_reference_frame(self, frame_id: str | None = None) -> _LoadedReferenceFrame | None:
        with self._frames_lock:
            if not self._frames:
                return None
            if frame_id:
                return self._frames.get(frame_id)
            return next(reversed(self._frames.values()))

    def get_detector(self) -> BaseDetector:
        """延迟初始化本地检测器，避免仅浏览复核台时占用额外推理内存。"""
        with self._detector_lock:
            if self._detector is not None:
                return self._detector
            model_abs = self.config.resolve_path(self.config.detector.model_path)
            self._detector = YoloxOnnxDetector(self.config.detector, model_abs)
            return self._detector

    def _calibration_files(self) -> Iterator[Path]:
        """仅枚举受管目录中的普通素材文件，rglob 默认不进入符号链接目录。"""
        for base in (self.project_root / "private", self.project_root / "data" / "sample_assets"):
            if base.parent.is_symlink() or base.is_symlink() or not base.is_dir():
                continue
            for path in base.rglob("*"):
                if path.suffix.lower() not in IMAGE_EXTENSIONS | VIDEO_EXTENSIONS:
                    continue
                if not path.is_symlink() and path.is_file() and path.resolve().is_relative_to(base):
                    yield path

    def calibration_file(self, relative: str) -> Path:
        for path in self._calibration_files():
            if path.relative_to(self.project_root).as_posix() == relative:
                return path
        raise FileNotFoundError("未找到可用的标定素材")

    def list_calibration_sources(self) -> list[dict[str, str]]:
        candidates = [
            {
                "path": path.relative_to(self.project_root).as_posix(),
                "kind": "image" if path.suffix.lower() in IMAGE_EXTENSIONS else "video",
            }
            for path in self._calibration_files()
        ]
        # 若存在实机抓拍的 private/calibration_frame.jpg，置顶方便默认自动加载
        candidates.sort(key=lambda item: (0 if item["path"] == "private/calibration_frame.jpg" else 1, item["path"]))
        return candidates

    def default_calibration_source(self, sources: list[dict[str, str]] | None = None) -> str | None:
        items = sources if sources is not None else self.list_calibration_sources()
        for item in items:
            if item["path"] == "private/calibration_frame.jpg":
                return item["path"]
        return None

    def load_current_zone(self) -> dict[str, Any]:
        """读取私有本地配置中的食盆区域，不存在则回退到当前配置。"""
        safe_rel, local_abs = validate_private_config_target(self.project_root, self.local_config_rel_path)
        zone_name = self.config.zone.name
        polygon = [(round(float(x), 4), round(float(y), 4)) for x, y in self.config.zone.polygon]
        exists_local = False

        if local_abs.exists():
            try:
                raw = yaml.safe_load(local_abs.read_text(encoding="utf-8")) or {}
                z = raw.get("zone") or {}
                if "name" in z:
                    zone_name = str(z["name"])
                if "polygon" in z:
                    polygon = validate_normalized_polygon(z["polygon"])
                exists_local = True
            except Exception:
                pass

        return {
            "zone_name": zone_name,
            "polygon": [[x, y] for x, y in polygon],
            "config_path": safe_rel,
            "exists_local": exists_local,
            "yaml_snippet": format_zone_yaml_snippet(zone_name, polygon),
        }

    def save_zone_to_private_config(
        self,
        zone_name: str,
        polygon: list[tuple[float, float]],
        target_rel: str | None = None,
    ) -> dict[str, Any]:
        """将标定好的归一化区域保存到 private/ 下的私有配置，绝不改动示例配置。"""
        clean_name = zone_name.strip() or "food_bowl"
        safe_rel, target_abs = validate_private_config_target(
            self.project_root,
            target_rel or self.local_config_rel_path,
        )

        # 若私有配置已存在则保留其全部其他字段；否则以示例配置为模板初始化
        data: dict[str, Any] = {}
        if target_abs.exists():
            data = yaml.safe_load(target_abs.read_text(encoding="utf-8")) or {}
        else:
            example_cfg = self.project_root / "configs" / "petvision.example.yaml"
            if example_cfg.exists():
                data = yaml.safe_load(example_cfg.read_text(encoding="utf-8")) or {}

        zone_dict = dict(data.get("zone") or {})
        zone_dict["name"] = clean_name
        zone_dict["polygon"] = [[round(x, 4), round(y, 4)] for x, y in polygon]
        data["zone"] = zone_dict

        target_abs.parent.mkdir(parents=True, exist_ok=True)
        header = (
            "# PetVision 本地私有配置（由可视化食盆区域标定页自动更新）\n"
            "# 注意：本文件位于 private/ 目录，已排除出版本控制，切勿上传至公开仓库。\n"
        )
        body = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        target_abs.write_text(header + body, encoding="utf-8")

        # 同步更新内存中的当前区域配置
        self.config.zone.name = clean_name
        self.config.zone.polygon = list(polygon)

        return {
            "saved_path": safe_rel,
            "zone_name": clean_name,
            "polygon": [[x, y] for x, y in polygon],
            "yaml_snippet": format_zone_yaml_snippet(clean_name, polygon),
        }


class ReviewRequestHandler(BaseHTTPRequestHandler):
    """处理本地 Web 复核台与食盆区域标定页的静态界面、JSON API 与受管视频片段请求。"""

    server: ReviewHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A003
        # 避免单元测试期间产生过多 stderr 噪音
        return

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html: str, status: HTTPStatus = HTTPStatus.OK) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self, max_bytes: int = MAX_JSON_BODY_BYTES) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > max_bytes:
            self._send_json({"error": "请求体为空或超过允许大小"}, HTTPStatus.BAD_REQUEST)
            return None
        try:
            raw = self.rfile.read(length).decode("utf-8")
            obj = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_json({"error": "JSON 解析失败"}, HTTPStatus.BAD_REQUEST)
            return None
        if not isinstance(obj, dict):
            self._send_json({"error": "请求体必须为 JSON 对象"}, HTTPStatus.BAD_REQUEST)
            return None
        return obj

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        if path in ("/", "/index.html"):
            self._send_html(REVIEW_HTML)
            return

        if path in ("/calibrate", "/calibrate.html"):
            self._send_html(CALIBRATE_HTML)
            return

        if path == "/api/events":
            qs = parse_qs(parsed.query)
            species = qs.get("species", [None])[0] or None
            status = qs.get("status", [None])[0] or None
            review_label = qs.get("review_label", [None])[0]
            events = self.server.store.list_events(
                species=species,
                status=status,
                review_label=review_label,
                ascending=False,
            )
            self._send_json({"events": [ev.to_dict() for ev in events], "count": len(events)})
            return

        if path == "/api/calibration/sources":
            sources = self.server.list_calibration_sources()
            self._send_json(
                {
                    "sources": sources,
                    "default_source": self.server.default_calibration_source(sources),
                }
            )
            return

        if path == "/api/calibration/zone":
            self._send_json(self.server.load_current_zone())
            return

        frame_match = re.fullmatch(r"/api/calibration/frame/([A-Za-z0-9_-]+)\.jpg", path)
        if frame_match:
            item = self.server.get_reference_frame(frame_match.group(1))
            if item is None:
                self._send_json({"error": "参考帧不存在或已过期"}, HTTPStatus.NOT_FOUND)
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(item.jpeg_bytes)))
            self.end_headers()
            self.wfile.write(item.jpeg_bytes)
            return

        if path.startswith("/clips/"):
            raw_name = unquote(path[len("/clips/") :])
            self._serve_clip(raw_name)
            return

        self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:  # noqa: N802
        parsed = urlparse(self.path)
        path = parsed.path

        match = re.fullmatch(r"/api/events/([^/]+)/review", path)
        if match:
            self._handle_review_post(unquote(match.group(1)))
            return

        if path == "/api/calibration/load-frame":
            self._handle_calibration_load_frame()
            return

        if path == "/api/calibration/preview-detect":
            self._handle_calibration_preview_detect()
            return

        if path == "/api/calibration/save-zone":
            self._handle_calibration_save_zone()
            return

        self._send_json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)

    def _handle_review_post(self, event_id: str) -> None:
        body = self._read_json_body(MAX_JSON_BODY_BYTES)
        if body is None:
            return

        label = str(body.get("review_label") or body.get("label") or "").strip()
        if label not in VALID_REVIEW_LABELS:
            self._send_json(
                {"error": f"无效标签 '{label}'，可选值: {', '.join(VALID_REVIEW_LABELS)}"},
                HTTPStatus.BAD_REQUEST,
            )
            return

        try:
            updated = self.server.store.update_review_label(event_id, label)
        except KeyError:
            self._send_json({"error": f"事件不存在: {event_id}"}, HTTPStatus.NOT_FOUND)
            return

        self._send_json({"event": updated.to_dict()})

    def _handle_calibration_load_frame(self) -> None:
        body = self._read_json_body(MAX_UPLOAD_BODY_BYTES)
        if body is None:
            return

        rel_path_raw = str(body.get("path") or "").strip()
        data_b64 = str(body.get("data_base64") or "").strip()
        filename = str(body.get("filename") or "").strip()

        try:
            frame_index = _frame_index(body.get("frame_index", 0))
            if rel_path_raw:
                safe_rel = _web_relative_path(rel_path_raw)
                abs_file = self.server.calibration_file(safe_rel)
                frame_bgr, source_type = extract_reference_frame_from_path(abs_file, frame_index=frame_index)
                source_name = safe_rel
            elif data_b64:
                if "," in data_b64 and data_b64.startswith("data:"):
                    data_b64 = data_b64.split(",", 1)[1]
                raw_bytes = base64.b64decode(data_b64, validate=True)
                frame_bgr, source_type = extract_reference_frame_from_bytes(
                    filename=filename or "upload.jpg",
                    raw_bytes=raw_bytes,
                    frame_index=frame_index,
                )
                source_name = Path(filename or "upload.jpg").name
            else:
                self._send_json({"error": "请提供项目相对路径 path 或上传内容 data_base64"}, HTTPStatus.BAD_REQUEST)
                return
        except FileNotFoundError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return
        except (ValueError, base64.binascii.Error) as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        ok, enc = cv2.imencode(".jpg", frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
        if not ok:
            self._send_json({"error": "参考帧 JPEG 编码失败"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        jpeg_bytes = enc.tobytes()
        h, w = frame_bgr.shape[:2]
        frame_id = f"fr_{uuid.uuid4().hex[:12]}"
        item = _LoadedReferenceFrame(
            frame_id=frame_id,
            bgr=frame_bgr,
            jpeg_bytes=jpeg_bytes,
            width=int(w),
            height=int(h),
            source_type=source_type,
            source_name=source_name,
        )
        self.server.put_reference_frame(item)

        self._send_json(
            {
                "frame_id": frame_id,
                "width": item.width,
                "height": item.height,
                "source_type": item.source_type,
                "source_name": item.source_name,
                "image_url": f"/api/calibration/frame/{frame_id}.jpg",
                "image_data_url": "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii"),
            }
        )

    def _handle_calibration_preview_detect(self) -> None:
        body = self._read_json_body(MAX_JSON_BODY_BYTES)
        if body is None:
            return

        frame_id = str(body.get("frame_id") or "").strip() or None
        frame_item = self.server.get_reference_frame(frame_id)
        if frame_item is None:
            self._send_json({"error": "尚未加载参考帧，请先调用 /api/calibration/load-frame"}, HTTPStatus.BAD_REQUEST)
            return

        try:
            polygon = validate_normalized_polygon(body.get("polygon"))
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        zone_name = str(body.get("zone_name") or self.server.config.zone.name or "food_bowl").strip()
        try:
            detector = self.server.get_detector()
            raw_dets = detector.detect(frame_item.bgr, timestamp_s=0.0)
        except Exception as exc:
            self._send_json({"error": f"本地检测器执行失败: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)
            return

        det_items: list[dict[str, Any]] = []
        species_counts: dict[str, int] = {}
        in_zone_species_counts: dict[str, int] = {}
        in_zone_count = 0

        for det in raw_dets:
            bc = detection_bottom_center(det.norm_bbox)
            hit = point_in_polygon(bc, polygon)
            species_counts[det.species] = species_counts.get(det.species, 0) + 1
            if hit:
                in_zone_count += 1
                in_zone_species_counts[det.species] = in_zone_species_counts.get(det.species, 0) + 1

            det_items.append(
                {
                    "species": det.species,
                    "confidence": round(float(det.confidence), 4),
                    "raw_label": det.raw_label,
                    "bbox": [round(float(v), 2) for v in det.bbox],
                    "norm_bbox": [round(float(v), 6) for v in det.norm_bbox],
                    "bottom_center": [round(bc[0], 6), round(bc[1], 6)],
                    "bottom_center_px": [
                        round(bc[0] * frame_item.width, 2),
                        round(bc[1] * frame_item.height, 2),
                    ],
                    "in_zone": hit,
                }
            )

        self._send_json(
            {
                "frame_id": frame_item.frame_id,
                "width": frame_item.width,
                "height": frame_item.height,
                "zone_name": zone_name,
                "polygon": [[x, y] for x, y in polygon],
                "total_detections": len(det_items),
                "in_zone_count": in_zone_count,
                "species_counts": species_counts,
                "in_zone_species_counts": in_zone_species_counts,
                "detections": det_items,
            }
        )

    def _handle_calibration_save_zone(self) -> None:
        body = self._read_json_body(MAX_JSON_BODY_BYTES)
        if body is None:
            return

        zone_name = str(body.get("zone_name") or "food_bowl").strip()
        target_path = body.get("target_path")
        try:
            polygon = validate_normalized_polygon(body.get("polygon"))
            saved = self.server.save_zone_to_private_config(
                zone_name=zone_name,
                polygon=polygon,
                target_rel=str(target_path) if target_path is not None else None,
            )
        except ValueError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return

        self._send_json(saved)

    def _serve_clip(self, raw_name: str) -> None:
        # 禁止子目录穿越，仅允许访问 clips_abs_dir 内的受管文件
        if not raw_name or "/" in raw_name or "\\" in raw_name or ".." in raw_name:
            self._send_json({"error": "非法文件名"}, HTTPStatus.BAD_REQUEST)
            return

        clip_path = (self.server.clips_abs_dir / raw_name).resolve()
        try:
            clip_path.relative_to(self.server.clips_abs_dir)
        except ValueError:
            self._send_json({"error": "拒绝访问目录外路径"}, HTTPStatus.FORBIDDEN)
            return

        if not clip_path.exists() or not clip_path.is_file():
            self._send_json({"error": "片段文件不存在"}, HTTPStatus.NOT_FOUND)
            return

        file_size = clip_path.stat().st_size
        mime_type, _ = mimetypes.guess_type(str(clip_path))
        content_type = mime_type or "video/mp4"

        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            range_spec = range_header[len("bytes=") :].split(",")[0].strip()
            start_s, end_s = range_spec.split("-", 1)
            start = int(start_s) if start_s else 0
            end = int(end_s) if end_s else file_size - 1
            end = min(end, file_size - 1)
            if start > end or start < 0:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.end_headers()
                return
            chunk_len = end - start + 1
            self.send_response(HTTPStatus.PARTIAL_CONTENT)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(chunk_len))
            self.end_headers()
            with clip_path.open("rb") as fh:
                fh.seek(start)
                self.wfile.write(fh.read(chunk_len))
            return

        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(file_size))
        self.end_headers()
        with clip_path.open("rb") as fh:
            self.wfile.write(fh.read())


def create_review_server(
    store: EventStore,
    clips_dir: str | Path,
    host: str = "127.0.0.1",
    port: int = 8765,
    config: PetVisionConfig | None = None,
    detector: BaseDetector | None = None,
    local_config_rel_path: str = DEFAULT_LOCAL_CONFIG_REL,
) -> ReviewHTTPServer:
    """创建本地复核与食盆标定 HTTP 服务器实例（便于 CLI 运行与 pytest 测试复用）。"""
    clips_path = Path(clips_dir)
    if not clips_path.is_absolute():
        clips_path = (store.project_root / ensure_relative_path(clips_path, store.project_root)).resolve()
    return ReviewHTTPServer(
        (host, port),
        store=store,
        clips_abs_dir=clips_path,
        config=config,
        detector=detector,
        local_config_rel_path=local_config_rel_path,
    )
