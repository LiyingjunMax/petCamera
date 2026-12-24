"""Persistent capture evidence. Times in records are UTC, intervals half open."""

import json
import os
import shutil
import time
import uuid
from datetime import datetime, timezone

from petvision.telemetry import get_current_rss_mib

DAY = 86400


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="microseconds")


def epoch(s):
    return datetime.fromisoformat(s).timestamp()


def uid():
    return uuid.uuid4().hex


def merge(intervals):
    result = []
    for a, b in sorted(intervals):
        if b < a:
            raise ValueError("negative gap")
        if result and a <= result[-1][1]:
            result[-1][1] = max(result[-1][1], b)
        else:
            result.append([a, b])
    return result


class Records:
    def __init__(self, store):
        self.store = store
        with store._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS capture(kind TEXT,id TEXT,body TEXT,PRIMARY KEY(kind,id))"
            )

    def save(self, *rows):
        with self.store._connect() as db:
            db.executemany(
                "INSERT OR REPLACE INTO capture VALUES(?,?,?)",
                [(k, i, json.dumps(v, allow_nan=False)) for k, i, v in rows],
            )

    def get(self, kind, key="current"):
        with self.store._connect() as db:
            row = db.execute(
                "SELECT body FROM capture WHERE kind=? AND id=?", (kind, key)
            ).fetchone()
            return json.loads(row[0]) if row else None

    def all(self, kind):
        with self.store._connect() as db:
            return {
                i: json.loads(body)
                for i, body in db.execute(
                    "SELECT id,body FROM capture WHERE kind=?", (kind,)
                )
            }


class Continuity:
    """Single writer. A checkpoint and corresponding coverage are committed together."""

    def __init__(self, records, version, zone, now, period=DAY, stall=2):
        self.db = records
        self.period = period
        self.stall = stall
        old = records.get("live") or {}
        self.s = dict(
            run_id=uid(),
            pid=os.getpid(),
            version=version,
            zone=zone,
            boot=iso(now),
            frames=0,
            processed=0,
            window=None,
            segment=None,
            gap=old.get("gap"),
            last=old.get("last"),
        )
        rows = []
        if old.get("window"):
            rows.append(
                self.report(
                    old, "version" if version != old["version"] else "restart", now
                )
            )
        if old.get("last") and not old.get("gap"):
            self.open_gap("manual" if old.get("manual") else "restart")
        if old.get("window") and not old.get("manual"):
            rows.append(
                (
                    "notice",
                    uid(),
                    dict(
                        component="process",
                        status="restart",
                        last=old.get("last"),
                        at=iso(now),
                    ),
                )
            )
        self.commit(*rows)

    def report(self, s, status, now):
        w = dict(s["window"])
        w.update(
            status=status,
            settled_at=iso(now),
            last_frame=s["last"],
            open_gap=s["gap"],
            ended_at=(
                iso(epoch(w["started_at"]) + self.period)
                if status == "passed"
                else iso(now)
            ),
        )
        return ("settlement", w["id"], w)

    def commit(self, *rows):
        s = self.s
        items = [("live", "current", s), *rows]
        for key in ("segment", "gap"):
            if s[key]:
                items.append((key, s[key]["id"], s[key]))
        self.db.save(*items)

    def open_gap(self, reason):
        s = self.s
        if not s["gap"]:
            s["gap"] = dict(
                id=uid(),
                run_id=s["run_id"],
                zone=s["zone"],
                started_at=s["last"] or s["boot"],
                ended_at=None,
                reason=reason,
            )
            s["segment"] = None

    def interrupt(self, reason, now, mono, stop=False):
        s = self.s
        self.open_gap(reason)
        rows = []
        w = s["window"]
        if w:
            elapsed = mono - s["mono"]
            if stop or elapsed > 10 or elapsed + w["total_gap_s"] > 60:
                w["pending_gap_s"] = elapsed
                rows.append(self.report(s, reason if stop else "failed", now))
                s["window"] = None
        s["manual"] = reason == "manual"
        self.commit(*rows)

    def frame(self, now, mono, decoded):
        s = self.s
        w = s["window"]
        rows = []
        if s["frames"] and mono - s["mono"] >= self.stall:
            self.open_gap("stall")
        if w and abs((now - epoch(w["started_at"])) - (mono - w["origin"])) > 1:
            rows.append(self.report(s, "clock_changed", now))
            w = None
            self.open_gap("clock_changed")
        if s["gap"]:
            g = s["gap"]
            g.update(ended_at=iso(now), recovered_run_id=s["run_id"])
            rows.append(("gap", g["id"], g))
            s["gap"] = None
            if w:
                gap = mono - s["mono"]
                w["reconnections"] += 1
                w["total_gap_s"] += gap
                w["max_gap_s"] = max(gap, w["max_gap_s"])
                if w["max_gap_s"] > 10 or w["total_gap_s"] > 60:
                    rows.append(self.report(s, "failed", now))
                    w = None
        if not s["segment"]:
            s["segment"] = dict(
                id=uid(), started_at=iso(now), run_id=s["run_id"], zone=s["zone"]
            )
        s["segment"]["ended_at"] = iso(now)
        s.update(
            last=iso(now),
            mono=mono,
            frames=s["frames"] + 1,
            decoded=decoded,
            processed=s["frames"] + 1,
        )
        if not w:
            w = dict(
                id=uid(),
                started_at=s["last"],
                origin=mono,
                run_id=s["run_id"],
                version=s["version"],
                pid=s["pid"],
                zone=s["zone"],
                max_gap_s=0,
                total_gap_s=0,
                reconnections=0,
                frames=0,
                cpu_start=time.process_time(),
                free_start=shutil.disk_usage(self.db.store.project_root).free,
                samples=0,
                rss_sum=0,
                rss_peak=0,
                cpu_peak=0,
            )
        s["window"] = w
        w["frames"] += 1
        elapsed = mono - w["origin"]
        if not w["samples"] or mono - w["sample_time"] >= 30 or elapsed >= self.period:
            rss = get_current_rss_mib()
            cpu = time.process_time()
            if w["samples"]:
                w["cpu_peak"] = max(
                    w["cpu_peak"], (cpu - w["cpu"]) / (mono - w["sample_time"])
                )
            w.update(
                sample_time=mono,
                cpu=cpu,
                cpu_mean=(cpu - w["cpu_start"]) / max(0.001, elapsed),
                rss_peak=max(w["rss_peak"], rss),
                rss_sum=w["rss_sum"] + rss,
                samples=w["samples"] + 1,
                disk_delta=w["free_start"]
                - shutil.disk_usage(self.db.store.project_root).free,
            )
            w["rss_mean"] = w["rss_sum"] / w["samples"]
        if elapsed >= self.period:
            rows.append(self.report(s, "passed", now))
            s["window"] = None
        self.commit(*rows)


def health(db, now, disabled=False, notify=lambda item: None, probes=None, stall=2):
    """Independent process. Persist transitions before optional local callback."""
    s = db.get("live") or {}
    prior = db.get("health") or {}
    age = now - epoch(s["last"]) if s.get("last") else None
    state = (
        "disabled"
        if disabled
        else (
            "unknown"
            if not s
            else "down" if s.get("gap") or age is None or age >= stall else "ok"
        )
    )
    states = {"capture": state}
    if state == "down" and s.get("window") and age is not None:
        w = s["window"]
        states["coverage"] = "down" if age > 10 or age + w["total_gap_s"] > 60 else "ok"
    elif "coverage" in prior:
        states["coverage"] = "disabled" if disabled else state
    if probes:
        for name, probe in probes.items():
            if disabled and name == "consumers":
                states[name] = "disabled"
                continue
            try:
                states[name] = "ok" if probe() else "down"
            except Exception:
                states[name] = "unknown"
    for name, status in states.items():
        before = prior.get(name, {})
        if before.get("status") == status:
            continue
        prior[name] = dict(status=status, since=iso(now))
        rows = [("health", "current", prior)]
        send = status in ("unknown", "down") or (
            status == "ok" and before.get("status") in ("down", "unknown")
        )
        if send:
            item = dict(
                component=name,
                status=status,
                at=iso(now),
                last=s.get("last"),
                duration=now - epoch(before.get("since", iso(now))),
            )
            rows.append(("notice", uid(), item))
        db.save(*rows)
        if send:
            notify(item)
    return states


def reports(db):
    # Immutable settlements are the source for retries; never infer success from uptime.
    existing = db.all("report")
    for key, w in db.all("settlement").items():
        if key in existing:
            if existing[key] != w:
                raise ValueError("report conflict")
        else:
            db.save(("report", key, w))
