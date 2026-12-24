"""上海自然日统计和独立人工复核记录。输入来自本地可信采集快照。"""
from __future__ import annotations

from contextlib import closing
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo

from petvision.config import VALID_REVIEW_LABELS

SH = ZoneInfo("Asia/Shanghai")
SPECIES = ("cat", "dog", "unknown")
BEHAVIORS = {"eating": "进食", "passing": "路过", "staying": "停留", "unknown": "未判定"}


class Conflict(ValueError):
    pass


def instant(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("时间缺少时区")
    return dt.astimezone(SH)


def span(row):
    a, b = instant(row["started_at"]), instant(row["ended_at"])
    if b <= a:
        raise ValueError("无效时段")
    return a, b


def overlaps(x, y):
    a, b = span(x)
    c, d = span(y)
    return a < d and c < b


def coverage(rows, start, end):
    changes = {start: [], end: []}
    for row in rows:
        a, b = span(row)
        if b <= start or a >= end:
            continue
        changes.setdefault(max(a, start), []).append((row["status"], 1))
        changes.setdefault(min(b, end), []).append((row["status"], -1))
    active = dict(valid=0, gap=0, unknown=0)
    totals = active.copy()
    ranges = []
    prev = start
    for stamp in sorted(changes):
        if stamp > prev:
            state = next((k for k in ("gap", "unknown", "valid") if active[k]), "unknown")
            totals[state] += (stamp - prev).total_seconds()
            if ranges and ranges[-1]["status"] == state:
                ranges[-1]["ended_at"] = stamp.isoformat()
            else:
                ranges.append(dict(started_at=prev.isoformat(), ended_at=stamp.isoformat(), status=state))
        for key, delta in changes[stamp]:
            active[key] += delta
        prev = stamp
    return dict(seconds=totals, ranges=ranges)


def describe_clip(event, root, now):
    raw = event.get("clip") or {}
    clip = {k: raw[k] for k in ("started_at", "ended_at", "reason", "status", "expires_at",
                               "visible", "strategy", "fallback_reason") if k in raw}
    name = Path(event.get("clip_path") or "").name
    state = clip.get("status") or ("ready" if name else "missing")
    if clip.get("expires_at") and now >= instant(clip["expires_at"]):
        state = "expired"
    if state in ("ready", "partial"):
        path = root / name
        if not name or path.is_symlink() or not path.is_file():
            state = "missing"
        else:
            clip["name"] = name
    clip["status"] = state
    clip["covered"] = None
    if clip.get("started_at") and clip.get("ended_at"):
        a, b = span(clip)
        clip["duration_s"] = (b - a).total_seconds()
        if event.get("evidence"):
            clip["covered"] = state in ("ready", "partial") and all(
                a <= x and y <= b for x, y in map(span, event["evidence"])
            )
    return clip


def match_candidates(visit, events):
    return [e["event_id"] for e in events if e["zone"] == visit["zone"]
            and (not e.get("run_id") or not visit.get("run_id") or e["run_id"] == visit["run_id"])
            and overlaps(visit, e)]


def reconcile(events, annotations):
    """按当前原始事件重新计算补记归属，保留人工选择，避免迟到写入后重复计数。"""
    systems = {e["event_id"]: e for e in events if not e.get("rerun")}
    visits = []
    extras = []
    claimed = set()
    for key, record in annotations.items():
        if record.get("result") != "visits":
            continue
        for i, visit in enumerate(record["visits"]):
            row = dict(visit, sample_id=key, index=i)
            visits.append(row)
            ids = match_candidates(row, systems.values())
            row.update(candidates=ids, resolution="pending")
            decision = row.get("decision")
            if decision == "merge" and row["event_id"] in ids:
                target = row["event_id"]
            elif decision == "add" and len(ids) == 1 and systems[ids[0]]["species"] == row["species"]:
                target = ids[0]
            elif decision == "add" and not ids:
                duplicate = next((v for v in extras if v["zone"] == row["zone"]
                                  and overlaps(row, v)), None)
                if duplicate:
                    if duplicate["species"] == row["species"]:
                        row.update(resolution="duplicate", linked_id=duplicate["event_id"])
                    continue
                identity = f"manual:{key}:{i}"
                extras.append(dict(row, event_id=identity, human_species=row["species"],
                                   review_label=row["behavior"], source="manual", status="completed"))
                row.update(resolution="manual", linked_id=identity)
                continue
            else:
                continue
            if target in claimed:
                continue
            claimed.add(target)
            row.update(resolution="merged", linked_id=target)
            event = systems[target]
            event["sample_id"] = key
            event["human_species"] = event.get("human_species") or row["species"]
            event["review_label"] = event.get("review_label") or row["behavior"]
    return list(systems.values()) + extras, visits


def daily(day, events, intervals):
    start = datetime.combine(date.fromisoformat(day), time(), SH)
    end = start + timedelta(days=1)
    summary = {sp: dict(count=0, system=0, manual=0, seconds=0, confirmed=0,
                        suspected=0, pending=0, unclear=0) for sp in SPECIES}
    details = []
    for event in events:
        a, b = span(event)
        if b <= start or a >= end:
            continue
        species = event.get("human_species") or event["species"]
        species = species if species in SPECIES else "unknown"
        label = event.get("review_label")
        metrics = ["seconds"]
        if a >= start:
            metrics += ["count", event["source"]]
            if not label:
                metrics.append("pending")
                if event.get("prediction") == "进食":
                    metrics.append("suspected")
            elif label == "进食":
                metrics.append("confirmed")
            elif label == "看不清":
                metrics.append("unclear")
        seconds = (min(end, b) - max(start, a)).total_seconds()
        for metric in metrics:
            summary[species][metric] += seconds if metric == "seconds" else 1
        details.append(dict(event, effective_species=species, day_seconds=seconds, metrics=metrics))
    return dict(day=day, summary=summary, coverage=coverage(intervals, start, end),
                events=sorted(details, key=lambda r: span(r)[0], reverse=True))


class Review:
    def __init__(self, store, clips, feed=dict, clock=lambda: datetime.now(SH)):
        self.store, self.clips, self.feed, self.clock = store, clips, feed, clock
        with closing(self.connect()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS review_history(
                revision INTEGER PRIMARY KEY, kind TEXT, object_id TEXT, saved_at TEXT, payload TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS review_lookup ON review_history(kind, object_id, revision)")
            db.commit()

    def connect(self):
        return sqlite3.connect(self.store.sqlite_abs_path)

    def history(self, kind, key):
        with closing(self.connect()) as db:
            return [dict(json.loads(data), revision=v, saved_at=t) for v, t, data in db.execute(
                "SELECT revision,saved_at,payload FROM review_history WHERE kind=? AND object_id=? ORDER BY revision",
                (kind, key))]

    def _write(self, kind, key, revision, change):
        with self.store._lock, closing(self.connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute("SELECT revision,payload FROM review_history WHERE kind=? AND object_id=? "
                               "ORDER BY revision DESC LIMIT 1", (kind, key)).fetchone()
            version, old = (prior[0], json.loads(prior[1])) if prior else (0, {})
            data = change(old)
            if data == old and (kind != "event" or "review_label" not in data
                                or self.store.get_event(key).review_label == data["review_label"]):
                return dict(revision=version)
            if revision is not None and revision != version:
                raise Conflict("记录已修改，请刷新后核对")
            if kind == "event" and "review_label" in data:
                db.execute("UPDATE events SET review_label=? WHERE event_id=?", (data["review_label"], key))
            cursor = db.execute("INSERT INTO review_history(kind,object_id,saved_at,payload) VALUES(?,?,?,?)",
                                (kind, key, self.clock().isoformat(), json.dumps(data, ensure_ascii=False)))
            db.commit()
            if kind == "event" and "review_label" in data:
                self.store._sync_jsonl()
            return dict(revision=cursor.lastrowid)

    def review(self, key, body):
        if not ("review_label" in body or "human_species" in body):
            raise ValueError
        if "revision" in body and type(body["revision"]) is not int:
            raise ValueError

        def change(old):
            ev = self.store.get_event(key)
            if not ev:
                raise KeyError(key)
            data = old.copy()
            if ev.review_label:
                data["review_label"] = ev.review_label
            if "human_species" in body:
                if body["human_species"] not in (*SPECIES, "看不清"):
                    raise ValueError
                data["human_species"] = body["human_species"]
            if "review_label" in body:
                if body["review_label"] not in VALID_REVIEW_LABELS:
                    raise ValueError
                data["review_label"] = body["review_label"]
            return data
        return self._write("event", key, body.get("revision"), change)

    def snapshot(self, *, feed=None, through_revision=None):
        if feed is None:
            feed = self.feed()
        with closing(self.connect()) as db:
            records = {(kind, key): dict(json.loads(data), revision=v, saved_at=t)
                       for kind, key, v, t, data in db.execute(
                           "SELECT kind,object_id,revision,saved_at,payload FROM review_history "
                           "WHERE revision IN (SELECT max(revision) FROM review_history "
                           "WHERE (? IS NULL OR revision<=?) GROUP BY kind,object_id)",
                           (through_revision, through_revision))}
        events, legacy = [], []
        for ev in self.store.list_events():
            row = ev.to_dict()
            metadata = feed.get("events", {}).get(ev.event_id, {})
            # The acquisition row owns identity, time, original species and legacy labels.
            for field in ("behavior", "evidence", "visibility", "run_id", "origin", "version",
                          "clip", "calibrated", "rerun", "detected_at", "written_at"):
                if field in metadata:
                    row[field] = metadata[field]
            row.setdefault("origin", "original")
            row["rerun"] = bool(row.get("rerun") or row["origin"] != "original")
            if row.get("calibrated") is False and row.get("behavior") == "eating":
                row.update(behavior="unknown", evidence=[])
            row.update(source="system", revision=0)
            row.update(records.get(("event", ev.event_id), {}))
            if ev.review_label:
                row["review_label"] = ev.review_label
            pred = row.get("behavior")
            row["prediction"] = BEHAVIORS.get(pred, pred or "未判定")
            row["clip"] = describe_clip(row, self.clips, self.clock())
            row.pop("clip_path", None)
            try:
                span(row)
            except ValueError:
                legacy.append(row)
            else:
                events.append(row)
        annotations = {k: r for (kind, k), r in records.items() if kind == "sample"}
        combined, visits = reconcile([e.copy() for e in events], annotations)
        return feed, events, legacy, annotations, combined, visits

    def report(self, day):
        feed, _, legacy, _, combined, _ = self.snapshot()
        return dict(daily(day, combined, feed.get("coverage", [])), legacy=legacy)

    def evaluation(self):
        feed, events, _, annotations, _, visits = self.snapshot()
        return dict(events=[e for e in events if not e.get("rerun")], observations=visits,
                    annotations=annotations, coverage=feed.get("coverage", []),
                    samples=[public_sample(s) for s in feed.get("samples", [])])

    def evaluation_input(self, *, run_id, zone, version, split, through_revision=None):
        """Build one complete original cohort. Caller selects a settled run and calibrated zone."""
        feed, events, _, annotations, _, _ = self.snapshot(through_revision=through_revision)
        predictions = []
        for event in events:
            if event["rerun"] or event["zone"] != zone or event.get("run_id") != run_id:
                continue
            if event.get("version", version) != version:
                raise ValueError("批次内版本不一致")
            raw = {k: event[k] for k in ("event_id", "zone", "run_id", "started_at", "ended_at",
                                         "status", "species", "origin", "visibility", "evidence") if k in event}
            # The historical selection outcome is independent of current file retention.
            raw.update(version=version, behavior=event.get("behavior") or "unknown",
                       clip={k: v for k, v in (feed.get("events", {}).get(event["event_id"], {}).get("clip") or {}).items()
                             if k in ("started_at", "ended_at", "status", "visible")})
            predictions.append(raw)
        scoped = [r for r in feed.get("coverage", []) if r.get("run_id") == run_id
                  and r.get("zone", zone) == zone]
        observations, windows, gaps = [], [], []
        for r in scoped:
            if r["status"] == "gap":
                gaps.append(dict(r, zone=zone))
        for key, record in annotations.items():
            if record["run_id"] != run_id or record["result"] == "unclear":
                continue
            for valid in record["valid"]:
                for part in coverage(scoped, *span(valid))["ranges"]:
                    if part["status"] == "valid":
                        windows.append(dict(part, run_id=run_id, zone=zone))
            for i, row in enumerate(record["visits"]):
                if row["zone"] != zone:
                    continue
                obs = {k: row[k] for k in ("run_id", "zone", "started_at", "ended_at",
                                           "species", "behavior", "complete", "actions")}
                obs.update(observation_id=f"{key}:{i}", split=split)
                observations.append(obs)
        return dict(version=version, split=split, events=predictions, observations=observations,
                    windows=windows, gaps=gaps)

    def samples(self, feed=None):
        feed, events, _, annotations, _, visits = self.snapshot(feed=feed)
        output = []
        batches = {}
        for sample in feed.get("samples", []):
            key = sample["sample_id"]
            row = public_sample(sample)
            expired = self.clock() >= instant(sample["expires_at"])
            row.update(expired=expired, reviewed=key in annotations)
            if key in annotations:
                row.update(annotation=annotations[key], matches=[v for v in visits if v["sample_id"] == key],
                           comparison=[e for e in events if overlaps(sample, e)
                                       and (not e.get("run_id") or e["run_id"] == sample["run_id"])])
            output.append(row)
            batch = batches.setdefault(row["batch_id"], dict(unreviewed=0, expires_at=row["expires_at"]))
            batch["unreviewed"] += int(not row["reviewed"])
        return dict(samples=output, batches=batches, unreviewed=sum(not s["reviewed"] for s in output))

    def annotate(self, key, body):
        feed, events, *_ = self.snapshot()
        sample = {s["sample_id"]: s for s in feed.get("samples", [])}[key]

        def change(old):
            if "decision" in body:
                data = dict(old, visits=[v.copy() for v in old["visits"]])
                index = body["index"]
                if type(index) is not int or not 0 <= index < len(data["visits"]):
                    raise ValueError
                visit = data["visits"][index]
                ids = match_candidates(visit, [e for e in events if not e.get("rerun")])
                visit.pop("event_id", None)
                decision = body["decision"]
                if decision == "merge" and body.get("event_id") in ids:
                    visit["event_id"] = body["event_id"]
                elif decision == "add" and ids and visit.get("decision") != "add":
                    raise Conflict("存在重叠事件，请核对")
                elif decision not in ("add", "pending"):
                    raise ValueError
                visit["decision"] = decision
                return data
            if self.clock() >= instant(sample["expires_at"]) and not old:
                raise Conflict("抽样已过期")
            valid = sample.get("valid", [])
            result = body["result"]
            if result not in ("visits", "empty", "unclear") or not valid:
                raise ValueError
            rows = body.get("visits", [])
            if not isinstance(rows, list) or bool(rows) != (result == "visits"):
                raise ValueError
            clean = []
            for v in rows:
                a, b = span(v)
                if not (span(sample)[0] <= a < b <= span(sample)[1]):
                    raise ValueError
                if not any(x <= a and b <= y for x, y in map(span, valid)):
                    raise ValueError
                if v["species"] not in (*SPECIES, "看不清") or v["behavior"] not in (*VALID_REVIEW_LABELS, ""):
                    raise ValueError
                zone = v["zone"].strip()
                if not zone or len(zone) > 128:
                    raise ValueError
                actions = []
                for action in v.get("actions", []):
                    x, y = span(action)
                    if not a <= x < y <= b:
                        raise ValueError
                    actions.append(dict(started_at=x.isoformat(), ended_at=y.isoformat()))
                complete = v.get("complete", True)
                if type(complete) is not bool:
                    raise ValueError
                clean.append(dict(complete=complete, started_at=a.isoformat(), ended_at=b.isoformat(), zone=zone,
                                  species=v["species"], behavior=v["behavior"], actions=actions,
                                  run_id=sample["run_id"], decision="pending"))
            # Retrying a form must not revoke a later decision for the same observation.
            for i, previous in enumerate(old.get("visits", [])):
                if i < len(clean) and all(previous[k] == value for k, value in clean[i].items()
                                          if k != "decision"):
                    clean[i] = previous
            return dict(result=result, visits=clean, batch_id=sample["batch_id"], run_id=sample["run_id"],
                        valid=valid)
        if type(body.get("revision")) is not int:
            raise ValueError
        return self._write("sample", key, body["revision"], change)


def public_sample(sample):
    return {k: sample[k] for k in ("sample_id", "batch_id", "run_id", "zone", "duration_s", "started_at", "ended_at",
                                    "valid", "expires_at", "status", "reason") if k in sample}
