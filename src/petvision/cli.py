"""PetVision 统一命令行入口 (`petvision`)。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from petvision.config import VALID_REVIEW_LABELS, load_config
from petvision.env_check import main_check_env
from petvision.pipeline import PetVisionPipeline
from petvision.retention import RetentionManager
from petvision.capture_feed import integrated_server, evaluate_run
from petvision.soak import SoakTestConfig, infer_source_kind, run_soak_test
from petvision.storage import EventStore
from petvision.telemetry import ResidentMonitor


def _cmd_check_env(args: argparse.Namespace) -> int:
    return main_check_env(as_json=args.json, project_root=args.project_root)


def _cmd_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, project_root=args.project_root)
    if args.source:
        cfg.source.uri = args.source
        if not args.source_kind:
            cfg.source.kind = infer_source_kind(args.source)
    if args.source_kind:
        cfg.source.kind = args.source_kind
    if args.no_clips:
        cfg.clips.enabled = False
    cfg.validate()

    pipeline = PetVisionPipeline(cfg, max_runtime_s=args.max_seconds)
    result = pipeline.run()

    if args.json:
        print(json.dumps(result.to_dict(), ensure_ascii=False, indent=2))
    else:
        st = result.stream_stats
        print(
            f"[PetVision] 运行完成 | 输入={st.source_kind} | 读取帧={st.total_frames_read} "
            f"| 抽样帧={st.sampled_frames} | 断流={st.disconnect_count} | 重连={st.reconnect_count} "
            f"| 确认事件={len(result.events)} | 峰值内存={result.peak_rss_mb:.1f} MiB"
        )
        for alert in result.camera_shift_alerts:
            print(f"[告警] {alert}")
        for ev in result.events:
            print(
                f"  - {ev.event_id} | {ev.zone}/{ev.species} | {ev.started_at} ~ {ev.ended_at} "
                f"| {ev.duration_s:.1f}s | max_count={ev.max_count} | {ev.status} | clip={ev.clip_path or '-'}"
            )
    return 0


def _cmd_soak_test(args: argparse.Namespace) -> int:
    soak_cfg = SoakTestConfig(
        source=args.source,
        source_kind=args.source_kind,
        duration_s=float(args.duration_s),
        verify_restart=bool(args.verify_restart),
        restart_at_s=args.restart_at_s,
        sample_fps=float(args.sample_fps),
        rtsp_transport=args.rtsp_transport,
        stall_timeout_s=float(args.stall_timeout_s),
        max_reconnect_attempts=int(args.max_reconnect_attempts),
        report_dir=args.report_dir,
    )
    report = run_soak_test(soak_cfg, project_root=args.project_root, save_report=True)
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.format_summary_zh())
    return 0


def _cmd_resident_run(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, project_root=args.project_root)
    if args.source:
        cfg.source.uri = args.source
        if not args.source_kind:
            cfg.source.kind = infer_source_kind(args.source)
    if args.source_kind:
        cfg.source.kind = args.source_kind
    if args.no_clips:
        cfg.clips.enabled = False
    cfg.validate()

    monitor = ResidentMonitor(
        config=cfg,
        duration_s=float(args.duration_s),
        sample_interval_s=float(args.sample_interval_s),
        report_dir=args.report_dir,
    )
    report = monitor.run()
    if args.json:
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(report.format_summary_zh())
    return 0


def _build_store(args: argparse.Namespace) -> tuple[EventStore, Path]:
    cfg = load_config(args.config, project_root=args.project_root)
    sqlite_rel = args.db or cfg.storage.sqlite_path
    jsonl_rel = args.jsonl or cfg.storage.jsonl_path
    store = EventStore(cfg.project_root, sqlite_rel_path=sqlite_rel, jsonl_rel_path=jsonl_rel)
    return store, cfg.resolve_path(cfg.clips.dir)


def _cmd_events_list(args: argparse.Namespace) -> int:
    store, _ = _build_store(args)
    events = store.list_events(
        species=args.species,
        status=args.status,
        limit=args.limit,
        ascending=args.asc,
    )
    if args.json:
        print(json.dumps([e.to_dict() for e in events], ensure_ascii=False, indent=2))
        return 0

    if not events:
        print("暂无到访记录。")
        return 0

    header = f"{'事件ID':<16} {'开始时间':<24} {'物种':<8} {'时长(s)':<8} {'同框':<4} {'状态':<12} {'复核标签':<8} {'片段路径'}"
    print(header)
    print("-" * len(header))
    for ev in events:
        print(
            f"{ev.event_id:<16} {ev.started_at:<24} {ev.species:<8} {ev.duration_s:<8.1f} "
            f"{ev.max_count:<4} {ev.status:<12} {(ev.review_label or '-'):<8} {ev.clip_path or '-'}"
        )
    return 0


def _cmd_events_review(args: argparse.Namespace) -> int:
    store, _ = _build_store(args)
    updated = store.update_review_label(args.event_id, args.label)
    if args.json:
        print(json.dumps(updated.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(f"已更新事件 {updated.event_id} 的人工复核标签为：{updated.review_label}")
    return 0


def _cmd_serve_review(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, project_root=args.project_root)
    store = EventStore(cfg.project_root, cfg.storage.sqlite_path, cfg.storage.jsonl_path)
    host = args.host or cfg.review_web.host
    port = args.port if args.port is not None else cfg.review_web.port
    server = integrated_server(store, cfg, host, port)
    print(f"PetVision 本地 Web 服务已启动（按 Ctrl+C 停止）:")
    print(f"  - 到访复核台     : http://{host}:{port}/")
    print(f"  - 食盆区域标定页 : http://{host}:{port}/calibrate")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n本地 Web 服务已停止。")
    finally:
        server.server_close()
    return 0


def _cmd_evaluate_review(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, project_root=args.project_root)
    store = EventStore(cfg.project_root, cfg.storage.sqlite_path, cfg.storage.jsonl_path)
    result = evaluate_run(store, cfg, args.run_id, args.split)
    if not result["metrics"]["detected"]["denominator"]:
        result["message"] = "样本不足"
    print(json.dumps(result, ensure_ascii=False))
    return 0


def _cmd_cleanup(args: argparse.Namespace) -> int:
    cfg = load_config(args.config, project_root=args.project_root)
    mgr = RetentionManager(cfg.project_root, cfg.clips.dir, cfg.retention)
    summary = mgr.cleanup()
    print(
        f"片段清理完成 | 过期删除={len(summary.deleted_expired)} | 超容删除={len(summary.deleted_over_quota)} "
        f"| 释放={summary.freed_bytes / (1024 * 1024):.3f} MiB "
        f"| 保留文件={summary.remaining_files} | 占用={summary.remaining_bytes / (1024 * 1024):.2f} MiB"
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="petvision",
        description="PetVision - 多宠家庭本地猫狗到访观察与复核命令行工具",
    )
    parser.add_argument(
        "--project-root",
        default=None,
        help="项目根目录路径（默认取当前工作目录）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    from petvision.daemon import command
    service = sub.add_parser("service", help="常驻采集及独立检查")
    service.add_argument("action", choices=["capture", "watch", "disable", "enable"])
    service.add_argument("--config")
    service.add_argument("--fixed", action="store_true")
    service.add_argument("--first-trial", action="store_true")
    service.add_argument("--once", action="store_true")
    service.add_argument("--consumer-port", type=int, help="独立检查本机流消费者数量的 API 端口")
    service.set_defaults(func=command)

    evaluation = sub.add_parser("evaluate-review", help="核对已结算样本的原始检测与独立标注")
    evaluation.add_argument("--config")
    evaluation.add_argument("--run-id", required=True)
    evaluation.add_argument("--split", choices=["holdout", "tuning"], required=True)
    evaluation.set_defaults(func=_cmd_evaluate_review)

    # check-env
    p_env = sub.add_parser("check-env", help="一键检查 PV-01 开发环境、局域网与硬件解码能力")
    p_env.add_argument("--json", action="store_true", help="以 JSON 格式输出核查结果")
    p_env.set_defaults(func=_cmd_check_env)

    # run
    p_run = sub.add_parser("run", help="运行采集、检测、事件合并与片段截取流水线")
    p_run.add_argument("--config", default=None, help="YAML 配置文件路径")
    p_run.add_argument("--source", default=None, help="覆盖配置中的视频文件路径或 RTSP 地址")
    p_run.add_argument("--source-kind", choices=["file", "rtsp"], default=None, help="覆盖输入类型")
    p_run.add_argument("--no-clips", action="store_true", help="本次运行关闭片段截取")
    p_run.add_argument("--max-seconds", type=float, default=None, help="实时流模式下最长运行秒数")
    p_run.add_argument("--json", action="store_true", help="以 JSON 格式输出运行汇总")
    p_run.set_defaults(func=_cmd_run)

    # soak-test (PV-02)
    p_soak = sub.add_parser(
        "soak-test",
        help="PV-02 连续取流稳定性、主动重启重连与异常断流自动恢复验证",
    )
    p_soak.add_argument("--source", required=True, help="RTSP 地址或本地视频文件路径")
    p_soak.add_argument("--source-kind", choices=["auto", "rtsp", "file"], default="auto", help="输入类型（默认自动识别）")
    p_soak.add_argument("--duration-s", type=float, default=1800.0, help="连续取流目标时长（秒，默认 1800 即 30 分钟）")
    p_soak.add_argument("--verify-restart", action="store_true", help="中途主动关闭并重建采集连接，验证重新取流耗时")
    p_soak.add_argument("--restart-at-s", type=float, default=None, help="主动重启触发时间点（秒，默认在中途一半位置）")
    p_soak.add_argument("--sample-fps", type=float, default=2.0, help="抽样帧率（默认 2.0 fps）")
    p_soak.add_argument("--rtsp-transport", default="tcp", help="RTSP 传输协议（默认 tcp）")
    p_soak.add_argument("--stall-timeout-s", type=float, default=8.0, help="无帧超时阈值（秒，默认 8.0）")
    p_soak.add_argument("--max-reconnect-attempts", type=int, default=0, help="最大重连次数（0 表示持续重试）")
    p_soak.add_argument("--report-dir", default="private/reports", help="脱敏 JSON 报告保存目录（相对路径）")
    p_soak.add_argument("--json", action="store_true", help="以 JSON 格式输出验证报告")
    p_soak.set_defaults(func=_cmd_soak_test)

    # resident-run (PV-06)
    p_res = sub.add_parser(
        "resident-run",
        help="PV-06 NAS 常驻运行监控与 24 小时负载/磁盘增量试跑评估",
    )
    p_res.add_argument("--config", required=True, help="YAML 配置文件路径")
    p_res.add_argument("--source", default=None, help="覆盖配置中的视频源（RTSP 地址或离线视频路径）")
    p_res.add_argument("--source-kind", choices=["file", "rtsp"], default=None, help="覆盖输入类型")
    p_res.add_argument("--duration-s", type=float, default=86400.0, help="目标常驻试跑时长（秒，默认 86400 即 24 小时）")
    p_res.add_argument("--sample-interval-s", type=float, default=30.0, help="资源与磁盘遥测采样间隔（秒，默认 30）")
    p_res.add_argument("--no-clips", action="store_true", help="本次试跑关闭片段截取")
    p_res.add_argument("--report-dir", default="private/reports", help="脱敏 JSON 与 Markdown 报告保存目录")
    p_res.add_argument("--json", action="store_true", help="以 JSON 格式输出评估报告")
    p_res.set_defaults(func=_cmd_resident_run)

    # events
    p_ev = sub.add_parser("events", help="查看与人工复核到访记录")
    ev_sub = p_ev.add_subparsers(dest="events_command", required=True)

    p_list = ev_sub.add_parser("list", help="按时间列出到访记录")
    p_list.add_argument("--config", default=None, help="YAML 配置文件路径")
    p_list.add_argument("--db", default=None, help="覆盖 SQLite 相对路径")
    p_list.add_argument("--jsonl", default=None, help="覆盖 JSONL 相对路径")
    p_list.add_argument("--species", choices=["cat", "dog", "unknown"], default=None)
    p_list.add_argument("--status", choices=["completed", "interrupted"], default=None)
    p_list.add_argument("--limit", type=int, default=50)
    p_list.add_argument("--asc", action="store_true", help="按时间升序排列")
    p_list.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_list.set_defaults(func=_cmd_events_list)

    p_rev = ev_sub.add_parser("review", help="对指定到访事件打人工复核标签")
    p_rev.add_argument("event_id", help="事件 ID")
    p_rev.add_argument("--label", required=True, choices=list(VALID_REVIEW_LABELS), help="人工复核标签")
    p_rev.add_argument("--config", default=None, help="YAML 配置文件路径")
    p_rev.add_argument("--db", default=None, help="覆盖 SQLite 相对路径")
    p_rev.add_argument("--jsonl", default=None, help="覆盖 JSONL 相对路径")
    p_rev.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_rev.set_defaults(func=_cmd_events_review)

    # serve-review
    p_web = sub.add_parser("serve-review", help="启动本地 Web 复核台与食盆区域标定页（默认仅监听 127.0.0.1:8765）")
    p_web.add_argument("--config", default=None, help="YAML 配置文件路径")
    p_web.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_web.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_web.set_defaults(func=_cmd_serve_review)

    # cleanup
    p_clean = sub.add_parser("cleanup", help="按保留天数与容量上限清理项目生成的受管片段")
    p_clean.add_argument("--config", default=None, help="YAML 配置文件路径")
    p_clean.set_defaults(func=_cmd_cleanup)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
