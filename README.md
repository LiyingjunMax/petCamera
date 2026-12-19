# PetVision · 多宠家庭本地猫狗食盆到访观察系统

PetVision 面向多宠家庭（复用现有小米摄像头 `MJSXJ15CM`，不额外采购硬件、不刷机、不依赖付费云端 API），在本地完成：**画面采集 → 轻量化 CPU 猫狗检测 → 可视化食盆区域标定与判定 → 到访事件合并 → 10 秒无声复核片段截取 → 本地 Web/CLI 人工复核打标 → PV-02 连续取流压测与 PV-06 NAS 24 小时常驻负载监控**。

> **核心问题**：今天有哪些时段，猫或狗在食盆附近停留过？打开 10 秒无声片段即可一键确认是「路过」「停留」「进食」还是「看不清」。

---

## 一、项目目录与核心架构

```text
petCamera/
├── pyproject.toml                   # Python 包定义与 petvision CLI 入口
├── requirements.lock                # 已锁定的轻量依赖版本清单
├── .gitignore                       # 严格排除凭据、私有配置、数据库、日志、模型与影像
├── README.md                        # 本使用与部署文档
├── PROGRESS.md                      # PV-01 ~ PV-06 进度与证据台账
├── configs/
│   ├── petvision.example.yaml       # 无密钥示例配置（2 fps、3s 确认、10s 离开、-an 无声）
│   └── go2rtc.example.yaml          # 仅监听 127.0.0.1:1984 / 127.0.0.1:8554 的示例配置
├── src/petvision/
│   ├── config.py                    # 配置加载、归一化坐标校验与相对路径红线约束
│   ├── env_check.py                 # PV-01 环境、局域网（脱敏）与硬件解码一键核查
│   ├── stream.py                    # PV-03 统一采集器（本地视频 + RTSP TCP + 5MP 即时降采样 + HEVC 首帧容错）
│   ├── soak.py                      # PV-02 连续取流稳定性、主动重启重连与断流恢复验证器
│   ├── detector.py                  # PV-04 真实 YOLOX-tiny ONNX 检测器 + 标注回放检测器
│   ├── zone.py                      # PV-04 归一化食盆底边中点判定 + 机位大幅偏移暂停告警
│   ├── events.py                    # PV-04 (区域+物种)事件合并状态机（含断流 interrupted 保护）
│   ├── clips.py                     # FFmpeg 10 秒无声 H.264(yuv420p/<=1280px/-an) 浏览器兼容短片截取与重解码校验
│   ├── retention.py                 # 按天数与容量上限清理（仅限清单内受管片段，含释放空间统计）
│   ├── storage.py                   # PV-05 SQLite + JSONL 双写存储（强制相对路径）
│   ├── pipeline.py                  # 端到端低内存单进程流水线与峰值 RSS 统计
│   ├── telemetry.py                 # PV-06 NAS 常驻运行监控与 24 小时负载/磁盘增量评估器
│   ├── review_web.py                # 本地 Web 复核台 (/) 与可视化食盆区域标定页 (/calibrate)
│   └── cli.py                       # petvision 统一命令行入口
├── scripts/
│   ├── download_model.py            # 自动下载并校验 YOLOX-tiny ONNX 模型
│   ├── evaluate_samples.py          # PV-04 七类带标注边界样本 + 机位偏移评测脚本
│   ├── run_e2e_offline_demo.py      # 真实 ONNX 模型 + 离线视频全链路闭环验证脚本
│   ├── nas_verify_and_prepare.sh    # 绿联 NAS 一键真机接管验收与标定参考帧准备脚本
│   ├── start_go2rtc_local.sh        # Linux / 绿联 NAS 本机安全启动 go2rtc（去 BOM、修前缀、自动备份合并）
│   ├── start_go2rtc_local.ps1       # Windows 本机安全启动 go2rtc（兼容 go2rtc_windows_amd64.exe、无 BOM UTF-8）
│   ├── verify_stream.sh             # Linux / 绿联 NAS 10 秒原始流验证
│   ├── verify_stream.ps1            # Windows PowerShell 10 秒原始流验证（对齐交接文档 5.2 节）
│   └── verify_stream_soak.ps1       # Windows PowerShell 连续 30 分钟稳定性与重启重连验证脚本
└── tests/                           # 25 项 pytest 单元测试与集成测试（含 HEVC 2960x1666 5MP 全链路测试）
```

---

## 二、环境要求与检测模型说明

### 1. 运行环境（已实测）
- Python `>= 3.11`（实测 `3.11.2`，独立 `.venv` 虚拟环境）
- FFmpeg / ffprobe（需支持 `h264` 与 `hevc` 解码；NAS 上实测为 `7.1.1-Jellyfin`）
- go2rtc `v1.10.0`（Linux 可直接放于被忽略的 `bin/go2rtc`；Windows 从官方 Release 下载 `go2rtc_win64.zip`）
- 核心 Python 依赖（见 `requirements.lock`）：
  - `opencv-python-headless==5.1.0.95`
  - `onnxruntime==1.32.0`
  - `numpy==2.4.6`
  - `pyyaml==6.0.5`
  - `pytest==9.2.0`

### 2. 默认猫狗检测模型
| 项目 | 说明 |
|---|---|
| 模型名称 | **Megvii YOLOX-tiny**（COCO 80 类预训练，`cat`=15、`dog`=16） |
| 模型版本 | `0.1.1rc0`（官方 ONNX Release：`yolox_tiny.onnx`，约 19.28 MiB） |
| 开源协议 | **Apache-2.0** |
| SHA256 校验值 | `427cc366d34e27ff7a03e2899b5e3671425c262ea2291f88bb942bc1cc70b0f7` |
| 实测常驻内存占用 | Intel Celeron N5105 `petvision resident-run`：轻负载 360p 均值 **163.03 MiB** / 峰值 **170.42 MiB**；实机规格 `hevc 2960x1666 @ 10.6 fps`（即时降采样至 `960x540` + H.264 切片）均值 **264.00 MiB** / 峰值 **306.00 MiB** |
| 模糊目标兜底 | 置信度处于 `[0.22, 0.35)` 或检测到其他 COCO 动物类别时保留 `unknown` |

---

## 三、一键运行命令（离线验证、标定与复核）

以下命令均在项目根目录执行：

```bash
# 1. PV-01：一键核查系统硬件、解码器、局域网（脱敏）与工具版本
.venv/bin/petvision check-env
# 或输出 JSON 格式：
.venv/bin/petvision check-env --json

# 2. 下载并校验 YOLOX-tiny ONNX 模型至 models/yolox_tiny.onnx
.venv/bin/python scripts/download_model.py

# 3. PV-04：运行七类带标注验证样本 + 机位偏移告警评测
.venv/bin/python scripts/evaluate_samples.py

# 4. 真实 ONNX 模型 + 离线视频全链路端到端验证（输出 10 秒无声片段与 SQLite/JSONL）
.venv/bin/python scripts/run_e2e_offline_demo.py

# 5. 单进程顺序运行全量 pytest 套件（25 项测试，含 5MP HEVC 端到端与 NAS 接管脚本测试）
.venv/bin/pytest -v
```

### 1. 可视化食盆区域标定与到访复核台（`serve-review`）

启动仅监听本机回环的轻量 Web 服务：

```bash
.venv/bin/petvision serve-review --host 127.0.0.1 --port 8765
```

- **预期输出**：
  ```text
  PetVision 本地 Web 服务已启动（按 Ctrl+C 停止）:
    - 到访复核台     : http://127.0.0.1:8765/
    - 食盆区域标定页 : http://127.0.0.1:8765/calibrate
  ```
- 若服务运行在绿联 NAS 上，可在家庭电脑通过 SSH 本地端口转发访问（不暴露 `0.0.0.0`）：
  ```bash
  ssh -N -L 8765:127.0.0.1:8765 <用户名>@<NAS局域网IP>
  ```
- **食盆区域标定页（`/calibrate`）操作步骤**：
  1. 从下拉框选择项目素材，或直接点击文件选择器上传 PV-02 产出的本地截图（`frame.jpg`）或视频录像（`sample.mkv` / `.mp4`，后端自动抽取首帧，支持 OpenCV + FFmpeg HEVC 兜底）。
  2. 选择 **多边形（>=3 点）** 或 **矩形（拖拽框选）** 在画布上绘制食盆区域，右侧实时展示归一化坐标 `[0.0000 ~ 1.0000]` 与 `zone:` YAML 片段。
  3. 点击 **「一键单帧检测落点预览」**：调用本地 `YOLOX-tiny` 检测器在参考帧上标出 `cat` / `dog` / `unknown` 边框及其**底边中点 `((x1+x2)/2, y2)`**，绿色高亮命中食盆区、红色标注区外。
  4. 点击 **「保存到 private/petvision.local.yaml」**（强制仅允许写入 `private/` 私有配置，绝不改动 `configs/petvision.example.yaml`），或复制 YAML 片段手动粘贴。

### 2. CLI 查看记录、人工打标与受管片段清理（PV-05）

```bash
# 按时间列出到访记录
.venv/bin/petvision events list

# 人工打标（可选：路过 / 停留 / 进食 / 看不清）
.venv/bin/petvision events review <event_id> --label 进食

# 手动执行一次受管片段过期/超容清理（仅清理清单内由 PetVision 生成的文件）
.venv/bin/petvision cleanup
```

---

## 四、小米摄像头 `MJSXJ15CM` 实机接入与连续压测指南（PV-02）

> 说明：go2rtc 属于第三方本地工具，登录米家账号需要由主人本人决定并在本机完成授权。**切勿将米家账号、密码、令牌、设备 ID 或完整流地址写入代码仓库或发送至聊天记录。**

### 路径 A：在家庭 Windows 电脑完成小米授权与基础验流（已实机跑通 `chuangmi.camera.069a01`）

1. **检查基础工具与 `go2rtc_windows_amd64.exe` 兼容说明**（PowerShell）：
   ```powershell
   Get-Command python,ffmpeg,ffprobe,go2rtc -ErrorAction SilentlyContinue
   ```
   - 从 [go2rtc 官方发布页](https://github.com/AlexxIT/go2rtc/releases) 下载 `go2rtc_win64.zip` 后，官方压缩包内解压出的可执行文件名为 **`go2rtc_windows_amd64.exe`**。
   - 直接将其放入项目 `bin\` 目录即可：`scripts\start_go2rtc_local.ps1` 会自动检测并复制为 `bin\go2rtc.exe`（也兼容手动改名为 `bin\go2rtc.exe` 或加入系统 `PATH`）。

2. **启动仅本机监听的 go2rtc**（自动备份、去 UTF-8 BOM、修复重复 `xiaomi://` 并以无 BOM UTF-8 安全合并 `%LOCALAPPDATA%\PetVision\go2rtc\go2rtc.yaml`）：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\start_go2rtc_local.ps1
   ```
   > **Windows 实机踩坑提示**：
   > - PowerShell 5.1 默认 `Set-Content -Encoding UTF8` 会写入 UTF-8 BOM 导致 `go2rtc` 解析异常；请始终使用 `start_go2rtc_local.ps1` 或无 BOM UTF-8 编辑配置。
   > - Windows 下 go2rtc 网页端点击 `Save & Restart` **不会真正重启进程**；每次修改 `go2rtc.yaml` 后，请在终端按 `Ctrl+C` 停止再重新运行 `start_go2rtc_local.ps1`。

3. **本机完成米家授权（含 `go2rtc v1.10.0` 小米 `passToken` 本地配置方法）**：
   - 打开 `http://127.0.0.1:1984/` → `Add` → `Xiaomi` 登录并选择目标小米摄像头（外壳 `MJSXJ15CM`，实测内部型号 `chuangmi.camera.069a01`），保存流名为 `petcam`。
   - **若 `go2rtc v1.10.0` 内置小米短信二次验证报错 `missing userId or passToken`**（因 `v1.10.0` 硬编码 `trust=false` 导致）：
     1. 在本机浏览器正常登录小米官网账号页，打开开发者工具（`F12` → `Application` / `存储` → `Cookies`），在本机读取自己的 `userId` 与 `passToken`（格式以 `V1:` 开头，**切勿发到任何聊天或仓库**）；
     2. 在本机私有文件 `%LOCALAPPDATA%\PetVision\go2rtc\go2rtc.yaml` 中加入（无 BOM UTF-8）：
        ```yaml
        xiaomi:
          <你的米家userId>: "V1:<你的passToken>"
        ```
     3. 按 `Ctrl+C` 重启 `start_go2rtc_local.ps1`，再打开 `http://127.0.0.1:1984/` → `Add` → `Xiaomi` 即可直接列出设备并拉通 `cs2+tcp` 实时流（`petcam`）。

4. **另开一个 PowerShell 运行 10 秒原始流验收脚本**（输出自动存入 `%LOCALAPPDATA%\PetVision\tests\`）：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream.ps1
   ```
   **预期输出**：依次通过 `ffprobe`、`frame.jpg`、`sample.mkv`（10 秒 `-an` 无声）、完整重解码与帧数校验，末尾打印 `音轨数量: 0` 与 `结论: 通过`（小米 `MJSXJ15CM` 实测：`hevc 2960x1666`，约 `10.6 fps`）。

5. **（可选）在 Windows 端运行连续 30 分钟稳定性与主动重启重连验证**：
   ```powershell
   powershell -ExecutionPolicy Bypass -File .\scripts\verify_stream_soak.ps1
   ```

### 路径 B（推荐接管）：Windows → 绿联 NAS 局域网安全迁移与一键真机接管

为在**绝不在聊天记录中传递任何密钥或 `go2rtc.yaml`** 的前提下，将 Windows 已配通的 `petcam` 无缝迁移至绿联 NAS（`UGREEN DX4600`）：

1. **经家庭局域网将 Windows 私有 `go2rtc.yaml` 直接复制到 NAS `private/` 目录**（`private/` 权限已收紧为 `0700` 且被 `.gitignore` 严格排除）：
   ```powershell
   # 方式 1：Windows PowerShell 一行 SCP（推荐）
   scp "$env:LOCALAPPDATA\PetVision\go2rtc\go2rtc.yaml" <NAS用户名>@<NAS局域网IP>:<workspace>/private/go2rtc.yaml
   ```
   也可通过局域网 SMB 共享将其放入 `private/go2rtc.yaml` 或 `private/config/go2rtc.yaml`（脚本同时兼容两种路径）。

2. **在绿联 NAS 一键执行真机接管与验收准备脚本**：
   ```bash
   ./scripts/nas_verify_and_prepare.sh
   ```
   脚本自动完成：
   - 备份原配置、去除 Windows UTF-8 BOM、修复重复 `xiaomi://` 前缀、强制锁定 `127.0.0.1:1984` 与 `127.0.0.1:8554`，并将文件权限收紧为 `0600`；
   - 按需拉起工作区 `bin/go2rtc`（默认验证结束后安全回收，零残留进程；加 `--keep-go2rtc` 可保持后台运行）；
   - 依次执行 `ffprobe` 编码分辨率探测 → 抓取高清实机参考帧到 `private/calibration_frame.jpg`（供 `/calibrate` 直接标定）→ 录制 10 秒 `-an` 无声片段并完成 `ffmpeg -xerror` 重解码校验 → 执行 `petvision soak-test --duration-s 20 --verify-restart` → 输出完全脱敏的 NAS `PV-02` 验收摘要。

3. **后续在 NAS 开展 30 分钟长稳与食盆标定**：
   ```bash
   # 保持本机 go2rtc 运行（另开终端或后台）
   ./scripts/start_go2rtc_local.sh private/go2rtc.yaml

   # 打开 Web 标定页加载 private/calibration_frame.jpg 划定食盆区域
   .venv/bin/petvision serve-review --host 127.0.0.1 --port 8765

   # PV-02 连续 30 分钟稳定性 + 主动重启重连验证（脱敏报告存入 private/reports/）
   .venv/bin/petvision soak-test \
     --source rtsp://127.0.0.1:8554/petcam \
     --duration-s 1800 \
     --verify-restart
   ```

---

## 五、PV-06 绿联 NAS 常驻运行监控与 24 小时试跑评估（`resident-run`）

在完成实机流验证与食盆区域标定（`private/petvision.local.yaml`）后，可使用内置的 `petvision resident-run` 执行带资源/磁盘遥测的 24 小时常驻评估：

```bash
# 1. 离线快速演练（验证配置、模型、切片与报告输出闭环）：
.venv/bin/petvision resident-run \
  --config configs/petvision.example.yaml \
  --source data/sample_assets/offline_e2e_demo.mp4 \
  --duration-s 60 \
  --sample-interval-s 3

# 2. 实机 24 小时常驻试跑（每 30 秒轻量采样一次，支持 Ctrl+C / SIGTERM 优雅收尾）：
.venv/bin/petvision resident-run \
  --config private/petvision.local.yaml \
  --duration-s 86400 \
  --sample-interval-s 30
```

**预期输出**：
- 驱动完整「采集 → 机位偏移检测 → 猫狗检测 → 食盆区域判定 → 事件合并 → 10 秒无声片段 → SQLite/JSONL 落盘 → 过期/超容自动清理」闭环；
- 到时或收到 `SIGINT`/`SIGTERM` 时自动结算进行中的已确认事件，在 `private/reports/` 下生成脱敏的 `pv06_resident_<时间戳>.json` 与中文 `pv06_resident_<时间戳>.md` 报告，完整记录：
  - 进程 RSS 均值 / 峰值（MiB）、进程 CPU 占用率估算；
  - 主机 `loadavg`（1m/5m/15m）与可用内存最低值 / 均值（MiB）；
  - `clips/` 文件数变化、磁盘空间净增量（MiB）以及自动清理释放的文件数与字节数；
  - 最长无帧间隔、断流/重连次数、各物种事件统计与机位偏移告警。

---

## 六、常见失败排查表

| 现象 | 优先排查与处理方法 |
|---|---|
| `go2rtc v1.10.0` 小米短信二次验证报 `missing userId or passToken` | 因 `v1.10.0` 内置小米登录硬编码 `trust=false`；请从本机浏览器登录小米官网提取 `passToken`（`V1:...`）写入本地 `go2rtc.yaml` 的 `xiaomi:` 段后重启 `go2rtc` 进程。 |
| Windows 解压 `go2rtc_win64.zip` 找不到 `go2rtc.exe` 或 `Save & Restart` 不生效 | 官方包内文件名为 `go2rtc_windows_amd64.exe`，新版 `start_go2rtc_local.ps1` 已自动复制为 `bin\go2rtc.exe` 并采用无 BOM UTF-8 写配置；修改配置后请按 `Ctrl+C` 重启脚本进程。 |
| 找不到设备或登录成功但列表为空 | 核对米家所在地区（如 `cn`）、账号下摄像头是否为主账号/共享可见、实际内部 `model` 型号（实测为 `chuangmi.camera.069a01`）；**切勿短时间反复重试登录**以免触发风控。 |
| 能看到设备但 `verify_stream` 无法取流 | 依次确认：① 米家 App 内实时画面可正常播放；② 主机与摄像头位于同一局域网（非访客隔离网络）；③ 主机可联网（go2rtc 新建小米连接需联网换取会话密钥）；④ 本机防火墙未拦截 `127.0.0.1:8554`；⑤ 配置中无重复 `xiaomi://` 前缀。 |
| HEVC 实时流刚连接时 FFmpeg 打印 `Could not find ref with POC` | 属于 `hevc 2960x1666` 中途接入尚未收到首个 IDR 关键帧前的正常解码过渡日志，收到首个 IDR 后即恢复正常；`VideoStreamReader` 已内置 `hevc_keyframe_grace_s` 宽限，不会误计为断流。 |
| 浏览器预览黑屏但 `ffprobe` 正常 | 小米 `MJSXJ15CM` 原始流为 `hevc 2960x1666`，部分浏览器不支持直接播 HEVC；PetVision 导出的 10 秒复核短片已自动转码为 `libx264 + yuv420p`（`<=1280px`、`-an`），可在 Web 复核台 100% 原生播放无黑屏。 |
| `soak-test` 显示 `auto_reconnect_verified: false` | 若 `disconnect_count == 0`，属于正常现象（说明全程未断流，不伪造“自动重连通过”）；如需实测自动重连，可在运行期间短暂断开网络或重启 go2rtc 观察恢复。 |
| `verify_stream_soak.ps1` 提示缺少 `ffmpeg` | 请安装 Windows 版 FFmpeg 并将 `bin` 目录加入系统 `PATH`，或激活已安装依赖的 `.venv`。 |
| `/calibrate` 页面上传 `sample.mkv` 抽首帧失败 | 确认系统 `PATH` 中存在 `ffmpeg`（后端优先 OpenCV，失败自动回退 `ffmpeg` 解码 HEVC/MKV）；若文件超过 32 MiB，请先截取 10 秒片段或单帧 `frame.jpg`。 |
| `/calibrate` 保存区域返回 400 | 检查是否至少绘制 3 个顶点且所有坐标在 `[0.0, 1.0]`；此外为防误改示例配置，接口强制仅允许保存到 `private/` 目录下的 `.yaml/.yml` 文件。 |
| `resident-run` 运行时 NAS 可用内存偏低 | 检查 `private/petvision.local.yaml` 中 `detector.num_threads` 保持 `2`、`source.sample_fps` 保持 `2.0`，避免并发运行多个推理进程触发 `earlyoom`。 |
| 出现“机位大幅移动”告警 | 说明镜头被转动或碰歪，系统已自动暂停区域统计以防脏数据；恢复镜头角度或到 `/calibrate` 重新标定并保存 `private/petvision.local.yaml` 后重启流水线。 |

---

## 七、隐私与安全设计

- **本地私密隔离**：真实配置、米家会话、令牌、测试录像、压测/常驻报告、SQLite 数据库与复核片段全部限制在 `private/`、`data/`、`models/`、`bin/` 等已被 `.gitignore` 严格排除的本地目录中。
- **默认关闭录音**：所有截图、10 秒复核片段及验证脚本均强制携带 FFmpeg `-an` 参数，且校验音轨数必须为 `0`。
- **仅限本机回环监听**：`go2rtc` 示例配置与启动脚本强制仅监听 `127.0.0.1:1984` 与 `127.0.0.1:8554`，Web 服务（`/` 与 `/calibrate`）默认仅监听 `127.0.0.1:8765`，不做公网映射。
- **自动脱敏输出**：`check-env`、`soak-test`、`resident-run` 及双端验证脚本自动对 RTSP 凭据和家庭局域网主机 IPv4（如 `192.168.0.x`）脱敏。
- **安全清理边界**：`RetentionManager` 仅清理 `.petvision_manifest.json` 清单中登记的、由 PetVision 自身生成的片段文件，绝不误删外部个人文件。
- **零侵入原则**：保留原厂米家 App 全部功能，不刷机、不使用 `sudo` 修改系统包，也不改动绿联 NAS 现有容器或正式服务。
