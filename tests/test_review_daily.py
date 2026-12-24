"""只使用 pytest 临时目录、模拟时钟、回环端口及合成输入。"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import json
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from petvision.events import VisitEvent
from petvision.review import Review, Conflict, SH
from petvision.review_web import create_review_server
from petvision.storage import EventStore

DAY = "2026-12-21"
BASE = datetime.fromisoformat(DAY).replace(tzinfo=SH)


def interval(start, end):
    return dict(started_at=(BASE + timedelta(seconds=start)).isoformat(),
                ended_at=(BASE + timedelta(seconds=end)).isoformat())


def event(i, start=None, duration=6, **kwargs):
    a = i * 15 if start is None else start
    return VisitEvent(str(i), "file", "bowl", "cat", **interval(a, a + duration),
                      duration_s=duration, max_count=1, **kwargs)


def setup_review(root):
    store = EventStore(root)
    clips = root / "data/clips"
    clips.mkdir()
    sample = dict(sample_id="s", batch_id="b", run_id="r", **interval(0, 300),
                  valid=[interval(0, 300)], expires_at=(BASE + timedelta(days=3)).isoformat(),
                  path="private/samples/s.mp4")
    feed = dict(events={}, samples=[sample], coverage=[dict(**interval(0, 86400), status="valid")])
    return Review(store, clips, lambda: feed, lambda: BASE + timedelta(days=1))


@pytest.fixture
def board(tmp_path):
    return setup_review(tmp_path)


def test_continuous(board):
    for i in range(12):
        board.store.save_event(event(i, review_label="进食" if i < 7 else "路过" if i < 9 else ""))
    for i in (9, 10, 11):
        board.feed()["events"][str(i)] = dict(behavior="passing" if i == 11 else "eating", version="v1")

    def check(*expected):
        data = board.report(DAY)
        row = data["summary"]["cat"]
        assert row["count"] == len(data["events"]) == 12
        keys = ["confirmed", "suspected", "pending", "unclear"]
        assert tuple(row[k] for k in keys) == expected
        for k in keys:
            assert sum(k in r["metrics"] for r in data["events"]) == row[k]

    check(7, 2, 3, 0)
    for _ in range(2):
        board.review("9", dict(review_label="进食", revision=0))
    assert len(board.history("event", "9")) == 1
    check(8, 1, 2, 0)
    board.review("10", dict(review_label="看不清"))
    check(8, 0, 1, 1)
    board.review("11", dict(review_label="进食"))
    check(9, 0, 0, 1)
    board.review("9", dict(review_label="路过"))
    check(8, 0, 0, 1)
    board.store.save_event(event(9))
    assert board.report(DAY)["summary"]["cat"]["confirmed"] == 8
    assert board.feed()["events"]["9"] == dict(behavior="eating", version="v1")


def test_race_and_late_prediction(board):
    board.store.save_event(event(0))
    assert board.report(DAY)["events"][0]["prediction"] == "未判定"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda _: board.review("0", dict(human_species="dog", revision=0)), range(16)))
    assert len(board.history("event", "0")) == 1
    assert board.report(DAY)["summary"]["dog"]["pending"] == 1
    with pytest.raises(Conflict):
        board.review("0", dict(review_label="路过", revision=0))
    board.review("0", dict(review_label="进食"))
    board.feed()["events"]["0"] = dict(behavior="passing", version="late")
    assert board.report(DAY)["summary"]["dog"]["confirmed"] == 1


def observation(start=150, species="dog", behavior="", duration=6):
    return dict(zone="bowl", species=species, behavior=behavior, **interval(start, start + duration))


def totals(board):
    summary = board.report(DAY)["summary"]
    return tuple(sum(r[k] for r in summary.values()) for k in ("count", "system", "manual", "confirmed"))


@pytest.mark.parametrize("case", ["merge", "late", "rerun"])
def test_correction(board, case):
    for i in range(8):
        board.store.save_event(event(i))
    assert "comparison" not in board.samples()["samples"][0]
    rev = board.annotate("s", dict(result="visits", visits=[observation()], revision=0))
    assert totals(board) == (8, 8, 0, 0)
    for _ in range(2):
        board.annotate("s", dict(decision="add", index=0, **rev))
    assert totals(board) == (9, 8, 1, 0)
    assert len(board.evaluation()["events"]) == 8
    board.clock = lambda: BASE + timedelta(days=3)
    assert board.samples()["samples"][0]["expired"]
    assert totals(board) == (9, 8, 1, 0)
    if case == "merge":
        board.store.save_event(event(7, start=150))
        assert board.evaluation()["observations"][0]["resolution"] == "pending"
        board.annotate("s", dict(index=0, decision="merge", event_id="7",
                                 revision=board.history("sample", "s")[-1]["revision"]))
        assert totals(board) == (8, 8, 0, 0)
        assert board.report(DAY)["summary"]["dog"]["system"] == 1
        assert next(e for e in board.evaluation()["events"] if e["event_id"] == "7")["species"] == "cat"
    else:
        ev = event(8, start=150)
        ev.species = "dog"
        board.store.save_event(ev)
        board.feed()["events"]["8"] = dict(rerun=case == "rerun")
        assert totals(board) == ((9, 9, 0, 0) if case == "late" else (9, 8, 1, 0))
    assert board.history("sample", "s")[1]["visits"][0]["decision"] == "add"


def test_five_observations(board):
    board.feed()["coverage"].append(dict(status="gap", **interval(90, 98)))
    for i in range(3):
        board.store.save_event(event(i, duration=40 if not i else 6, start=i * 45))
        board.feed()["events"][str(i)] = dict(behavior="passing" if i else "eating")
    # Move the third observation clear of the gap.
    board.store.save_event(event(2, start=75))
    board.feed()["samples"][0]["valid"] = [interval(0, 90), interval(98, 300)]
    first = observation(0, "cat", "进食", 40)
    first["actions"] = [interval(20, 26)]
    visits = [first, observation(45, behavior="路过"), observation(75, "cat", "进食"), observation(110, behavior="停留")]
    with pytest.raises(ValueError):
        board.annotate("s", dict(revision=0, result="visits", visits=visits+[observation(91, "cat", "停留", 3.2)]))
    board.annotate("s", dict(revision=0, result="visits", visits=visits))
    data = board.evaluation()
    assert [o["candidates"] for o in data["observations"]] == [["0"], ["1"], ["2"], []]
    assert board.report(DAY)["coverage"]["seconds"]["gap"] == 8
    assert len(data["events"]) == 3 and len(data["observations"]) == 4


def test_midnight(board):
    assert board.report(DAY)["coverage"]["seconds"]["valid"] == 86400
    assert board.report("2026-12-22")["coverage"]["seconds"]["unknown"] == 86400
    board.feed()["coverage"] += [dict(status="gap", **interval(86396, 86404)),
                                 dict(status="gap", **interval(86397, 86401))]
    board.store.save_event(event(1, start=86398, status="interrupted"))
    board.review("1", dict(review_label="进食"))
    for day, count, seconds in [(DAY, 1, 2), ("2026-12-22", 0, 4)]:
        data = board.report(day)
        assert data["coverage"]["seconds"]["gap"] == 4
        row = data["summary"]["cat"]
        assert row["confirmed"] == row["count"] == count and row["seconds"] == seconds


def test_clip_states(board):
    board.store.save_event(event(0, duration=40, clip_path="data/clips/e.mp4"))
    clip = dict(status="ready", reason="fallback", **interval(0, 10))
    board.feed()["events"]["0"] = dict(clip=clip, evidence=[interval(20, 26)])
    def read():
        return board.report(DAY)["events"][0]["clip"]
    assert read()["status"] == "missing"
    (board.clips/"e.mp4").write_bytes(b"test")
    assert read()["covered"] is False and read()["reason"] == "fallback"
    clip.update(interval(18, 28))
    assert read()["covered"] and read()["duration_s"] == 10
    for state in ("pending", "interrupted", "expired"):
        clip["status"] = state
        assert read()["status"] == state


def test_http(board, tmp_path):
    sample = board.feed()["samples"][0]
    media = tmp_path / sample["path"]
    media.parent.mkdir(parents=True)
    subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=s=160x90:d=1", "-an", "-c:v", "libx264", str(media)], check=True)
    board.store.save_event(event(0))
    server = create_review_server(board.store, board.clips, port=0, review_feed=board.feed,
                                  review_clock=lambda: board.clock(), sample_root="private/samples")
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    def request(path, payload=None, headers=None):
        req = Request("http://%s:%s" % server.server_address + path,
                      data=json.dumps(payload).encode() if payload else None,
                      headers=headers or {"Content-Type":"application/json"})
        with urlopen(req, timeout=4) as response:
            return response.read()
    try:
        assert "抽样复核" in request("/").decode()
        assert not server.list_calibration_sources()
        assert b"comparison" not in request("/api/samples")
        assert request("/sample-video/s", headers={"Range":"bytes=-9"}) == media.read_bytes()[-9:]
        assert request("/sample-video/s") == media.read_bytes()
        assert json.loads(request("/api/day?day="+DAY))["summary"]["cat"]["count"] == 1
        request("/api/events/0/review", dict(human_species="dog", revision=0))
        request("/api/samples/s/annotation", dict(revision=0, result="empty"))
        assert b"comparison" in request("/api/samples")
        for bad in ("private/samples/../x.mp4", "private/x.mp4", "private/samples/link.mp4"):
            (media.parent.parent / "x.mp4").write_bytes(b"forbidden")
            sample["path"] = bad
            if bad.endswith("link.mp4"):
                (tmp_path / bad).symlink_to(media)
            with pytest.raises(HTTPError) as exc:
                request("/sample-video/s")
            assert exc.value.code == 404
        sample["path"] = media.relative_to(tmp_path).as_posix()
        board.clock = lambda: BASE + timedelta(days=3)
        with pytest.raises(HTTPError) as exc:
            request("/sample-video/s", headers={"Range":"bytes=0-3"})
        assert exc.value.code == 410
        assert json.loads(request("/api/samples"))["samples"][0]["annotation"]["result"] == "empty"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def test_batch_expiry_and_duplicate(board):
    sample = board.feed()["samples"][0]
    board.feed()["samples"] = [dict(sample, sample_id=f"s{i}") for i in range(24)]
    for i in range(18):
        key = f"s{i}"
        if i < 2:
            rev = board.annotate(key, dict(revision=0, result="visits", visits=[observation()]))
            board.annotate(key, dict(**rev, index=0, decision="add"))
        else:
            board.annotate(key, dict(revision=0, result="unclear" if i == 2 else "empty"))
    assert totals(board) == (1, 0, 1, 0)
    assert board.samples()["unreviewed"] == 6
    board.clock = lambda: BASE + timedelta(days=3)
    rows = board.samples()["samples"]
    assert sum(s["expired"] and not s["reviewed"] for s in rows) == 6
    assert len(board.evaluation()["annotations"]) == 18
    with pytest.raises(Conflict):
        board.annotate("s23", dict(revision=0, result="empty"))
    assert totals(board) == (1, 0, 1, 0)


def test_adapter(board):
    board.store.save_event(event(1))
    feed = board.feed()
    feed["events"]["1"] = dict(run_id="r", behavior="eating", calibrated=False, version="v1",
                               origin="original", species="dog", review_label="进食")
    feed["coverage"] = [dict(run_id="r", status="valid", **interval(0, 300)),
                        dict(run_id="r", status="gap", **interval(178, 186))]
    board.annotate("s", dict(result="visits", revision=0, visits=[observation(15)]))
    board.review("1", dict(human_species="dog", review_label="进食"))
    data = board.evaluation_input(run_id="r", zone="bowl", version="v1", split="holdout")
    assert data["events"][0]["species"] == "cat" and data["events"][0]["behavior"] == "unknown"
    assert "review_label" not in data["events"][0]
    assert len(data["windows"]) == 2 and len(data["gaps"]) == 1
    assert data["observations"][0]["species"] == "dog"
    assert data["observations"][0]["complete"]
    assert data["observations"][0]["observation_id"] == "s:0"


def test_shared_examples(board, tmp_path):
    examples = pytest.importorskip("petvision.behavior_examples")
    evaluator = pytest.importorskip("petvision.behavior_eval")

    def install(rows):
        for row in rows:
            board.store.save_event(VisitEvent(**{k: row[k] for k in VisitEvent.__dataclass_fields__ if k in row}))
            board.feed()["events"][row["event_id"]] = row

    rows, edits = examples.twelve()
    install(rows)
    for change, expected in zip([None] + edits, [(7, 2, 3, 0), (8, 1, 2, 0), (8, 1, 2, 0),
                                                (8, 0, 1, 1), (9, 0, 0, 1), (8, 0, 0, 1)], strict=True):
        if change:
            board.review(change[0], dict(review_label=change[1]))
        counts = board.report("2026-01-01")["summary"]["cat"]
        assert counts["count"] == 12
        assert tuple(counts[k] for k in ("confirmed", "suspected", "pending", "unclear")) == expected

    board = setup_review(tmp_path / "joint")
    sample = examples.five()
    install(sample["events"])
    board.feed()["coverage"] = [dict(r, status="valid") for r in sample["windows"]] + [
        dict(r, status="gap") for r in sample["gaps"]]
    board.feed()["samples"][0].update(run_id="demo", valid=sample["windows"], **examples.span(0, 300))
    labels = {"eating": "进食", "passing": "路过", "staying": "停留"}
    observations = [dict(o, behavior=labels[o["behavior"]]) for o in sample["observations"][:4]]
    rev = board.annotate("s", dict(result="visits", revision=0, visits=observations))
    board.annotate("s", dict(**rev, index=3, decision="add"))
    data = board.evaluation_input(run_id="demo", zone="bowl", version=sample["version"], split="holdout")
    assert len(data["events"]) == 3
    assert board.report("2026-01-01")["summary"]["dog"]["manual"] == 1
    metrics = evaluator.evaluate(**data)["metrics"]
    assert metrics["detected"]["ratio"] == 3/4
    assert metrics["species"]["ratio"] == metrics["behavior"]["ratio"] == 2/3
    assert metrics["action_covered"]["ratio"] == 1/2
    assert evaluator.evaluate(**sample)["metrics"]["statuses"]["gap"] == 1
    run = dict(events=data.pop("events"), version=data.pop("version"))
    result = evaluator.compare(variants={"original":run, "same":run}, **data)
    assert result["same"]["paired"]["detected"]["denominator"] == 4


def test_retry_form_does_not_undo_confirmation(board):
    form = dict(result="visits", revision=0, visits=[observation()])
    rev = board.annotate("s", form)
    final = board.annotate("s", dict(**rev, index=0, decision="add"))
    assert board.annotate("s", form) == final
    assert totals(board) == (1, 0, 1, 0)
    assert len(board.history("sample", "s")) == 2


def test_observation_revision_cutoff(board):
    rev = board.annotate("s", dict(result="visits", revision=0, visits=[observation()]))
    board.annotate("s", dict(result="empty", **rev))
    args = dict(run_id="r", zone="bowl", version="v1", split="holdout")
    assert not board.evaluation_input(**args)["observations"]
    assert len(board.evaluation_input(**args, through_revision=rev["revision"])["observations"]) == 1
