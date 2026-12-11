"""问题 5：200 条备忘占 200MB，打开列表要 3 秒 -> 元数据分页投影 + 不读正文/音频。"""

import tracemalloc

from mobile.app import VoiceMemoApp
from mobile.audio import synthesize_tone_pcm
from mobile.models import Memo, Segment


def _build_library(tmp_path, n=60):
    app = VoiceMemoApp(tmp_path / "data")
    pcm = synthesize_tone_pcm(120)  # 每个备忘一个真实 WAV（约 3.8KB）
    for i in range(n):
        segments = [
            Segment(id=f"m{i:03d}-s{j}", start_ms=j * 30000, end_ms=(j + 1) * 30000,
                    text=f"备忘 {i} 第 {j} 段转写内容，包含关键词预算与上线计划。")
            for j in range(6)
        ]
        memo = Memo(
            id=f"m{i:03d}",
            title=f"会议备忘 {i:03d}",
            created_at=f"2026-12-11T{i // 60:02d}:{i % 60:02d}:00+08:00",
            duration_ms=180000,
            tags=["会议"] if i % 2 else [],
            segments=segments,
            audio_bytes=pcm,
        )
        app.store.upsert_memo(memo)
    app._reindex()
    return app


def test_list_returns_lightweight_paged_summary(tmp_path):
    app = _build_library(tmp_path, n=60)

    page1 = app.list_memos(limit=20, offset=0)
    assert page1["total"] == 60
    assert len(page1["items"]) == 20
    assert all("segments" not in item for item in page1["items"])
    assert all("text" not in item for item in page1["items"])
    assert all(item["has_audio"] for item in page1["items"])

    page2 = app.list_memos(limit=20, offset=20)
    page3 = app.list_memos(limit=20, offset=40)
    ids = [i["id"] for i in page1["items"] + page2["items"] + page3["items"]]
    assert len(set(ids)) == 60  # 分页不重不漏

    tagged = app.list_memos(limit=100, tag="会议")
    assert tagged["total"] == 30


def test_list_latency_and_memory_are_bounded(tmp_path):
    app = _build_library(tmp_path, n=60)

    # 预热
    for _ in range(20):
        app.list_memos(limit=50)

    import time

    latencies = []
    tracemalloc.start()
    try:
        for _ in range(200):
            t0 = time.perf_counter()
            app.list_memos(limit=50, offset=0)
            latencies.append((time.perf_counter() - t0) * 1000)
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    latencies.sort()
    p50 = latencies[len(latencies) // 2]
    p99 = latencies[min(len(latencies) - 1, int(round(0.99 * (len(latencies) - 1))))]
    peak_mb = peak / (1024 * 1024)
    print(f"\n[list] n=60 p50={p50:.3f}ms p99={p99:.3f}ms peak={peak_mb:.2f}MB")

    # 旧实现体感 3000ms；修复后单页查询应在个位数~几十毫秒。
    assert p99 < 200.0
    assert peak_mb < 64.0
