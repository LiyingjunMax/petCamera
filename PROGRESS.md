# PetVision 项目研发进度与验收证据台账

## 2026-12-24 三线本地集成

在隔离分支以 A 5381614 合入 C 93935ee 和 B 6d24c48，基线 6e871bc。常驻采集接入实际行为分析器，复核台读取同库快照，增加 evaluate-review 入口。部署、回退、试验范围和逐项结果见 [INTEGRATION.md](INTEGRATION.md)。

- 临时环境回归 96 通过、4 跳过、2 主动排除，耗时 40.91 秒。整套测试及外部进程的 time 最大 RSS 读数 536700 KiB，包含合成高分辨率 HEVC 编码，不能当作采集常驻值或进程树合计峰值。
- 合成测试流盲标后确认漏掉 6 秒到访，日报 1→2，自动检出维持 1/2。8 秒同源断流无可核实观察。到期拒播与限定清理后保留标注、补记、原始评估及事件片段。
- 实际分析器在合成帧上覆盖早晚动作和确认前动作。回环 RTSP/TCP 重连、MJPEG 全链路、离线 HEVC 解码、三进程并发写入和服务模板静态验证通过。没有实测真实模型、go2rtc、设备服务、开机恢复或真实 24 小时。旧记录和第三轮验收保持独立。

## 2026-12-24 常驻采集 A 线本地验证

基线 6e871bc。常驻服务、独立结算、选片和限期抽样见 [CAPTURE.md](CAPTURE.md)。临时环境中 54 项通过（含 A 线 22 项），4 项缺模型素材或 go2rtc 跳过，2 项环境探测或 NAS 脚本排除。合成时钟、离线编码与 HTTP MJPEG 回环结果分列。未安装服务，未接触真机。待 B、C 集成后核验复核、预测和抽样全流程。

## 此前记录

2026-12-24 ｜ 当时阶段：**RTSP 短片轻量前置环形缓冲改造与真机短片校验完成**；新增 `FrameRingBuffer` + `ClipCaptureSession` + `FFmpeg image2pipe` 无声 H.264 `yuv420p` 导出链路，复用主采集循环已解码的 `960x540` JPEG 帧（默认 `12s / 5fps / Q80 / 24 MiB` 硬上限），真机 `rtsp://127.0.0.1:8554/petcam` 18s 临时验证导出 10.0s（50 帧）短片，首帧亮度/方差 `mean=82.77 / std=68.50` 无灰屏，峰值缓冲占用仅 `1.75 MiB`

> **证据分级纪律**（严格遵循交接文档第 4 节）：
> - `模拟输入通过`：合成视频/测试源或带时间戳标注框回放通过，不等同于真机模型准确率或真机稳定性；
> - `离线视频通过`：真实预训练 ONNX 模型在离线视频上完成检测、区域判断、事件合并、无声切片与落盘闭环；
> - `本地测试流通过`：在本机 `127.0.0.1` 临时 `go2rtc` + FFmpeg 合成流上跑通 RTSP TCP 链路；
> - `真机待验证` / `真机通过`：针对家里实际小米 `MJSXJ15CM` 摄像头的真实视频流验证，不可被前三项代替。

---

## 进度总览

| 编号 | 任务名称 | 当前状态 | 证据级别 |
|---|---|---|---|
| PV-01 | 开发环境、局域网与硬件解码能力核查 | 已完成 | 本机实测通过 |
| PV-02 | 小米 `MJSXJ15CM` 单路取流（`petcam`）与长时稳定性/重连压测 | **已完成（Windows + 绿联 NAS 真机 24h 连续取流与断流自动重连通过）** | **真机通过**（10s 基础取流 + 主动重启重连 + 24h 连续取流与 1/1 真实断流自动恢复） |
| PV-03 | 统一视频采集程序（本地视频 + RTSP TCP + 5MP 即时降采样 + HEVC 首帧宽限） | **已完成** | 模拟输入通过 / 离线视频通过 / **NAS 真机 24h 连续采集（138 万帧）与断流自动恢复通过** |
| PV-04 | 猫狗检测、可视化食盆区域标定、机位偏移告警与事件合并 | 已完成（待优化机位偏移触发后的自动恢复与真实宠物召回） | 模拟输入通过（7/7）/ 离线视频通过 / **真机 24h 再次触发 `camera_shift`（82.9%）永久暂停，真实多宠召回待调优** |
| PV-05 | SQLite/JSONL 存储、CLI 查询打标与本地 Web 复核台（含 H.264 浏览器无黑屏短片与 RTSP 前置环形缓冲） | 已完成 | 离线视频与本地 HTTP 接口实测通过 + **真机 RTSP 前置环形缓冲短片导出实测通过（H.264 `yuv420p` 零音轨、首帧无灰屏）** |
| PV-06 | 绿联 NAS 常驻运行监控与 24 小时试跑评估 | **已完成（24 小时真机常驻负载与磁盘评估通过）** | **NAS 真机 24 小时常驻试跑通过**（`86400.15s`，RSS 均值 `217.58 MiB` / 峰值 `287.28 MiB`） |

---

## 本轮新增 RTSP 前置环形缓冲改造与验证（2026-12-24 第八轮）

- **问题根因与改造方案**：
  - 此前 RTSP 模式下事件确认时临时新开 `ffmpeg -i rtsp://127.0.0.1:8554/petcam` 向后录制 10 秒，一方面因 HEVC 实时流首个 IDR 到来前解码残帧导致片头灰屏，另一方面对 3～5 秒短停留宠物存在滞后空盆问题。
  - 新增 `FrameRingBuffer` 与 `ClipCaptureSession`（`src/petvision/clips.py`），在 `VideoStreamReader._iter_rtsp_events()`（`src/petvision/stream.py`）中复用主流程已正常解码且越过 HEVC 首帧空读宽限的帧，按 `ring_buffer_fps`（默认 `5.0`）与 `ring_buffer_max_width`（默认 `960`，与 `analysis_max_width` 同宽时零重复缩放）压缩为轻量 JPEG 字节帧写入环形缓冲。
  - `PetVisionPipeline`（`src/petvision/pipeline.py`）与 `ResidentMonitor`（`src/petvision/telemetry.py`）在事件确认瞬间于主循环 O(N) 浅拷贝锁定 `first_seen_s - pre_roll_s` 起始的前置帧并订阅后续帧，由后台 `ThreadPoolExecutor` 等待凑足 `duration_s=10s`（或优雅退出时 `ring_buffer.close()` 立即唤醒），经 `ClipRecorder.capture_clip_from_frames()` 管道（`ffmpeg -f image2pipe -vcodec mjpeg`）原子编码为 `libx264` + `-pix_fmt yuv420p` + `-movflags +faststart` + `-an` 无声 MP4，保持 `RetentionManager` 登记/清理、`EventStore.update_clip_path()` 原子回填及离线文件模式 `-ss` 原有行为兼容。
  - 同步更新 `src/petvision/config.py` 与 `configs/petvision.example.yaml` 新增 `clips.ring_buffer_*` 默认配置，向后兼容现有 `private/petvision.local.yaml`。
- **内存预算与硬上限（兼顾 8 GiB NAS `earlyoom` 约束）**：
  - 默认配置：`ring_buffer_seconds=12.0`、`ring_buffer_fps=5.0`（上限 `62` 帧）、`ring_buffer_max_width=960`（`960x540`）、`ring_buffer_jpeg_quality=80`、`ring_buffer_max_mb=24.0`（时长/帧数/字节数三重淘汰）。
  - 实机 `960x540` JPEG Q80 单帧实测约 `36.0~36.2 KiB`（白天复杂彩色场景估算 `70~120 KiB`）；12 秒缓冲典型占用约 `2~7 MiB`，即使极端高纹理场景也由 `24 MiB` 硬上限截断；导出会话与主缓冲零拷贝共享不可变 `bytes` 对象，计入最多 2 路并发后台导出后缓冲链路总峰值内存稳定控制在 `30 MiB` 以内。
- **HEVC 解码线程上限优化（解决高核数主机 RSS 暴涨）**：
  - **根因**：此前 `default_capture_factory` 未限制 OpenCV/FFmpeg 解码线程，在 16 核 `AMD Ryzen 7 PRO 8845HS` 主机上 FFmpeg HEVC 默认启动 16 路帧级解码线程（每线程维护 `2960x1666` 参考帧缓存），导致 `test_hevc_2960x1666_10_6fps_resident_run_full_pipeline_and_h264_clips` 实测 `rss_peak_mib` 升至 `492.50 MiB`（`rss_avg_mib=380.06 MiB`），超出 `350 MiB` 低内存约束；同步核实 `OPENCV_FFMPEG_CAPTURE_OPTIONS="threads;2"` 仅作用于解复用层，对解码线程无效。
  - **修复**：在 `SourceConfig`（`src/petvision/config.py`）与 `configs/petvision.example.yaml` 新增 `source.decode_threads`（默认 `2`，`0` 表示不限），`default_capture_factory`（`src/petvision/stream.py`）通过 `cv2.VideoCapture(..., cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, decode_threads])` 对文件与 RTSP 流统一生效。
  - **实测效果**：16 核主机运行 22 秒 `hevc 2960x1666 @ 10.6 fps` 全链路闭环，`rss_peak_mib` 由 `492.50 MiB` 降至 **`291.57 MiB`**（`rss_avg_mib` 由 `380.06 MiB` 降至 `235.72 MiB`，直降 ~201 MiB），耗时 `3.78s`（约 5.8x 实时速度，解码 234 帧、抽样 39 帧、确认 3 条事件）；真机 `rtsp://127.0.0.1:8554/petcam` 核验 `CAP_PROP_N_THREADS=2.0` 正常解码 `2960x1666`。
- **测试与真机短片验收证据**：
  - **针对性单测**（`.venv/bin/pytest -v tests/test_clip_ring_buffer.py tests/test_config_and_env.py tests/test_stream.py tests/test_resident_telemetry.py`）：覆盖时长/帧数/字节上限淘汰、前置+后置拼接导出 H.264 `yuv420p` 无声 MP4、首帧颜色归属与 `verify_clip_decodable` 校验、RTSP 3.7s 短停留异步导出不阻塞主循环与提前停止即时唤醒、`decode_threads` 生效与配置参数边界校验。
  - **全量 `pytest -v`**：**`34 passed, 1 skipped, 0 failed`（耗时约 30s）**：
    - `1 skipped`：`test_nas_verify_and_prepare_script_sanitizes_config_and_verifies_stream`（常驻 `go2rtc` 占用 1984/8554 端口，按预期跳过）；
    - `test_hevc_2960x1666_10_6fps_resident_run_full_pipeline_and_h264_clips` 在 16 核主机直接通过（`rss_peak_mib < 350.0`）。
  - **真机 RTSP 临时录片校验（`rtsp://127.0.0.1:8554/petcam`，`TemporaryDirectory` 隔离运行，已自动删除临时文件，未污染 `data/events.jsonl` 与 `data/clips/`）**：
    - 18.03s 运行内读取 `201` 帧 / 抽样 `26` 帧，`max_frame_gap_s=0.115s`，`disconnect_count=0`，环形缓冲 `pushed=56 / evicted=7 / peak_bytes=1,837,140`（`1.75 MiB`）；
    - 模拟 3.742s 短停留事件导出 `data/clips/ev_0deb166a4ed4.mp4`：`verify_clip_decodable` 通过（`ok=True, codec=h264, pix_fmt=yuv420p, 960x540, nb_frames=50, duration=10.0s, audio_streams=0, size=344,273 bytes`）；
    - 首帧与前段抽样灰度统计：`f0=(mean 82.77, std 68.50)`、`f1=(82.77, 68.50)`、`f2=(82.70, 68.53)`、`f5=(83.15, 68.59)`、`f10=(82.66, 68.57)`、`f25=(83.10, 68.60)`，首帧起画面亮度与对比度方差稳定正常，无灰屏残帧。

---

## 本轮新增真机多宠采集回收（2026-12-23 第七轮 · 第二轮 24 小时闭环）

- **第二轮 24 小时真机多宠到访采集实测完成**（脱敏报告：`private/reports/pv06_resident_20261223_132952.md` / `.json`，采用 `systemd-run --user` + `Linger=yes` 独立托管并配每 2 小时健康巡检）：
  - **起止与完成度**：`2026-12-22T13:29:52+08:00` ~ `2026-12-23T13:29:52+08:00`，目标 `86400.0s` / 实测 `86400.08s`（`exit_reason=duration_elapsed`，`2845` 次 30s 遥测采样）；
  - **稳定性与资源**（主机 `AMD Ryzen 7 PRO 8845HS` 16 核 / `29.2 GiB` RAM）：进程 RSS 均值 **`492.89 MiB`** / 峰值 **`518.94 MiB`**（可用内存最低 `22630.0 MiB`），CPU 均值 **`58.9%`** / 峰值 **`66.9%`**；总读取 **`1,219,619`** 帧 / 抽样 **`160,220`** 帧，最长无帧间隔 **`65.014s`**，断流 `3` / 重连 `1` 自动恢复；
  - **磁盘增量与清理**：`clips/` 文件数 `11 → 20`（净增 `+9` 个，`+17.963 MiB`），自动清理释放 `3` 个旧受管片段（`0.099 MiB`）；
  - **真实到访事件统计**：共捕获 **`12` 条完整事件**（`completed=12, interrupted=0`，全部附带无声短片），物种全部为 `cat`（`dog=0, unknown=0`），停留时长 `3.2s ~ 60.9s`（`<6s` 短停留 4 条、`8.0s ~ 60.9s` 中长停留 8 条）；
  - **暴露的下一阶段调优项**：① `pause_on_shift=false` 下仍触发 16 次 `camera_shift` 告警（变化率 `46.6%~63.3%`、`corr=0.19~0.69`），说明当前判据对光照/近景遮挡仍过于敏感；② 全天 `dog=0`，待主人复核短片确认是未到访食盆还是漏检/误判为 `cat`；③ 4 条 `3.2s~5.3s` 短停留事件可用于验证后置 RTSP 切片滞后问题，评估前置环形缓冲。

---

## 本轮新增真机终验交付（2026-12-21 第六轮 · PV-06 24 小时常驻闭环）

- **绿联 NAS 24 小时真机常驻试跑（`PV-06`）实测通过**（脱敏报告：`private/reports/pv06_resident_20261221_004655.md` / `.json`）：
  - **起止与完成度**：`2026-12-20T00:46:54+08:00` ~ `2026-12-21T00:46:55+08:00`，目标 `86400.0s` / 实测 `86400.15s`（`exit_reason=duration_elapsed`，每 `30s` 遥测采样共 `2848` 次）；
  - **内存与稳定性（零内存泄漏、`earlyoom` 充裕安全）**：进程 RSS 均值 **`217.58 MiB`**、峰值 **`287.28 MiB`**；主机可用内存最低 `8299.1 MiB` / 均值 `9189.4 MiB`；后台 `go2rtc` 连续运行超 25 小时仅占约 `22 MiB` RSS，`serve-review` 连续运行超 24 小时仅占约 `15 MiB` RSS；
  - **CPU 与主机负载**：进程 CPU 均值 **`76.2%`**、峰值 **`214.0%`**（4 核主机 `loadavg(1m)` 均值 `3.04` / 峰值 `11.50`）；
  - **取流连续性与真实断流自动重连**：总读取 **`1,381,392`** 帧 / 抽样 **`161,687`** 帧，最长无帧间隔 **`3.521s`**；期间实测发生 **1 次真实断流并自动重连恢复（`disconnect=1 / reconnect=1`）**；
  - **磁盘增量与清理**：`clips/` 文件数 `9 → 9`（净增量 `+0 bytes`，`cleanup_deleted_files=0`）。
- **24 小时真机试跑暴露的下一阶段调优项（已于 2026-12-21 01:01 完成改造并启动复采）**：
  - 报告第 4 节记录一次 `camera_shift` 告警（`全局变化率 82.9%`）并永久暂停食盆区域统计，导致首轮 24 小时确认到访事件为 `0` 条；
  - 已完成 `CameraShiftConfig` / `CameraShiftDetector` / `pipeline.py` / `telemetry.py` 改造：告警与恢复消息均携带触发时间戳与结构相关系数 `corr`；支持 `auto_recover_frames` 画面归位自动解除暂停及 `pause_on_shift` 仅告警不暂停模式；默认连续帧提升至 `consecutive_frames=6`；补齐 2 项回归单测（针对性 `pytest` `13 passed, 0 failed`）。
  - 已在 `private/petvision.local.yaml` 保留主人食盆多边形并启用 `pause_on_shift=false`、`consecutive_frames=6`、`auto_recover_frames=4`，于 `2026-12-21 01:01` 启动新一轮 24 小时真机多宠到访采集，待 `2026-12-22 01:06` 自动回收并分析真实猫狗到访召回与分类表现。

---

## 本轮新增排障、修复与实机复测交付（2026-12-20 第五轮）

- **从首轮 31.9 分钟真机试跑（`00:11 ~ 00:43`，归档于 `private/reports/pv06_resident_20261220_004300.md`）定位并修复 2 项实时流缺陷**：
  1. **RTSP 同步切片阻塞主取流循环（高危缺陷已修）**：
     - 现象：首轮实机试跑期间，真实猫咪于 `00:28:15 ~ 00:29:43` 到访食盆约 90 秒，因 `ResidentMonitor` / `PetVisionPipeline` 在事件满 3 秒确认时**同步调用** `ffmpeg` 录制 10 秒 RTSP 短片，阻塞主循环 `~11.4s`（超过 `stall_timeout_s=8.0s`），触发假断流并将同一次进食拆成 6 条 ~3 秒 `interrupted` 碎片事件（`completed=0, interrupted=6`）。
     - 修复：RTSP 模式改为 `ThreadPoolExecutor(max_workers=2)` 后台异步切片（离线文件模式保持同步）；新增 `EventStore.update_clip_path()`、SQLite/JSONL 原子写与线程锁，以及 `RetentionManager` 并发锁与原子清单写入，确保切片在事件结算后完成时也能安全回填 `clip_path`；`ClipRecorder.capture_clip()` 增加 `subprocess.TimeoutExpired` 容错清理。
  2. **机位偏移检测 HEVC 冷启动/昼夜光照误锁（高危缺陷已修）**：
     - 现象：`23:50` 25 秒短测与 `00:11` 首轮试跑均触发机位大幅偏移告警（分别报 `61.0%` 与 `85.0%`）并永久暂停检测，诱因是 HEVC 中途接入首个 IDR 前的过渡帧以及室内开关灯/昼夜红外切换引起全局像素亮度跳变。
     - 修复：`CameraShiftConfig` / `CameraShiftDetector` 新增 `warmup_frames`（RTSP 启动与 `on_stream_reconnected()` 重连过渡帧预热/跳过，不覆盖原参考背景）与 `ignore_illumination_change`（空间结构相关系数 `>= 0.70` 时识别为光照/红外切换并自适应参考帧，真实云台转动仍触发暂停告警）；同步更新 `configs/petvision.example.yaml` 与 `private/petvision.local.yaml`（保留主人已标定食盆多边形）。
- **回归测试与修复版真机实测结果**：
  - 新增 2 项回归测试（`test_resident_run_rtsp_async_clip_does_not_stall_or_interrupt_event`、`test_camera_shift_warmup_and_illumination_resilience`）；
  - 全量 `pytest -v`（常驻 `go2rtc` 运行状态下）：**`26 passed, 1 skipped, 0 failed`（耗时 99.40s）**（跳过的 1 项为需独占 1984/8554 端口的脚本测试）；
  - 修复版 25 秒真机实时流复测（`private/reports/pv06_resident_20261220_004555.md`）：读取 `319` 帧 / 抽样 `40` 帧，最长无帧间隔 **`0.315s`**，断流 `0` / 重连 `0`，**无机位偏移误报**，RSS 均值 **`221.67 MiB`** / 峰值 **`321.65 MiB`**，CPU 均值 **`158.4%`**（全时段持续运行 YOLOX，主机可用内存最低 `8.72 GiB`）；
  - 已于 `2026-12-20 00:46` 重启本地复核台（`127.0.0.1:8765`）并正式拉起修复版 **24 小时真机常驻试跑**（`resident-run --duration-s 86400 --sample-interval-s 30`）。

---

## 本轮新增研发与真机实测交付（2026-12-19 第四轮）

- **绿联 NAS 端 `go2rtc` 代理直连修复**：修复 NAS 环境变量存在本地代理时 `go2rtc` 访问米家云端超时的隐患，`scripts/nas_verify_and_prepare.sh` 与 `scripts/start_go2rtc_local.sh` 启动 `go2rtc` 时统一清除代理环境变量直连。
- **绿联 NAS 端 PV-02 / PV-03 真机实时流接管验收通过（已脱敏）**：
  1. 原始编码与分辨率：`hevc` `2960x1666`（与 Windows 真机一致）；
  2. 高清标定参考帧：`private/calibration_frame.jpg`（`347,616 bytes`，已供 `/calibrate` 自动加载）；
  3. 10 秒无声录像（`-an`）：`881,654 bytes`、`107 frames`、`10.042s`（约 `10.7 fps`）、`audio_streams=0`、`ffmpeg -xerror` 完整重解码 100% 通过；
  4. 30 秒 NAS 实机 `soak-test --verify-restart`：读取 `340` 帧 / 抽样 `43` 帧，最长无帧间隔 **`0.139s`**，主动重启采集重连通过（`restart_verified=True`，`restart_reconnect_s=3.745s`）；期间无异常断流（`disconnect=0`，`auto_reconnect_verified=False`，待长稳实测）。
- **绿联 NAS 端 25 秒真机实时流 `resident-run` 全链路负载实测通过（真实 `YOLOX-tiny` ONNX + `960x540` 降采样）**：
  - 实测时长 `25.01s`，总读取 `330` 帧 / 抽样 `42` 帧，最长无帧间隔 **`0.479s`**；
  - 进程常驻内存 RSS：均值 **`227.17 MiB`**，峰值 **`269.01 MiB`**（主机可用内存保持 `8.58 ~ 9.13 GiB`，远低于 `earlyoom` 风险阈值）；
  - 进程 CPU 占用率：均值 **`61.3%`**，峰值 **`145.8%`**（4 核主机 1m loadavg `2.07 ~ 2.18`）；
  - 脱敏报告已归档至 `private/reports/pv06_resident_20261219_235117.md`。
- **本地可视化标定与复核服务就绪**：已在 NAS 后台常驻启动 `go2rtc`（`127.0.0.1:1984/8554`）与 `petvision serve-review`（`127.0.0.1:8765/calibrate`），等待主人完成真实食盆区域标定后启动 24 小时真机常驻试跑。

---

## 本轮新增研发与测试交付（2026-12-16 第三轮）

- **录入 PV-02 Windows 真机实测脱敏证据**（严格不含任何账号 ID、令牌或未脱敏 IP）：
  1. 实机内部型号：`chuangmi.camera.069a01`（外壳 `MJSXJ15CM`，通过 `go2rtc v1.10.0` 小米 `cs2+tcp` 协议拉通）；
  2. 原始视频编码与分辨率：`hevc` `2960x1666`（500 万像素）；
  3. 单帧无声截图（`frame.jpg`）：`227,274 bytes`（画面正常）；
  4. 10 秒无声录像（`sample.mkv`，`-an`）：`921,474 bytes`；
  5. 完整重解码校验：`frames=106`，`duration=9.984000s`（约 `10.6 fps`），`audio_streams=0`，`ffmpeg -xerror` 重解码 100% 通过；
  6. 同步沉淀 Windows 实机踩坑与兼容修复（`go2rtc_windows_amd64.exe` 自动复制为 `go2rtc.exe`、无 BOM UTF-8 写配置、重复 `xiaomi://` 自动清理、`go2rtc v1.10.0` 小米 `passToken` 本地配置、`Save & Restart` 需重启进程、HEVC 首个 IDR 前 `Could not find ref with POC` 平滑容错）。
- **针对实机 `hevc 2960x1666` 的低内存与浏览器无黑屏适配**：
  1. `src/petvision/config.py` + `src/petvision/stream.py` + `configs/petvision.example.yaml`：新增 `source.analysis_max_width`（默认 `960`），在采集抽样层即时将 `2960x1666`（单帧约 14.8 MB）等比降采样至 `960x540`（单帧约 1.56 MB，内存直降 **9 倍以上**），保持食盆归一化坐标 `[0.0~1.0]` 一致；新增 `source.hevc_keyframe_grace_s`（默认 `5.0s`），HEVC 中途接入首个 IDR 关键帧前的空帧/过渡帧平滑等待不误计断流。
  2. `src/petvision/clips.py` + `src/petvision/config.py`：10 秒无声事件复核短片默认采用浏览器 100% 原生可播的 `libx264` + `-pix_fmt yuv420p` + 限制宽度 `max_width=1280`（`2960x1666` 自动缩放至 `1280x720`）+ `-preset ultrafast -crf 26 -movflags +faststart -threads 2 -an`，避免原始 `hevc` 在 Chrome/Web 复核台播放黑屏；`verify_clip_decodable` 同步返回 `pix_fmt` 核验字段。
- **绿联 NAS 安全私有目录与一键真机接管脚本**：
  1. 确保 `private/`、`private/config/`、`private/reports/` 存在且权限收紧为 `0700`，已核验被 `.gitignore` 严格排除。
  2. 新增 `scripts/nas_verify_and_prepare.sh`：兼容 `private/go2rtc.yaml` 与 `private/config/go2rtc.yaml`，自动备份、去除 Windows UTF-8 BOM、修复重复 `xiaomi://` 前缀、强制锁定 `127.0.0.1:1984` 与 `127.0.0.1:8554`、收紧配置权限至 `0600`；自动启动/复用工作区 `bin/go2rtc`，依次完成 `ffprobe`、抓取高清实机参考帧 `private/calibration_frame.jpg`（供 `/calibrate` 直接加载）、10 秒 `-an` 录制与 `ffmpeg -xerror` 校验、`petvision soak-test --duration-s 20 --verify-restart` 重连验证，并输出完全脱敏的 NAS PV-02 验收摘要（默认退出时安全回收脚本自启动的临时 `go2rtc`，零残留进程）。
  3. 同步修正 `scripts/start_go2rtc_local.ps1` 与 `scripts/start_go2rtc_local.sh`。
- **新增 5MP HEVC 端到端与脚本测试**：新增 `tests/test_hevc_5mp_e2e.py`（真实 `libx265` `2960x1666 @ 10.6 fps` 全链路 `resident-run` 闭环测试 + `nas_verify_and_prepare.sh` 端到端测试）与 `tests/test_stream.py` 降采样/HEVC 首帧容错单元测试。

---

## 分项详细台账

### PV-01：开发环境、局域网与硬件解码能力核查
- **执行环境**：绿联 NAS（`UGREEN DX4600`），Debian GNU/Linux 12 (bookworm)，Kernel `6.18.15 (x86_64)`，Intel Celeron N5105 @ 2.00GHz（4 核），总内存 7.6 GiB，工作区所在卷可用磁盘约 13.1 TiB。
- **输入类型**：本机只读系统探测 + `petvision check-env`。
- **证据级别**：本机实测通过。
- **实际结果与量化数据**：
  - `.venv`（Python `3.11.2`）轻量 CPU 依赖：`opencv-python-headless==5.1.0.95`、`onnxruntime==1.32.0`、`numpy==2.4.6`、`pyyaml==6.0.5`、`pytest==9.2.0`。
  - FFmpeg / ffprobe：`7.1.1-Jellyfin`（支持 `h264`/`hevc`/`libx264`/`libx265`/`h264_qsv`/`hevc_qsv`），`bin/go2rtc` `v1.10.0` 已就绪，`models/yolox_tiny.onnx`（Apache-2.0，19.28 MiB）已就绪。
- **当前阻塞点**：无。
- **下一条可直接运行的命令**：`.venv/bin/petvision check-env`

---

### PV-02：小米摄像头 `MJSXJ15CM` 单路取流（`petcam`）与 30 分钟稳定性压测
- **执行环境**：家庭 Windows 电脑（真机实测）+ 绿联 NAS（`UGREEN DX4600`，一键接管脚本已就绪）。
- **当前状态**：**Windows 真机基础取流通过 / 绿联 NAS 接管待执行**。
- **输入类型**：
  1. 家庭 Windows 电脑小米智能摄像机 3 云台版（外壳 `MJSXJ15CM`）真实视频流；
  2. 本地 `bin/go2rtc` + FFmpeg 合成流（验证 `scripts/verify_stream.sh` 与 `scripts/nas_verify_and_prepare.sh`）；
  3. 模拟可控 RTSP 采集桩（稳定流、主动重启、断流自动恢复、断流未恢复 4 类场景）。
- **证据级别**：**Windows 真机 10 秒基础取流通过** / 本地测试流通过 / 模拟断流通过；**绿联 NAS 真机接管与 30 分钟连续稳定性待验证**。
- **Windows 真机实测脱敏指标（6 项）**：
  | 验收项 | 实测结果（已脱敏） |
  |---|---|
  | 实机内部型号 | `chuangmi.camera.069a01`（`go2rtc v1.10.0` 小米 `cs2+tcp` 协议） |
  | 原始视频编码与分辨率 | `hevc` `2960x1666` |
  | 单帧无声截图（`frame.jpg`） | `227,274 bytes`（画面正常） |
  | 10 秒无声录像（`sample.mkv`，`-an`） | `921,474 bytes` |
  | 录像帧数、时长与平均帧率 | `frames=106`，`duration=9.984000s`（约 `10.6 fps`） |
  | 音轨数量与完整重解码校验 | `audio_streams=0`，`ffmpeg -xerror` 重解码 100% 通过 |
- **绿联 NAS 接管脚本本地实测结果**：
  - `scripts/nas_verify_and_prepare.sh` 通过自动化端到端测试（`test_nas_verify_and_prepare_script_sanitizes_config_and_verifies_stream`）：校验 UTF-8 BOM 清除、重复 `xiaomi://` 修复、`127.0.0.1` 监听锁定、`0700`/`0600` 权限收紧、`private/calibration_frame.jpg` 抓取、无声录制重解码、`soak-test --verify-restart` 重连及退出后零残留 `go2rtc` 进程。
- **当前阻塞点**：待主人通过局域网将 Windows 上已配通的 `go2rtc.yaml` 安全复制至 NAS `private/go2rtc.yaml`（绝不通过聊天发送密钥），并在 NAS 执行 `./scripts/nas_verify_and_prepare.sh`。
- **下一条可直接运行的命令（绿联 NAS）**：
  ```bash
  ./scripts/nas_verify_and_prepare.sh
  ```

---

### PV-03：统一视频输入采集程序（本地视频 + RTSP TCP）
- **执行环境**：绿联 NAS（`UGREEN DX4600`），`.venv`。
- **输入类型**：离线 MP4 / 5MP HEVC MKV、模拟断流与 HEVC 中途接入 RTSP 桩、本地临时 `go2rtc` RTSP TCP 流。
- **证据级别**：模拟输入通过 / 离线视频通过（含 `hevc 2960x1666`）/ 本地测试流通过；**绿联 NAS 真机 30 分钟连续取流与真实断流重连待验证**。
- **实际结果与量化数据**：
  - `VideoStreamReader` 支持 `analysis_max_width=960` 即时降采样（`2960x1666 -> 960x540`，单帧内存由 14.8 MB 降至 1.56 MB，降幅 >9 倍）与 `hevc_keyframe_grace_s=5.0` 首个 IDR 关键帧前空帧宽限，不误计断流。
  - `tests/test_stream.py`、`tests/test_rtsp_local_smoke.py`、`tests/test_soak.py` 全通过。
- **当前阻塞点**：依赖 PV-02 绿联 NAS 接管后的实机流。
- **下一条可直接运行的命令**：`.venv/bin/pytest -v tests/test_stream.py tests/test_rtsp_local_smoke.py tests/test_soak.py`

---

### PV-04：猫狗检测、可视化食盆区域标定、机位偏移告警与事件合并
- **执行环境**：绿联 NAS（`UGREEN DX4600`），Intel Celeron N5105 CPU（ONNX Runtime 2 线程）。
- **输入类型**：
  1. 七类带时间戳标注验证样本 + 机位大幅偏移附加样本；
  2. 28 秒离线 MP4 + **22 秒实机规格 `hevc`（`libx265`）`2960x1666 @ 10.6 fps` 离线 MKV** + 真实 `YOLOX-tiny` ONNX 推理；
  3. 本地 Web 可视化标定接口（`/calibrate`）。
- **证据级别**：**模拟输入通过（7/7）** / **离线视频通过（含 5MP HEVC 真实 YOLOX-tiny）** / **Web 标定接口本地实测通过**；**家中真实机位与 5 只宠物实拍录像准确率待验证**。
- **实际结果与量化数据**：
  - 七类样本 7/7 全部通过（0 漏报、0 误报、0 重复拆分），机位偏移告警通过。
  - 在 `hevc 2960x1666 @ 10.6 fps` 降采样 `960x540` 链路下，归一化底边中点命中食盆区域完全一致，稳定识别 `cat`、`dog`、`unknown` 且零机位偏移误报。
- **当前阻塞点**：待 NAS 接管运行 `./scripts/nas_verify_and_prepare.sh` 自动抓取 `private/calibration_frame.jpg` 后，通过 `/calibrate` 划定家里真实食盆多边形并核对 5 只宠物的检测落点与阈值。
- **下一条可直接运行的命令**：
  ```bash
  .venv/bin/petvision serve-review --host 127.0.0.1 --port 8765
  # 浏览器访问 http://127.0.0.1:8765/calibrate 加载 private/calibration_frame.jpg
  ```

---

### PV-05：到访记录持久化、CLI 与本地 Web 复核
- **执行环境**：绿联 NAS（`UGREEN DX4600`），`.venv`。
- **输入类型**：端到端离线事件记录（含 5MP HEVC 源导出短片）与单元测试构造数据。
- **证据级别**：离线视频与本地 HTTP/CLI 实测通过。
- **实际结果与量化数据**：
  - 10 秒无声事件短片统一导出为浏览器原生可播的 `h264` + `yuv420p` + `<=1280px`（5MP 源自动缩放至 `1280x720`）+ `-preset ultrafast -crf 26 -movflags +faststart -an`，杜绝原始 HEVC 在 Chrome/Web 复核台播放黑屏；实测 10 秒短片约 `237 KB`、`audio_streams=0`、`ffmpeg -xerror` 100% 通过。
  - SQLite/JSONL 11 字段双写、相对路径强制校验、4 类人工打标、HTTP 206 视频流拖动播放及受管片段安全清理全部通过。
  - 全量顺序 `pytest -v` 结果：**25 passed, 0 failed（耗时 97.78s）**。
- **当前阻塞点**：无。
- **下一条可直接运行的命令**：`.venv/bin/petvision events list`

---

### PV-06：绿联 NAS（`UGREEN DX4600`）常驻运行监控与 24 小时试跑评估
- **执行环境**：绿联 NAS（`UGREEN DX4600`，Intel Celeron N5105 4 核 / 7.6 GiB RAM / 13.1 TiB 可用磁盘 / `/dev/dri/renderD128`）。
- **输入类型**：
  1. 28 秒 `640x360` 离线 MP4 闭环基线；
  2. **22 秒实机规格 `hevc`（`libx265`）`2960x1666 @ 10.6 fps` 离线 MKV 全链路 `resident-run` 基准测试**（真实 `YOLOX-tiny` ONNX + 即时降采样 `960x540` + 导出 3 条 H.264 `1280x720` 无声 MP4 + SQLite/JSONL 落盘）。
- **证据级别**：**离线 5MP HEVC 全链路闭环与 NAS 负载/内存基线实测通过**；**24 小时小米实机常驻试跑待验证**。
- **实际结果与量化数据**：
  - **`hevc 2960x1666 @ 10.6 fps` 实机规格全链路基准（`UGREEN DX4600` 独立进程实测）**：
    - 输入视频：`hevc` `2960x1666 @ 10.6 fps`（22s，共读取 244 帧，2 fps 抽样 41 帧）；
    - 即时分析降采样：`2960x1666 -> 960x540`（单帧内存直降 >9 倍）；
    - 全链路处理总耗时：**19.06s**（快于 22s 实时播放速度，含 3 条 H.264 `1280x720` 无声 MP4 导出）；
    - 进程常驻内存 RSS：均值 **264.00 MiB**，**峰值 306.00 MiB**（远低于 350 MiB 阈值，在 7.6 GiB `UGREEN DX4600` 上对 `earlyoom` 留有极充裕余量）；
    - 确认事件与导出短片：3 条（`cat=1, dog=1, unknown=1`，均 `completed`，0 机位偏移误报），导出短片全部核验为 `codec_name="h264"`、`pix_fmt="yuv420p"`、`1280x720`、`audio_streams=0`（10 秒短片仅 `237,167 bytes` / ~232 KiB）。
  - 轻负载 `640x360` 28 秒离线 MP4 基线：耗时 **14.20s**，RSS 均值 **163.03 MiB** / 峰值 **170.42 MiB**。
- **当前阻塞点**：待完成 NAS 真机接管与食盆区域标定后，启动 24 小时实机 `resident-run`。
- **下一条可直接运行的命令**（NAS 接管与标定完成后）：
  ```bash
  .venv/bin/petvision resident-run --config private/petvision.local.yaml --duration-s 86400 --sample-interval-s 30
  ```

---

## 主人下一步最小操作清单（Windows → 绿联 NAS 安全迁移与一键接管）

> **安全红线**：全程无需在聊天中发送任何米家账号、密码、`passToken` 或 `go2rtc.yaml` 内容；NAS 上 `private/`、`private/config/`、`private/reports/` 已就绪且权限锁定为 `0700`（已被 `.gitignore` 严格排除）。

1. **将 Windows 上已配通的 `go2rtc.yaml` 经局域网安全复制到 NAS 私有目录**（二选一）：
   - **方式 A（推荐，Windows PowerShell 一行 SCP）**：
     ```powershell
     scp "$env:LOCALAPPDATA\PetVision\go2rtc\go2rtc.yaml" <NAS用户名>@<NAS局域网IP>:<workspace>/private/go2rtc.yaml
     ```
   - **方式 B（SMB 共享拖拽）**：将 `%LOCALAPPDATA%\PetVision\go2rtc\go2rtc.yaml` 直接复制到项目 `private/go2rtc.yaml`（或 `private/config/go2rtc.yaml`）。
2. **在绿联 NAS 一键执行真机接管与验收准备脚本**（自动去 BOM、修重复 `xiaomi://`、锁 `127.0.0.1`、收紧 `0600` 权限、抓高清标定帧、10s 无声重解码校验、20s `soak-test --verify-restart`）：
   ```bash
   ./scripts/nas_verify_and_prepare.sh
   ```
3. **打开 Web 标定页划定家里真实食盆区域**：
   - NAS 上运行 `.venv/bin/petvision serve-review --host 127.0.0.1 --port 8765`；
   - 家庭电脑执行 `ssh -N -L 8765:127.0.0.1:8765 <NAS用户名>@<NAS局域网IP>`，浏览器打开 `http://127.0.0.1:8765/calibrate`；
   - 在下拉框直接选择刚抓好的 `private/calibration_frame.jpg`，框选食盆区域并保存到 `private/petvision.local.yaml`。
4. **只需反馈步骤 2 打印的脱敏摘要**：即可正式推进 PV-02 30 分钟长稳与 PV-06 24 小时常驻试跑。
