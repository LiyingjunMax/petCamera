# PetVision PV-02 Windows PowerShell 原始视频流验收脚本（严格对齐交接文档 5.2 节）
# 用法：powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream.ps1
# 注意：只在家庭电脑本地运行，输出文件存放在 %LOCALAPPDATA%\PetVision\tests\，请勿将含敏感地址的输出发到聊天中。

param(
    [string]$Stream = "rtsp://127.0.0.1:8554/petcam",
    [int]$Duration = 10
)

$ErrorActionPreference = "Stop"

# 检查依赖工具
foreach ($tool in @("ffprobe", "ffmpeg")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) {
        throw "未找到必需工具: $tool，请先安装 FFmpeg 并加入 PATH。"
    }
}

$runId = [guid]::NewGuid().ToString("N")
$run = Join-Path $env:LOCALAPPDATA ("PetVision\tests\" + $runId)
New-Item -ItemType Directory -Path $run -ErrorAction Stop | Out-Null

$frame = Join-Path $run "frame.jpg"
$clip = Join-Path $run "sample.mkv"
$redacted = $Stream -replace '(rtsp://)[^/@]+@', '$1***@'

Write-Host "=== PetVision PV-02 视频流验证开始（Windows） ==="
Write-Host "目标流（脱敏）: $redacted"
Write-Host "私有输出目录  : $run"

# 1. 获取视频编码与实际分辨率
Write-Host "[1/5] 读取视频编码与分辨率 (ffprobe TCP)..."
$probeOut = ffprobe -v error -rtsp_transport tcp -select_streams v:0 -show_entries stream=codec_name,width,height -of json $Stream
if ($LASTEXITCODE -ne 0) { throw "读取流信息失败（退出码 $LASTEXITCODE）" }
$probeJson = $probeOut | ConvertFrom-Json
if (-not $probeJson.streams -or $probeJson.streams.Count -eq 0) {
    throw "未探测到有效视频轨"
}
$vStream = $probeJson.streams[0]
Write-Host ("  编码: {0} | 分辨率: {1}x{2}" -f $vStream.codec_name, $vStream.width, $vStream.height)

# 2. 解码一帧保存截图（排除音频）
Write-Host "[2/5] 截取单帧画面 -> frame.jpg (-an)..."
ffmpeg -nostdin -v error -n -rtsp_transport tcp -i $Stream -map 0:v:0 -frames:v 1 -an $frame
if ($LASTEXITCODE -ne 0) { throw "截图失败（退出码 $LASTEXITCODE）" }

# 3. 保存约 10 秒无声录像（排除音频）
Write-Host "[3/5] 录制 $Duration 秒无声视频 -> sample.mkv (-c:v copy -an)..."
ffmpeg -nostdin -v error -n -rtsp_transport tcp -i $Stream -map 0:v:0 -t $Duration -c:v copy -an $clip
if ($LASTEXITCODE -ne 0) { throw "录像失败（退出码 $LASTEXITCODE）" }

# 4. 重新完整解码录像
Write-Host "[4/5] 完整重解码校验 sample.mkv..."
ffmpeg -nostdin -v error -xerror -i $clip -map 0:v:0 -f null -
if ($LASTEXITCODE -ne 0) { throw "录像解码失败（退出码 $LASTEXITCODE）" }

# 5. 检查时长、帧数并确认无音轨
Write-Host "[5/5] 统计帧数、时长并核验无音轨..."
$clipProbeOut = ffprobe -v error -count_frames -show_entries stream=codec_type,codec_name,width,height,nb_read_frames:format=duration -of json $clip
if ($LASTEXITCODE -ne 0) { throw "读取录像统计信息失败（退出码 $LASTEXITCODE）" }
$clipJson = $clipProbeOut | ConvertFrom-Json

$videoTracks = @($clipJson.streams | Where-Object { $_.codec_type -eq "video" })
$audioTracks = @($clipJson.streams | Where-Object { $_.codec_type -eq "audio" })
$nbFrames = if ($videoTracks.Count -gt 0) { [int]$videoTracks[0].nb_read_frames } else { 0 }
$clipDuration = [double]$clipJson.format.duration

$items = Get-Item -LiteralPath $frame, $clip | Select-Object Name, Length
$items | Format-Table -AutoSize

Write-Host "=== PV-02 脱敏验收摘要 ==="
Write-Host ("编码 / 分辨率 : {0} / {1}x{2}" -f $vStream.codec_name, $vStream.width, $vStream.height)
Write-Host ("录像时长/帧数 : {0:N2}s / {1} frames" -f $clipDuration, $nbFrames)
Write-Host ("音轨数量      : {0} (必须为 0)" -f $audioTracks.Count)

if ([int]$vStream.width -le 0 -or [int]$vStream.height -le 0) { throw "视频分辨率无效" }
if ($nbFrames -le 1 -or $clipDuration -le 0) { throw "录像帧数不足或时长异常" }
if ($audioTracks.Count -ne 0) { throw "录像包含非预期音轨" }

Write-Host "结论          : 通过（编码有效、截图可读、无声录像可完整重解码出多帧）"
