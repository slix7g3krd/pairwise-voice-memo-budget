"""问题 4：锁屏把录音截成两个文件、接缝丢半句 -> 会话归并 + 无损拼接 + 接缝修复。"""

import wave

from mobile.app import VoiceMemoApp
from mobile.audio import read_wav_pcm, synthesize_tone_pcm
from mobile.recording import merge_recording


def _chunks():
    pcm_a = synthesize_tone_pcm(1500, freq=330)
    pcm_b = synthesize_tone_pcm(1200, freq=440)
    return [
        {
            "seq": 0,
            "pcm": pcm_a,
            "segments": [
                {"start_ms": 0, "end_ms": 800, "text": "今天周会同步了季度进度"},
                {"start_ms": 800, "end_ms": 1500, "text": "另外预算的事我们明天"},
            ],
        },
        {
            "seq": 1,
            "pcm": pcm_b,
            "segments": [
                {"start_ms": 0, "end_ms": 700, "text": "三点开会对齐细节"},
                {"start_ms": 700, "end_ms": 1200, "text": "记得把合同带过来"},
            ],
        },
    ]


def test_merge_is_lossless_and_rebuilds_split_sentence(tmp_path):
    out_wav = tmp_path / "merged.wav"
    outcome = merge_recording(_chunks(), memo_id="seam-1", title="锁屏录音", out_wav_path=out_wav)

    assert outcome.chunk_count == 2
    assert outcome.merged_duration_ms == 2700  # 1500 + 1200，无间隙无丢失
    assert outcome.lost_ms_total <= 300
    seam = outcome.seams[0]
    assert seam.split_detected and seam.recovered
    assert seam.lost_ms == 0
    assert seam.boundary_ms == 1500
    assert "预算的事我们明天三点开会" in seam.merged_text

    memo = outcome.memo
    texts = [s.text for s in memo.segments]
    assert any("预算的事我们明天三点开会" in t for t in texts)
    # 接缝片段跨越两个分片的分界点 1500ms。
    seam_seg = next(s for s in memo.segments if "预算的事" in s.text)
    assert seam_seg.start_ms < 1500 < seam_seg.end_ms
    assert seam_seg.start_ms == 800 and seam_seg.end_ms == 2200

    # 合并出的 WAV 可被标准库读取，时长对账一致。
    pcm, rate = read_wav_pcm(out_wav)
    with wave.open(str(out_wav), "rb") as wf:
        assert wf.getframerate() == 16000 and wf.getnchannels() == 1
    assert len(pcm) == int(2700 * 32)  # 32 字节/毫秒


def test_seam_overlap_text_is_deduplicated(tmp_path):
    chunks = [
        {"pcm": synthesize_tone_pcm(1000), "segments": [
            {"start_ms": 0, "end_ms": 1000, "text": "我们明天三点"}]},
        {"pcm": synthesize_tone_pcm(1000), "segments": [
            {"start_ms": 0, "end_ms": 1000, "text": "明天三点开会"}]},
    ]
    outcome = merge_recording(chunks, memo_id="overlap-1")
    seam = outcome.seams[0]
    assert seam.overlap_chars == 4  # “明天三点”
    assert seam.merged_text == "我们明天三点开会"


def test_lock_interruption_recovers_two_files_as_one_memo(tmp_path):
    app = VoiceMemoApp(tmp_path / "data")
    session = app.create_recording_session(session_id="sess-lock", title="开会三分钟")

    # 录到一半锁屏：第一个分片定稿，journal 标记 interrupted。
    rec1 = session.add_chunk(
        synthesize_tone_pcm(1500),
        segments=[
            {"start_ms": 0, "end_ms": 800, "text": "今天周会同步了季度进度"},
            {"start_ms": 800, "end_ms": 1500, "text": "另外预算的事我们明天"},
        ],
        interrupted_by_lock=True,
    )
    assert rec1["file"] == "chunk-000.wav"
    assert session.journal["state"] == "interrupted"
    assert (session.dir / "chunk-000.wav").exists()

    # 解锁后继续录：第二个文件挂到同一个会话（旧实现这里会变成第二条录音）。
    session.add_chunk(
        synthesize_tone_pcm(1200),
        segments=[
            {"start_ms": 0, "end_ms": 700, "text": "三点开会对齐细节"},
            {"start_ms": 700, "end_ms": 1200, "text": "记得把合同带过来"},
        ],
    )
    assert (session.dir / "chunk-001.wav").exists()

    # 应用重启后的恢复扫描：两个分片 -> 恰好一条逻辑备忘。
    reports = app.recover_recordings()
    assert len(reports) == 1
    assert reports[0]["chunk_count"] == 2
    assert app.store.count() == 1

    memo = app.get_memo("memo-sess-lock")
    assert memo is not None
    assert memo.duration_ms == 2700
    assert any("预算的事我们明天三点开会" in s.text for s in memo.segments)
    assert (app.store.data_dir / memo.audio_path).exists()

    # journal 已终结，重复恢复不会产生重复备忘。
    assert app.recover_recordings() == []
    assert app.store.count() == 1

    # 接缝那句话现在能被关键词检索到，并给出跨接缝时间点。
    hits = app.search("预算", memo_id="memo-sess-lock")
    assert len(hits) == 1
    assert hits[0].start_ms == 800 and hits[0].end_ms == 2200
