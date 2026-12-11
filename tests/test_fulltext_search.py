"""问题 2：二十条备忘搜关键词只搜得到标题 -> 必须索引全部转写正文。"""

from mobile.app import VoiceMemoApp


def _build_20_memos(app):
    for i in range(20):
        if i == 7:
            transcript = (
                f"第 {i} 条会议记录：大家讨论了日常排期，"
                "另外灯塔项目的联调环境已经就绪，周五验证。"
            )
        else:
            transcript = f"第 {i} 条会议记录：同步了本周进度与待办，没有提到特殊项目。"
        app.ingest(
            {
                "id": f"m{i:02d}",
                "title": f"周会记录第{i + 1}条",  # 标题里都没有“灯塔项目”
                "created_at": f"2026-12-11T09:{i:02d}:00+08:00",
                "text": transcript,
                "duration_ms": 60000,
            }
        )


def test_keyword_in_transcript_is_found_across_20_memos(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    _build_20_memos(app)

    hits = app.search("灯塔项目")
    assert len(hits) >= 1
    transcript_hits = [h for h in hits if h.field == "transcript"]
    assert len(transcript_hits) == 1
    hit = transcript_hits[0]
    assert hit.memo_id == "m07"
    assert "灯塔项目" in hit.text
    assert hit.start_ms >= 0

    grouped = app.search_timestamps("灯塔项目")
    assert [g["memo_id"] for g in grouped] == ["m07"]


def test_keyword_in_title_still_found(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest({"id": "t1", "title": "灯塔项目复盘会", "text": "会议回顾了上线过程。"})
    hits = app.search("灯塔项目")
    assert any(h.field == "title" and h.memo_id == "t1" for h in hits)


def test_chinese_punctuation_and_case_normalization(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest(
        {
            "id": "en1",
            "title": "Release Notes",
            "text": "The Release v2.3 build is ready; 预算（季度）已审批。",
        }
    )
    assert app.search("release")  # 英文大小写
    assert app.search("v2.3")     # 标点归一
    assert app.search("预算季度")  # 中文标点被去掉后的连续短语
    assert app.search("预算", memo_id="en1")


def test_whitespace_query_is_and_semantics(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    app.ingest({"id": "q1", "title": "A", "text": "预算已经批准，合同下周签署。"})
    assert app.search("预算 合同")
    assert not app.search("预算 不存在的词")
