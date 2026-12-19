#!/usr/bin/env bash
# PetVision PV-02 Linux / 绿联 NAS 本机 go2rtc 启动脚本
# 特点：
# 1. 严格仅在本地私有目录 private/go2rtc/go2rtc.yaml 中维护配置（已被 .gitignore 排除）。
# 2. 若已存在配置，先自动备份再安全合并 127.0.0.1:1984 / 127.0.0.1:8554 监听项，绝不覆盖已有 streams。
# 3. 禁止监听 0.0.0.0，保障家庭视频与米家会话不暴露到局域网或公网。

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
PRIVATE_DIR="${PROJECT_ROOT}/private/go2rtc"
CONFIG_FILE="${1:-${PRIVATE_DIR}/go2rtc.yaml}"
PYTHON_BIN="${PROJECT_ROOT}/.venv/bin/python"
if [[ ! -x "${PYTHON_BIN}" ]]; then
  PYTHON_BIN="$(command -v python3)"
fi

GO2RTC_BIN="${PROJECT_ROOT}/bin/go2rtc"
if [[ ! -x "${GO2RTC_BIN}" ]]; then
  GO2RTC_BIN="$(command -v go2rtc || true)"
fi

if [[ -z "${GO2RTC_BIN}" ]]; then
  echo "[错误] 未找到 go2rtc 可执行文件（检查了 bin/go2rtc 与系统 PATH）。" >&2
  echo "请从 https://github.com/AlexxIT/go2rtc/releases 下载 go2rtc_linux_amd64 到 bin/go2rtc 并赋予可执行权限。" >&2
  exit 1
fi

mkdir -p "$(dirname "${CONFIG_FILE}")"
chmod 700 "$(dirname "${CONFIG_FILE}")" 2>/dev/null || true

# 若配置文件已存在，先自动备份再安全合并仅本机监听项
if [[ -f "${CONFIG_FILE}" ]]; then
  BACKUP_FILE="${CONFIG_FILE}.bak.$(date +%Y%m%d_%H%M%S)"
  cp -p "${CONFIG_FILE}" "${BACKUP_FILE}"
  echo "[信息] 检测到已有 go2rtc 配置，已自动备份至: ${BACKUP_FILE}"
fi

"${PYTHON_BIN}" - "${CONFIG_FILE}" <<'PY'
import re
import sys
from pathlib import Path
import yaml

cfg_path = Path(sys.argv[1])
data = {}
if cfg_path.exists():
    raw_text = cfg_path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    loaded = yaml.safe_load(raw_text)
    if isinstance(loaded, dict):
        data = loaded

api_cfg = data.get("api") if isinstance(data.get("api"), dict) else {}
rtsp_cfg = data.get("rtsp") if isinstance(data.get("rtsp"), dict) else {}
api_cfg["listen"] = "127.0.0.1:1984"
rtsp_cfg["listen"] = "127.0.0.1:8554"
data["api"] = api_cfg
data["rtsp"] = rtsp_cfg

dup_re = re.compile(r"^(?:xiaomi://){2,}", re.IGNORECASE)
streams = data.get("streams")
if isinstance(streams, dict):
    for k, v in list(streams.items()):
        if isinstance(v, str):
            streams[k] = dup_re.sub("xiaomi://", v.strip())
        elif isinstance(v, list):
            streams[k] = [dup_re.sub("xiaomi://", item.strip()) if isinstance(item, str) else item for item in v]

cfg_path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding="utf-8")
PY
chmod 600 "${CONFIG_FILE}" 2>/dev/null || true

echo "=== PetVision 本机 go2rtc 启动 ==="
echo "可执行文件 : ${GO2RTC_BIN}"
echo "私有配置   : ${CONFIG_FILE}"
echo "管理页面   : http://127.0.0.1:1984/ （仅本机监听）"
echo "RTSP 地址  : rtsp://127.0.0.1:8554/petcam （仅本机监听）"
echo "提示（NAS 无桌面环境时）：可在家庭局域网电脑上执行 SSH 本地端口转发："
echo "  ssh -N -L 1984:127.0.0.1:1984 <用户名>@<NAS局域网IP>"
echo "随后在本机浏览器打开 http://127.0.0.1:1984/ -> Add -> Xiaomi 登录授权并保存流名为 petcam。"
echo "按 Ctrl+C 即可停止 go2rtc。"

exec env -u http_proxy -u https_proxy -u HTTP_PROXY -u HTTPS_PROXY -u all_proxy -u ALL_PROXY \
  "${GO2RTC_BIN}" -config "${CONFIG_FILE}"
