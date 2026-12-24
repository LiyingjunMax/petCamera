# 常驻采集本地交付

> 本文保留独立开发阶段的接口和验证记录。当前三线入口、适配和验证范围见 [INTEGRATION.md](INTEGRATION.md)。


从 6e871bc 开发。旧 run、resident-run、serve-review 入口保留。常驻入口只接受启用了 10 秒缓冲短片、分析频率至少 2 fps 的实时配置。暂定连续 2 秒无成功处理帧视为停顿，实际读失败直接记中断。打开和读超时各 5 秒。连接成功后仍等有效帧恢复才重置退避。确认和离开使用原配置。

## 操作方案（未部署）

仅在另行获准后使用。下列命令中的配置文件是占位符，所有进程应使用同一工作目录和同一数据库。

```sh
petvision service capture --config CONFIG
petvision service watch --config CONFIG
petvision service watch --once --config CONFIG
petvision service disable --config CONFIG
petvision service enable --config CONFIG
```

- capture 与 watch 是两个进程，各自按数据库路径加独占锁。watch 每秒读取处理进度、重试生成本地报告和到期清理。--once 用于单独检查，不能和已运行的 watch 共用锁。health 接受本地 notify(item) 和 probes 字典，探测异常记 unknown。未连接外部通知、取流服务管理 API 或真实消费者计数。帧进度只能证明这一条流水线的消费。整机离线期间不能告警，重启时保留中断记录。
- disable 持久化停用标记，采集在下一次检查退出，正在阻塞的读取和已排队的编码需要收尾。enable 只解除标记，需再启动采集。保持 watch 工作以处理到期。人工停用不用 kill 代替。
- 仅首轮明确加 --first-trial。先持久化 24 个随机起点，既有计划始终复用。分析图按区域外扩 10% 裁切，宽至多 480，最多 2 fps，独立内存 16 MiB，单任务异步编码，批次含临时文件共 512 MiB。可用空间低于配额另加 256 MiB 时停止抽样。编码依赖 Linux /proc、prlimit、FFmpeg 和 ffprobe。未落盘的样本遇突然退出会丢失，重启标为 missed。批次原定结束后 48 小时统一到期。文件名由批次及序号构造，清理使用目录描述符，拒绝符号链接目录。回放必须先核对 expires_at，即使清理失败也拒绝读取。
- --fixed 仅影响后续事件。A 独立版用 Capture(observe=...) 注入评分，未接入 C 时默认回退。每次命中输入 (track, packet, 区内检测)，返回同单调时轴的 (起秒, 止秒, 可见度, 是否动作) 序列。动作时段算并集。C 接入须按首次命中建立分析器，按原始归一化图像校准食盆点，未校准时不判进食，物种策略保留原计数。采集复用主解码环形缓冲，原窗、智能窗与待编码帧合计限制 48 MiB（保守重复计引用），单编码线程，总在途最多 4 个。环形缓冲另计，默认 24 MiB。编码输入拼接、子进程及解码内存另计。只在全片校验、帧数时长、无音轨和首帧灰度标准差检查后发布。无可用完整片时保留实际片长或标缺片。

## 数据交接

SQLite 追加 capture(kind,id,body)，body 为 JSON。通过 Records(EventStore(...)).all(kind) 按键取，单例用 get(kind)。时间戳带时区，左闭右开。原 events、JSONL、event_id 和 review_label 保留，附加记录只在 SQLite。回填或恢复不覆盖已有标签。

| kind | 主键与内容 |
| --- | --- |
| live | current，run_id、pid、boot、version、last、decoded 解码进度、processed 处理进度、window、gap |
| segment / gap | id，run_id、zone、started_at、ended_at。缺口未恢复时结束为空，恢复补 recovered_run_id。日历按上海日界截断，未覆盖区域未知 |
| settlement / report | 独立时段 id，起止、进程、配置及代码模型摘要、采样帧数、重连、累计与最长缺口、未闭合证据、CPU 核数与 RSS MiB 均峰、所在卷可用空间差。每 30 秒抽测进程，磁盘差含其他写入。passed 仅指覆盖核验，不代替短片和识别结论 |
| health / notice | 当前组件状态与本地变更记录。报告冲突保留原件并标无法核实 |
| checkpoint / clip | event_id，检查点恢复为 interrupted。短片含 run_id、zone、status、reason、mode、started_at、ended_at、固定或最佳窗口起点，按可用程度提供。pending、ready、partial、missing 分别表示处理中、可用、不足、缺片。另用原 clip_path 核对实际存在 |
| plan / sample | current 批次及 sample_id 记录。batch_id、zone、started_at、ended_at、expires_at、status、reason、duration_s。可用时另有 run_id、valid_start、valid_end、path。未录、过期、缺口不等于没有到访 |

## 本机验收

在独立临时环境按 requirements.lock 测试。复制源码、脚本、示例和测试到空临时目录，排除环境网卡探测和 NAS 准备脚本。没有实际模型、家庭素材或 go2rtc。旧模型 CLI 测试无模型时提前返回，未计作模型验证。

| 输入 | 实测 |
| --- | --- |
| 模拟时钟 | 6×10 秒通过，10.1 秒和 7×9 秒失败并重计。重复中断不叠加，重叠 2–8 与 5–10 合为 8 秒。跨上海午夜各 4 秒保留一段。未恢复待核，已超限失败。重启间隔 2 秒、换版分别留档，重复报告不新增，冲突不覆盖。无事件、停用再启动、异常去重与恢复、探针异常通过 |
| 合成帧及离线 MP4 | 61 秒早期 4–8、40 秒晚期 20–26 均覆盖，3 秒短访可用前后画面。无评分、损坏候选、预算不足均回到第 2 秒原窗，完整解码且只有一条。画面不足标 partial。阻塞编码第 5 项降级，未完成事件恢复及保留复核通过 |
| 本机回环 HTTP MJPEG | 临时独占端口，合成帧经 OpenCV FFmpeg 解码，主动断开重连，留下多段覆盖，短周期结算后继续读帧。RTSP 仅替身验证，未实测 RTSP 服务 |
| 抽样 | 模拟编码和时钟分别录满 7200、漏一段 6900 秒。实际编码一段 300 秒无事件样本并完整解码。中断后同段不续录。空间不足跳过。临时目录到期前后、目录替换失败重试、24 段及临时文件清理、其他文件保留通过 |
| 合成并发 | 960×540，模拟 66 秒，猫狗早晚动作，3 次 20 秒结算不拆事件。抽样关闭和开启各 660/660 帧，候选峰值 19766800 字节、环形峰值 6028874 字节。两次独立进程峰值 122.07 / 125.95 MiB，采集段 Python 进程 CPU 0.77 / 1.36 秒，MP4 共 249590 / 299436 字节。非实时压测，未测子进程合计峰值或真实丢帧 |

## 部署与回退清单

1. 另行批准后留存旧轮证据，核对既有服务、监控、访问范围、用户级托管与开机条件。备份配置、代码、模型、SQLite 一致性快照、JSONL、保留清单和复核记录。保留旧版本及到期清理能力。
2. 模板 templates/petvision@.service 仅供审阅，实例 capture、watch。核实路径、权限、独立复核台和取流服务的启动顺序与故障恢复，保持原监听范围。切换涉及停止旧采集和等待首个处理帧，实际中断未测。检查首帧、推理进度、记录、报告、回放、健康状态和资源。正式长测期间固定版本，跨重启重新计时。
3. 选片问题先切 --fixed。若影响主采集则停用新版并恢复旧版本和配置，保留新写入记录，避免用旧库覆盖。另保留原计划清理任务，不得延长抽样。尚未验证用户服务、整机启动、实际停机、真实资源、真实 24 小时和人工可见度。三线联合核验另记。
