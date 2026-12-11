"""问题 1：进度条拖到哪儿都回到起点 -> seek 必须真正改变播放位置并持久化。"""

from mobile.app import VoiceMemoApp


def _make_app(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest(
        {
            "id": "three-min",
            "title": "三分钟会议备忘",
            "created_at": "2026-12-11T10:00:00+08:00",
            "duration_ms": 180000,
            "segments": [
                {"start_ms": 0, "end_ms": 90000, "text": "开头讨论季度预算。"},
                {"start_ms": 90000, "end_ms": 180000, "text": "后半段确认上线时间。"},
            ],
        }
    )
    return app


def test_seek_sets_position_and_play_starts_there(tmp_path):
    app = _make_app(tmp_path)
    state = app.load_player("three-min")
    assert state["position_ms"] == 0  # 首次打开从头开始

    actual = app.seek("three-min", 150000)["position_ms"]
    assert actual == 150000

    snap = app.play()
    assert snap["playing"] is True
    assert snap["position_ms"] == 150000  # 拖到 2:30，播放就从 2:30 开始

    advanced = app.advance(1000)
    assert advanced["position_ms"] == 151000


def test_seek_is_clamped_to_duration(tmp_path):
    app = _make_app(tmp_path)
    app.load_player("three-min")
    assert app.player.seek(999_999) == 180000
    assert app.player.seek(-10) == 0


def test_position_persists_and_resumes_after_reopen(tmp_path):
    data_dir = tmp_path / "data"
    app = _make_app(tmp_path)
    app.load_player("three-min")
    app.player.seek(151000)
    app.player.pause()  # 暂停即落库

    # 模拟关闭应用 / 重新打开同一份数据。
    app.close()
    app2 = VoiceMemoApp(data_dir)
    state = app2.load_player("three-min")
    assert state["position_ms"] == 151000  # 重新打开停在拖动的位置，而不是起点
    app2.play()
    assert app2.player.state.position_ms == 151000


def test_search_hit_jumps_to_exact_timestamp(tmp_path):
    app = _make_app(tmp_path)
    app.load_player("three-min")
    hits = app.search("上线")
    assert len(hits) == 1
    assert hits[0].start_ms == 90000  # 那句话在 1:30
    snap = app.play_hit(hits[0])
    assert snap["position_ms"] == 90000 and snap["playing"] is True
    app.advance(500)
    assert app.player.state.position_ms == 90500
