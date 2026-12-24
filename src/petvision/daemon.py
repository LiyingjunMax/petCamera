"""Long-lived capture and independent local health/report commands."""

import hashlib
import json
import re
from http.client import HTTPConnection
from urllib.parse import urlsplit
import signal
import time
from dataclasses import asdict
from pathlib import Path

from petvision.config import load_config
from petvision.continuity import Records, Continuity, health, reports, iso
from petvision.events import VisitEvent, aggregate_zone_detections
from petvision.observations import Observations
from petvision.behavior import VERSION
from petvision.pipeline import PetVisionPipeline
from petvision.sampling import Sampler, plan, expire
from petvision.selection import Selector, verify_clip_decodable
from petvision.storage import EventStore


def consumer_probe(port, source):
    """Read only the configured local stream. Do not follow redirects or persist the payload."""
    name = urlsplit(source).path.strip("/")
    if not name or not 1 <= port <= 65535:
        raise ValueError("consumer probe config")
    connection = HTTPConnection("127.0.0.1", port, timeout=0.5)
    try:
        connection.request("GET", "/api/streams")
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("consumer API unavailable")
        consumers = json.loads(response.read(1024 * 1024))[name]["consumers"]
        if consumers is None:
            return False
        if not isinstance(consumers, list):
            raise ValueError("consumer response")
        return bool(consumers)
    finally:
        connection.close()


def recover(db, rec):
    db.store._sync_jsonl()
    for key, row in db.all("checkpoint").items():
        if not row:
            continue
        if not db.store.get_event(key):
            db.store.save_event(VisitEvent(**row["event"]))
        if row.get("prediction") and not db.get("prediction", key):
            db.save(("prediction", key, row["prediction"]))
        if not db.get("clip", key):
            db.save(
                (
                    "clip",
                    key,
                    dict(
                        event_id=key,
                        run_id=row["run_id"],
                        status="missing",
                        reason="restart",
                    ),
                )
            )
        db.save(("checkpoint", key, None))
    for key, row in db.all("clip").items():
        if row["status"] != "pending":
            continue
        if not re.fullmatch("ev_[0-9a-f]{12}", key):
            continue
        (rec.clips_abs_dir / f".{key}.tmp.mp4").unlink(missing_ok=True)
        path = rec.clips_abs_dir / f"{key}.mp4"
        row.update(status="missing", reason="restart")
        if (
            row.get("path") == f"{rec.clips_rel_dir}/{key}.mp4"
            and path.is_file()
            and not path.is_symlink()
        ):
            result = verify_clip_decodable(path)
            if result.ok and abs(result.duration_s - row["duration_s"]) < 0.05:
                rec.retention.register_clip(row["path"])
                db.store.update_clip_path(key, row["path"])
                row["status"] = "ready" if row["duration_s"] == 10 else "partial"
        db.save(("clip", key, row))
    old = db.get("live")
    if old:
        info = db.get("run", old["run_id"])
        if info and "ended_at" not in info:
            info.update(ended_at=old.get("last"), interrupted=True)
            db.save(("run", info["run_id"], info))


class Capture:
    def __init__(
        self,
        pipeline,
        db,
        version,
        smart=True,
        observe=None,
        wall=time.time,
        clock=time.monotonic,
        period=86400,
    ):
        self.p = pipeline
        self.db = db
        self.wall, self.clock = wall, clock
        cfg = pipeline.config
        recover(db, pipeline.clip_recorder)
        self.log = Continuity(
            db, version, cfg.zone.name, wall(), period, cfg.source.stall_timeout_s
        )
        run = self.log.s["run_id"]
        self.run_info = dict(
            run_id=run,
            version=VERSION,
            zone=cfg.zone.name,
            started_at=self.log.s["boot"],
            confirm_seconds=cfg.events.confirm_seconds,
            leave_seconds=cfg.events.leave_seconds,
        )
        db.save(("run", run, self.run_info))
        self.selector = Selector(db, pipeline.clip_recorder, run, smart=smart)
        self.analysis = Observations(cfg.zone, run)
        self.sample = Sampler(
            db, run, cfg.zone.polygon, wall(), bowl=self.analysis.bowl
        )
        self.observe = observe or self.analysis
        self.manual = False

        # Compare each buffered frame, even when inference runs at lower fps.
        def push(frame, timestamp_s):
            if pipeline.ring_buffer.push(frame, timestamp_s):
                for track in pipeline.tracker.active_tracks():
                    if track.confirmed:
                        self.selector.observe(track, pipeline.ring_buffer, timestamp_s)

        pipeline.reader._frame_buffer_callback = push

    def finish(self, events):
        for ev in events:
            self.db.store.save_event(ev)
            if self.observe is self.analysis:
                self.db.save(("prediction", ev.event_id, self.analysis.summary(ev)))
            self.selector.finish(ev)
            self.db.save(("checkpoint", ev.event_id, None))
        self.p.tracker.discard_closed()

    def gap(self, reason, stop=False):
        self.log.interrupt(reason, self.wall(), self.clock(), stop)
        self.finish(self.p.tracker.handle_stream_interrupted())
        self.selector.active.clear()
        self.analysis.prune(set())
        ring = self.p.ring_buffer
        ring.reset()
        self.sample.finish(reason)

    def run(self):
        p = self.p
        try:
            for event in p.reader.iter_events():
                if p.reader.stop_requested():
                    break
                if event.kind == "interrupted":
                    self.gap("stream")
                    continue
                if event.kind == "reconnected":
                    p.shift_detector.on_stream_reconnected()
                    continue
                pkt = event.packet
                if pkt is None:
                    continue
                now, mono = self.wall(), self.clock()
                if (
                    self.log.s["frames"]
                    and mono - self.log.s["mono"] >= self.log.stall
                    and not self.log.s["gap"]
                ):
                    self.gap("stall")
                if p.shift_detector.update(pkt.frame, time_label=pkt.time_label).paused:
                    self.gap("shift")
                    continue
                t = pkt.timestamp_s
                dets = [
                    d
                    for d in p.detector.detect(pkt.frame, timestamp_s=t)
                    if p.zone_checker.contains_bbox(d.norm_bbox)
                ]
                counts = aggregate_zone_detections(
                    p.zone_checker.name, [d.species for d in dets]
                )
                out = p.tracker.update(t, pkt.time_label, counts)
                self.finish(out.closed_events)
                tracks = p.tracker.active_tracks()
                ids = {tr.event_id for tr in tracks}
                self.analysis.prune(ids)
                for key in set(self.selector.active) - ids:
                    del self.selector.active[key]
                for tr in tracks:
                    failed = False
                    try:
                        evidence = (
                            list(self.observe(tr, pkt, dets))
                            if self.observe and tr.last_seen_s == t
                            else []
                        )
                    except Exception:
                        failed = True
                        evidence = []
                    self.selector.observe(tr, p.ring_buffer, t, evidence)
                    if failed:
                        choice = self.selector.active[tr.event_id]
                        choice.best = []
                        choice.reason = "analysis_failed"
                rows = [
                    (
                        "checkpoint",
                        ev.event_id,
                        dict(
                            run_id=self.log.s["run_id"],
                            event=ev.to_dict(),
                            prediction=(
                                self.analysis.summary(ev)
                                if self.observe is self.analysis
                                else None
                            ),
                        ),
                    )
                    for ev in p.tracker.checkpoints()
                ]
                if rows:
                    self.db.save(*rows)
                self.log.frame(now, mono, p.reader.stats.total_frames_read)
                try:
                    self.sample.frame(now, pkt.frame)
                except Exception:
                    self.sample.finish("error")
                del p.reader.stats.reconnect_durations_s[:-100]
        finally:
            self.gap("manual" if self.manual else "stop", True)
            self.selector.close()
            self.sample.close()

            self.run_info.update(ended_at=iso(self.wall()))
            self.db.save(("run", self.run_info["run_id"], self.run_info))


def command(args):
    import fcntl

    cfg = load_config(args.config, project_root=args.project_root)
    db = Records(
        EventStore(cfg.project_root, cfg.storage.sqlite_path, cfg.storage.jsonl_path)
    )
    marker = db.store.sqlite_abs_path.with_suffix(".disabled")
    if args.action == "disable":
        marker.touch()
        return 0
    if args.action == "enable":
        marker.unlink(missing_ok=True)
        return 0
    lock = db.store.sqlite_abs_path.with_suffix("." + args.action + ".lock")
    with lock.open("a") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.action == "watch":
            while True:

                def settle():
                    reports(db)
                    return True

                probes = {"reports": settle, "cleanup": lambda: expire(db, time.time())}
                if args.consumer_port is not None:
                    probes["consumers"] = lambda: consumer_probe(
                        args.consumer_port, cfg.source.uri
                    )
                health(
                    db,
                    time.time(),
                    marker.exists(),
                    probes=probes,
                )

                if args.once:
                    return 0
                time.sleep(1)
        if marker.exists():
            return 0
        if (
            cfg.source.kind != "rtsp"
            or not cfg.clips.enabled
            or not cfg.clips.ring_buffer_enabled
            or cfg.clips.duration_s != 10
            or cfg.source.sample_fps < 2
        ):
            raise ValueError(
                "capture requires RTSP, >=2 fps analysis and 10s buffered clips"
            )
        cfg.source.max_reconnect_attempts = 0
        cfg.source.stall_timeout_s = 2
        expire(db, time.time())
        pipe = PetVisionPipeline(cfg, store=db.store)

        digest = hashlib.sha256(repr((asdict(cfg), args.fixed)).encode())
        for path in sorted(Path(__file__).parent.glob("*.py")):
            digest.update(path.read_bytes())
        if cfg.detector.backend == "yolox_onnx":
            digest.update(cfg.resolve_path(cfg.detector.model_path).read_bytes())
        if args.first_trial:
            plan(db, time.time() + 2, cfg.zone.name)
        cap = Capture(pipe, db, digest.hexdigest(), smart=not args.fixed)
        stopping = False

        def stop(*_):
            nonlocal stopping
            stopping = True

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)

        def requested():
            cap.manual = marker.exists()
            return cap.manual or stopping

        def delay(seconds):
            until = time.monotonic() + seconds
            while not requested() and time.monotonic() < until:
                if cap.log.s["gap"] and cap.log.s["window"]:
                    cap.log.interrupt("stream", time.time(), time.monotonic())
                time.sleep(min(0.5, max(0, until - time.monotonic())))

        pipe.reader.stop_requested = requested
        pipe.reader._sleep = delay
        cap.run()
    return 0
