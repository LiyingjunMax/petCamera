# PetVision PV-02 Windows PowerShell 本机 go2rtc 安全启动脚本
# 用法：powershell -ExecutionPolicy Bypass -File .\scripts\start_go2rtc_local.ps1
# 说明：
# 1. 严格使用用户本地私有目录 %LOCALAPPDATA%\PetVision\go2rtc\go2rtc.yaml，不污染项目仓库。
# 2. 自动兼容官方 go2rtc_win64.zip 解压出的 go2rtc_windows_amd64.exe，自动复制为 bin\go2rtc.exe。
# 3. 已有配置先自动备份，再以无 BOM UTF-8 安全合并 api/rtsp 仅监听 127.0.0.1，
#    自动修复重复 xiaomi:// 前缀，绝不覆盖已有 xiaomi:/streams: 配置。
# 4. Windows 下 go2rtc 网页端 Save & Restart 不会真正重启进程，修改配置后请按 Ctrl+C 重新运行本脚本。

param(
    [string]$ConfigPath = (Join-Path $env:LOCALAPPDATA "PetVision\go2rtc\go2rtc.yaml")
)

$ErrorActionPreference = "Stop"

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Resolve-Path (Join-Path $scriptDir "..")
$binDir = Join-Path $projectRoot "bin"
$go2rtcBin = Join-Path $binDir "go2rtc.exe"

# 1. 自动兼容官方 go2rtc_win64.zip 解压出的 go2rtc_windows_amd64.exe -> 复制为 bin\go2rtc.exe
if (-not (Test-Path -LiteralPath $go2rtcBin)) {
    $winAmd64Candidates = @(
        (Join-Path $binDir "go2rtc_windows_amd64.exe"),
        (Join-Path $projectRoot "go2rtc_windows_amd64.exe"),
        (Join-Path $binDir "go2rtc_win64\go2rtc_windows_amd64.exe")
    )
    $foundWinAmd64 = $null
    foreach ($cand in $winAmd64Candidates) {
        if (Test-Path -LiteralPath $cand) {
            $foundWinAmd64 = $cand
            break
        }
    }
    if ($foundWinAmd64) {
        if (-not (Test-Path -LiteralPath $binDir)) {
            New-Item -ItemType Directory -Path $binDir -Force | Out-Null
        }
        Copy-Item -LiteralPath $foundWinAmd64 -Destination $go2rtcBin -Force
        Write-Host "[信息] 检测到 $foundWinAmd64，已自动复制为 $go2rtcBin"
    }
}

# 若工作区 bin\go2rtc.exe 仍不存在，再从系统 PATH 查找 go2rtc / go2rtc_windows_amd64
if (-not (Test-Path -LiteralPath $go2rtcBin)) {
    $cmd = Get-Command go2rtc -ErrorAction SilentlyContinue
    if (-not $cmd) {
        $cmd = Get-Command go2rtc_windows_amd64 -ErrorAction SilentlyContinue
    }
    if ($cmd) {
        $go2rtcBin = $cmd.Source
    } else {
        Write-Error "未找到 go2rtc.exe 或 go2rtc_windows_amd64.exe。请从 https://github.com/AlexxIT/go2rtc/releases 下载 go2rtc_win64.zip，解压放入 bin\ 目录后重试。"
        exit 1
    }
}

$cfgDir = Split-Path -Parent $ConfigPath
if (-not (Test-Path -LiteralPath $cfgDir)) {
    New-Item -ItemType Directory -Path $cfgDir -Force | Out-Null
}

# 2. 已有配置先自动备份，避免覆盖用户原有 xiaomi / streams 配置
if (Test-Path -LiteralPath $ConfigPath) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $backup = "$ConfigPath.bak.$stamp"
    Copy-Item -LiteralPath $ConfigPath -Destination $backup -Force
    Write-Host "[信息] 检测到已有 go2rtc 配置，已自动备份至: $backup"
}

$utf8NoBom = New-Object System.Text.UTF8Encoding($false)

function Write-Utf8NoBom {
    param([string]$Path, [string]$Text)
    [System.IO.File]::WriteAllText($Path, $Text, $utf8NoBom)
}

function Repair-Go2RtcYamlPowerShell {
    param([string]$Path)
    if (-not (Test-Path -LiteralPath $Path)) {
        $template = "api:`n  listen: `"127.0.0.1:1984`"`nrtsp:`n  listen: `"127.0.0.1:8554`"`n"
        Write-Utf8NoBom -Path $Path -Text $template
        return
    }
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    $startIdx = 0
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) {
        $startIdx = 3
        Write-Host "[信息] 已自动移除配置文件中的 UTF-8 BOM。"
    }
    $rawText = [System.Text.Encoding]::UTF8.GetString($bytes, $startIdx, $bytes.Length - $startIdx)
    $fixedText = [regex]::Replace($rawText, '(?i)(xiaomi://){2,}', 'xiaomi://')
    if ($fixedText -ne $rawText) {
        Write-Host "[信息] 已自动修复重复的 xiaomi:// 前缀。"
    }
    Write-Utf8NoBom -Path $Path -Text $fixedText
}

# 3. 优先使用 Python + PyYAML 安全合并（去 BOM、修复重复 xiaomi://、强制 127.0.0.1、无 BOM UTF-8 写回）
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
$usedPythonYaml = $false
if ($pythonCmd) {
    $mergeCode = @"
import re
import sys
from pathlib import Path
try:
    import yaml
except ImportError:
    sys.exit(2)

p = Path(sys.argv[1])
data = {}
if p.exists():
    raw_text = p.read_bytes().decode('utf-8-sig').replace('\r\n', '\n')
    loaded = yaml.safe_load(raw_text)
    if isinstance(loaded, dict):
        data = loaded

api_cfg = data.get('api') if isinstance(data.get('api'), dict) else {}
rtsp_cfg = data.get('rtsp') if isinstance(data.get('rtsp'), dict) else {}
api_cfg['listen'] = '127.0.0.1:1984'
rtsp_cfg['listen'] = '127.0.0.1:8554'
data['api'] = api_cfg
data['rtsp'] = rtsp_cfg

dup_re = re.compile(r'^(?:xiaomi://){2,}', re.IGNORECASE)
streams = data.get('streams')
if isinstance(streams, dict):
    for k, v in list(streams.items()):
        if isinstance(v, str):
            streams[k] = dup_re.sub('xiaomi://', v.strip())
        elif isinstance(v, list):
            streams[k] = [dup_re.sub('xiaomi://', item.strip()) if isinstance(item, str) else item for item in v]

out_text = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
p.write_bytes(out_text.encode('utf-8'))
"@
    & $pythonCmd.Source -c $mergeCode $ConfigPath
    if ($LASTEXITCODE -eq 0) {
        $usedPythonYaml = $true
    } elseif ($LASTEXITCODE -eq 2) {
        Repair-Go2RtcYamlPowerShell -Path $ConfigPath
        Write-Warning "当前 Python 未安装 PyYAML，已完成无 BOM UTF-8 与重复 xiaomi:// 修正；请确认 $ConfigPath 中 api.listen 与 rtsp.listen 均为 127.0.0.1。"
    } else {
        throw "合并 go2rtc 配置失败，退出码: $LASTEXITCODE"
    }
} else {
    Repair-Go2RtcYamlPowerShell -Path $ConfigPath
}

Write-Host "=== PetVision 本机 go2rtc 启动（Windows） ==="
Write-Host "可执行文件 : $go2rtcBin"
Write-Host "私有配置   : $ConfigPath （无 BOM UTF-8）"
Write-Host "管理页面   : http://127.0.0.1:1984/ （仅本机访问）"
Write-Host "RTSP 地址  : rtsp://127.0.0.1:8554/petcam"
Write-Host "提示 1     : 若 go2rtc v1.10.0 网页端小米短信二次验证报 missing userId or passToken，"
Write-Host "             请从本机浏览器登录小米官网提取 passToken (V1:...) 写入本机 go2rtc.yaml 的 xiaomi: 段。"
Write-Host "提示 2     : Windows 下网页端 Save & Restart 不会真正重启进程，修改配置后请按 Ctrl+C 重新运行本脚本。"
Write-Host "下一步     : 另开一个终端运行 .\scripts\verify_stream.ps1 验证 10 秒无声取流。"

& $go2rtcBin -config $ConfigPath
