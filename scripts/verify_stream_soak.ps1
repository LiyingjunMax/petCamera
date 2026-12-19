# PetVision PV-02 Windows PowerShell 连续 30 分钟稳定性与重启重连验证脚本
# 用法：
#   1) 完整 30 分钟稳定性 + 主动重启重连验证（推荐在 10 秒 verify_stream.ps1 通过后运行）：
#      powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream_soak.ps1
#   2) 自定义时长（如先试跑 120 秒）：
#      powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream_soak.ps1 -Duration 120
#   3) 仅连续读取不做中途主动重启：
#      powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream_soak.ps1 -SkipRestart
#
# 隐私红线：
# - 仅在本机私有目录保存脱敏报告（不保存原始家庭录像、账号、密码或局域网具体主机 IP）。
# - 只有实际发生过异常断流并自动恢复收到有效帧时，才会记录 auto_reconnect_verified = true。

param(
    [string]$Stream = "rtsp://127.0.0.1:8554/petcam",
    [int]$Duration = 1800,
    [double]$SampleFps = 2.0,
    [switch]$SkipRestart
)

$ErrorActionPreference = "Stop"

function Redact-SourceUri([string]$Uri) {
    $masked = $Uri -replace '([a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@', '$1***@'
    $masked = [regex]::Replace($masked, '\b(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})\b', {
        param($m)
        if ($m.Value -eq "127.0.0.1") { return $m.Value }
        return ("{0}.{1}.{2}.x" -f $m.Groups[1].Value, $m.Groups[2].Value, $m.Groups[3].Value)
    })
    return $masked
}

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$projectRoot = Split-Path -Parent $scriptDir
$redactedStream = Redact-SourceUri $Stream

Write-Host "=== PetVision PV-02 连续取流与重启重连验证（Windows） ==="
Write-Host "目标流（脱敏）: $redactedStream"
Write-Host ("计划时长      : {0} 秒 ({1:N1} 分钟) | 主动重启验证: {2}" -f $Duration, ($Duration / 60.0), (-not $SkipRestart))

# 优先调用项目内置 Python CLI（petvision soak-test），确保与 NAS/Linux 使用同一套采集器代码
$pythonCandidates = @(
    (Join-Path $projectRoot ".venv\Scripts\python.exe"),
    (Join-Path $projectRoot "venv\Scripts\python.exe")
)
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if ($pyCmd) {
    $pythonCandidates += $pyCmd.Source
}

$selectedPython = $null
foreach ($cand in $pythonCandidates) {
    if ($cand -and (Test-Path -LiteralPath $cand)) {
        & $cand -c "import petvision.soak" 2>$null
        if ($LASTEXITCODE -eq 0) {
            $selectedPython = $cand
            break
        }
    }
}

if ($selectedPython) {
    Write-Host "检测到 PetVision Python 环境，调用内置 petvision soak-test 引擎..."
    $cliArgs = @(
        "-m", "petvision.cli",
        "--project-root", $projectRoot,
        "soak-test",
        "--source", $Stream,
        "--duration-s", "$Duration",
        "--sample-fps", "$SampleFps"
    )
    if (-not $SkipRestart) {
        $cliArgs += "--verify-restart"
    }
    & $selectedPython @cliArgs
    if ($LASTEXITCODE -ne 0) {
        throw "petvision soak-test 执行失败（退出码 $LASTEXITCODE）"
    }
    exit 0
}

# 兜底模式：若 Windows 暂未配置 Python .venv，则使用 FFmpeg 连续拉流完成 30 分钟稳定性与主动重启验证
Write-Host "未检测到已安装依赖的 Python 环境，自动切换为 FFmpeg 连续取流验证模式..."
if (-not (Get-Command "ffmpeg" -ErrorAction SilentlyContinue)) {
    throw "未找到 ffmpeg，且未配置 PetVision Python 环境。请先安装 FFmpeg 或创建 .venv。"
}

function Run-FfmpegSoakPhase([string]$Uri, [int]$PhaseSec) {
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = "ffmpeg"
    $psi.Arguments = "-nostdin -v error -rtsp_transport tcp -i `"$Uri`" -map 0:v:0 -t $PhaseSec -an -progress pipe:1 -f null -"
    $psi.UseShellExecute = $false
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.CreateNoWindow = $true

    $proc = New-Object System.Diagnostics.Process
    $proc.StartInfo = $psi
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    [void]$proc.Start()

    $frames = 0
    $firstFrameSec = $null
    $lastFrameTick = $null
    $maxGapSec = 0.0

    while (-not $proc.StandardOutput.EndOfStream) {
        $line = $proc.StandardOutput.ReadLine()
        if ($line -match '^frame=(\d+)$') {
            $curFrames = [int]$matches[1]
            $nowSec = $sw.Elapsed.TotalSeconds
            if ($curFrames -gt $frames) {
                if ($null -eq $firstFrameSec) {
                    $firstFrameSec = $nowSec
                }
                if ($null -ne $lastFrameTick) {
                    $gap = $nowSec - $lastFrameTick
                    if ($gap -gt $maxGapSec) { $maxGapSec = $gap }
                }
                $lastFrameTick = $nowSec
                $frames = $curFrames
            }
        }
    }

    $stderrText = $proc.StandardError.ReadToEnd()
    $proc.WaitForExit()
    $sw.Stop()

    return [PSCustomObject]@{
        ExitCode      = $proc.ExitCode
        ElapsedSec    = [math]::Round($sw.Elapsed.TotalSeconds, 3)
        Frames        = $frames
        FirstFrameSec = if ($null -ne $firstFrameSec) { [math]::Round($firstFrameSec, 3) } else { $null }
        MaxGapSec     = [math]::Round($maxGapSec, 3)
        ErrorSnippet  = if ($stderrText) { ($stderrText.Trim() -split "`n")[0] } else { "" }
    }
}

$reportDir = Join-Path $env:LOCALAPPDATA "PetVision\reports"
New-Item -ItemType Directory -Path $reportDir -Force | Out-Null
$startedAt = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
$overallSw = [System.Diagnostics.Stopwatch]::StartNew()

$totalFrames = 0
$maxGap = 0.0
$disconnectCount = 0
$reconnectCount = 0
$framesAfterReconnect = 0
$restartVerified = $null
$restartReconnectSec = $null

if (-not $SkipRestart -and $Duration -ge 4) {
    $phase1Sec = [int][math]::Floor($Duration / 2)
    $phase2Sec = $Duration - $phase1Sec
    Write-Host "[阶段 1/2] 连续读取 $phase1Sec 秒..."
    $p1 = Run-FfmpegSoakPhase -Uri $Stream -PhaseSec $phase1Sec
    $totalFrames += $p1.Frames
    if ($p1.MaxGapSec -gt $maxGap) { $maxGap = $p1.MaxGapSec }
    if ($p1.ExitCode -ne 0) { $disconnectCount += 1 }

    Write-Host "[主动重启] 已关闭第一阶段采集进程，正在重新连接并进入阶段 2/2 ($phase2Sec 秒)..."
    $p2 = Run-FfmpegSoakPhase -Uri $Stream -PhaseSec $phase2Sec
    $totalFrames += $p2.Frames
    if ($p2.MaxGapSec -gt $maxGap) { $maxGap = $p2.MaxGapSec }
    if ($p2.ExitCode -ne 0) { $disconnectCount += 1 }

    if ($p2.Frames -gt 0 -and $null -ne $p2.FirstFrameSec) {
        $restartVerified = $true
        $restartReconnectSec = $p2.FirstFrameSec
    } else {
        $restartVerified = $false
    }
} else {
    Write-Host "[连续读取] 正在拉流 $Duration 秒..."
    $p1 = Run-FfmpegSoakPhase -Uri $Stream -PhaseSec $Duration
    $totalFrames += $p1.Frames
    $maxGap = $p1.MaxGapSec
    if ($p1.ExitCode -ne 0) { $disconnectCount += 1 }
}

$overallSw.Stop()
$endedAt = (Get-Date).ToString("yyyy-MM-ddTHH:mm:sszzz")
$elapsedSec = [math]::Round($overallSw.Elapsed.TotalSeconds, 3)
$avgFps = if ($elapsedSec -gt 0) { [math]::Round($totalFrames / $elapsedSec, 3) } else { 0.0 }

# 严格证据纪律：FFmpeg 兜底模式未实际观察到异常断流后的自动恢复，不标记 auto_reconnect_verified = true
$autoReconnectVerified = ($disconnectCount -gt 0 -and $reconnectCount -gt 0 -and $framesAfterReconnect -gt 0)
$autoReconnectNote = if ($autoReconnectVerified) {
    "已实测发生异常断流并完成自动重连恢复取流"
} elseif ($disconnectCount -gt 0) {
    "发生异常退出/断流，建议使用 Python petvision soak-test 进一步验证自动退避重连"
} else {
    "未发生断流，自动重连待实测"
}

$reportObj = [ordered]@{
    mode                     = "windows_ffmpeg_fallback"
    started_at               = $startedAt
    ended_at                 = $endedAt
    source_kind              = "rtsp"
    source_redacted          = $redactedStream
    target_duration_s        = $Duration
    elapsed_s                = $elapsedSec
    total_frames_read        = $totalFrames
    avg_read_fps             = $avgFps
    max_frame_gap_s          = $maxGap
    disconnect_count         = $disconnectCount
    reconnect_count          = $reconnectCount
    auto_reconnect_verified  = $autoReconnectVerified
    auto_reconnect_note      = $autoReconnectNote
    verify_restart_requested = (-not $SkipRestart)
    restart_verified         = $restartVerified
    restart_reconnect_s      = $restartReconnectSec
}

$reportFile = Join-Path $reportDir ("soak_" + (Get-Date).ToString("yyyyMMdd_HHmmss") + ".json")
$reportObj | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $reportFile -Encoding UTF8

Write-Host ""
Write-Host "=== PV-02 连续取流脱敏摘要（可安全复制反馈） ==="
Write-Host "来源（脱敏）  : $redactedStream"
Write-Host ("实测时长/帧数 : {0:N2}s / {1} frames (平均 {2:N2} fps)" -f $elapsedSec, $totalFrames, $avgFps)
Write-Host ("最长无帧间隔  : {0:N3}s" -f $maxGap)
if (-not $SkipRestart) {
    if ($restartVerified) {
        Write-Host ("主动重启验证  : 通过（重新出帧耗时 {0:N3}s）" -f $restartReconnectSec)
    } else {
        Write-Host "主动重启验证  : 未通过（重启后未收到有效帧）"
    }
}
Write-Host ("异常断流/重连 : 断流 {0} 次 -> {1}" -f $disconnectCount, $autoReconnectNote)
Write-Host "脱敏 JSON 报告: $reportFile"
