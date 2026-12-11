"""问题 6：换手机后转写文本全没了只剩音频 -> 备份包/sidecar 携带全文迁移。"""

import hashlib
import shutil
import zipfile
from pathlib import Path

from mobile.app import VoiceMemoApp
from mobile.audio import synthesize_tone_pcm


def _build_old_phone(tmp_path):
    old_dir = tmp_path / "old-phone"
    app = VoiceMemoApp(old_dir)
    for i in range(25):
        app.ingest(
            {
                "id": f"phone-m{i:02d}",
                "title": f"换机测试备忘 {i:02d}",
                "created_at": f"2026-12-10T12:{i:02d}:00+08:00",
                "duration_ms": 120000,
                "segments": [
                    {"start_ms": 0, "end_ms": 60000, "text": f"备忘 {i} 的第一段，关键词预算{i % 3}。"},
                    {"start_ms": 60000, "end_ms": 120000, "text": f"备忘 {i} 的第二段，确认上线安排。"},
                ],
                "tags": ["迁移"],
            }
        )
        app.seek(f"phone-m{i:02d}", 1000 + i)  # 播放进度也要随迁移保留

    # 再补一条带真实音频的录音合并备忘。
    app.ingest(
        {
            "id": "phone-audio",
            "title": "带音频的锁屏录音",
            "chunks": [
                {"pcm": synthesize_tone_pcm(1000), "segments": [
                    {"start_ms": 0, "end_ms": 1000, "text": "音频分片一，预算"}]},
                {"pcm": synthesize_tone_pcm(800), "segments": [
                    {"start_ms": 0, "end_ms": 800, "text": "音频分片二，会议"}]},
            ],
        }
    )
    return app, old_dir


def _hash(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def test_backup_zip_roundtrip_to_new_phone(tmp_path):
    old, old_dir = _build_old_phone(tmp_path)
    backup = tmp_path / "voice-memo-backup.zip"
    old.export_backup(backup)
    assert backup.exists() and backup.stat().st_size > 0

    with zipfile.ZipFile(backup) as zf:
        names = zf.namelist()
        assert "voice-memo-backup/manifest.json" in names
        assert "voice-memo-backup/memos.json" in names
        assert any(n.startswith("voice-memo-backup/audio/") for n in names)

    new_dir = tmp_path / "new-phone"
    new = VoiceMemoApp(new_dir)
    result = new.import_backup(backup, mode="replace")
    assert result["memos"] == 26

    # 全部转写、时间戳、标题、播放进度逐条一致。
    old_memos = {m.id: m for m in old.store.all_memos()}
    new_memos = {m.id: m for m in new.store.all_memos()}
    assert set(old_memos) == set(new_memos)
    for mid, om in old_memos.items():
        nm = new_memos[mid]
        assert nm.title == om.title
        assert nm.playback_position_ms == om.playback_position_ms
        assert [(s.start_ms, s.end_ms, s.text) for s in nm.ordered_segments()] == [
            (s.start_ms, s.end_ms, s.text) for s in om.ordered_segments()
        ]

    # 新手机上全文检索与时间点完全可用。
    grouped = new.search_timestamps("预算")
    assert len(grouped) == 26  # 25 条文本备忘 + 1 条音频合并备忘都含“预算”
    assert all(len(g["timestamps_ms"]) >= 1 for g in grouped)

    # 音频字节逐一致（不是只剩音频而文本丢失，也不是音频损坏）。
    old_audio = old.store.data_dir / old_memos["phone-audio"].audio_path
    new_audio = new.store.data_dir / new_memos["phone-audio"].audio_path
    assert old_audio.exists() and new_audio.exists()
    assert _hash(old_audio) == _hash(new_audio)

    # 重复导入（merge）幂等，不产生重复。
    again = new.import_backup(backup, mode="merge")
    assert again["memos"] == 26 and new.store.count() == 26


def test_sidecar_recovery_when_database_missing(tmp_path):
    old, old_dir = _build_old_phone(tmp_path)
    old.close()

    # 模拟把整个应用数据目录拷到新手机，但本地数据库没有被带走/损坏：
    # 删除 memos.db 及其 WAL，只留下音频与 *.transcript.json sidecar。
    recovered_dir = tmp_path / "recovered-phone"
    shutil.copytree(old_dir, recovered_dir)
    for suffix in ("", "-wal", "-shm"):
        (recovered_dir / f"memos.db{suffix}").unlink(missing_ok=True)

    app = VoiceMemoApp(recovered_dir)
    assert app.store.count() == 0
    restored = app.recover_sidecars()
    assert len(restored) == 26
    assert app.store.count() == 26
    hits = app.search("上线")
    assert any(h.memo_id == "phone-m00" for h in hits)
