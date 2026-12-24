"""Offline-only baseline vs temporal species voting on pre-filtered in-zone detections."""

from collections import deque
from time import process_time_ns

from petvision.events import EventTracker, aggregate_zone_detections

BASELINE = "tracker-v1"
CANDIDATE = "temporal-v1"


def _iou(a, b):
    x, y, r, s = a.norm_bbox
    u, v, p, q = b.norm_bbox
    overlap = max(0, min(r, p) - max(x, u)) * max(0, min(s, q) - max(y, v))
    return overlap / max(1e-9, (r - x) * (s - y) + (p - u) * (q - v) - overlap)


class TemporalVote:
    """Resolve weak cat/dog hits only with spatially consistent neighbours."""

    def __init__(self):
        self.history = deque(maxlen=12)

    def update(self, t, detections):
        labels = []
        for det in detections:
            raw = det.raw_label or det.species
            label = det.species
            if raw in ("cat", "dog") and det.confidence < 0.55:
                votes = {"cat": 0.0, "dog": 0.0}
                votes[raw] += det.confidence
                for ts, frame in self.history:
                    if t - ts > 1.5:
                        continue
                    matches = [d for d in frame if _iou(det, d) >= 0.5]
                    if len(matches) == 1:
                        d = matches[0]
                        name = d.raw_label or d.species
                        if name in votes:
                            votes[name] += d.confidence
                winner = max(votes, key=votes.get)
                if votes[winner] >= 0.75 and votes[winner] >= 0.72 * sum(
                    votes.values()
                ):
                    label = winner
            labels.append(label)
        self.history.append((t, tuple(detections[:16])))
        return labels


def replay(frames, config, *, run_id, zone, candidate=False):
    """One continuous run. frames yields (seconds, aware ISO timestamp, in-zone list)."""
    version = CANDIDATE if candidate else BASELINE
    tracker = EventTracker(
        config, "replay", pre_confirm_gap_s=1.5 if candidate else 1.0
    )
    vote = TemporalVote()
    elapsed = count = 0
    for t, stamp, detections in frames:
        start = process_time_ns()
        labels = (
            vote.update(t, detections) if candidate else [d.species for d in detections]
        )
        tracker.update(t, stamp, aggregate_zone_detections(zone, labels))
        elapsed += process_time_ns() - start
        count += 1
    tracker.finalize_eof()
    events = []
    for i, e in enumerate(tracker.closed_events):
        events.append(
            dict(
                e.to_dict(),
                event_id=f"{run_id}-{zone}-{version}-{i}",
                run_id=run_id,
                version=version,
                origin="rerun",
            )
        )
    return {
        "events": events,
        "version": version,
        "origin": "rerun",
        "resources": {"frames": count, "update_cpu_ns": elapsed},
    }
