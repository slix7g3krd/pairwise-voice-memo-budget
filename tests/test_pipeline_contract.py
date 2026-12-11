"""pipeline 对外接口约定与数值兼容内核测试。"""

import random

from mobile import pipeline


def test_api_surface():
    for name in ("prepare", "process", "reset"):
        assert callable(getattr(pipeline, name))
    pipeline.reset()


def test_empty_batch():
    assert pipeline.process([]) == []
    assert pipeline.process(()) == []


def test_numeric_kernel_matches_probe_contract():
    # 与初始 bench/probe.py 的 PARAMS 完全同口径：span=120 width=9 labels=10。
    rnd = random.Random(11)
    for _ in range(500):
        values = [rnd.randrange(120) for _ in range(9)]
        out = pipeline.process([{"values": values}])[0]
        assert set(out.keys()) == {"label"}
        assert out["label"] == sum(values) % 10
        assert isinstance(out["label"], int) and 0 <= out["label"] <= 9


def test_numeric_bare_sequence_and_multi_batch():
    assert pipeline.process([[1, 2, 3]]) == [{"label": 6}]
    batch = [{"values": [0] * 9}, {"values": [119] * 9}]
    outs = pipeline.process(batch)
    assert outs == [{"label": 0}, {"label": (119 * 9) % 10}]


def test_numeric_determinism_and_reset_isolation():
    rnd = random.Random(20261211)
    payloads = [{"values": [rnd.randrange(120) for _ in range(9)]} for _ in range(300)]
    a = pipeline.process(payloads)
    b = pipeline.process(payloads)
    assert a == b
    pipeline.reset()
    c = pipeline.process(payloads)
    assert c == a


def test_numeric_inputs_not_mutated():
    payloads = [{"values": [1, 2, 3, 4, 5, 6, 7, 8, 9]} for _ in range(100)]
    snapshot = [dict(p) for p in payloads]
    pipeline.process(payloads)
    assert payloads == snapshot
    assert payloads[0]["values"] == [1, 2, 3, 4, 5, 6, 7, 8, 9]


def test_business_batch_returns_segments_and_matches():
    item = {
        "id": "biz-1",
        "title": "产品例会",
        "duration_ms": 60000,
        "segments": [
            {"start_ms": 0, "end_ms": 30000, "text": "讨论搜索功能的关键词召回。"},
            {"start_ms": 30000, "end_ms": 60000, "text": "确定下周发布语音备忘修复版本。"},
        ],
    }
    outs = pipeline.process([item], {"query": "关键词"})
    assert len(outs) == 1
    out = outs[0]
    assert out["id"] == "biz-1"
    assert out["segment_count"] == 2
    assert out["timestamps_ms"] == [0, 30000]
    assert len(out["matches"]) == 1
    assert out["matches"][0]["start_ms"] == 0
    assert "关键词" in out["matches"][0]["text"]


def test_business_input_not_mutated():
    item = {
        "id": "biz-2",
        "title": "原始",
        "segments": [{"start_ms": 0, "end_ms": 1000, "text": "预算"}],
    }
    snapshot = {"id": "biz-2", "title": "原始", "segments": [dict(item["segments"][0])]}
    pipeline.process([item], {"query": "预算"})
    assert item == snapshot


def test_prepare_then_module_facade_search_and_seek():
    pipeline.prepare(
        [
            {
                "id": "facade-1",
                "title": " facade 演示",
                "duration_ms": 180000,
                "segments": [
                    {"start_ms": 0, "end_ms": 90000, "text": "第一件事关于合同金额。"},
                    {"start_ms": 90000, "end_ms": 180000, "text": "第二件事关于交付日期。"},
                ],
            }
        ]
    )
    grouped = pipeline.search_timestamps("合同")
    assert len(grouped) == 1
    assert grouped[0]["memo_id"] == "facade-1"
    assert grouped[0]["timestamps_ms"] == [0]

    state = pipeline.seek("facade-1", 150000)
    assert state["position_ms"] == 150000
    played = pipeline.play()
    assert played["position_ms"] == 150000 and played["playing"] is True

    listing = pipeline.list_memos()
    assert listing["total"] == 1
    assert "segments" not in listing["items"][0]  # 列表投影不含正文
