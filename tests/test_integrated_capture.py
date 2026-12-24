"""Only temporary databases, synthetic images, bound loopback listeners and simulated clocks."""

from contextlib import contextmanager
from datetime import datetime, timezone
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import multiprocessing
import threading
from types import SimpleNamespace

import cv2
import numpy as np
import pytest

from petvision.behavior import VERSION
from petvision.behavior_eval import evaluate
from petvision.capture_feed import integrated_server
from petvision.clips import verify_clip_decodable
from petvision.config import PetVisionConfig, load_config
from petvision.continuity import Records, Continuity, health, epoch, iso
from petvision.daemon import Capture, consumer_probe, recover
from petvision.detector import Detection
from petvision.events import VisitEvent
from petvision.observations import calibrated_center, crop_center
from petvision.pipeline import PetVisionPipeline
from petvision.review import Review, SH
from petvision.sampling import plan, expire, DIR
from petvision.storage import EventStore


@contextmanager
def serving(server):
    with server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


class Local(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass


def request(server, path, data=None, status=200):
    conn = HTTPConnection(*server.server_address, timeout=4)
    try:
        conn.request(
            "POST" if data else "GET",
            path,
            json.dumps(data) if data else None,
            {"Content-Type": "application/json"},
        )
        resp = conn.getresponse()
        raw = resp.read()
        assert resp.status == status, (resp.status, raw[:80])
        return json.loads(raw) if path.startswith("/api/") else raw
    finally:
        conn.close()


def test_health_probe(tmp_path):
    class API(Local):
        def do_GET(self):
            self.send_response(self.server.code)
            self.end_headers()
            self.wfile.write(
                json.dumps({"fixture": {"consumers": self.server.consumers}}).encode()
            )

    db = Records(EventStore(tmp_path))
    c = Continuity(db, "v", "z", 0)
    c.frame(0, 0, 1)
    sent = []
    with serving(ThreadingHTTPServer(("127.0.0.1", 0), API)) as srv:
        port = srv.server_port
        probes = {"consumers": lambda: consumer_probe(port, "/fixture")}
        for t, code, count in [
            (0, 200, 1),
            (0.1, 200, 0),
            (0.5, 200, 0),
            (0.7, 503, 0),
            (1, 200, 1),
            (3, 200, 1),
            (4, 200, 1),
            (5, 200, 1),
        ]:
            srv.code = code
            srv.consumers = [{}] * count
            if t == 5:
                c.frame(t, t, 2)
            health(db, t, notify=sent.append, probes=probes)
        assert [(r["component"], r["status"]) for r in sent] == [
            ("consumers", "down"),
            ("consumers", "unknown"),
            ("consumers", "ok"),
            ("capture", "down"),
            ("capture", "ok"),
        ]
        assert sent[-1]["duration"] == 2
        srv.consumers = []
        assert health(db, 6, True, sent.append, probes)["consumers"] == "disabled"
        assert len(sent) == 5

    def unreachable():
        raise ConnectionRefusedError

    assert health(db, 6, probes={"consumers": unreachable})["consumers"] == "unknown"


def config(root):
    cfg = PetVisionConfig(project_root=root)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "fixture"
    cfg.source.stall_timeout_s = 2
    cfg.source.analysis_max_width = 200
    cfg.zone.camera_shift.enabled = False
    cfg.zone.bowl_center = (0.55, 0.6)
    return cfg


def frame(on=False, dog=False):
    f = np.full((200, 200, 3), 80, np.uint8)
    f[:, ::4] = 180
    if on:
        f[117:123, 107:113] = 250
    if dog:
        f[130:170, 70:130] = (0, 0, 250)
    return cv2.resize(f, (400, 400), interpolation=cv2.INTER_NEAREST)


def detect(t, seconds, both):
    if not 4.1 <= t <= seconds + 4.1:
        return []
    dets = [Detection("cat", 0.9, (0, 0, 0, 0), (0.18, 0.1, 0.84, 0.9))]
    if both and t >= 16:
        dets.append(Detection("dog", 0.91, (0, 0, 0, 0), (0.2, 0.2, 0.4, 0.86)))
    return dets


@pytest.mark.parametrize(
    "seconds,start,end,mode",
    [
        (61, 4, 8, "both"),
        (40, 20, 26, "late"),
        (40, 20, 26, "corrupt"),
        (40, 20, 26, "uncalibrated"),
        (20, 0, 2, "early"),
        (20, 0, 2, "error"),
    ],
)
def test_actual_selection(tmp_path, seconds, start, end, mode, monkeypatch):
    from petvision import selection
    from petvision.behavior import BehaviorAnalyzer

    cfg = config(tmp_path)
    if mode == "uncalibrated":
        cfg.zone.bowl_center = None
    if mode == "corrupt":
        original = selection.encode

        def bad(path, frames, duration):
            if frames[0].timestamp_s > 10:
                raise ValueError("bad")
            original(path, frames, duration)

        monkeypatch.setattr(selection, "encode", bad)
    if mode == "error":

        def bad(*args):
            raise RuntimeError

        monkeypatch.setattr(BehaviorAnalyzer, "observe_frame", bad)
    t = [0.0]

    class Camera:
        def read(self):
            t[0] = round(t[0] + 0.1, 1)
            since = round(t[0] - 4.1, 1)
            return True, frame(start < since < end and int(round(since * 10)) % 10 >= 5)

        def isOpened(self):
            return True

        def get(self, *args):
            return 0

        def release(self):
            pass

    detector = SimpleNamespace(
        detect=lambda f, timestamp_s: detect(timestamp_s, seconds, mode == "both")
    )
    p = PetVisionPipeline(
        cfg,
        detector=detector,
        capture_factory=lambda *args: Camera(),
        clock=lambda: t[0],
        max_runtime_s=seconds + (5 if mode == "both" else 15),
    )
    p.reader._now_iso_tz = lambda: iso(t[0])
    db = Records(p.store)
    cap = Capture(p, db, "fixture", wall=lambda: t[0], clock=lambda: t[0])
    cap.run()
    assert not cap.analysis.tracks
    events = {e.species: e for e in p.store.list_events()}
    assert len(events) == (2 if mode == "both" else 1)
    if mode == "both":
        assert db.get("prediction", events["dog"].event_id)["behavior"] == "staying"
        assert events["dog"].status == "interrupted"
    cat = events["cat"]
    assert cat.duration_s == seconds
    pred = db.get("prediction", cat.event_id)
    clip = db.get("clip", cat.event_id)
    assert pred["version"] == VERSION and clip["run_id"] == pred["run_id"]
    if mode in ("uncalibrated", "error"):
        assert pred["behavior"] == "unknown" and not pred["evidence"]
    else:
        assert pred["behavior"] == "eating"
        (evidence,) = pred["evidence"]
        assert epoch(evidence["started_at"]) == pytest.approx(start + 4.1)
        assert epoch(evidence["ended_at"]) == pytest.approx(end + 4.1)
    if mode in ("corrupt", "error"):
        assert clip["mode"] == "fixed" and clip["started_at"] == clip["fixed_start"]
        assert epoch(clip["started_at"]) == pytest.approx(2.1)
    elif mode != "uncalibrated":
        assert clip["reason"] == "action"
        assert (
            epoch(clip["started_at"]) <= start + 4.1
            and epoch(clip["ended_at"]) >= end + 4.1
        )
    for ev in events.values():
        info = verify_clip_decodable(tmp_path / ev.clip_path)
        assert info.ok and info.duration_s == 10 and info.audio_streams == 0
    assert len(list(p.clip_recorder.clips_abs_dir.glob("*.mp4"))) == len(events)
    if mode == "late":
        # Simulate loss after atomic publish, before the event link was committed.
        p.store.update_review_label(cat.event_id, "路过")
        with p.store._connect() as sql:
            sql.execute(
                "UPDATE events SET clip_path='' WHERE event_id=?", (cat.event_id,)
            )
        db.save(
            ("clip", cat.event_id, dict(clip, status="pending")),
            (
                "checkpoint",
                cat.event_id,
                dict(event=cat.to_dict(), run_id=clip["run_id"]),
            ),
        )
        recover(db, p.clip_recorder)
        recover(db, p.clip_recorder)
        (restored,) = p.store.list_events()
        assert restored.review_label == "路过" and restored.clip_path == cat.clip_path
        assert db.get("clip", cat.event_id)["status"] == "ready"
        assert db.get("prediction", cat.event_id) == pred


def test_transform(tmp_path):
    path = tmp_path / "cfg.yaml"
    path.write_text("zone:\n  bowl_center: [0.55, 0.6]\n")
    zone = load_config(path, project_root=tmp_path).zone
    point = calibrated_center(zone)
    assert point == (0.55, 0.6)
    assert crop_center(point, (400, 400), (0, 0, 400, 400)) == pytest.approx(point)
    assert crop_center(point, (200, 200), (20, 60, 180, 200)) == pytest.approx(
        (90 / 160, 60 / 140)
    )
    assert crop_center(point, (200, 200), (0, 0, 100, 200)) is None
    for bad in [(0.1, 0.6), (2, 1), (float("nan"), 0.5), None, "bad", [0.5]]:
        zone.bowl_center = bad
        assert calibrated_center(zone) is None


def test_three_way_loopback(tmp_path, capsys):
    cfg = config(tmp_path)
    db = Records(EventStore(tmp_path))
    batch = plan(db, 1767225600, cfg.zone.name)
    key = batch["batch_id"] + "-00"
    origin = epoch(db.get("sample", key)["started_at"])
    now = [0.0]
    # Real MJPEG decode, accelerated delivery. Detector intentionally misses the red subject.
    images = [
        cv2.imencode(".jpg", frame(*args))[1].tobytes()
        for args in ((False, False), (True, False), (False, True))
    ]

    class Source(Local):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=x")
            self.end_headers()
            try:
                for i in range(1, 380):
                    jpg = images[
                        2 if 171 <= i <= 231 else int(51 < i < 91 and (i - 1) % 10 >= 5)
                    ]
                    self.wfile.write(
                        b"--x\r\nContent-Type: image/jpeg\r\n\r\n" + jpg + b"\r\n"
                    )
            except OSError:
                pass

    with serving(ThreadingHTTPServer(("127.0.0.1", 0), Source)) as source:

        class Camera:
            def __init__(self, *args):
                self.reader = cv2.VideoCapture(
                    f"http://127.0.0.1:{source.server_port}/live", cv2.CAP_FFMPEG
                )
                assert self.reader.isOpened()

            def read(self):
                now[0] = round(now[0] + (8 if now[0] == 30.1 else 0.1), 1)
                return self.reader.read()

            def __getattr__(self, key):
                return getattr(self.reader, key)

        detector = SimpleNamespace(
            detect=lambda f, timestamp_s: detect(timestamp_s, 8, False)
        )
        pipe = PetVisionPipeline(
            cfg,
            detector=detector,
            store=db.store,
            capture_factory=Camera,
            clock=lambda: now[0],
            max_runtime_s=41,
        )
        pipe.reader._now_iso_tz = lambda: iso(origin + now[0])
        cap = Capture(
            pipe, db, "demo", wall=lambda: origin + now[0], clock=lambda: now[0]
        )
        cap.run()
    (event,) = db.store.list_events()
    assert event.status == "completed" and event.clip_path
    assert db.get("prediction", event.event_id)["behavior"] == "eating"
    sample = db.get("sample", key)
    assert sample["reason"] == "stream" and sample["duration_s"] == 30.5
    assert sample["bowl_center"] == pytest.approx([90 / 160, 50 / 130])
    video = tmp_path / sample["path"]
    reader = cv2.VideoCapture(str(video))
    reader.set(cv2.CAP_PROP_POS_MSEC, 19000)
    ok, subject = reader.read()
    reader.release()
    assert ok and subject[80, 80, 2] > 200 and subject[80, 80, 0] < 40
    wall = [origin + 86400]
    day = datetime.fromtimestamp(origin, SH).date().isoformat()
    review_store = EventStore(tmp_path)

    def server():
        return integrated_server(review_store, cfg, "127.0.0.1", 0, lambda: wall[0])

    with serving(server()) as srv:

        def daily():
            return request(srv, "/api/day?day=" + day)

        route = "/api/samples/" + key + "/annotation"
        media = "/sample-video/" + key
        sample_ui = request(srv, "/api/samples")["samples"][0]
        assert sample_ui["playable"] and "comparison" not in sample_ui
        assert epoch(sample_ui["valid"][0]["ended_at"]) == origin + 30.1
        assert request(srv, media) == video.read_bytes()
        assert not srv.list_calibration_sources()
        assert daily()["summary"]["cat"]["suspected"] == 1
        assert daily()["events"][0]["clip"]["covered"]

        def span(a, b):
            return dict(started_at=iso(origin + a), ended_at=iso(origin + b))

        observations = [
            dict(
                zone=cfg.zone.name,
                species="cat",
                behavior="进食",
                actions=[span(5.1, 9.1)],
                **span(4.1, 12.1),
            ),
            dict(zone=cfg.zone.name, species="dog", behavior="", **span(17.1, 23.1)),
        ]
        rev = request(
            srv, route, dict(revision=0, result="visits", visits=observations)
        )
        assert len(request(srv, "/api/samples")["samples"][0]["comparison"]) == 1

        def evaluation():
            args = srv.review.evaluation_input(
                run_id=sample["run_id"],
                zone=cfg.zone.name,
                version=VERSION,
                split="holdout",
            )
            assert len(args["observations"]) == 2
            assert any(
                epoch(g["ended_at"]) - epoch(g["started_at"]) == 8 for g in args["gaps"]
            )
            assert all(epoch(w["ended_at"]) <= origin + 30.1 for w in args["windows"])
            return evaluate(**args)["metrics"]["detected"]

        before = evaluation()
        assert before["yes"] == 1 and before["denominator"] == 2
        assert daily()["summary"]["dog"]["count"] == 0
        save = dict(**rev, index=1, decision="add")
        request(srv, route, save)
        request(srv, route, save)
        assert daily()["summary"]["dog"]["manual"] == 1 and before == evaluation()
        assert len(db.store.list_events()) == 1
        wall[0] = epoch(batch["expires_at"])
        request(srv, media, status=404)
        assert video.is_file()
        other = tmp_path / DIR / "unrelated.mp4"
        other.touch()
        assert expire(db, wall[0])
        assert not video.exists() and other.is_file()
        assert (
            request(srv, "/clips/" + (tmp_path / event.clip_path).name)
            == (tmp_path / event.clip_path).read_bytes()
        )
        assert before == evaluation()
    with serving(server()) as restarted:
        assert restarted.review.report(day)["summary"]["dog"]["manual"] == 1
        assert len(restarted.review.history("sample", key)) == 2
        from petvision.cli import main

        capsys.readouterr()
        assert (
            main(
                [
                    "--project-root",
                    str(tmp_path),
                    "evaluate-review",
                    "--run-id",
                    sample["run_id"],
                    "--split",
                    "holdout",
                ]
            )
            == 0
        )
        assert json.loads(capsys.readouterr().out)["metrics"]["detected"] == before
        assert restarted.review.samples()["samples"][0]["expired"]


def write_many(root, mode, gate):
    store = EventStore(root)
    board = Review(store, root / "data/clips")
    gate.wait(10)
    for i in range(15):
        if mode == "review":
            board.review(
                "ev_aaaaaaaaaaaa", {"review_label": "进食" if i % 2 == 0 else "路过"}
            )
        elif mode == "attach":
            store.update_clip_path("ev_aaaaaaaaaaaa", "data/clips/example.mp4")
        else:
            store.save_event(
                VisitEvent(
                    "ev_aaaaaaaaaaaa", "rtsp", "food_bowl", "cat", iso(0), iso(8), 8, 1
                )
            )


def test_concurrent_exports(tmp_path):
    store = EventStore(tmp_path)
    key = "ev_aaaaaaaaaaaa"
    store.save_event(
        VisitEvent(
            key, "rtsp", "food_bowl", "cat", iso(0), iso(8), 8, 1, review_label="停留"
        )
    )
    ctx = multiprocessing.get_context("spawn")
    gate = ctx.Barrier(3)
    processes = [
        ctx.Process(target=write_many, args=(tmp_path, mode, gate))
        for mode in ("review", "capture", "attach")
    ]
    for p in processes:
        p.start()
    for p in processes:
        p.join(30)
        assert p.exitcode == 0
    row = store.get_event(key)
    assert row.review_label == "进食" and row.clip_path == "data/clips/example.mp4"
    assert json.loads(store.jsonl_abs_path.read_text()) == row.to_dict()
    store.jsonl_abs_path.write_text("incomplete")
    recover(Records(store), None)
    assert json.loads(store.jsonl_abs_path.read_text()) == row.to_dict()


def test_cli_service_and_review(tmp_path, monkeypatch, capsys):
    from petvision import cli
    from petvision.review_web import ReviewHTTPServer

    cfg = config(tmp_path)
    store = EventStore(tmp_path)
    db = Records(store)
    c = Continuity(db, "mock", "food_bowl", 0)
    c.frame(0, 0, 1)
    c.frame(1, 1, 2)
    db.save(
        (
            "run",
            "fixture",
            dict(
                ended_at=iso(1),
                version=VERSION,
                zone="food_bowl",
                confirm_seconds=3,
                leave_seconds=10,
            ),
        )
    )
    argv = ["--project-root", str(tmp_path)]
    assert (
        cli.main(
            argv + ["evaluate-review", "--run-id", "fixture", "--split", "holdout"]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["message"] == "样本不足"

    def one_request(server):
        assert server.sample_root == tmp_path / DIR
        assert server.review.report("1970-01-01")["coverage"]["seconds"]["valid"] == 1

    monkeypatch.setattr(ReviewHTTPServer, "serve_forever", one_request)
    assert cli.main(argv + ["serve-review", "--port", "0"]) == 0
    capsys.readouterr()


def test_user_template_static(tmp_path):
    import os
    from pathlib import Path
    import shutil
    import subprocess

    if not shutil.which("systemd-analyze"):
        pytest.skip("systemd-analyze unavailable")
    units = tmp_path / "etc/systemd/system"
    units.mkdir(parents=True)
    fake = (
        tmp_path
        / Path(os.environ["HOME"]).relative_to("/")
        / "petvision/.venv/bin/petvision"
    )
    fake.parent.mkdir(parents=True)
    fake.touch(mode=0o700)
    shutil.copy(
        Path(__file__).resolve().parents[1] / "templates/petvision@.service", units
    )
    for name in ("basic", "sysinit", "shutdown", "default"):
        (units / (name + ".target")).write_text(
            "[Unit]\nDescription=Fixture\nDefaultDependencies=no\n"
        )
    subprocess.run(
        [
            "systemd-analyze",
            "verify",
            "--root=" + str(tmp_path),
            "--man=no",
            "--generators=no",
            "petvision@capture.service",
            "petvision@watch.service",
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )


def test_evaluation_while_capturing(tmp_path):
    from petvision.capture_feed import evaluate_run

    cfg = config(tmp_path)
    db = Records(EventStore(tmp_path))
    c = Continuity(db, "mock", cfg.zone.name, 100)
    key = c.s["run_id"]
    c.frame(100, 0, 1)
    db.save(
        (
            "run",
            key,
            dict(
                version=VERSION, zone=cfg.zone.name, confirm_seconds=3, leave_seconds=10
            ),
        ),
        (
            "sample",
            "test",
            dict(
                sample_id="test",
                run_id=key,
                zone=cfg.zone.name,
                valid_start=iso(90),
                valid_end=iso(99),
                duration_s=9,
                expires_at=iso(500),
            ),
        ),
    )

    def run():
        return evaluate_run(db.store, cfg, key, "holdout")

    with pytest.raises(ValueError):
        run()
    for i in range(1, 15):
        c.frame(100 + i, i, i + 1)
    db.save(("checkpoint", "test", dict(run_id=key, event=dict(started_at=iso(98)))))
    with pytest.raises(ValueError):
        run()
    db.save(("checkpoint", "test", None))
    assert run()["metrics"]["detected"]["ratio"] is None


@pytest.mark.parametrize(
    "behavior,label,observed",
    [
        ("passing", "路过", "路过"),
        ("unknown", "未判定", "停留"),
        ("eating", "进食", "进食"),
    ],
)
def test_calibration_across_review(tmp_path, monkeypatch, behavior, label, observed):
    """One full synthetic visit, followed by an independent sample annotation."""
    from petvision.behavior import BehaviorAnalyzer
    from petvision.capture_feed import snapshot

    cfg = config(tmp_path)
    calibrated = behavior == "eating"
    if not calibrated:
        cfg.zone.bowl_center = None
    db = Records(EventStore(tmp_path))
    batch = plan(db, 1767225600, cfg.zone.name)
    sample_key = batch["batch_id"] + "-00"
    origin = epoch(db.get("sample", sample_key)["started_at"])
    t = [0.0]
    raw = {}
    summary = BehaviorAnalyzer.summary

    def record(self, *args, **kwargs):
        result = summary(self, *args, **kwargs)
        raw[result["event_id"]] = json.loads(json.dumps(result))
        return result

    monkeypatch.setattr(BehaviorAnalyzer, "summary", record)

    class Camera:
        def read(self):
            t[0] = round(t[0] + 0.1, 1)
            return True, frame(
                calibrated and 5.1 < t[0] < 9.1 and round(t[0] * 10) % 10 >= 5
            )

        def isOpened(self):
            return True

        def get(self, *args):
            return 0

        def release(self):
            pass

    def hits(image, timestamp_s):
        if not 4.1 <= timestamp_s <= 10.1:
            return []
        x = 0.15 + 0.05 * (timestamp_s - 4.1) if behavior == "passing" else 0.35
        return [Detection("cat", 0.9, (0, 0, 0, 0), (x, 0.1, x + 0.35, 0.9))]

    pipe = PetVisionPipeline(
        cfg,
        store=db.store,
        detector=SimpleNamespace(detect=hits),
        capture_factory=lambda *args: Camera(),
        clock=lambda: t[0],
        max_runtime_s=21,
    )
    pipe.reader._now_iso_tz = lambda: iso(origin + t[0])
    cap = Capture(pipe, db, "fixture", wall=lambda: origin + t[0], clock=lambda: t[0])
    cap.run()
    (event,) = db.store.list_events()
    key = event.event_id
    assert event.status == "completed" and event.duration_s == 6
    assert raw[key]["behavior"] == behavior
    stored = db.get("prediction", key)
    assert stored == dict(raw[key], calibrated=calibrated)
    assert bool(stored["evidence"]) == calibrated
    day = datetime.fromtimestamp(origin, SH).date().isoformat()
    board = Review(
        EventStore(tmp_path),
        pipe.clip_recorder.clips_abs_dir,
        lambda: snapshot(db, origin + 100),
        lambda: datetime.fromtimestamp(origin + 100, SH),
    )
    report = board.report(day)
    (detail,) = report["events"]
    assert (detail["event_id"], detail["behavior"], detail["prediction"]) == (
        key,
        behavior,
        label,
    )
    counts = report["summary"]["cat"]
    assert (
        counts["count"],
        counts["pending"],
        counts["suspected"],
        counts["confirmed"],
    ) == (1, 1, int(calibrated), 0)
    board.annotate(
        sample_key,
        dict(
            result="visits",
            revision=0,
            visits=[
                dict(
                    zone=cfg.zone.name,
                    species="cat",
                    behavior=observed,
                    started_at=iso(origin + 4.1),
                    ended_at=iso(origin + 10.1),
                    complete=True,
                )
            ],
        ),
    )
    (comparison,) = board.samples()["samples"][0]["comparison"]
    assert (comparison["event_id"], comparison["prediction"]) == (key, label)
    scope = dict(
        run_id=stored["run_id"], zone=cfg.zone.name, version=VERSION, split="holdout"
    )
    data = board.evaluation_input(**scope)
    (row,) = data["events"]
    assert (row["event_id"], row["behavior"], row["evidence"]) == (
        key,
        behavior,
        stored["evidence"],
    )
    metrics = evaluate(**data)["metrics"]
    for field in ("detected", "species", "behavior"):
        metric = metrics[field]
        n = int(field != "behavior" or behavior != "unknown")
        assert (metric["yes"], metric["denominator"], metric["unknown"]) == (
            n,
            n,
            1 - n,
        )
        assert metric["ratio"] == (1 if n else None)
    board.review(key, {"review_label": "路过"})
    assert board.report(day)["summary"]["cat"]["suspected"] == 0
    assert board.evaluation_input(**scope) == data
    assert db.get("prediction", key) == stored
