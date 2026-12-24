"""Offline evaluation of independent, blinded observation snapshots. No database access."""

import itertools
import json
import sys
from collections import Counter
from datetime import datetime

LABELS = {"进食": "eating", "路过": "passing", "停留": "staying"}


def _time(value):
    t = datetime.fromisoformat(value)
    if t.utcoffset() is None:
        raise ValueError("timezone required")
    return t


def _span(row):
    a, b = _time(row["started_at"]), _time(row["ended_at"])
    if a >= b:
        raise ValueError("positive interval required")
    return a, b


def _same(a, b):
    return (a["zone"], a["run_id"]) == (b["zone"], b["run_id"])


def _overlap(a, b):
    x, y = _span(a)
    u, v = _span(b)
    return max(x, u) < min(y, v)


def _inside(a, b):
    x, y = _span(a)
    u, v = _span(b)
    return u <= x and y <= v


def _duration(row):
    a, b = _span(row)
    return (b - a).total_seconds()


def _unique(rows, key):
    result = {}
    for row in rows:
        _span(row)
        if result.setdefault(row[key], row) != row:
            raise ValueError("resolve revisions before evaluation")
    return list(result.values())


def _score(o, e):
    scores = {}
    for field, allowed in (
        ("species", ("cat", "dog")),
        ("behavior", ("passing", "staying", "eating")),
    ):
        actual = LABELS.get(o.get(field), o.get(field))
        predicted = LABELS.get(e.get(field), e.get(field))
        scores[field] = (
            actual == predicted if actual in allowed and predicted in allowed else None
        )
        scores["predicted_" + field] = predicted
    clip = e.get("clip") or {}
    ready = clip.get("status") == "ready"
    scores["missing"] = (
        False if ready else True if clip.get("status") == "missing" else None
    )
    scores["visible"] = clip.get("visible") if ready else None
    actions = o.get("actions", [])
    scores["action_covered"] = None
    if ready and actions and all(_inside(action, o) for action in actions):
        scores["action_covered"] = any(_inside(action, clip) for action in actions)
    return scores


def _metrics(rows):
    result = {
        "samples": len(rows),
        "statuses": dict(Counter(r["status"] for r in rows)),
    }
    for key in (
        "detected",
        "species",
        "behavior",
        "action_covered",
        "visible",
        "missing",
    ):
        pool = (
            rows if key == "detected" else [r for r in rows if r["status"] == "matched"]
        )
        yes = sum(r.get(key) is True for r in pool)
        n = sum(isinstance(r.get(key), bool) for r in pool)
        result[key] = {
            "yes": yes,
            "no": n - yes,
            "denominator": n,
            "unknown": len(pool) - n,
            "ratio": yes / n if n else None,
        }
    return result


def evaluate(
    *,
    observations,
    events,
    windows,
    version,
    split,
    gaps=(),
    origin="original",
    confirm_seconds=3.0,
    leave_seconds=10.0,
    resources=None,
):
    """windows = fully reviewed intersection of valid sample and detector coverage."""
    if split not in ("tuning", "holdout") or origin not in ("original", "rerun"):
        raise ValueError("invalid split or origin")
    if not version or confirm_seconds <= 0 or leave_seconds <= 0:
        raise ValueError("need a version and positive event thresholds")
    if any(o.get("split", split) != split for o in observations):
        raise ValueError("mixed cohorts")
    obs = _unique(observations, "observation_id")
    preds = _unique(
        [
            e
            for e in events
            if e.get("origin") == origin and e.get("version") == version
        ],
        "event_id",
    )
    for w in [*windows, *gaps]:
        _span(w)

    def blocked(o):
        return any(_same(o, g) and _overlap(o, g) for g in gaps)

    def valid(o):
        return any(_same(o, w) and _inside(o, w) for w in windows) and not blocked(o)

    # Use all possible neighbours, including boundary observations, to avoid
    # claiming a clean match where a prediction could cover two animals.
    edges = [
        [j for j, e in enumerate(preds) if _same(o, e) and _overlap(o, e)] for o in obs
    ]
    degree = Counter(j for neighbours in edges for j in neighbours)
    rows = []
    groups = {
        k: []
        for k in (
            "cat",
            "dog",
            "day",
            "night",
            "infrared_switch",
            "short",
            "small_dog",
            "occluded",
        )
    }
    for i, o in enumerate(obs):
        js = edges[i]
        row = {
            "observation_id": o["observation_id"],
            "event_ids": [preds[j]["event_id"] for j in js],
            "actual_species": o.get("species"),
            "actual_behavior": o.get("behavior"),
        }
        a, b = _span(o)
        neighbours = [
            other
            for other in obs
            if other is not o
            and _same(other, o)
            and o.get("species") in ("cat", "dog")
            and other.get("species") == o.get("species")
            and max(
                (_span(other)[0] - b).total_seconds(),
                (a - _span(other)[1]).total_seconds(),
            )
            < leave_seconds
        ]
        if blocked(o):
            status = "gap"
        elif (
            not valid(o)
            or o.get("complete") is not True
            or any(
                preds[j].get("status") == "interrupted" or blocked(preds[j]) for j in js
            )
        ):
            status = "uncertain"
        elif neighbours:
            status = "same_species_group"
        elif _duration(o) < confirm_seconds:
            status = "below_threshold"
        elif len(js) > 1:
            ordered = sorted(_span(preds[j]) for j in js)
            disjoint = all(
                left[1] <= right[0] for left, right in itertools.pairwise(ordered)
            )
            status = (
                "split" if disjoint and all(degree[j] == 1 for j in js) else "uncertain"
            )
        elif not js:
            status = "miss"
            row["detected"] = False
        elif degree[js[0]] > 1:
            peers = [p for p, links in zip(obs, edges) if js[0] in links and p is not o]
            status = (
                "uncertain"
                if any(_overlap(p, o) or not valid(p) for p in peers)
                else "merge"
            )
        else:
            status = "matched"
            row.update(_score(o, preds[js[0]]), detected=True)
        row["status"] = status
        rows.append(row)
        for name, group in groups.items():
            if (
                name in (o.get("species"), o.get("lighting"))
                or o.get(name) is True
                or (name == "short" and _duration(o) <= 6)
            ):
                group.append(row)
    return {
        "version": version,
        "origin": origin,
        "split": split,
        "rows": rows,
        "metrics": _metrics(rows),
        "groups": {k: _metrics(v) for k, v in groups.items()},
        "resources": resources,
        "gap_count": len(gaps),
        "unmatched_events": [
            e["event_id"]
            for j, e in enumerate(preds)
            if not degree[j] and valid(e) and e.get("status") != "interrupted"
        ],
    }


def compare(*, variants, **sample):
    """Evaluate multiple complete runs over one immutable observation cohort."""
    results = {name: evaluate(**sample, **run) for name, run in variants.items()}
    # Paired comparisons exclude unknowns in either run for this metric only.
    for key in (
        "detected",
        "species",
        "behavior",
        "action_covered",
        "visible",
        "missing",
    ):
        common = (
            set.intersection(
                *[
                    {
                        row["observation_id"]
                        for row in report["rows"]
                        if isinstance(row.get(key), bool)
                    }
                    for report in results.values()
                ]
            )
            if results
            else set()
        )
        for report in results.values():
            subset = [row for row in report["rows"] if row["observation_id"] in common]
            report.setdefault("paired", {})[key] = _metrics(subset)[key]
    return results


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    print(
        json.dumps(
            (compare if "variants" in payload else evaluate)(**payload),
            ensure_ascii=False,
        )
    )
