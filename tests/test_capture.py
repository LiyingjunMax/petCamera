from types import SimpleNamespace
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cv2
import numpy as np
import pytest

from petvision.cli import main
from petvision.clips import BufferedFrame
from petvision.config import PetVisionConfig
from petvision.continuity import (
    Continuity,
    Records,
    health,
    reports,
    merge,
    epoch,
    iso,
    DAY,
)
from petvision.daemon import Capture, recover
from petvision.events import VisitEvent
from petvision.pipeline import PetVisionPipeline
from petvision.sampling import plan, Sampler, expire, DIR
from petvision.selection import Selector, encode, verify_clip_decodable
from petvision.storage import EventStore

image = np.random.default_rng(3).integers(0, 255, (64, 96, 3), np.uint8)


@pytest.fixture
def db(tmp_path):
    return Records(EventStore(tmp_path))


def pipeline(db, **kwargs):
    cfg = PetVisionConfig(project_root=db.store.project_root)
    cfg.source.kind = "rtsp"
    cfg.source.uri = "synthetic"
    cfg.source.stall_timeout_s = 2
    cfg.zone.camera_shift.enabled = False
    return PetVisionPipeline(
        cfg,
        detector=SimpleNamespace(detect=lambda *a, **k: []),
        store=db.store,
        **kwargs,
    )


@pytest.mark.parametrize(
    "count,length,passed", [(6, 10, True), (1, 10.1, False), (7, 9, False)]
)
def test_window(db, count, length, passed):
    c = Continuity(db, "v", "z", 0, stall=DAY + 1)
    c.frame(0, 0, 1)
    for n in range(count):
        t = n * (length + 1)
        c.frame(t, t, n + 1)
        c.interrupt("lost", t, t)
        c.interrupt("lost", t, t)
        c.frame(t + length, t + length, n + 2)
    if passed:
        c.frame(DAY, DAY, 99)
    reports(db)
    reports(db)
    (r,) = db.all("report").values()
    assert r["status"] == ("passed" if passed else "failed")
    assert r["total_gap_s"] == pytest.approx(length * count)
    assert len(db.all("gap")) == count
    if not passed:
        assert c.s["window"]["origin"] == t + length
    assert merge([(2, 8), (5, 10)]) == [[2, 10]]
    assert db.store.list_events() == []


def test_open_midnight_restart(db):
    c = Continuity(db, "v", "z", 0, period=4)
    c.frame(57600 - 4, 0, 1)
    c.interrupt("lost", 57600, 4)
    assert not db.all("settlement")
    c.frame(57604, 8, 2)
    assert next(iter(db.all("settlement").values()))["max_gap_s"] == 8
    (g,) = db.all("gap").values()
    assert epoch(g["started_at"]) == 57596 and epoch(g["ended_at"]) == 57604
    c.frame(57605, 9, 3)
    c = Continuity(db, "v", "z", 57607)
    c.frame(57607, 0, 1)
    Continuity(db, "new", "z", 57608)
    assert {r["status"] for r in db.all("settlement").values()} == {
        "passed",
        "restart",
        "version",
    }


def test_disabled_and_health(db, tmp_path):
    argv = ["--project-root", str(tmp_path), "service"]
    for cmd in ["disable", "capture", "capture", "watch", "enable"]:
        assert main(argv + [cmd, "--once"]) == 0
    assert not db.all("notice")
    c = Continuity(db, "v", "z", 0)
    c.frame(0, 0, 1)
    log = []
    for t in (1, 3, 4):
        health(db, t, notify=log.append)
    c.frame(5, 5, 2)
    health(db, 5, notify=log.append)
    assert [i["status"] for i in log] == ["down", "ok"]
    assert health(db, 5, probes={"consumers": lambda: 1 / 0})["consumers"] == "unknown"
    c.interrupt("lost", 16, 16)
    assert next(iter(db.all("settlement").values()))["status"] == "failed"


@pytest.mark.parametrize(
    "seconds,action,reason",
    [
        (61, 4, "action"),
        (61, None, "no_evidence"),
        (40, 20, "action"),
        (3, None, "no_evidence"),
        (4, None, "partial"),
        (40, 20, "smart_failed"),
        (40, 20, "budget"),
    ],
)
def test_choice(db, tmp_path, seconds, action, reason, monkeypatch):
    p = pipeline(db)
    ring = p.ring_buffer
    s = Selector(db, p.clip_recorder, "r")
    key = "ev_123456abcdef"
    ev = VisitEvent(key, "rtsp", "z", "cat", iso(4), iso(seconds + 4), seconds, 1)
    db.store.save_event(ev)
    tr = SimpleNamespace(event_id=key, first_seen_s=4, confirmed=False)
    if reason == "smart_failed":
        from petvision import selection

        real = selection.encode

        def corrupt(path, frames, duration):
            if frames[0].timestamp_s > 10:
                path.write_bytes(b"bad")
            real(path, frames, duration)

        monkeypatch.setattr(selection, "encode", corrupt)
    for i in range((8 if reason == "partial" else 14 + seconds) * 5 + 1):
        t = i / 5
        ring.push(image, t)
        if t >= 4:
            tr.confirmed = t >= 7
            if reason == "budget" and t == 13:
                s.budget = s.active[key].size()
            s.observe(
                tr,
                ring,
                t,
                (
                    [(t - 0.2, t, 1, True)]
                    if action and action < t - 4 <= action + (4 if seconds == 61 else 6)
                    else []
                ),
            )
    s.finish(ev)
    s.close()
    row = db.get("clip", key)
    assert row["status"] == ("partial" if reason == "partial" else "ready"), row
    if reason != "partial":
        assert row["reason"] == reason
    start = epoch(row["started_at"])
    if reason == "action":
        assert start <= 4 + action and start + 10 >= 4 + action + (
            4 if seconds == 61 else 6
        )
    else:
        assert start == 2
    path = tmp_path / db.store.get_event(key).clip_path
    info = verify_clip_decodable(path)
    assert info.ok and info.duration_s == pytest.approx(row["duration_s"], abs=0.01)
    assert len(list(path.parent.glob("*.mp4"))) == 1
    db.store.update_review_label(key, "进食")
    db.save(("checkpoint", key, dict(run_id="r", event=ev.to_dict())))
    recover(db, p.clip_recorder)
    recover(db, p.clip_recorder)
    assert db.store.get_event(key).review_label == "进食"


@pytest.mark.parametrize(
    "count,duration,limit",
    [
        (38, 10, None),
        (41, 10, None),
        (468, 299.0355143547058, 512 * 1024**2),
        (550, 299.5874960422516, 512 * 1024**2),
    ],
)
def test_fractional_rate_preserves_frames_and_duration(tmp_path, count, duration, limit):
    jpeg = cv2.imencode(".jpg", image)[1].tobytes()
    h, w = image.shape[:2]
    frames = [BufferedFrame(i * duration / count, jpeg, w, h) for i in range(count)]
    path = tmp_path / "fractional.tmp.mp4"
    encode(path, frames, duration, limit)
    info = verify_clip_decodable(path)
    assert info.ok, info.error
    assert info.nb_frames == count
    assert info.duration_s == pytest.approx(duration, abs=0.05)
    assert info.audio_streams == 0


def test_plan_expiry(db, tmp_path):
    assert not db.all("sample")
    p = plan(db, 0, "z")
    assert p == plan(db, 100, "z")
    rows = db.all("sample")
    assert (
        len(rows) == 24
        and sum(epoch(r["ended_at"]) - epoch(r["started_at"]) for r in rows.values())
        == 7200
    )
    d = tmp_path / DIR
    d.mkdir()
    for key in rows:
        for ext in (".mp4", ".tmp.mp4"):
            (d / (key + ext)).touch()
    (d / "other.mp4").touch()
    (tmp_path / "event.mp4").touch()
    assert expire(db, 3 * DAY - 1) and len(list(d.iterdir())) == 49
    d.rename(tmp_path / "real")
    d.symlink_to(tmp_path / "real")
    assert not expire(db, 3 * DAY)
    d.unlink()
    (tmp_path / "real").rename(d)
    assert expire(db, 3 * DAY + 1) and expire(db, 3 * DAY + 2)
    assert list(d.iterdir()) == [d / "other.mp4"] and (tmp_path / "event.mp4").exists()


def test_sample(db, tmp_path):
    plan(db, 0, "z")
    cfg = PetVisionConfig(project_root=tmp_path)
    rows = list(db.all("sample").values())
    a, b, c = [epoch(r["started_at"]) for r in rows[:3]]
    s = Sampler(db, "r", cfg.zone.polygon, a + 301)
    assert len(s.todo) * 300 == 6900
    for i in range(601):
        s.frame(b + i / 2, image)
    s.close()
    row = db.get("sample", rows[1]["sample_id"])
    assert row["duration_s"] == 300, row
    assert verify_clip_decodable(tmp_path / row["path"]).ok
    s = Sampler(db, "r2", cfg.zone.polygon, c - 1, quota=0)
    s.frame(c, image)
    s.close()
    assert db.get("sample", rows[2]["sample_id"])["reason"] == "space"
    assert not db.store.list_events()


@pytest.mark.parametrize("jitter,expected_frames", [(0.4998, 545), (0.5002, 546)])
def test_sample_jitter_full_window(db, tmp_path, jitter, expected_frames):
    plan(db, 0, "z")
    s = Sampler(db, "r", PetVisionConfig(project_root=tmp_path).zone.polygon, 0)
    row = s.todo[0]
    start = epoch(row["started_at"])
    for i in range(5):
        s.frame(start + i * 0.55, image)
    offset = 2.2 + jitter
    while offset < 300:
        s.frame(start + offset, image)
        offset += 0.55
    s.frame(start + 300, image)
    s.close()
    result = db.get("sample", row["sample_id"])
    assert (result["status"], result["reason"]) == ("ready", "end")
    assert result["duration_s"] == 300
    info = verify_clip_decodable(tmp_path / result["path"])
    assert info.ok and info.audio_streams == 0
    assert info.nb_frames == expected_frames
    assert info.duration_s == pytest.approx(300, abs=0.05)


@pytest.mark.parametrize("interval,reason", [(1.0, "stop"), (1.0002, "gap")])
def test_sample_gap_after_skipped_frame(db, tmp_path, interval, reason):
    plan(db, 0, "z")
    s = Sampler(db, "r", PetVisionConfig(project_root=tmp_path).zone.polygon, 0)
    first, second = s.todo[:2]
    start = epoch(first["started_at"])
    for offset in (0, 0.5, 0.75):
        s.frame(start + offset, image)
    assert len(s.frames) == 2
    s.frame(start + 0.75 + interval, image)
    s.finish("stop")
    s.future.result(timeout=5)
    assert db.get("sample", first["sample_id"])["reason"] == reason
    s.frame(epoch(second["started_at"]), image)
    assert s.row is second and len(s.frames) == 1
    s.close()


def test_loopback(db):
    # One bound ephemeral listener. Force disconnects, consume through FFmpeg.
    jpeg = cv2.imencode(".jpg", image)[1].tobytes()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=x")
            self.end_headers()
            try:
                for _ in range(32):
                    self.wfile.write(
                        b"--x\r\nContent-Type: image/jpeg\r\n\r\n" + jpeg + b"\r\n"
                    )
                    time.sleep(0.09)
            except OSError:
                pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()

        def factory(*args):
            return cv2.VideoCapture(
                "http://127.0.0.1:%s/live" % server.server_port, cv2.CAP_FFMPEG
            )

        p = pipeline(db, capture_factory=factory, max_runtime_s=7)
        cap = Capture(p, db, "v", period=1)
        try:
            cap.run()
        finally:
            server.shutdown()
        reports(db)
        assert p.reader.stats.reconnect_count >= 1
        assert len(db.all("segment")) >= 2
        assert any(r["status"] == "passed" for r in db.all("report").values())
        assert db.get("live")["decoded"] > 20 and db.get("live")["processed"] > 4


@pytest.mark.parametrize("sampling", [False, True])
def test_parallel(db, tmp_path, sampling):
    from petvision.detector import Detection
    from petvision.telemetry import get_current_rss_mib
    from petvision.pipeline import get_peak_rss_mb

    now = [0.0]
    origin = 0
    if sampling:
        plan(db, 0, "food_bowl")
        origin = epoch(next(iter(db.all("sample").values()))["started_at"])

    class Fake:
        def isOpened(self):
            return True

        def release(self):
            pass

        def get(self, *args):
            return 0

        def read(self):
            now[0] = round(now[0] + 0.1, 1)
            return True, large

    large = cv2.resize(image, (960, 540))
    p = pipeline(
        db, capture_factory=lambda *args: Fake(), max_runtime_s=66, clock=lambda: now[0]
    )
    p.reader._now_iso_tz = lambda: iso(origin + now[0])

    def detect(frame, timestamp_s):
        return [
            Detection(sp, 0.9, (1, 2, 3, 4), (0.4, 0.4, 0.6, 0.75))
            for sp in ("cat", "dog")
            if timestamp_s >= (4 if sp == "cat" else 32)
        ]

    p.detector.detect = detect

    def observe(tr, pkt, dets):
        t = pkt.timestamp_s
        a = 8 if tr.species == "cat" else 50
        return [(t - 0.5, t, 1, a < t <= a + 4)]

    cap = Capture(
        p,
        db,
        "v",
        observe=observe,
        wall=lambda: origin + now[0],
        clock=lambda: now[0],
        period=20,
    )
    before = time.process_time()
    rss = get_current_rss_mib()
    cap.run()
    print(
        "sample",
        sampling,
        "cpu",
        time.process_time() - before,
        "rss",
        rss,
        get_current_rss_mib(),
        get_peak_rss_mb(),
        "candidates",
        cap.selector.peak,
        "ring",
        p.ring_buffer.stats().peak_bytes,
        "frames",
        p.reader.stats.total_frames_read,
        "disk",
        sum(x.stat().st_size for x in tmp_path.rglob("*.mp4")),
    )
    assert (
        p.reader.stats.total_frames_read == 660
        and cap.selector.peak <= cap.selector.budget
    )
    assert len(db.store.list_events()) == 2
    assert (
        len([r for r in db.all("settlement").values() if r["status"] == "passed"]) == 3
    )
    for ev in db.store.list_events():
        row = db.get("clip", ev.event_id)
        assert ev.status == "interrupted" and row["reason"] == "action"
        assert epoch(row["started_at"]) - origin == pytest.approx(
            4.1 if ev.species == "cat" else 44.1, abs=0.6
        )
    if sampling:
        assert next(iter(db.all("sample").values()))["duration_s"] > 65


def test_restart_and_missing(db):
    p = pipeline(db)
    key = "ev_aaaaaaaaaaaa"
    ev = VisitEvent(key, "rtsp", "z", "cat", iso(0), iso(5), 5, 1, status="interrupted")
    db.save(("checkpoint", key, dict(event=ev.to_dict(), run_id="r")))
    recover(db, p.clip_recorder)
    recover(db, p.clip_recorder)
    assert len(db.store.list_events()) == 1
    assert db.get("clip", key)["status"] == "missing"
    assert db.store.get_event(key).status == "interrupted"


def test_queue_and_report_conflict(db, monkeypatch):
    from petvision import selection

    p = pipeline(db)
    s = Selector(db, p.clip_recorder, "r")
    gate = threading.Event()

    def slow(*args):
        gate.wait(3)
        raise ValueError("bad")

    monkeypatch.setattr(selection, "encode", slow)
    for i in range(51):
        p.ring_buffer.push(image, i * 0.2)
    for i in range(5):
        key = f"ev_{i:012d}"
        ev = VisitEvent(key, "rtsp", "z", "dog", iso(0), iso(10), 10, 1)
        db.store.save_event(ev)
        s.observe(
            SimpleNamespace(event_id=key, first_seen_s=0, confirmed=True),
            p.ring_buffer,
            10,
            [],
        )
        s.finish(ev)
    assert s.pending == 4 and db.get("clip", key)["reason"] == "queue_full"
    gate.set()
    s.close()
    assert s.pending == s.queued == 0 and len(db.store.list_events()) == 5
    db.save(
        ("settlement", "w", {"status": "passed"}), ("report", "w", {"status": "failed"})
    )
    with pytest.raises(ValueError):
        reports(db)
    assert db.get("report", "w")["status"] == "failed"


@pytest.mark.parametrize("miss", [0, 1])
def test_entire_trial_clock(db, miss, monkeypatch):
    from petvision import sampling

    def mock_encode(path, frames, duration, limit):
        assert len(frames) == 600 and duration == 300
        path.write_bytes(b"test")

    monkeypatch.setattr(sampling, "encode", mock_encode)
    plan(db, 0, "z")
    cfg = PetVisionConfig(project_root=db.store.project_root)
    s = Sampler(db, "r", cfg.zone.polygon, 0)
    for row in list(s.todo)[miss:]:
        start = epoch(row["started_at"])
        for i in range(601):
            s.frame(start + i * 0.5, image)
        s.future.result(timeout=5)
    s.close()
    assert sum(r["duration_s"] for r in db.all("sample").values()) == (24 - miss) * 300


def test_interrupted_sample(db):
    plan(db, 0, "z")
    s = Sampler(
        db, "r", PetVisionConfig(project_root=db.store.project_root).zone.polygon, 0
    )
    row = s.todo[0]
    start = epoch(row["started_at"])
    for i in range(12):
        s.frame(start + i * 0.5, image)
    s.finish("stream")
    s.frame(start + 10, image)
    s.close()
    result = db.get("sample", row["sample_id"])
    assert result["reason"] == "stream" and result["duration_s"] == 6
    assert len(s.todo) == 23
