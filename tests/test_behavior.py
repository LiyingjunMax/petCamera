"""Synthetic frames and independent labels only. No network, files or system clock."""

import json

import numpy as np
import pytest

from petvision.behavior import BehaviorAnalyzer
from petvision.behavior_eval import compare, evaluate
from petvision.behavior_examples import at, event, five, scope, span, twelve
from petvision.config import EventsConfig
from petvision.detector import Detection
from petvision.species_replay import replay


def det(species="cat", x=0.15, score=0.9, raw="", width=0.6):
    return Detection(species, score, (0, 0, 0, 0), (x, 0.1, x + width, 0.9), raw)


def frame(on=False):
    f = np.full((200, 200, 3), 80, np.uint8)
    f[:, ::4] = 180
    if on:
        f[97:103, 97:103] = 250
    return f


def finish(a):
    return json.loads(json.dumps(a.summary("e", "bowl", "demo", at(0))))


@pytest.mark.parametrize("length,start,end", [(61, 4, 8), (40, 20, 26), (40, 0, 2)])
def test_action(length, start, end):
    cat = BehaviorAnalyzer("cat", (0.5, 0.5))
    dog = BehaviorAnalyzer("dog", (0.5, 0.5))
    for i in range(length * 2 + 1):
        t = i / 2
        f = frame(start < t < end and i % 2)
        s = cat.observe(t, f, det())
        dog.observe(t, f, det("dog", x=0.05, width=0.3))
        if t == start + 1.5:
            assert s["action"] == (start, t)
    assert finish(cat)["evidence"] == [span(start, end)]
    assert finish(cat)["behavior"] == "eating"
    assert finish(dog)["behavior"] == "staying"


def test_long_bounded():
    a = BehaviorAnalyzer("cat", (0.5, 0.5))
    frames = [frame(), frame(True)]
    for i in range(5000):
        a.observe(i / 2, frames[int(i % 10 in (1, 3))], det())
    assert finish(a)["evidence_truncated"]
    assert len(finish(a)["evidence"]) <= 33
    assert finish(a)["evidence"][0] == span(0, 2)


def test_motion_uncertainty():
    for mode in (
        "stationary",
        "occluded",
        "dark",
        "no_bowl",
        "passing",
        "gap",
        "flash",
    ):
        a = BehaviorAnalyzer("cat", None if mode == "no_bowl" else (0.5, 0.5))
        for i in range(9):
            f = frame(i % 2 and mode != "stationary")
            if mode == "dark":
                f[:] = 0
            if mode == "flash" and i % 2:
                f[:] = 255 - f
            a.observe(
                i * 2 if mode == "gap" else i / 2,
                f,
                det(x=0.05 + i * 0.04 if mode == "passing" else 0.15),
                occluded=mode == "occluded",
            )
        assert finish(a)["behavior"] == ("passing" if mode == "passing" else "unknown")
    with pytest.raises(ValueError):
        a.observe(0, None, None)


def test_twelve():
    events, changes = twelve()
    rows = {r["event_id"]: r for r in events}
    assert len(rows) == 12
    for idx, (k, label) in enumerate([("demo-1", "进食"), *changes]):
        rows[k]["review_label"] = label
        assert (
            sum(e["review_label"] == "进食" for e in events),
            sum(not e["review_label"] and e["behavior"] == "eating" for e in events),
            sum(not e["review_label"] for e in events),
            sum(e["review_label"] == "看不清" for e in events),
        ) == [
            (7, 2, 3, 0),
            (8, 1, 2, 0),
            (8, 1, 2, 0),
            (8, 0, 1, 1),
            (9, 0, 0, 1),
            (8, 0, 0, 1),
        ][idx]


def test_five():
    sample = five()
    report = evaluate(**sample)
    m = report["metrics"]
    assert m["detected"] == {
        "yes": 3,
        "no": 1,
        "denominator": 4,
        "unknown": 1,
        "ratio": 0.75,
    }
    assert m["species"]["ratio"] == m["behavior"]["ratio"] == 2 / 3
    assert m["action_covered"]["ratio"] == 0.5
    assert m["visible"]["yes"] == 3
    assert report["rows"][0]["action_covered"] is False
    assert report["groups"]["dog"]["detected"]["no"] == 1
    assert report["groups"]["night"]["detected"]["ratio"] is None
    sample["observations"].pop()
    assert evaluate(**sample)["metrics"]["statuses"] == {"matched": 3, "miss": 1}
    sample["observations"] = []
    assert evaluate(**sample)["metrics"]["detected"]["ratio"] is None


def test_revisions_and_clips():
    s = five()
    s["events"][0]["clip"] = {"status": "missing"}
    s["events"][1]["behavior"] = "unknown"
    s["observations"][2]["behavior"] = "看不清"
    s["events"] += [
        dict(event(4, 140, 146, "staying"), origin=o) for o in ("manual", "rerun")
    ]
    s["events"].append(s["events"][0])
    m = evaluate(**s)["metrics"]
    assert m["missing"]["yes"] == 1 and m["action_covered"]["denominator"] == 1
    assert m["behavior"]["unknown"] == 2 and m["detected"]["no"] == 1
    s["events"].append(event(4, 140, 146, "staying"))
    assert evaluate(**s)["metrics"]["detected"]["yes"] == 4
    s["observations"][0]["split"] = "tuning"
    with pytest.raises(ValueError):
        evaluate(**s)


def test_matching():
    s = five()
    s["events"] = [
        event(1, 10, 20, "passing"),
        event(2, 30, 50, "eating"),
        event(3, 70, 112, "passing"),
        event(4, 146, 155, "passing"),
        dict(event(5, 140, 146, "passing"), zone="other"),
    ]
    assert evaluate(**s)["metrics"]["statuses"] == {
        "split": 1,
        "merge": 2,
        "miss": 1,
        "gap": 1,
    }
    s["confirm_seconds"] = 7
    assert evaluate(**s)["metrics"]["statuses"]["below_threshold"] == 2
    s["observations"][1].update(scope(49, 57))
    assert evaluate(**s)["rows"][1]["status"] == "uncertain"
    s["observations"][1]["species"] = "cat"
    assert evaluate(**s)["rows"][1]["status"] == "same_species_group"
    s["windows"] = []
    assert evaluate(**s)["metrics"]["detected"]["ratio"] is None


def test_replay():
    frames = []
    for i in range(61):
        t = i / 2
        hits = []
        if t <= 3 and t not in (1, 1.5):
            hits = [det("dog")]
        if 20 <= t <= 26:
            hits = [det("unknown", 0.3, 0.27, "dog", 0.12)]
        frames.append((t, at(t), hits))
    runs = {
        k: replay(
            frames, EventsConfig(), run_id="demo", zone="bowl", candidate=k == "new"
        )
        for k in ("old", "new")
    }
    obs = [
        dict(
            scope(a, b),
            observation_id=str(a),
            species="dog",
            complete=True,
            small_dog=a == 20,
            occluded=a == 0,
        )
        for a, b in [(0, 3), (20, 26)]
    ]
    results = compare(
        variants=runs, observations=obs, windows=[scope(-1, 40)], split="tuning"
    )
    assert results["old"]["metrics"]["detected"]["yes"] == 1
    assert results["old"]["metrics"]["species"]["unknown"] == 1
    assert results["new"]["metrics"]["species"]["yes"] == 2
    assert results["new"]["groups"]["small_dog"]["species"]["yes"] == 1
    assert results["new"]["groups"]["occluded"]["detected"]["yes"] == 1
    assert results["new"]["resources"]["frames"] == 61


def test_overlap_and_interruption():
    for species in ("cat", "dog"):
        a = BehaviorAnalyzer(species, (0.5, 0.5))
        for i in range(12):
            a.observe_frame(i / 2, frame(i % 2), [det(), det("dog")])
        assert finish(a)["behavior"] == "unknown"
    s = five()
    s["events"][0]["status"] = "interrupted"
    assert evaluate(**s)["rows"][0]["status"] == "uncertain"


def test_compare_clips():
    import copy

    s = five()
    old = s.pop("events")
    new = copy.deepcopy(old)
    new[0]["clip"].update(span(28, 38))
    new[2]["clip"] = {"status": "missing"}
    report = compare(**s, variants={"old": {"events": old}, "new": {"events": new}})
    assert report["old"]["paired"]["action_covered"]["ratio"] == 0
    assert report["new"]["paired"]["action_covered"]["ratio"] == 1
    assert report["new"]["paired"]["action_covered"]["denominator"] == 1
    assert report["new"]["metrics"]["missing"]["yes"] == 1


def test_offline_video(tmp_path):
    import cv2

    path = str(tmp_path / "demo.avi")
    writer = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), 2.0, (200, 200))
    assert writer.isOpened()
    for i in range(81):
        writer.write(frame(40 < i < 52 and i % 2))
    writer.release()
    cap = cv2.VideoCapture(path)
    a = BehaviorAnalyzer("cat", (0.5, 0.5))
    for i in range(81):
        ok, f = cap.read()
        assert ok
        a.observe_frame(i / 2, f, [det()])
    cap.release()
    assert finish(a)["evidence"] == [span(20, 26)]
