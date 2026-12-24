"""Translate hits in the full analysis frame to online selection evidence."""

from math import isfinite

from petvision.behavior import BehaviorAnalyzer, VERSION
from petvision.zone import point_in_polygon


def calibrated_center(zone):
    point = zone.bowl_center
    if not isinstance(point, (tuple, list)) or len(point) != 2:
        return None
    if not all(type(x) in (int, float) and 0 < x < 1 and isfinite(x) for x in point):
        return None
    return tuple(point) if point_in_polygon(point, zone.polygon) else None


def crop_center(point, shape, rect):
    """Map an original normalized point into an integer half-open pixel crop."""
    if point is None:
        return None
    h, w = shape[:2]
    l, top, r, b = rect
    x, y = point[0] * w, point[1] * h
    if l <= x < r and top <= y < b:
        return ((x - l) / (r - l), (y - top) / (b - top))
    return None


class Observations:
    def __init__(self, zone, run_id):
        self.bowl = calibrated_center(zone)
        self.run_id = run_id
        self.tracks = {}

    def prune(self, active):
        for key in set(self.tracks) - active:
            del self.tracks[key]

    def __call__(self, tr, pkt, dets):
        key = tr.event_id
        t = pkt.timestamp_s
        if key not in self.tracks or self.tracks[key][0] != tr.first_seen_s:
            self.tracks[key] = (
                tr.first_seen_s,
                BehaviorAnalyzer(tr.species, self.bowl),
                t,
            )
        start, analyzer, previous = self.tracks[key]
        if analyzer is None:
            return []
        try:
            point = analyzer.observe_frame(t, pkt.frame, dets)
        except Exception:
            self.tracks[key] = (start, None, t)
            raise
        self.tracks[key] = (start, analyzer, t)
        spans = []
        if t - previous <= 1:
            spans.append((previous, t, point["visibility"], False))
        if point["action"]:
            # The analyzer extends one span on each hit. Do not add visibility twice.
            spans.append((*point["action"], point["visibility"], True))
        return spans

    def summary(self, ev):
        _, analyzer, _ = self.tracks.get(ev.event_id, (None, None, None))
        if analyzer is None:
            return dict(
                event_id=ev.event_id,
                zone=ev.zone,
                run_id=self.run_id,
                species=ev.species,
                started_at=ev.started_at,
                ended_at=ev.ended_at,
                version=VERSION,
                origin="original",
                behavior="unknown",
                evidence=[],
                visibility=None,
                reason="analysis_failed",
            )
        result = analyzer.summary(ev.event_id, ev.zone, self.run_id, ev.started_at)
        result["calibrated"] = self.bowl is not None
        return result
