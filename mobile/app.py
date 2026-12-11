"""VoiceMemoApp：语音备忘修复后的统一应用门面。

把六个真实痛点对应到可调用、可测试的用例：

1. 进度条拖动回到起点      -> Player.seek / play_at（位置唯一写入口并持久化）
2. 关键词只能搜标题        -> SearchEngine 索引标题 + 全部转写片段
3. 一条备忘两件事只给一个点 -> 片段级多命中，返回多个 start_ms
4. 锁屏截两个文件丢半句    -> RecordingSession journal + merge_recording 无损合并/接缝重建
5. 200 条/200MB 列表 3 秒  -> MemoStore.list_memos 元数据分页投影
6. 换机后转写消失          -> SQLite + 音频旁 sidecar + zip 备份/恢复
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Optional

from .models import Memo, SearchHit, Segment
from .player import Player
from .recording import RecordingSession, merge_recording, recover_pending_sessions
from .search import SearchEngine
from .store import MemoStore
from .text import allocate_timestamps, compact, split_sentences


def _to_ms(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, (int, float)):
        return int(value)
    return int(float(str(value)))


def _deterministic_id(item: dict[str, Any]) -> str:
    payload = json.dumps(item, sort_keys=True, ensure_ascii=False, default=str)
    return "memo-" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:12]


class VoiceMemoApp:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else None
        self.store = MemoStore(self.data_dir)
        self.engine = SearchEngine()
        for memo in self.store.all_memos():
            self.engine.add_memo(memo)
        self.player = Player(self.store)

    # ================= 记录归一化与批量处理（pipeline 入口复用） =================
    def normalize_record(self, item: dict[str, Any]) -> tuple[Memo, Optional[dict]]:
        """把外部业务记录归一化为领域 Memo；不修改调用方传入的字典。"""
        if not isinstance(item, dict):
            raise TypeError("备忘记录必须是 dict")
        item = dict(item)  # 浅拷贝，只读原始结构
        memo_id = str(item.get("id") or item.get("memo_id") or _deterministic_id(item))
        title = str(item.get("title") or item.get("name") or "未命名备忘")
        created_at = str(item.get("created_at") or item.get("created") or "")
        tags = [str(t) for t in (item.get("tags") or [])]
        duration_ms = _to_ms(item.get("duration_ms", item.get("duration", 0)))
        if item.get("duration_sec") is not None:
            duration_ms = int(round(float(item["duration_sec"]) * 1000))  # type: ignore[arg-type]

        report: Optional[dict] = None

        # 情况 A：记录本身是锁屏产生的多个音频分片 -> 先合并成一条逻辑备忘。
        chunks = item.get("chunks")
        if chunks:
            target_wav = None
            if self.store.audio_dir is not None:
                target_wav = self.store.audio_dir / f"{memo_id}.wav"
            outcome = merge_recording(
                list(chunks),
                memo_id=memo_id,
                title=title,
                created_at=created_at,
                out_wav_path=target_wav,
            )
            memo = outcome.memo
            if target_wav is not None:
                # 库内一律存相对数据目录的路径，保证备份包布局稳定。
                memo.audio_path = f"audio/{memo_id}.wav"
            memo.tags = tags
            report = outcome.report_dict()
            return memo, report

        segments_raw = item.get("segments") or item.get("utterances") or item.get("turns")
        text_blob = item.get("text") or item.get("transcript") or item.get("transcript_text")

        # 情况 B：带时间戳的片段列表。
        if isinstance(segments_raw, list) and segments_raw:
            segments = []
            for seq, raw in enumerate(segments_raw):
                if isinstance(raw, str):
                    raw = {"text": raw}
                start = _to_ms(raw.get("start_ms", raw.get("start", 0)))
                end = _to_ms(raw.get("end_ms", raw.get("end", 0)))
                if raw.get("start_sec") is not None:
                    start = int(round(float(raw["start_sec"]) * 1000))
                if raw.get("end_sec") is not None:
                    end = int(round(float(raw["end_sec"]) * 1000))
                seg_id = str(raw.get("id") or f"{memo_id}-s{seq}")
                segments.append(
                    Segment(
                        id=seg_id, start_ms=start, end_ms=end, text=str(raw.get("text", ""))
                    )
                )
            duration_ms = max(duration_ms, max((s.end_ms for s in segments), default=0))
            memo = Memo(
                id=memo_id,
                title=title,
                created_at=created_at,
                duration_ms=duration_ms,
                tags=tags,
                segments=segments,
                source=str(item.get("source", "recording")),
            )
            return memo, report

        # 情况 C：只有整段转写文本 -> 按句切分并分配可检索的时间点。
        if isinstance(text_blob, str) and text_blob.strip():
            sentences = split_sentences(text_blob) or [text_blob.strip()]
            if duration_ms <= 0:
                # 无时长时按中文语音约 4 字/秒估算，仅用于时间轴展示。
                duration_ms = max(1000, int(round(len(compact(text_blob)) / 4.0 * 1000)))
            spans = allocate_timestamps(sentences, duration_ms)
            segments = [
                Segment(
                    id=f"{memo_id}-s{i}",
                    start_ms=start,
                    end_ms=end,
                    text=sentences[i],
                )
                for i, (start, end) in enumerate(spans)
            ]
            memo = Memo(
                id=memo_id,
                title=title,
                created_at=created_at,
                duration_ms=duration_ms,
                tags=tags,
                segments=segments,
                source=str(item.get("source", "transcript")),
            )
            return memo, report

        # 情况 D：只有元数据/音频指针，没有转写（等待转写或从备份恢复）。
        memo = Memo(
            id=memo_id,
            title=title,
            created_at=created_at,
            duration_ms=duration_ms,
            audio_path=item.get("audio_path"),
            size_bytes=int(item.get("size_bytes") or 0),
            tags=tags,
            source=str(item.get("source", "recording")),
        )
        return memo, report

    def ingest(self, item: dict[str, Any]) -> Memo:
        memo, _report = self.normalize_record(item)
        self.store.upsert_memo(memo)
        self.engine.add_memo(memo)
        return memo

    def process_one(self, item: dict[str, Any], options: Optional[dict] = None) -> dict[str, Any]:
        """处理一条业务记录：归一化入库/建索引，并按 options.query 附加命中。"""
        memo, report = self.normalize_record(item)
        self.store.upsert_memo(memo)
        self.engine.add_memo(memo)

        result = memo.to_dict()
        result["timestamps_ms"] = [s.start_ms for s in memo.ordered_segments()]
        if report is not None:
            result["merge"] = report
        query = (options or {}).get("query")
        if query:
            hits = self.engine.search(str(query), memo_id=memo.id)
            result["query"] = str(query)
            result["matches"] = [h.to_dict() for h in hits]
        return result

    def process_batch(self, batch: list[dict[str, Any]], options: Optional[dict] = None) -> list[dict[str, Any]]:
        return [self.process_one(item, options) for item in batch]

    # ================= 检索 =================
    def search(self, query: str, memo_id: Optional[str] = None, limit: Optional[int] = None) -> list[SearchHit]:
        return self.engine.search(query, memo_id=memo_id, limit=limit)

    def search_timestamps(self, query: str) -> list[dict]:
        return self.engine.timestamps_by_memo(query)

    # ================= 列表 / 详情 =================
    def list_memos(self, limit: int = 50, offset: int = 0, tag: Optional[str] = None) -> dict:
        summaries, total = self.store.list_memos(limit=limit, offset=offset, tag=tag)
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "items": [s.to_dict() for s in summaries],
        }

    def get_memo(self, memo_id: str) -> Optional[Memo]:
        return self.store.get_memo(memo_id)

    # ================= 播放 / seek =================
    def load_player(self, memo_id: str) -> dict:
        self.player.load(memo_id)
        return self.player.snapshot().to_dict()

    def seek(self, memo_id: str, position_ms: int) -> dict:
        if self.player.state.memo_id != memo_id:
            self.player.load(memo_id)
        actual = self.player.seek(position_ms)
        return {"memo_id": memo_id, "position_ms": actual, "state": self.player.snapshot().to_dict()}

    def play(self, memo_id: Optional[str] = None, from_ms: Optional[int] = None) -> dict:
        if memo_id is not None and self.player.state.memo_id != memo_id:
            self.player.load(memo_id)
        return self.player.play(from_ms).to_dict()

    def pause(self) -> dict:
        return self.player.pause().to_dict()

    def advance(self, delta_ms: int) -> dict:
        return self.player.advance(delta_ms).to_dict()

    def play_hit(self, hit: SearchHit) -> dict:
        return self.player.jump_to_hit(hit).to_dict()

    # ================= 录音会话与锁屏恢复 =================
    def create_recording_session(self, session_id: Optional[str] = None, title: str = "录音备忘") -> RecordingSession:
        if self.store.recordings_dir is None:
            raise RuntimeError("录音会话需要数据目录（VoiceMemoApp(data_dir=...)）")
        return RecordingSession(self.store.recordings_dir, session_id=session_id, title=title)

    def recover_recordings(self) -> list[dict]:
        """启动恢复：把所有未终结的锁屏截分会话合并入库为单条备忘。"""
        if self.store.recordings_dir is None:
            return []
        pending = recover_pending_sessions(self.store.recordings_dir)
        reports: list[dict] = []
        for item in pending:
            outcome = item["outcome"]
            memo = outcome.memo
            if memo.audio_bytes is not None and self.store.audio_dir is not None:
                target = self.store.audio_dir / f"{memo.id}.wav"
                target.write_bytes(memo.audio_bytes)
                memo.audio_path = f"audio/{memo.id}.wav"
                memo.size_bytes = len(memo.audio_bytes)
                memo.audio_bytes = None
            self.store.upsert_memo(memo)
            self.engine.add_memo(memo)

            journal_path = item["journal_path"]
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
            journal["state"] = "recovered"
            journal["memo_id"] = memo.id
            tmp = journal_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(journal, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(journal_path)
            reports.append(outcome.report_dict())
        return reports

    # ================= 换机备份 / 恢复 =================
    def export_backup(self, dest: str | Path) -> Path:
        return self.store.export_backup(dest)

    def import_backup(self, src: str | Path, mode: str = "merge") -> dict:
        result = self.store.import_backup(src, mode=mode)
        self._reindex()
        return result

    def recover_sidecars(self) -> list[str]:
        restored = self.store.rebuild_from_sidecars()
        if restored:
            self._reindex()
        return restored

    def _reindex(self) -> None:
        self.engine.clear()
        for memo in self.store.all_memos():
            self.engine.add_memo(memo)
        self.player = Player(self.store)

    def reset(self) -> None:
        self.store.clear()
        self.engine.clear()
        self.player = Player(self.store)

    def close(self) -> None:
        self.store.close()
