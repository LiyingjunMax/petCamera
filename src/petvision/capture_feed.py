"""Read the side tables in a single SQLite snapshot for the review server."""

from collections import defaultdict
from contextlib import closing
import json
import time

from petvision.continuity import Records, iso, epoch
from petvision.sampling import expire, DIR
from petvision.review_web import create_review_server
from petvision.review import Review
from petvision.behavior_eval import evaluate


def snapshot(db, now):
    rows = defaultdict(dict)
    with closing(db.store._connect()) as con:
        for kind, key, value in con.execute(
            "SELECT kind,id,body FROM capture WHERE kind IN ('prediction','clip','segment','gap','sample')"
        ):
            rows[kind][key] = json.loads(value)
    events = rows["prediction"]
    for key, clip in rows["clip"].items():
        meta = events.setdefault(key, {})
        meta.setdefault("run_id", clip["run_id"])
        clip["strategy"] = clip.get("mode", "")
        if clip["strategy"] == "fixed" and clip["reason"] != "fixed_mode":
            clip["fallback_reason"] = clip["reason"]
        meta["clip"] = clip
    coverage = []
    for kind, state in (("segment", "valid"), ("gap", "gap")):
        for r in rows[kind].values():
            if not r["ended_at"]:
                r["ended_at"] = iso(now)
            if epoch(r["ended_at"]) > epoch(r["started_at"]):
                coverage.append(dict(r, status=state))
    samples = []
    for key, r in sorted(rows["sample"].items()):
        r["valid"] = []
        if r.get("valid_end") and r["duration_s"] > 0:
            # The last encoded frame may display into a gap. Only annotate
            # the intersection that was actually observed by this process.
            for part in coverage:
                if (
                    part["status"] != "valid"
                    or part["run_id"] != r["run_id"]
                    or part["zone"] != r["zone"]
                ):
                    continue
                start = max(epoch(part["started_at"]), epoch(r["valid_start"]))
                end = min(epoch(part["ended_at"]), epoch(r["valid_end"]))
                if end > start:
                    r["valid"].append(dict(started_at=iso(start), ended_at=iso(end)))
        if now >= epoch(r["expires_at"]):
            r.pop("path", None)
        samples.append(r)
    return dict(events=events, coverage=coverage, samples=samples)


def integrated_server(store, cfg, host, port, clock=time.time):
    from datetime import datetime, timezone

    db = Records(store)
    expire(db, clock())
    return create_review_server(
        store,
        clips_dir=cfg.clips.dir,
        host=host,
        port=port,
        config=cfg,
        review_feed=lambda: snapshot(db, clock()),
        sample_root=DIR,
        review_clock=lambda: datetime.fromtimestamp(clock(), timezone.utc),
    )


def evaluate_run(store, cfg, key, split):
    db = Records(store)
    info = db.get("run", key)
    if not info:
        raise ValueError("批次没有采集证据")
    if not info.get("ended_at"):
        # A first-trial plan can finish while the capture process keeps running.
        # Do not classify an event awaiting confirmation or publication as a miss.
        live = db.get("live")
        if not live or live["run_id"] != key or not live["last"]:
            raise ValueError("采集进度待核实")
        samples = [
            r
            for r in db.all("sample").values()
            if r.get("run_id") == key and r.get("valid_end")
        ]
        cutoff = max((epoch(r["valid_end"]) for r in samples), default=0)
        pending = any(
            r and r["run_id"] == key and epoch(r["event"]["started_at"]) <= cutoff
            for r in db.all("checkpoint").values()
        )
        encoding = any(
            r["run_id"] == key and r["status"] == "pending"
            for r in db.all("clip").values()
        )
        if (
            pending
            or encoding
            or epoch(live["last"])
            <= cutoff + info["confirm_seconds"] + info["leave_seconds"]
        ):
            raise ValueError("请等样本内到访和短片结算后再评估")
    review = Review(
        store, cfg.resolve_path(cfg.clips.dir), lambda: snapshot(db, time.time())
    )
    data = review.evaluation_input(
        run_id=key, zone=info["zone"], version=info["version"], split=split
    )
    return evaluate(
        **data,
        confirm_seconds=info["confirm_seconds"],
        leave_seconds=info["leave_seconds"],
    )
