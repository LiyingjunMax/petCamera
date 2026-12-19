#!/usr/bin/env bash
# PetVision PV-02 绿联 NAS 一键真机接管与验收准备脚本
#
# 功能说明：
# 1. 确保 private/、private/config/、private/reports/ 存在且权限收紧为 0700。
# 2. 自动查找 private/go2rtc.yaml 或 private/config/go2rtc.yaml（兼容 private/go2rtc/go2rtc.yaml），
#    自动备份原文件、去除 Windows UTF-8 BOM、修复重复 xiaomi:// 前缀、
#    强制锁定 api.listen=127.0.0.1:1984 与 rtsp.listen=127.0.0.1:8554，并收紧文件权限为 0600。
# 3. 若本机 127.0.0.1:8554 尚未运行 go2rtc，自动拉起本工作区 bin/go2rtc；
#    默认在验收结束后安全回收脚本自身拉起的临时 go2rtc（加 --keep-go2rtc 可保持后台运行）。
# 4. 对 rtsp://127.0.0.1:8554/petcam 依次执行：
#    ① ffprobe 读取编码与分辨率；
#    ② 抓取高清实机参考帧至 private/calibration_frame.jpg（供 /calibrate 直接标定食盆）；
#    ③ 录制 10 秒 -an 无声片段并完成 ffmpeg -xerror 完整重解码与零音轨校验；
#    ④ 执行 petvision soak-test --duration-s 20 --verify-restart 验证 NAS 本机重启重连耗时；
#    ⑤ 输出完全脱敏的 NAS PV-02 验收摘要（绝不打印账号、passToken、设备 ID 或未脱敏 IP）。
#
# 用法：
#   ./scripts/nas_verify_and_prepare.sh [--config private/go2rtc.yaml] [--keep-go2rtc] [--soak-duration 20] [--clip-duration 10]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PROJECT_ROOT="${PETVISION_PROJECT_ROOT:-${REPO_ROOT}}"

EXPLICIT_CONFIG=""
KEEP_GO2RTC=0
CLIP_DURATION="${PETVISION_CLIP_DURATION:-10}"
SOAK_DURATION="${PETVISION_SOAK_DURATION:-20}"
STREAM_NAME="${PETVISION_STREAM_NAME:-petcam}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --config)
      EXPLICIT_CONFIG="${2:-}"
      shift 2
      ;;
    --keep-go2rtc)
      KEEP_GO2RTC=1
      shift
      ;;
    --clip-duration)
      CLIP_DURATION="${2:-10}"
      shift 2
      ;;
    --soak-duration)
      SOAK_DURATION="${2:-20}"
      shift 2
      ;;
    --stream-name)
      STREAM_NAME="${2:-petcam}"
      shift 2
      ;;
    -h|--help)
      sed -n '2,23p' "$0"
      exit 0
      ;;
    *)
      if [[ -z "${EXPLICIT_CONFIG}" && -f "$1" ]]; then
        EXPLICIT_CONFIG="$1"
        shift
      else
        echo "[错误] 未知参数: $1" >&2
        exit 2
      fi
      ;;
  esac
done

PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="${REPO_ROOT}/.venv/bin/python"
fi
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3 || true)"
fi
if [[ -z "${PYTHON_BIN}" ]]; then
  echo "[错误] 未找到 Python 解释器（检查了 .venv/bin/python 与 python3）。" >&2
  exit 1
fi

PETVISION_BIN="${PROJECT_ROOT}/.venv/bin/petvision"
if [[ ! -x "${PETVISION_BIN}" ]]; then
  PETVISION_BIN="${REPO_ROOT}/.venv/bin/petvision"
fi
if [[ ! -x "${PETVISION_BIN}" ]]; then
  PETVISION_BIN="$(command -v petvision || true)"
fi

GO2RTC_BIN="${PROJECT_ROOT}/bin/go2rtc"
if [[ ! -x "${GO2RTC_BIN}" ]]; then
  GO2RTC_BIN="${REPO_ROOT}/bin/go2rtc"
fi
if [[ ! -x "${GO2RTC_BIN}" ]]; then
  GO2RTC_BIN="$(command -v go2rtc || true)"
fi

command -v ffprobe >/dev/null 2>&1 || { echo "[错误] 未找到 ffprobe" >&2; exit 1; }
command -v ffmpeg >/dev/null 2>&1 || { echo "[错误] 未找到 ffmpeg" >&2; exit 1; }
if [[ -z "${GO2RTC_BIN}" ]]; then
  echo "[错误] 未找到 bin/go2rtc 可执行文件。" >&2
  exit 1
fi

# 1. 确保私有安全目录存在且权限为 0700
PRIVATE_DIR="${PROJECT_ROOT}/private"
PRIVATE_CONFIG_DIR="${PRIVATE_DIR}/config"
PRIVATE_REPORTS_DIR="${PRIVATE_DIR}/reports"
mkdir -p "${PRIVATE_DIR}" "${PRIVATE_CONFIG_DIR}" "${PRIVATE_REPORTS_DIR}"
chmod 700 "${PRIVATE_DIR}" "${PRIVATE_CONFIG_DIR}" "${PRIVATE_REPORTS_DIR}"

# 2. 查找 go2rtc.yaml（兼容 private/go2rtc.yaml 与 private/config/go2rtc.yaml）
CONFIG_FILE=""
if [[ -n "${EXPLICIT_CONFIG}" ]]; then
  if [[ -f "${EXPLICIT_CONFIG}" ]]; then
    CONFIG_FILE="$(cd "$(dirname "${EXPLICIT_CONFIG}")" && pwd)/$(basename "${EXPLICIT_CONFIG}")"
  else
    echo "[错误] 指定的配置文件不存在: ${EXPLICIT_CONFIG}" >&2
    exit 1
  fi
else
  for candidate in \
    "${PRIVATE_DIR}/go2rtc.yaml" \
    "${PRIVATE_CONFIG_DIR}/go2rtc.yaml" \
    "${PRIVATE_DIR}/go2rtc/go2rtc.yaml"
  do
    if [[ -f "${candidate}" ]]; then
      CONFIG_FILE="${candidate}"
      break
    fi
  done
fi

if [[ -z "${CONFIG_FILE}" ]]; then
  cat >&2 <<'EOF'
[阻塞] 未找到绿联 NAS 私有 go2rtc.yaml 配置文件！
请不要在聊天记录中发送密钥，直接通过局域网 SCP 或 SMB 将 Windows 上已跑通的 go2rtc.yaml 复制到以下任一位置：
  - private/go2rtc.yaml
  - private/config/go2rtc.yaml

示例（在家庭 Windows PowerShell 中执行）：
  scp "$env:LOCALAPPDATA\PetVision\go2rtc\go2rtc.yaml" <NAS用户名>@<NAS局域网IP>:<workspace>/private/go2rtc.yaml

复制完成后再重新执行本脚本：
  ./scripts/nas_verify_and_prepare.sh
EOF
  exit 1
fi

# 3. 备份并清洗配置（去 UTF-8 BOM、修重复 xiaomi:// 前缀、锁定 127.0.0.1、收紧 0600 权限）
BACKUP_FILE="${CONFIG_FILE}.bak.$(date +%Y%m%d_%H%M%S)"
cp -p "${CONFIG_FILE}" "${BACKUP_FILE}"
chmod 600 "${BACKUP_FILE}"

SANITIZE_SUMMARY="$("${PYTHON_BIN}" - "${CONFIG_FILE}" "${STREAM_NAME}" <<'PY'
import re
import sys
from pathlib import Path
import yaml

cfg_path = Path(sys.argv[1])
stream_name = sys.argv[2]

raw_bytes = cfg_path.read_bytes()
had_bom = raw_bytes.startswith(b"\xef\xbb\xbf")
text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n")

loaded = yaml.safe_load(text)
if loaded is None:
    data = {}
elif isinstance(loaded, dict):
    data = loaded
else:
    raise SystemExit("[错误] go2rtc.yaml 顶层结构必须为 YAML 映射（字典）。")

api_cfg = data.get("api") if isinstance(data.get("api"), dict) else {}
rtsp_cfg = data.get("rtsp") if isinstance(data.get("rtsp"), dict) else {}
api_cfg["listen"] = "127.0.0.1:1984"
rtsp_cfg["listen"] = "127.0.0.1:8554"
data["api"] = api_cfg
data["rtsp"] = rtsp_cfg

dup_prefix_re = re.compile(r"^(?:xiaomi://){2,}", re.IGNORECASE)
fixed_prefixes = 0


def _clean_url(val: str) -> str:
    global fixed_prefixes
    s = val.strip()
    new_s, n = dup_prefix_re.subn("xiaomi://", s)
    if n > 0:
        fixed_prefixes += n
    return new_s


streams = data.get("streams")
has_target_stream = False
if isinstance(streams, dict):
    for k, v in list(streams.items()):
        if isinstance(v, str):
            streams[k] = _clean_url(v)
        elif isinstance(v, list):
            streams[k] = [_clean_url(item) if isinstance(item, str) else item for item in v]
    has_target_stream = stream_name in streams and bool(streams[stream_name])

# 使用无 BOM UTF-8 写回
out_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
cfg_path.write_text(out_text, encoding="utf-8")

print(
    f"bom_removed={'yes' if had_bom else 'no'} "
    f"dup_xiaomi_fixed={fixed_prefixes} "
    f"has_stream={'yes' if has_target_stream else 'no'}"
)
if not has_target_stream:
    sys.exit(3)
PY
)" || {
  rc=$?
  if [[ "${rc}" -eq 3 ]]; then
    chmod 600 "${CONFIG_FILE}"
    echo "[错误] 配置文件已完成安全收紧，但未在 streams 段找到 '${STREAM_NAME}' 流定义。" >&2
    exit 1
  fi
  exit "${rc}"
}
chmod 600 "${CONFIG_FILE}"

CONFIG_REL="${CONFIG_FILE#${PROJECT_ROOT}/}"
echo "=== PetVision 绿联 NAS PV-02 一键真机接管验收 ==="
echo "配置文件（脱敏） : ${CONFIG_REL}（权限已收紧为 0600，${SANITIZE_SUMMARY}）"
echo "私有目录权限     : private/ private/config/ private/reports/ -> 0700"

# 4. 检查并按需启动本工作区 bin/go2rtc（仅监听 127.0.0.1:1984 与 127.0.0.1:8554）
_is_port_open() {
  "${PYTHON_BIN}" - "$1" <<'PY'
import socket, sys
port = int(sys.argv[1])
with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
    s.settimeout(0.3)
    sys.exit(0 if s.connect_ex(("127.0.0.1", port)) == 0 else 1)
PY
}

STARTED_GO2RTC_PID=""
GO2RTC_LOG="${PRIVATE_REPORTS_DIR}/go2rtc_nas_verify.log"

cleanup() {
  if [[ -n "${STARTED_GO2RTC_PID}" && "${KEEP_GO2RTC}" -eq 0 ]]; then
    if kill -0 "${STARTED_GO2RTC_PID}" 2>/dev/null; then
      kill "${STARTED_GO2RTC_PID}" 2>/dev/null || true
      for _ in $(seq 1 25); do
        kill -0 "${STARTED_GO2RTC_PID}" 2>/dev/null || break
        sleep 0.2
      done
      kill -9 "${STARTED_GO2RTC_PID}" 2>/dev/null || true
      wait "${STARTED_GO2RTC_PID}" 2>/dev/null || true
    fi
  fi
}
trap cleanup EXIT

if _is_port_open 8554; then
  echo "[go2rtc] 检测到本机 127.0.0.1:8554 已在监听，直接复用现有 go2rtc 进程。"
else
  echo "[go2rtc] 正在后台启动工作区 ${GO2RTC_BIN} ..."
  touch "${GO2RTC_LOG}"
  chmod 600 "${GO2RTC_LOG}"
  env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
    "${GO2RTC_BIN}" -config "${CONFIG_FILE}" >"${GO2RTC_LOG}" 2>&1 &
  STARTED_GO2RTC_PID="$!"

  READY=0
  for _ in $(seq 1 50); do
    if ! kill -0 "${STARTED_GO2RTC_PID}" 2>/dev/null; then
      echo "[错误] go2rtc 启动后意外退出，请检查私有日志 private/reports/go2rtc_nas_verify.log（切勿外发含凭据内容）。" >&2
      exit 1
    fi
    if _is_port_open 8554; then
      READY=1
      break
    fi
    sleep 0.2
  done
  if [[ "${READY}" -ne 1 ]]; then
    echo "[错误] 等待 127.0.0.1:8554 就绪超时。" >&2
    exit 1
  fi
  echo "[go2rtc] 本机 127.0.0.1:8554 已就绪（PID=${STARTED_GO2RTC_PID}）。"
fi

STREAM_URL="rtsp://127.0.0.1:8554/${STREAM_NAME}"
RUN_TS="$(date +%Y%m%d_%H%M%S)"
RUN_DIR="${PRIVATE_DIR}/tests/nas_verify_${RUN_TS}_$$"
mkdir -p "${RUN_DIR}"
chmod 700 "${RUN_DIR}"

CAL_FRAME_ABS="${PRIVATE_DIR}/calibration_frame.jpg"
CAL_FRAME_TMP="${PRIVATE_DIR}/.calibration_frame_${RUN_TS}_$$.jpg"
CLIP_ABS="${RUN_DIR}/sample.mkv"
SOAK_JSON_OUT="${RUN_DIR}/soak_stdout.json"

echo "[1/4] ffprobe 读取流编码与分辨率 (${STREAM_URL})..."
PROBE_JSON="$(ffprobe -v error -rtsp_transport tcp -analyzeduration 5000000 -probesize 5000000 \
  -select_streams v:0 -show_entries stream=codec_name,width,height,r_frame_rate -of json "${STREAM_URL}")"

echo "[2/4] 抓取高清实机参考帧 -> private/calibration_frame.jpg (-an)..."
ffmpeg -nostdin -v error -y -rtsp_transport tcp -analyzeduration 5000000 -probesize 5000000 \
  -i "${STREAM_URL}" -map 0:v:0 -frames:v 1 -q:v 2 -an "${CAL_FRAME_TMP}"
chmod 600 "${CAL_FRAME_TMP}"
mv -f "${CAL_FRAME_TMP}" "${CAL_FRAME_ABS}"

echo "[3/4] 录制 ${CLIP_DURATION} 秒无声片段 (-c:v copy -an) 并执行 ffmpeg -xerror 完整重解码校验..."
ffmpeg -nostdin -v error -y -rtsp_transport tcp -analyzeduration 5000000 -probesize 5000000 \
  -i "${STREAM_URL}" -map 0:v:0 -t "${CLIP_DURATION}" -c:v copy -an "${CLIP_ABS}"
chmod 600 "${CLIP_ABS}"
ffmpeg -nostdin -v error -xerror -i "${CLIP_ABS}" -map 0:v:0 -f null -
CLIP_JSON="$(ffprobe -v error -count_frames \
  -show_entries stream=codec_type,codec_name,width,height,nb_read_frames:format=duration \
  -of json "${CLIP_ABS}")"

echo "[4/4] 执行 petvision soak-test --duration-s ${SOAK_DURATION} --verify-restart 验证本机重启重连..."
if [[ -n "${PETVISION_BIN}" ]]; then
  "${PETVISION_BIN}" --project-root "${PROJECT_ROOT}" soak-test \
    --source "${STREAM_URL}" \
    --duration-s "${SOAK_DURATION}" \
    --verify-restart \
    --json >"${SOAK_JSON_OUT}"
else
  PYTHONPATH="${PROJECT_ROOT}/src" "${PYTHON_BIN}" -m petvision.cli --project-root "${PROJECT_ROOT}" soak-test \
    --source "${STREAM_URL}" \
    --duration-s "${SOAK_DURATION}" \
    --verify-restart \
    --json >"${SOAK_JSON_OUT}"
fi
chmod 600 "${SOAK_JSON_OUT}"

# 5. 校验结果并打印完全脱敏的 NAS PV-02 验收摘要
"${PYTHON_BIN}" - "${PROBE_JSON}" "${CLIP_JSON}" "${CAL_FRAME_ABS}" "${CLIP_ABS}" "${SOAK_JSON_OUT}" <<'PY'
import json
import sys
from pathlib import Path

probe = json.loads(sys.argv[1])
clip = json.loads(sys.argv[2])
cal_p = Path(sys.argv[3])
clip_p = Path(sys.argv[4])
soak = json.loads(Path(sys.argv[5]).read_text(encoding="utf-8"))

p_streams = probe.get("streams", [])
if not p_streams:
    raise SystemExit("[失败] ffprobe 未检测到视频轨")
v_in = p_streams[0]
codec = str(v_in.get("codec_name") or "unknown")
w = int(v_in.get("width") or 0)
h = int(v_in.get("height") or 0)

c_streams = clip.get("streams", [])
v_clips = [s for s in c_streams if s.get("codec_type") == "video"]
a_clips = [s for s in c_streams if s.get("codec_type") == "audio"]
nb_frames = int(v_clips[0].get("nb_read_frames") or 0) if v_clips else 0
duration_s = float((clip.get("format") or {}).get("duration") or 0.0)
avg_fps = (nb_frames / duration_s) if duration_s > 0 else 0.0

cal_size = cal_p.stat().st_size if cal_p.exists() else 0
clip_size = clip_p.stat().st_size if clip_p.exists() else 0

print("\n=== PetVision 绿联 NAS PV-02 脱敏验收摘要 ===")
print(f"原始编码 / 分辨率       : {codec} / {w}x{h}")
print(f"高清标定参考帧          : private/calibration_frame.jpg ({cal_size} bytes)")
print(f"10 秒无声录像 (-an)     : {clip_size} bytes | {nb_frames} frames | {duration_s:.3f}s (~{avg_fps:.1f} fps)")
print(f"音轨数量 / 重解码校验   : audio_streams={len(a_clips)} | ffmpeg -xerror 100% 通过")
print(
    f"NAS 本机 soak-test      : 读取 {soak.get('total_frames_read', 0)} 帧 / 抽样 {soak.get('sampled_frames', 0)} 帧 "
    f"| 最长无帧间隔 {soak.get('max_frame_gap_s', 0)}s"
)
print(
    f"主动重启采集重连验证    : restart_verified={soak.get('restart_verified')} "
    f"| restart_reconnect_s={soak.get('restart_reconnect_s')}s"
)
print(
    f"异常断流与自动重连状态  : disconnect={soak.get('disconnect_count', 0)} / reconnect={soak.get('reconnect_count', 0)} "
    f"| auto_reconnect_verified={soak.get('auto_reconnect_verified')} ({soak.get('auto_reconnect_note', '')})"
)
print(f"脱敏 JSON 报告路径      : {soak.get('report_path', '')}")

if w <= 0 or h <= 0:
    raise SystemExit("[失败] 视频分辨率无效")
if cal_size <= 0:
    raise SystemExit("[失败] 标定参考帧为空")
if nb_frames <= 1 or duration_s <= 0:
    raise SystemExit("[失败] 无声录像帧数不足或时长异常")
if len(a_clips) != 0:
    raise SystemExit("[失败] 检测到非预期音轨（必须为 0）")
if not soak.get("restart_verified"):
    raise SystemExit("[失败] NAS 本机主动重启采集连接重连未通过")

print("结论                    : 通过（绿联 NAS 真机接管与参考帧标定准备就绪）")
print("\n下一步建议：")
print("  1. 启动本地 Web 标定页（通过 SSH -L 8765:127.0.0.1:8765 在家庭电脑浏览器访问）：")
print("     .venv/bin/petvision serve-review --host 127.0.0.1 --port 8765")
print("     在 http://127.0.0.1:8765/calibrate 直接选择 private/calibration_frame.jpg 划定食盆区域并保存。")
print("  2. 正式常驻运行前保持 go2rtc 仅本机运行：")
print("     ./scripts/start_go2rtc_local.sh private/go2rtc.yaml")
PY

if [[ -n "${STARTED_GO2RTC_PID}" && "${KEEP_GO2RTC}" -eq 1 ]]; then
  echo "[go2rtc] 已按 --keep-go2rtc 参数保留后台进程（PID=${STARTED_GO2RTC_PID}）。"
fi
