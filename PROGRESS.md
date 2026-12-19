# PetVision 项目研发进度与验收证据台账

最后更新：2026-12-19 ｜ 当前阶段：**PV-02 已在绿联 NAS 端完成小米 `MJSXJ15CM`（`chuangmi.camera.069a01`）真机接管、10 秒无声片段重解码、30 秒 `soak-test --verify-restart` 重连与 25 秒真机实时流 `resident-run` 负载实测**；本地 `go2rtc`（`127.0.0.1:1984/8554`）与可视化食盆标定页（`127.0.0.1:8765/calibrate`）已常驻就绪，待完成真实食盆区域标定后启动 **PV-06 24 小时真机常驻试跑**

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
| PV-02 | 小米 `MJSXJ15CM` 单路取流（`petcam`）与 30 分钟稳定性/重启压测 | **Windows + 绿联 NAS 真机基础取流与主动重启重连通过** / 30 分钟长稳待并入 24h 常驻 | **Windows & NAS 真机 10s 基础取流 + 30s 连续取流 + 主动重启重连通过** / **异常断流自动重连与 24h 长稳待验证** |
| PV-03 | 统一视频采集程序（本地视频 + RTSP TCP + 5MP 即时降采样 + HEVC 首帧宽限） | 已完成 | 模拟输入通过 / 离线视频通过（含 5MP HEVC）/ **NAS 真机 30s 实时流与重启重连通过** / **24h 长稳待验证** |
| PV-04 | 猫狗检测、可视化食盆区域标定、机位偏移告警与事件合并 | 已完成（含 Web 可视化标定与底边中点预览） | 模拟输入通过（7/7）/ 离线视频通过（含 5MP HEVC 真实 YOLOX-tiny）/ **真机实拍准确率待验证** |
| PV-05 | SQLite/JSONL 存储、CLI 查询打标与本地 Web 复核台（含 H.264 浏览器无黑屏短片） | 已完成 | 离线视频与本地 HTTP 接口实测通过（H.264 `yuv420p` 零音轨核验通过） |
| PV-06 | 绿联 NAS 常驻运行监控与 24 小时试跑评估 | **25s 真机实时流负载实测通过**，待食盆标定后启动 24h 试跑 | 离线 5MP HEVC 闭环 + **NAS 真机 25s 实时流负载实测通过** / **24h 真机试跑待验证** |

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
