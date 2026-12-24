"""Deterministic, fictional records for offline integration. No file or clock access."""

from datetime import datetime, timedelta

BASE = datetime.fromisoformat("2026-01-01T08:00:00+08:00")
VERSION = "example-v1"


def at(seconds):
    return (BASE + timedelta(seconds=seconds)).isoformat()


def span(start, end):
    return {"started_at": at(start), "ended_at": at(end)}


def scope(start, end):
    return dict(run_id="demo", zone="bowl", **span(start, end))


def event(i, start, end, behavior):
    return dict(
        **scope(start, end),
        event_id=f"demo-{i}",
        species="cat",
        duration_s=end - start,
        status="completed",
        source_kind="replay",
        max_count=1,
        behavior=behavior,
        version=VERSION,
        origin="original",
        evidence=[span(start + 1, start + 3)] if behavior == "eating" else [],
        visibility=0.85,
    )


def twelve():
    events = [
        event(i, i * 60, i * 60 + 12, "passing" if i in (8, 9, 12) else "eating")
        for i in range(1, 13)
    ]
    for i, row in enumerate(events):
        row["review_label"] = "进食" if i < 7 else "路过" if i < 9 else ""
    changes = [
        ("demo-10", "进食"),
        ("demo-10", "进食"),
        ("demo-11", "看不清"),
        ("demo-12", "进食"),
        ("demo-10", "路过"),
    ]
    return events, changes


def five():
    observations = [
        dict(
            **scope(start, end),
            observation_id=f"obs-{i}",
            species=species,
            behavior=behavior,
            actions=actions,
            lighting=light,
            complete=True,
        )
        for i, (start, end, species, behavior, actions, light) in enumerate(
            [
                (10, 50, "cat", "eating", [span(30, 36)], "day"),
                (70, 74, "dog", "passing", [], "day"),
                (100, 112, "cat", "eating", [span(104, 107)], "day"),
                (140, 146, "dog", "staying", [], "day"),
                (180, 183.2, "cat", "staying", [], "day"),
            ],
            1,
        )
    ]
    events = [
        event(1, 10, 50, "eating"),
        event(2, 70, 74, "passing"),
        event(3, 100, 112, "passing"),
    ]
    events[0]["evidence"] = [span(30, 36)]
    for row, start in zip(events, [8, 68, 99]):
        row["clip"] = dict(**span(start, start + 10), status="ready", visible=True)
    return {
        "observations": observations,
        "events": events,
        "windows": [scope(0, 178), scope(186, 300)],
        "gaps": [scope(178, 186)],
        "version": VERSION,
        "split": "holdout",
    }
