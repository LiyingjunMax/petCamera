"""One bounded analyzer per (run, zone, species) track, including tentative hits."""

from collections import deque
from datetime import datetime, timedelta
from math import hypot, isfinite

import cv2
import numpy as np

from petvision.detector import Detection

VERSION = "bowl-motion-v1"


class BehaviorAnalyzer:
    def __init__(self, species: str, bowl: tuple[float, float] | None = None):
        """bowl is a calibrated normalized point. Without it, only track visibility/travel."""
        self.species = species
        self.bowl = bowl
        self._previous = None
        self._last = self._start = None
        self._first_center = self._center = None
        self._path = self._quality = 0.0
        self._count = self._hits = self._motions = self._segments = 0
        self._continuous = True
        self._ever_near = False
        self._recent = deque(maxlen=32)
        self._best = None

    def observe_frame(self, timestamp_s, frame, in_zone):
        """Select one target, suppress evidence if multiple boxes cover the bowl."""
        target = max(
            (d for d in in_zone if d.species == self.species),
            key=lambda d: d.confidence,
            default=None,
        )
        ambiguous = False
        if self.bowl is not None:
            u, v = self.bowl
            ambiguous = (
                sum(
                    x <= u <= r and y <= v <= b
                    for x, y, r, b in (d.norm_bbox for d in in_zone)
                )
                > 1
            )
        return self.observe(timestamp_s, frame, target, occluded=ambiguous)

    def observe(
        self,
        timestamp_s: float,
        frame: np.ndarray | None,
        detection: Detection | None,
        *,
        occluded: bool = False,
    ) -> dict:
        """Return current visibility and active evidence in the caller's clock."""
        t = float(timestamp_s)
        if not isfinite(t) or (self._last is not None and t <= self._last):
            raise ValueError("expected increasing finite timestamps")
        if self._start is None:
            self._start = t
        contiguous = self._last is not None and t - self._last <= 1.0
        if self._last is not None and not contiguous:
            self._continuous = False
        self._count += 1
        visibility = 0.0
        patch = center = None
        near = False
        if (
            not occluded
            and detection is not None
            and detection.species == self.species
            and frame is not None
            and frame.size
            and detection.confidence >= 0.35
        ):
            x, y, r, b = detection.norm_bbox
            h, w = frame.shape[:2]
            if (
                0 <= x < r <= 1
                and 0 <= y < b <= 1
                and min((r - x) * w, (b - y) * h) >= 16
            ):
                crop = frame[int(y * h) : int(b * h), int(x * w) : int(r * w)]
                small = cv2.resize(crop, (32, 32))
                gray = (
                    cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                    if small.ndim == 3
                    else small
                )
                visibility = float(
                    min(1.0, detection.confidence) * min(1.0, gray.std() / 24)
                )
                if visibility >= 0.35:
                    center = ((x + r) / 2, (y + b) / 2)
                    self._hits += 1
                    if self._center is not None:
                        self._path += hypot(
                            center[0] - self._center[0], center[1] - self._center[1]
                        )
                    self._center = center
                    self._first_center = self._first_center or center
                    if self.bowl:
                        u, v = self.bowl
                        # Fixed image coordinates avoid motion from detector box jitter.
                        size = max(8, int(0.05 * min(w, h)))
                        a, c = int(u * w), int(v * h)
                        near = (
                            x * w <= a - size
                            and a + size <= r * w
                            and y * h <= c - size
                            and c + size <= b * h
                        )
                        if near:
                            self._ever_near = True
                            region = cv2.resize(
                                frame[c - size : c + size, a - size : a + size],
                                (32, 32),
                            )
                            patch = (
                                cv2.cvtColor(region, cv2.COLOR_BGR2GRAY)
                                if region.ndim == 3
                                else region
                            )
        self._quality += visibility
        active = None
        motion = False
        if contiguous and patch is not None and self._previous is not None:
            prior, point = self._previous
            delta = cv2.absdiff(prior, patch) > 18
            inner = delta[8:24, 8:24].mean()
            outer = (delta.sum() - inner * 256) / 768
            motion = (
                0.08 <= inner <= 0.85
                and outer < 0.08
                and hypot(center[0] - point[0], center[1] - point[1]) < 0.025
            )
        if motion:
            if not self._motions:
                self._onset = self._last
            self._motions += 1
            if self._motions >= 3 and t - self._onset >= 1.0:
                active = (self._onset, t)
                if self._recent and self._recent[-1][0] == self._onset:
                    self._recent.pop()
                else:
                    self._segments += 1
                self._recent.append(active)
                if (
                    self._best is None
                    or t - self._onset > self._best[1] - self._best[0]
                ):
                    self._best = active
        else:
            self._motions = 0
        self._previous = (patch, center) if near else None
        self._last = t
        return {"timestamp_s": t, "visibility": visibility, "action": active}

    def summary(self, event_id: str, zone: str, run_id: str, started_at: str) -> dict:
        """started_at is the absolute time of the first observe call."""
        start = datetime.fromisoformat(started_at)
        if start.utcoffset() is None or self._start is None:
            raise ValueError("need aware start and at least one observation")

        def stamp(t):
            return (start + timedelta(seconds=t - self._start)).isoformat()

        spans = list(self._recent)
        if self._best and self._best not in spans:
            spans.insert(0, self._best)
        label = "unknown"
        if spans:
            label = "eating"
        elif self._continuous and self._hits >= 4 and self._hits == self._count:
            distance = hypot(
                self._center[0] - self._first_center[0],
                self._center[1] - self._first_center[1],
            )
            if distance >= 0.18 and distance >= 0.8 * self._path:
                label = "passing"
            elif (
                self._path <= 0.08
                and self._last - self._start >= 3
                and self.bowl is not None
                and not self._ever_near
            ):
                label = "staying"
        return {
            "event_id": event_id,
            "zone": zone,
            "run_id": run_id,
            "species": self.species,
            "started_at": started_at,
            "ended_at": stamp(self._last),
            "origin": "original",
            "version": VERSION,
            "behavior": label,
            "visibility": self._quality / self._count,
            "evidence": [
                {"started_at": stamp(a), "ended_at": stamp(b)} for a, b in spans
            ],
            "evidence_truncated": self._segments > len(spans),
        }
