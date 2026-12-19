"""PV-05 存储层、CLI 列表与打标、Web 复核接口及受管片段安全清理测试。"""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from petvision.cli import main as cli_main
from petvision.config import RetentionConfig
from petvision.events import VisitEvent
from petvision.retention import RetentionManager
from petvision.review_web import create_review_server
from petvision.storage import EventStore


def test_storage_relative_path_and_jsonl_sync(tmp_path: Path) -> None:
    store = EventStore(tmp_path, "data/petvision.db", "data/events.jsonl")

    ev = VisitEvent(
        event_id="ev_001",
        source_kind="file",
        zone="food_bowl",
        species="cat",
        started_at="00:00:03.000",
        ended_at="00:00:11.000",
        duration_s=8.0,
        max_count=2,
        clip_path="data/clips/ev_001.mp4",
        status="completed",
        review_label="",
    )
    store.save_event(ev)

    # 拒绝绝对路径和目录穿越
    bad_ev = VisitEvent(
        event_id="ev_bad",
        source_kind="file",
        zone="food_bowl",
        species="dog",
        started_at="00:00:20.000",
        ended_at="00:00:26.000",
        duration_s=6.0,
        max_count=1,
        clip_path="/tmp/illegal_abs.mp4",
        status="completed",
    )
    with pytest.raises(ValueError):
        store.save_event(bad_ev)

    # 验证 CLI 列表与打标
    rc_list = cli_main(["--project-root", str(tmp_path), "events", "list", "--json"])
    assert rc_list == 0

    rc_rev = cli_main(
        ["--project-root", str(tmp_path), "events", "review", "ev_001", "--label", "进食"]
    )
    assert rc_rev == 0

    loaded = store.get_event("ev_001")
    assert loaded is not None
    assert loaded.review_label == "进食"

    # 验证 JSONL 同步落盘且包含全部最小字段
    lines = [json.loads(line) for line in store.jsonl_abs_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 1
    required_fields = {
        "event_id",
        "source_kind",
        "zone",
        "species",
        "started_at",
        "ended_at",
        "duration_s",
        "max_count",
        "clip_path",
        "status",
        "review_label",
    }
    assert required_fields.issubset(lines[0].keys())
    assert lines[0]["review_label"] == "进食"


def test_retention_cleanup_only_deletes_managed_clips(tmp_path: Path) -> None:
    clips_dir = tmp_path / "data" / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)

    # 模拟一个非 PetVision 生成的外部文件，必须绝对保留
    external_file = clips_dir / "user_personal_video.mp4"
    external_file.write_bytes(b"X" * (2 * 1024 * 1024))

    old_clip = clips_dir / "ev_old.mp4"
    mid_clip = clips_dir / "ev_mid.mp4"
    new_clip = clips_dir / "ev_new.mp4"
    old_clip.write_bytes(b"A" * 600_000)
    mid_clip.write_bytes(b"B" * 600_000)
    new_clip.write_bytes(b"C" * 600_000)

    now = time.time()
    mgr = RetentionManager(
        tmp_path,
        "data/clips",
        RetentionConfig(max_days=7, max_total_mb=1.0),
    )
    mgr.register_clip("data/clips/ev_old.mp4", created_at_epoch=now - 10 * 86400)  # 过期
    mgr.register_clip("data/clips/ev_mid.mp4", created_at_epoch=now - 2 * 86400)  # 超出 1MB 上限将被清理
    mgr.register_clip("data/clips/ev_new.mp4", created_at_epoch=now - 60)  # 最新，保留

    summary = mgr.cleanup(now_epoch=now)
    assert "data/clips/ev_old.mp4" in summary.deleted_expired
    assert "data/clips/ev_mid.mp4" in summary.deleted_over_quota
    assert not old_clip.exists()
    assert not mid_clip.exists()
    assert new_clip.exists()
    # 外部文件绝不被误删
    assert external_file.exists()


def test_review_web_api_and_clip_serving(tmp_path: Path) -> None:
    store = EventStore(tmp_path, "data/petvision.db", "data/events.jsonl")
    clips_dir = tmp_path / "data" / "clips"
    clips_dir.mkdir(parents=True, exist_ok=True)
    clip_file = clips_dir / "ev_web_1.mp4"
    clip_file.write_bytes(b"0123456789abcdef")

    store.save_event(
        VisitEvent(
            event_id="ev_web_1",
            source_kind="file",
            zone="food_bowl",
            species="dog",
            started_at="00:01:00.000",
            ended_at="00:01:08.500",
            duration_s=8.5,
            max_count=1,
            clip_path="data/clips/ev_web_1.mp4",
            status="completed",
        )
    )

    server = create_review_server(store, clips_dir=clips_dir, host="127.0.0.1", port=0)
    host, port = server.server_address
    base = f"http://{host}:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # 1. 访问复核首页 HTML
        with urllib.request.urlopen(f"{base}/", timeout=5) as resp:
            assert resp.status == 200
            html = resp.read().decode("utf-8")
            assert "PetVision" in html
            assert "进食" in html

        # 2. GET /api/events
        with urllib.request.urlopen(f"{base}/api/events", timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
            assert payload["count"] == 1
            assert payload["events"][0]["event_id"] == "ev_web_1"

        # 3. POST /api/events/<id>/review 逐一验证 4 个标签
        for label in ("路过", "停留", "进食", "看不清"):
            req = urllib.request.Request(
                f"{base}/api/events/ev_web_1/review",
                data=json.dumps({"review_label": label}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=5) as resp:
                assert resp.status == 200
                data = json.loads(resp.read().decode("utf-8"))
                assert data["event"]["review_label"] == label

        # 4. 非法标签返回 400
        bad_req = urllib.request.Request(
            f"{base}/api/events/ev_web_1/review",
            data=json.dumps({"review_label": "非法标签"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_info:
            urllib.request.urlopen(bad_req, timeout=5)
        assert exc_info.value.code == 400

        # 5. Range 请求播放片段
        clip_req = urllib.request.Request(f"{base}/clips/ev_web_1.mp4", headers={"Range": "bytes=0-7"})
        with urllib.request.urlopen(clip_req, timeout=5) as resp:
            assert resp.status == 206
            assert resp.read() == b"01234567"
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)
