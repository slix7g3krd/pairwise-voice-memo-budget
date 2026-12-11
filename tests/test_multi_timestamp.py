"""问题 3：同一条备忘前后两件事，检索只返回一个时间点 -> 片段级多命中。"""

from mobile.app import VoiceMemoApp


def _two_topics_app(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest(
        {
            "id": "two-topics",
            "title": "一条备忘里的两件事",
            "duration_ms": 180000,
            "segments": [
                {
                    "id": "topic-a",
                    "start_ms": 0,
                    "end_ms": 80000,
                    "text": "上午先过预算审批流程，预算表格今天下班前发出。",
                },
                {
                    "id": "topic-b",
                    "start_ms": 80000,
                    "end_ms": 180000,
                    "text": "下午确认预算到账时间，以及采购合同的签署安排。",
                },
            ],
        }
    )
    return app


def test_same_keyword_in_two_segments_returns_two_timestamps(tmp_path):
    app = _two_topics_app(tmp_path)
    hits = app.search("预算", memo_id="two-topics")
    transcript_hits = [h for h in hits if h.field == "transcript"]
    assert len(transcript_hits) == 2  # 不再只返回一个时间点
    timestamps = sorted(h.start_ms for h in transcript_hits)
    assert timestamps == [0, 80000]

    grouped = app.search_timestamps("预算")
    assert len(grouped) == 1
    assert grouped[0]["memo_id"] == "two-topics"
    assert sorted(grouped[0]["timestamps_ms"]) == [0, 80000]


def test_each_topic_keyword_routes_to_its_own_timepoint(tmp_path):
    app = _two_topics_app(tmp_path)
    approval = app.search("审批", memo_id="two-topics")
    assert [h.start_ms for h in approval if h.field == "transcript"] == [0]

    purchase = app.search("采购", memo_id="two-topics")
    assert [h.start_ms for h in purchase if h.field == "transcript"] == [80000]


def test_blob_transcript_with_two_sentences_gets_two_timepoints(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest(
        {
            "id": "blob-two",
            "title": "整段转写",
            "duration_ms": 120000,
            "text": "第一件事讨论预算方案。第二件事确认预算执行。",
        }
    )
    grouped = app.search_timestamps("预算")
    assert len(grouped) == 1
    ts = grouped[0]["timestamps_ms"]
    assert len(ts) == 2 and ts[0] < ts[1]  # 两个句子各自一个时间点
