"""One explicit trial. No backfill and no extension on capture restart."""

import os
import random
import re
import shutil
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
import cv2

from petvision.clips import BufferedFrame
from petvision.continuity import iso, epoch, uid, DAY
from petvision.selection import encode, MiB
from petvision.observations import crop_center
from petvision.stream import downsample_frame_for_analysis

DIR = ".petvision-samples"
QUOTA = 512 * MiB


def plan(db, now, zone):
    existing = db.get("plan")
    if existing:
        return existing
    batch = uid()
    p = dict(
        batch_id=batch,
        zone=zone,
        started_at=iso(now),
        ended_at=iso(now + DAY),
        expires_at=iso(now + 3 * DAY),
    )
    rows = []
    for i in range(24):
        start = now + 3600 * i + random.randint(1, 3300)
        key = f"{batch}-{i:02d}"
        rows.append(
            (
                "sample",
                key,
                dict(
                    batch_id=batch,
                    sample_id=key,
                    zone=zone,
                    started_at=iso(start),
                    ended_at=iso(start + 300),
                    expires_at=p["expires_at"],
                    status="planned",
                    duration_s=0,
                ),
            )
        )
    db.save(("plan", "current", p), *rows)
    return p


@contextmanager
def directory(db, batch):
    if not re.fullmatch("[a-f0-9]{32}", batch):
        raise ValueError("batch")
    root = db.store.project_root / DIR
    root.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def expire(db, now):
    p = db.get("plan")
    if not p or p.get("cleaned_at") or now < epoch(p["expires_at"]):
        return True
    batch = p["batch_id"]
    try:
        with directory(db, batch) as fd:
            for i in range(24):
                key = f"{batch}-{i:02d}"
                row = db.get("sample", key)
                if not row or row["batch_id"] != batch:
                    raise ValueError("manifest")
                for ext in (".mp4", ".tmp.mp4"):
                    try:
                        os.unlink(key + ext, dir_fd=fd)
                    except FileNotFoundError:
                        pass
                row.update(status="expired", path="")
                db.save(("sample", key, row))
        p.update(cleaned_at=iso(now), cleanup_error=False)
    except (OSError, ValueError):
        p["cleanup_error"] = True
    db.save(("plan", "current", p))
    return not p["cleanup_error"]


class Sampler:
    def __init__(self, db, run_id, polygon, now, quota=QUOTA, bowl=None):
        self.bowl = bowl
        self.db, self.run_id, self.quota = db, run_id, quota
        self.pool = ThreadPoolExecutor(1)
        self.future = None
        self.row = None
        self.last_input_s = None
        self.frames = []
        self.bytes = 0
        self.bounds = [
            (max(0, min(axis) - 0.1), min(1, max(axis) + 0.1)) for axis in zip(*polygon)
        ]
        self.todo = []
        for key, r in sorted(db.all("sample").items()):
            if r["status"] in ("recording", "encoding") or (
                r["status"] == "planned" and epoch(r["started_at"]) < now
            ):
                self.save(r, "missed", "restart")
            elif r["status"] == "planned":
                self.todo.append(r)

    def save(self, r, status, reason):
        r.update(status=status, reason=reason)
        self.db.save(("sample", r["sample_id"], r))

    def frame(self, t, frame):
        if self.row and t >= epoch(self.row["ended_at"]):
            self.finish("end")
        while not self.row and self.todo and epoch(self.todo[0]["started_at"]) <= t:
            r = self.todo.pop(0)
            if t - epoch(r["started_at"]) > 1:
                self.save(r, "missed", "late")
                continue
            if self.future and not self.future.done():
                self.save(r, "missed", "busy")
                continue
            self.row = r
            self.last_input_s = None
            r.update(run_id=self.run_id, valid_start=iso(t))
            self.save(r, "recording", "")
        if not self.row:
            return
        # Even frames skipped by the JPEG rate limit prove input continuity.
        if self.last_input_s is not None and t - self.last_input_s > 1:
            return self.finish("gap")
        self.last_input_s = t
        if self.frames and t - self.frames[-1].timestamp_s < 0.499999:
            return
        if (
            self.quota < MiB
            or shutil.disk_usage(self.db.store.project_root).free
            < self.quota + 256 * MiB
        ):
            return self.finish("space")
        h, w = frame.shape[:2]
        (l, r), (a, b) = self.bounds
        rect = (int(l * w), int(a * h), int(r * w), int(b * h))
        left, top, right, bottom = rect
        if not self.frames:
            self.row.update(
                crop=rect, bowl_center=crop_center(self.bowl, frame.shape, rect)
            )
        elif self.row["crop"] != rect:
            return self.finish("geometry_changed")
        small = downsample_frame_for_analysis(frame[top:bottom, left:right], 480)
        ok, buf = cv2.imencode(".jpg", small, [cv2.IMWRITE_JPEG_QUALITY, 70])
        if not ok or self.bytes + buf.size > 16 * MiB:
            return self.finish("budget")
        self.frames.append(
            BufferedFrame(t, buf.tobytes(), small.shape[1], small.shape[0])
        )
        self.bytes += buf.size

    def finish(self, reason):
        if not self.row:
            return
        r, frames = self.row, self.frames
        self.row, self.frames, self.bytes = None, [], 0
        self.last_input_s = None
        if len(frames) < 2 or reason == "space":
            return self.save(r, "missed", reason)
        self.save(r, "encoding", reason)
        self.future = self.pool.submit(self.export, r, frames, reason)

    def export(self, r, frames, reason):
        key = r["sample_id"]
        try:
            if (
                not re.fullmatch("[a-f0-9]{32}-(0[0-9]|1[0-9]|2[0-3])", key)
                or key[:-3] != self.db.get("plan")["batch_id"]
            ):
                raise ValueError("id")
            with directory(self.db, r["batch_id"]) as fd:
                used = sum(
                    os.stat(f, dir_fd=fd, follow_symlinks=False).st_size
                    for f in os.listdir(fd)
                )
                if self.quota - used < MiB:
                    return self.save(r, "missed", "quota")
                temp = key + ".tmp.mp4"
                # Pin parent through the worker process even if a directory is renamed.
                path = Path(f"/proc/{os.getpid()}/fd/{fd}") / temp
                end = min(epoch(r["ended_at"]), frames[-1].timestamp_s + 0.5)
                duration = end - frames[0].timestamp_s
                try:
                    encode(path, frames, duration, self.quota - used)
                    os.replace(temp, key + ".mp4", src_dir_fd=fd, dst_dir_fd=fd)
                finally:
                    path.unlink(missing_ok=True)
                r.update(
                    valid_end=iso(end), duration_s=duration, path=f"{DIR}/{key}.mp4"
                )
                self.save(r, "ready" if duration >= 299 else "partial", reason)
        except Exception:
            self.save(r, "missed", "encode")

    def close(self):
        self.finish("stop")
        self.pool.shutdown()
