#!/usr/bin/env bash
# PetVision PV-02 原始视频流验收脚本（Linux / 绿联 NAS，对应交接文档 5.2 节）
# 用法：./scripts/verify_stream.sh [rtsp://127.0.0.1:8554/petcam] [录像秒数默认10]
# 说明：
# 1. 所有临时截图与 10 秒无声录像均写入本地私有目录 private/tests/（已被 .gitignore 排除）。
# 2. 严格校验每一步退出码：ffprobe 编码分辨率 -> 单帧截图 -> 10 秒无声录像(-an) -> 完整重解码 -> 帧数与无音轨校验。
# 3. 输出脱敏验收摘要，不打印包含账号密码的完整地址。

set -euo pipefail

STREAM="${1:-rtsp://127.0.0.1:8554/petcam}"
DURATION="${2:-10}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
RUN_ID="$(date +%Y%m%d_%H%M%S)_$$"
RUN_DIR="${PROJECT_ROOT}/private/tests/${RUN_ID}"
mkdir -p "${RUN_DIR}"

FRAME="${RUN_DIR}/frame.jpg"
CLIP="${RUN_DIR}/sample.mkv"

# 脱敏显示流地址（隐藏任何 user:pass@ 凭据段）
REDACTED_STREAM="$(printf '%s' "${STREAM}" | sed -E 's#(rtsp://)[^/@]+@#\1***@#')"

command -v ffprobe >/dev/null 2>&1 || { echo "[失败] 未找到 ffprobe" >&2; exit 1; }
command -v ffmpeg >/dev/null 2>&1 || { echo "[失败] 未找到 ffmpeg" >&2; exit 1; }

echo "=== PetVision PV-02 视频流验证开始 ==="
echo "目标流（脱敏）: ${REDACTED_STREAM}"
echo "私有输出目录  : private/tests/${RUN_ID}"

echo "[1/5] 读取视频编码与分辨率 (ffprobe TCP)..."
PROBE_JSON="$(ffprobe -v error -rtsp_transport tcp -select_streams v:0 \
  -show_entries stream=codec_name,width,height -of json "${STREAM}")"
echo "${PROBE_JSON}"

echo "[2/5] 截取单帧画面 -> frame.jpg (-an)..."
ffmpeg -nostdin -v error -n -rtsp_transport tcp -i "${STREAM}" \
  -map 0:v:0 -frames:v 1 -an "${FRAME}"

echo "[3/5] 录制 ${DURATION} 秒无声视频 -> sample.mkv (-c:v copy -an)..."
ffmpeg -nostdin -v error -n -rtsp_transport tcp -i "${STREAM}" \
  -map 0:v:0 -t "${DURATION}" -c:v copy -an "${CLIP}"

echo "[4/5] 完整重解码校验 sample.mkv..."
ffmpeg -nostdin -v error -xerror -i "${CLIP}" -map 0:v:0 -f null -

echo "[5/5] 统计帧数、时长并核验无音轨..."
CLIP_JSON="$(ffprobe -v error -count_frames \
  -show_entries stream=codec_type,codec_name,width,height,nb_read_frames:format=duration \
  -of json "${CLIP}")"

PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
[[ -x "${PYTHON_BIN}" ]] || PYTHON_BIN="$(command -v python3)"

"${PYTHON_BIN}" - "${PROBE_JSON}" "${CLIP_JSON}" "${FRAME}" "${CLIP}" <<'PY'
import json
import sys
from pathlib import Path

probe = json.loads(sys.argv[1])
clip = json.loads(sys.argv[2])
frame_p = Path(sys.argv[3])
clip_p = Path(sys.argv[4])

streams_p = probe.get("streams", [])
if not streams_p:
    raise SystemExit("[失败] 流探测未返回视频轨")
v_in = streams_p[0]
w, h = int(v_in.get("width") or 0), int(v_in.get("height") or 0)
codec = v_in.get("codec_name", "unknown")

clip_streams = clip.get("streams", [])
v_clips = [s for s in clip_streams if s.get("codec_type") == "video"]
a_clips = [s for s in clip_streams if s.get("codec_type") == "audio"]
nb_frames = int(v_clips[0].get("nb_read_frames") or 0) if v_clips else 0
duration = float((clip.get("format") or {}).get("duration") or 0.0)

frame_size = frame_p.stat().st_size if frame_p.exists() else 0
clip_size = clip_p.stat().st_size if clip_p.exists() else 0

print("\n=== PV-02 脱敏验收摘要 ===")
print(f"编码 / 分辨率 : {codec} / {w}x{h}")
print(f"单帧截图大小  : {frame_size} bytes")
print(f"录像文件大小  : {clip_size} bytes")
print(f"录像时长/帧数 : {duration:.2f}s / {nb_frames} frames")
print(f"音轨数量      : {len(a_clips)} (必须为 0)")

if w <= 0 or h <= 0:
    raise SystemExit("[失败] 视频分辨率无效")
if frame_size <= 0:
    raise SystemExit("[失败] 截图文件为空")
if nb_frames <= 1 or duration <= 0:
    raise SystemExit("[失败] 录像帧数不足或时长异常")
if len(a_clips) != 0:
    raise SystemExit("[失败] 录像包含非预期音轨")
print("结论          : 通过（编码有效、截图可读、无声录像可完整重解码出多帧）")
PY
