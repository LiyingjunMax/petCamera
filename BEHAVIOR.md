# 整次行为与离线对照

> 本文保留独立开发阶段的接口和验证记录。当前三线入口、适配和验证范围见 [INTEGRATION.md](INTEGRATION.md)。


基线为 6e871bc，沿用 EventTracker 的 (zone, species) 轨道、event_id、首次和末次命中时间。代码没有改采集、配置、计数、数据库或复核。所有时间区间左闭右开。以下命令从仓库根在已装项目依赖的环境中运行。

## A 接线

```python
from petvision.behavior import BehaviorAnalyzer

# 每个 run、区域、物种的第一次命中创建一个实例。这里的坐标只适用于合成图。
track = BehaviorAnalyzer(species, bowl=(0.5, 0.5))
# 每次命中调用，in_zone 是同帧所有区内 Detection 的列表
point = track.observe_frame(pkt.timestamp_s, pkt.frame, in_zone)
# 也可直接 track.observe(pkt.timestamp_s, pkt.frame, det, occluded=False)，二选一
# 结算时传入原事件标识和带时区的首次命中时间
prediction = track.summary(ev.event_id, ev.zone, run_id, ev.started_at)
```

- 确认前即调用，候选丢弃或重新计时就重建实例。默认确认前超过 1 秒未命中重置，确认满 3 秒，确认后连续离开满 10 秒结算，以实际 EventTracker 配置为准。自首次命中起使用同一单调秒轴。按命中调用，勿把结算等待时间加入轨道。断流、移位或 EOF 后结束并清除实例。原离线文件的相对时间标签要另定带时区的回放原点。摘要时间仅用于关联，保留事件本身的起止时间。
- point 包含 timestamp_s、visibility 和 action。action 为同秒轴的 (开始秒, 结束秒) 或 None，持续动作逐步延长。选片方缓存近期有效返回，按区间并集计覆盖，别累加重叠段。None 只表示此刻没有新增证据。先过滤断流和无效帧，优先覆盖动作，再比可见度，平局保留早窗。评分失败沿用固定窗口。
- bowl 是归一化食盆中心点，需要校准。区域多边形只用于判入区，不能保证中心就是食盆。未提供点时仍有可见度和路过判断，不报进食。使用同类最高置信框，多框同时覆盖食盆时保守跳过。仅接受对比度和置信度足够的主体，固定食盆邻域缩至 32×32，框中心稳定且中央变化、外围稳定至少连续三次并跨 1 秒，才报疑似进食。相邻超过 1 秒不连接。平稳单向移动判路过，远离食盆且轨迹稳定判停留。低采样率、头部遮挡、小框可能漏判，局部玩耍可能误判。无头部关键点，不能据此确认摄食。
- 只保留上一块灰度图、最近 32 段和最长段，超限有 evidence_truncated。分析器单线程使用，按轨道串行更新。停用时跳过调用，保留已存结果。新物种策略只在离线回放中启用。

## B 展示和输入映射

`petvision.behavior_examples.twelve()` 返回 12 条模拟事件与顺序修改 (event_id, review_label) 列表。`five()` 返回下节的完整输入，两组示例独立使用。预测记录由 event_id、zone、run_id、started_at、ended_at 关联。species 为 cat/dog/unknown，behavior 为 eating/passing/staying/unknown，对应疑似进食、路过、停留、未判定。version 为 bowl-motion-v1，origin 为 original。evidence 是带 started_at、ended_at 的绝对时段列表。visibility 是命中时主体可用性均值，范围 0 至 1，不能当成人工看清。人工 review_label 单独保存，旧记录缺预测时显示未判定。

## C 离线核验

```sh
export PYTHONPATH=src
python -c 'import json; from petvision.behavior_examples import five; print(json.dumps(five()))' | python -m petvision.behavior_eval
python -m pytest tests/test_behavior.py tests/test_zone_and_events.py
```

输入为单个 JSON 对象，也可直接传给 `petvision.behavior_eval.evaluate(**sample)`。

- windows 传入独立盲审完成、样本有效且检测覆盖完整的交集，合并连续区间。gaps 为缺口。均带 run_id、zone 和 ISO 带时区起止时间。同源无画面只传缺口，不造观察。没有观察时 ratio 为 null。已明确无人到访的有效窗口中，未匹配系统事件列入 unmatched_events，供检查误报。
- observations 每次独立观察含相同四个定位字段、observation_id、complete、species、behavior 和人工 actions 时段列表。先按复核截止点解析修订，跨边界或部分可见填 complete=false。同类同框或离开不足 leave_seconds 的观察应按现有口径先标成一次，分开输入则列 same_species_group 待核。confirm_seconds 使用实际连续可确认时长门槛。不可把短片复核当作独立观察。lighting 可填 day/night/infrared_switch，small_dog、occluded 为布尔值，short 取不超过 6 秒。
- events 传入本批完整的原始检测快照，含 version、origin、event_id 和定位字段。没有行为输出也保留事件并补本批版本及 unknown。迟到写入按检测来源处理，补记用 manual，事后跑用 rerun。每次只选择一个版本及来源，缺事件将视作未检出，务必核对批次已结算。相同 ID 内容冲突时拒绝评估。动作核验用独立标注，clip 为带起止的 ready 或 missing、pending 等状态对象，visible 只填人工布尔值。至少完整覆盖一段已知动作算该次覆盖。片段缺失、可见度未知、行为未判定分开统计。
- 只给区域、批次相同且时间有交集的唯一一对一关系评分。多段不重叠预测对应一次观察列 split，单一预测跨多次分离观察列 merge，重叠竞争列 uncertain。此类关系、缺口、未达门槛都不直接算漏检。rows 可按观察 ID 核查新增、遗漏和混淆。metrics 和 groups 报 yes、no、denominator、unknown、ratio。物种、行为及短片指标只在成功匹配中计算。missing 的 yes 表示缺片。
- 预先按完整观察批次划分 tuning 和 holdout，同一批禁止跨集合重复使用。split 传入所选集合，带 split 的观察若混用则拒绝。同一批可用以下方式对照。paired 每项只比较两边均有结论的观察，结合各自 unknown 阅读。固定选片与智能选片也可各传一次对应的 events 和 version，共用观察。

```python
from petvision.species_replay import replay
from petvision.behavior_eval import compare

# frames 是同一连续时段的可重复迭代列表，每项为 (秒, ISO时间, 区内Detection列表)
variants = {name: replay(frames, config.events, run_id=run_id, zone=zone, candidate=flag)
            for name, flag in [('old', False), ('new', True)]}
reports = compare(variants=variants, observations=observations, windows=windows,
                  gaps=gaps, split='holdout', confirm_seconds=config.events.confirm_seconds,
                  leave_seconds=config.events.leave_seconds)
```

tracker-v1 复用原状态机。temporal-v1 将确认前漏帧容忍延至 1.5 秒，低置信猫狗框按 1.5 秒内重叠框的原始类别加权投票，最多保留 12 帧各 16 框。仅能利用检测器已输出的弱框，无法找回完全没有检测的个体。可能增加误报或延续上一只动物的物种。回放 ID 仅用于对照，不写回日报。resources 记录更新 CPU 纳秒和帧数，不含模型推理或解码。两种回放均标 rerun。

## 本机验证范围

- 隔离环境 Python 3.12、OpenCV 5.1，13 项新增及 6 项原有区域事件测试通过。12 条复核按顺序得到确认数 7、8、8、8、9、8。5 次模拟中 4 次完整、3 次检出，物种和行为各 2/3，短片覆盖动作 1/2，人工可见 3/3，缺片 0。模拟断流内的已知到访仅用于测试。另测重复、补记、重跑、迟写、边界、遮挡、未知及分组。
- 合成帧验证确认前、早期、晚期动作、并发、无证据和长轨道截断。临时 MJPG 文件 2 fps 回放定位 20–26 秒。另以独占临时回环端口传送 123 帧合成 HTTP MJPEG，模拟 2 fps 时间戳，解码后定位 4–8 秒。没有测试真实流、真实模型、A 的候选编码和回退或 NAS。
- 调参用合成弱框和遮挡短访两例，原方法检出 1 次且物种未知，候选检出 2 次且均为狗。未验证真实小型犬、昼夜、红外切换或留出集效果。维持原有正式计数。
- 单次本机测量，双轨共用 200×200 合成帧，三批各 1 万帧 CPU 约 0.92、0.40、0.40 秒，含解释器及依赖的进程峰值三次均 250812 KiB。另用单个弱框重复 1 万帧，原状态更新约 18 ms，候选约 51 ms。结果仅描述本机合成输入，不能推断整机负载或实际丢帧。
