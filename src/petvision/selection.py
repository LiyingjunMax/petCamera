"""Bounded online window selection and validated single publication."""

from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import subprocess
import threading
import cv2

from petvision.clips import verify_clip_decodable
from petvision.continuity import iso, epoch, merge

MiB = 1024**2


def encode(path, frames, duration, limit=None):
    """Encode every source frame once. No fps filter or audio stream."""
    if len(frames) < 2 or duration <= 0:
        raise ValueError("short")
    # Pin both rates so FFmpeg cannot infer a different output cadence for MJPEG.
    rate = str(len(frames) / duration)
    args = ["prlimit", f"--fsize={limit}", "--"] if limit else []
    args += [
        "ffmpeg",
        "-nostdin",
        "-v",
        "error",
        "-xerror",
        "-f",
        "mjpeg",
        "-framerate",
        rate,
        "-i",
        "pipe:0",
        "-an",
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-c:v",
        "libx264",
        "-threads",
        "1",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-r",
        rate,
        "-n",
        str(path),
    ]
    subprocess.run(
        args,
        input=b"".join(f.jpeg_bytes for f in frames),
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=60,
    )
    check = verify_clip_decodable(path)
    if (
        not check.ok
        or abs(check.duration_s - duration) > 0.05
        or check.nb_frames != len(frames)
    ):
        raise ValueError("decode")
    cap = cv2.VideoCapture(str(path), cv2.CAP_FFMPEG, [cv2.CAP_PROP_N_THREADS, 1])
    try:
        ok, first = cap.read()
        if not ok or cv2.cvtColor(first, cv2.COLOR_BGR2GRAY).std() < 1:
            raise ValueError("flat")
    finally:
        cap.release()


@dataclass
class Choice:
    start: float
    fixed: list = field(default_factory=list)
    best: list = field(default_factory=list)
    evidence: deque = field(default_factory=lambda: deque(maxlen=256))
    score: tuple = (0, 0)
    complete: bool = False
    reason: str = "no_evidence"
    available_start: float | None = None

    def size(self):
        return sum(
            len(f.jpeg_bytes) for frames in (self.fixed, self.best) for f in frames
        )


class Selector:
    def __init__(self, db, recorder, run_id, budget=48 * MiB, smart=True):
        self.db, self.rec, self.run_id = db, recorder, run_id
        self.pool = ThreadPoolExecutor(1)
        self.lock = threading.Lock()
        self.active = {}
        self.budget = budget
        self.pending = self.queued = self.peak = 0
        self.smart = smart
        self.step = 1 / recorder.config.ring_buffer_fps

    def observe(self, track, ring, t, evidence=()):
        c = self.active.setdefault(track.event_id, Choice(track.first_seen_s))
        if c.start != track.first_seen_s:
            c = self.active[track.event_id] = Choice(track.first_seen_s)
        c.evidence.extend(evidence)
        if not track.confirmed:
            return
        start = max(0, c.start - self.rec.config.pre_roll_s)
        buf = ring.snapshot_frames()
        if c.available_start is None and buf:
            # At startup / reconnect the configured pre-roll may predate the stream.
            c.available_start = max(start, min(c.start, buf[0].timestamp_s))
        if c.available_start is not None:
            start = c.available_start

        def window(a, b):
            fs = [f for f in buf if a <= f.timestamp_s < b]
            for i in range(1, len(fs)):
                if fs[i].timestamp_s - fs[i - 1].timestamp_s > 2 * self.step + 0.001:
                    fs = fs[:i]
                    break
            return fs

        def full(fs, a, b):
            return (
                len(fs) > 1
                and fs[0].timestamp_s - a <= self.step + 0.001
                and b - fs[-1].timestamp_s <= 1.5 * self.step + 0.001
            )

        def keep(key, frames):
            with self.lock:
                old = getattr(c, key)
                setattr(c, key, frames)
                used = self.queued + sum(v.size() for v in self.active.values())
                if used > self.budget and key == "fixed":
                    for other in self.active.values():
                        if not other.best:
                            continue
                        used -= sum(len(f.jpeg_bytes) for f in other.best)
                        other.best = []
                        other.score = (0, 0)
                        other.reason = "budget"
                        if used <= self.budget:
                            break
                if used > self.budget:
                    setattr(c, key, old)
                    c.reason = "budget"
                    return False
                self.peak = max(self.peak, used)
                return True

        if not c.complete:
            fs = window(start, start + 10)
            if fs and fs[0].timestamp_s - start > self.step + 0.001:
                fs = []
            if len(fs) > len(c.fixed) and keep("fixed", fs):
                c.complete = t >= start + 10 and full(fs, start, start + 10)
            elif t >= start + 10 and full(c.fixed, start, start + 10):
                c.complete = True
        if c.reason == "analysis_failed":
            return
        if not self.smart:
            c.reason = "fixed_mode"
            return
        if not c.evidence or t < 10:
            return
        fs = window(t - 10, t)
        if not full(fs, t - 10, t):
            return
        actions = []
        visible = 0
        for a, b, v, eating in c.evidence:
            weight = max(0, min(b, t) - max(a, fs[0].timestamp_s)) * v
            if not eating:
                visible += weight
            if eating and weight > 0:
                actions.append((max(a, fs[0].timestamp_s), min(b, t)))
        action = sum(b - a for a, b in merge(actions))
        score = (round(action, 5), round(visible, 5))
        if score > c.score and keep("best", fs):
            c.score = score

    def finish(self, event):
        c = self.active.pop(event.event_id, Choice(0))
        meta = dict(
            event_id=event.event_id,
            run_id=self.run_id,
            zone=event.zone,
            status="pending",
            reason=c.reason,
        )
        if c.fixed:
            meta["fixed_start"] = iso(
                epoch(event.started_at) + c.fixed[0].timestamp_s - c.start
            )
            meta["fixed_complete"] = c.complete
        if c.best:
            meta["best_start"] = iso(
                epoch(event.started_at) + c.best[0].timestamp_s - c.start
            )
            meta["action_s"], meta["visibility_s"] = c.score
        with self.lock:
            if self.pending >= 4:
                meta.update(status="missing", reason="queue_full")
            else:
                self.pending += 1
                self.queued += c.size()
        self.db.save(("clip", event.event_id, meta))
        if meta["status"] == "pending":
            self.pool.submit(self.publish, c, event, meta)

    def publish(self, c, event, meta):
        key = event.event_id
        folder = self.rec.clips_abs_dir
        temp = folder / f".{key}.tmp.mp4"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            for smart, frames in ((True, c.best), (False, c.fixed)):
                if len(frames) < 2:
                    continue
                duration = (
                    10
                    if smart or c.complete
                    else min(
                        10, frames[-1].timestamp_s - frames[0].timestamp_s + self.step
                    )
                )
                try:
                    encode(temp, frames, duration)
                except Exception:
                    meta["reason"] = "smart_failed" if smart else "fixed_failed"
                    temp.unlink(missing_ok=True)
                    continue
                start = epoch(event.started_at) + frames[0].timestamp_s - c.start
                rel = f"{self.rec.clips_rel_dir}/{key}.mp4"
                meta.update(
                    started_at=iso(start),
                    ended_at=iso(start + duration),
                    duration_s=duration,
                    reason=(
                        ("action" if c.score[0] else "visible")
                        if smart
                        else (
                            c.reason
                            if meta["reason"] != "smart_failed"
                            else "smart_failed"
                        )
                    ),
                    mode="smart" if smart else "fixed",
                    path=rel,
                )
                self.db.save(("clip", key, meta))
                temp.replace(folder / f"{key}.mp4")
                self.rec.retention.register_clip(rel)
                self.rec.retention.cleanup()
                if not (folder / f"{key}.mp4").is_file():
                    meta.update(reason="retention", path="")
                    break
                self.db.store.update_clip_path(key, rel)
                meta["status"] = "ready" if smart or c.complete else "partial"
                if meta["status"] == "partial":
                    meta["shortfall"] = "incomplete_window"
                break
        except Exception:
            meta["reason"] = "publish_failed"
        finally:
            with self.lock:
                self.pending -= 1
                self.queued -= c.size()
            if meta["status"] == "pending":
                meta["status"] = "missing"
            self.db.save(("clip", key, meta))

    def close(self):
        self.pool.shutdown()
