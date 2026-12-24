# 日报与独立复核接线

> 本文保留独立开发阶段的接口和验证记录。当前三线入口、适配和验证范围见 [INTEGRATION.md](INTEGRATION.md)。


基线 6e871bc。B 只改复核模块，不启服务或修改配置。原 create_review_server 调用仍可用。未接入采集快照时覆盖未知、行为未判定，原事件和本地短片仍可查。只有相对时间或缺时区的事件放在「无日期历史」，不推测日期。访问范围沿用原本地监听，勿暴露到外网。

## A 接入

传入不带参数的 review_feed 函数，每次返回同一时点的本地可信字典。样本 ID 在各批次间唯一。时段均为带时区的 ISO 时间、左闭右开。路径相对项目根目录，抽样根目录必须独立于短片目录。以下是合成输入，event_id 为 e1 的原事件先由 A 写入 EventStore。

```python
from petvision.review_web import create_review_server

def span(start, end):
    return dict(started_at=f"2026-01-01T08:00:{start:02}+08:00",
                ended_at=f"2026-01-01T08:00:{end:02}+08:00")

def snapshot():
    return dict(
        events={"e1": dict(run_id="demo", origin="original", version="example-v1",
                           behavior="eating", calibrated=True, visibility=0.85,
                           evidence=[span(20, 26)],
                           clip=dict(status="ready", strategy="smart", **span(18, 28)))},
        coverage=[dict(run_id="demo", status="valid", **span(0, 55)),
                  dict(run_id="demo", status="gap", **span(55, 59))],
        samples=[dict(sample_id="b1-s1", batch_id="b1", run_id="demo", **span(0, 59),
                      valid=[span(0, 55)], expires_at="2026-01-04T08:00:00+08:00",
                      status="interrupted", reason="断流", path="data/review_samples/b1/s1.mp4")],
    )

# store 是 A 创建的 EventStore 实例。测试使用 port=0，正常接线沿用原参数。
server = create_review_server(store, "data/clips", port=0, review_feed=snapshot,
                              sample_root="data/review_samples")
```

- events 按 event_id 查找附加元数据。事件时间、物种、区域、clip_path 沿用事件表，feed 不覆盖原物种或复核字段。传 C 的原始 behavior、version、evidence、visibility。无有效食盆点时传 calibrated=False，保留分析器按移动轨迹给出的 passing。没有足够证据时传 unknown。复核台只将明确未校准却传入 eating 的矛盾记录按未判定展示和评估，不改写原始存储。不要把离线物种候选写入原事件。迟写仍用 original，可带 detected_at 和 written_at。事后重跑另存，不覆盖原 ID，origin=rerun 或 rerun=True 不计日报或原始检出。保证批次元数据稳定，B 不归档外部预测。
- clip.status 为 pending/generating、ready、interrupted、missing、expired。附 strategy、reason、fallback_reason、expires_at 和时段。证据未全部覆盖时提示谨慎复核。C 的覆盖率按其独立人工动作定义另算。缺文件仅改变当前可播放性。事件 status 与 clip.status 各自独立。
- coverage 的 valid/gap/unknown 分别表示已证实有效、断流和未知，未提供部分按未知。同一时刻优先 gap，其次 unknown，最后 valid。评估按 run_id、可选 zone 过滤。日报按上海自然日拆分秒数，含跨日续段，计次和行为归开始日。中断时 A 应以最后有效时间结算。
- 每段独立样本提供不随重启变化的批次统一 expires_at、实际有效 valid 数组、缺失原因和计划范围。A 清理录像后仍保留计划与有效时段，已保存的观察包含标注时的有效范围。抽样回放仅限清单内单链接 MP4，按请求和分块时刻检查到期。禁止把抽样文件或副本放进其他可回看目录。B 不清理录像，不能撤回到期前已下载的内容。测试可注入返回带时区 datetime 的 review_clock。

## 页面与复核 API

首页点数字筛选，支持物种和状态；抽样入口只在整段保存后返回对照。该流程用于减少先看系统结果的偏差，本机用户仍可主动切到日报。

- GET /api/day?day=2026-01-01 返回 summary、events、legacy、coverage。events.metrics 对应可点击的汇总项。人工物种和行为分别保存，行为未复核才计 pending，自动疑似进食为其中的 suspected。看不清单列。
- POST /api/events/e1/review 接受 JSON 如 `{"revision":0,"human_species":"dog"}`，或单独传 review_label 为进食、路过、停留、看不清。旧接口可不带 revision。保留 GET /api/events、/clips/ 文件名回看和标定入口。
- GET /api/samples 返回各批截止时间、未复核数、样本有效范围及状态。GET /sample-video/b1-s1 支持 Range。POST /api/samples/b1-s1/annotation 初次提交 revision=0，result 可为 empty、unclear 或 visits。empty 仅表示有效范围内没有到访。一次提交该段全部 visits，每项含 zone、species、behavior（中文或空串）、started_at、ended_at、complete 和 actions 时段数组。边界不全请取消勾选整次可见。
- 同一路径提交 `{"revision":1,"index":0,"decision":"add"}` 确认补记。实际 revision 用上次响应，index 从 0 开始。merge 需传候选 event_id，pending 暂缓或撤销。修改观察重新核对，内容相同重试保留决定。按区域、批次及时间交集找候选，旧事件缺 run_id 时仅按区域与时间。重合的同种独立补记只计一次。确认补记后迟写的唯一同种事件自动归并，多候选或物种不同待核对，已有明确事件复核优先。合并只影响展示，原判不变。决策记录与当前动态匹配见 server.review.evaluation()，修订见 history("sample", sample_id) 和 history("event", event_id)。
- SQLite 同库新增 review_history 表与 review_lookup 索引，BEGIN IMMEDIATE 串行写，冲突返回 409，行为同步原表和 JSONL。旧 CLI 直接写标签仍可读取，但不产生 B 的修订。A 应在 save_event 重复回填时保护已有标签，统一多进程 JSONL 写入，当前基线的锁只覆盖同一个 EventStore。查询当前按全量事件生成，数据量增大应实测查询开销。

## C 评估

```python
from petvision.behavior_eval import evaluate, compare

data = server.review.evaluation_input(run_id="demo", zone="bowl",
                                      version="example-v1", split="holdout")
report = evaluate(**data)
original = dict(events=data.pop("events"), version=data.pop("version"))
# candidate 由 C 提供，含独立的 events、version、origin
paired = compare(variants={"original": original, "candidate": candidate}, **data)
```

按已结算且版本一致的批次调用，使用实际 confirm_seconds、leave_seconds。可传 through_revision 截止观察修订号，预测和覆盖仍需 A 保留相应快照。采集覆盖必须有 run_id，windows 取已复核样本有效范围和有效采集交集。无到访仍保留有效窗口，整段看不清或未复核不纳入。只用独立观察，补记和事件纠正均不生成预测。缺口不虚构观察。无样本时按 C 输出的空比例显示样本不足。

## 本地验证与回退

在独立环境从仓库根执行 `PYTHONPATH=src python -m pytest tests/test_review_daily.py tests/test_storage_retention_web.py tests/test_calibration_web.py -k 'not real_yolox'`。B 单独运行跳过 C 的联测项。只读导出 93935ee 两个纯 Python 样例及评估模块到临时目录，加入测试进程的 petvision.__path__ 后共 21 项通过，真实模型 1 项主动排除。单次 pytest 耗时 3.08 秒，进程峰值 RSS 96104 KiB，含依赖和测试，不能推算常驻开销。

- twelve 的确认、疑似、待复核、看不清依次为 (7,2,3,0)、(8,1,2,0)、重复不变、(8,0,1,1)、(9,0,0,1)、(8,0,0,1)，每步总计 12。另测并发相同写入、旧版本冲突、迟到预测、缺行为、跨日拆分及动作覆盖。
- 次日补记 8→9，原事件误认合并回 8，迟写变 9 系统加 0 补记，重跑保持 8 系统加 1 补记。24 段模拟到期后 18 段保留标注，6 段未复核。five 中 8 秒缺口内 1 次模拟观察被排除，可核验检出 3/4，物种和行为各 2/3，动作覆盖 1/2。compare 使用同一输入核对配对分母。
- 临时目录生成无声 MP4，回环端口检查整段、Range、路径、到期拒绝和标定隔离。临时浏览器配置的无头 Chrome 跑通打标、先标后看、补记及返回日报。未测真实影像、模型、服务、采集流或 A 清理和编码，未做 NAS 验收。
- 集成前备份 SQLite 与 JSONL。回退时恢复上一版复核代码和调用参数，保留附加表和样本清单，旧版仅可见行为标签。旧版标定会扫描 private 与 data/sample_assets，若 A 使用其下的抽样目录，回退前须保持该目录隔离或保留标定排除规则。未作部署或数据迁移。
