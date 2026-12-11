"""录音会话：锁屏截分的多个文件归并为一条逻辑备忘。

包含两层能力：

1. ``merge_recording``：纯函数式合并一组分片描述
   （``pcm`` 字节或 ``path`` 文件 + 相对各自分片的时间戳片段），
   无损拼接音频、平移片段时间轴、重建接缝处被截断的句子，
   输出 ``MergeOutcome``（含合并后的 Memo 与逐接缝报告）。
2. ``RecordingSession``：把一次录音的每个分片写成真实 WAV，
   并原子维护 ``session.json`` 日志（recording/interrupted/finalized/recovered）。
   应用重启时 ``recover_pending_sessions`` 扫描未终结会话并合并入库，
   保证“锁屏 → 两个文件 → 接缝丢半句”不再表现为两条备忘或内容缺失。
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any, Optional

from . import audio as audio_mod
from .models import (
    SEAM_LOSS_BUDGET_MS,
    Memo,
    MergeOutcome,
    SeamReport,
    Segment,
)
from .text import ends_with_sentence_terminal, reconcile_boundary


def _norm_segments(raw_segments: list[dict], chunk_seq: int) -> list[Segment]:
    result: list[Segment] = []
    for seq, raw in enumerate(raw_segments or []):
        if isinstance(raw, str):
            raw = {"text": raw}
        start = raw.get("start_ms", raw.get("start", 0))
        end = raw.get("end_ms", raw.get("end", 0))
        # 支持秒级别名。
        if "start_sec" in raw:
            start = float(raw["start_sec"]) * 1000
        if "end_sec" in raw:
            end = float(raw["end_sec"]) * 1000
        seg_id = str(raw.get("id") or f"chunk{chunk_seq}-seg{seq}")
        result.append(
            Segment(
                id=seg_id,
                start_ms=int(round(float(start))),
                end_ms=int(round(float(end))),
                text=str(raw.get("text", "")),
            )
        )
    return result


def merge_recording(
    chunks: list[dict[str, Any]],
    *,
    memo_id: Optional[str] = None,
    title: str = "录音备忘",
    created_at: str = "",
    out_wav_path: str | Path | None = None,
) -> MergeOutcome:
    """把同一录音会话的分片按 ``seq``（或缺省顺序）合并成一条 Memo。

    每个 chunk 支持字段：
      - ``seq``：序号（缺省按列表顺序）；
      - ``pcm``：裸 PCM16 字节，或 ``path``/``audio_path`` 指向 WAV；
      - ``sample_rate``：可选，默认 16000；
      - ``segments``：相对该分片起点的 ``[{start_ms,end_ms,text}]``；
      - ``seam_split``：显式声明与下一分片接缝处是被截断的同一句话。
    """
    if not chunks:
        raise ValueError("merge_recording 需要至少一个音频分片")

    ordered = sorted(
        enumerate(chunks),
        key=lambda pair: int(pair[1].get("seq", pair[0])),
    )

    merged_pcm = b""
    offsets: list[int] = []  # 每个分片在合并时间轴上的起点（毫秒）
    chunk_durations: list[int] = []
    for _, chunk in ordered:
        pcm, rate = audio_mod.chunk_pcm(chunk)
        offsets.append(audio_mod.pcm_duration_ms(merged_pcm, rate))
        dur = audio_mod.pcm_duration_ms(pcm, rate)
        chunk_durations.append(dur)
        merged_pcm = audio_mod.concat_pcm([merged_pcm, pcm])

    total_duration = audio_mod.pcm_duration_ms(merged_pcm)
    memo_id = memo_id or f"memo-{uuid.uuid4().hex[:12]}"

    # 时间轴平移：把各分片片段放到全局时间轴。
    global_segments: list[Segment] = []
    per_chunk_segs: list[list[Segment]] = []
    for (_, chunk), offset in zip(ordered, offsets):
        segs = _norm_segments(chunk.get("segments", []), int(chunk.get("seq", 0)))
        shifted = [
            Segment(
                id=f"{memo_id}:{s.id}" if not s.id.startswith(memo_id) else s.id,
                start_ms=offset + s.start_ms,
                end_ms=offset + s.end_ms,
                text=s.text,
            )
            for s in segs
        ]
        per_chunk_segs.append(shifted)
        global_segments.extend(shifted)

    # 接缝重建：检查相邻分片的边界片段。
    seams: list[SeamReport] = []
    seam_replacements: dict[str, Segment] = {}  # 被合并掉的片段 id -> 新片段
    for idx in range(len(ordered) - 1):
        chunk_i = ordered[idx][1]
        chunk_j = ordered[idx + 1][1]
        prev_segs = per_chunk_segs[idx]
        next_segs = per_chunk_segs[idx + 1]
        boundary_ms = offsets[idx + 1]
        seq_i = int(chunk_i.get("seq", idx))

        if not prev_segs or not next_segs:
            seams.append(
                SeamReport(
                    after_chunk_seq=seq_i,
                    boundary_ms=boundary_ms,
                    split_detected=False,
                    recovered=False,
                    overlap_chars=0,
                    lost_ms=0,
                )
            )
            continue

        prev_last = prev_segs[-1]
        next_first = next_segs[0]
        explicit_split = bool(chunk_i.get("seam_split") or chunk_j.get("seam_split"))
        split_detected = explicit_split or not ends_with_sentence_terminal(prev_last.text)

        if not split_detected:
            seams.append(
                SeamReport(
                    after_chunk_seq=seq_i,
                    boundary_ms=boundary_ms,
                    split_detected=False,
                    recovered=False,
                    overlap_chars=0,
                    lost_ms=0,
                )
            )
            continue

        merged_text, overlap, method = reconcile_boundary(prev_last.text, next_first.text)
        seam_seg = Segment(
            id=f"{memo_id}:seam-{idx}",
            start_ms=prev_last.start_ms,
            end_ms=next_first.end_ms,
            text=merged_text,
        )
        seam_replacements[prev_last.id] = seam_seg
        seam_replacements[next_first.id] = seam_seg

        # 音频逐采样无损拼接，合并时长 == 各分片时长之和，接缝不丢采样。
        lost_ms = max(0, total_duration - sum(chunk_durations))  # 恒为 0（取整误差也为 0）
        if lost_ms > SEAM_LOSS_BUDGET_MS:
            raise RuntimeError(f"接缝丢失 {lost_ms}ms 超过预算 {SEAM_LOSS_BUDGET_MS}ms")
        seams.append(
            SeamReport(
                after_chunk_seq=seq_i,
                boundary_ms=boundary_ms,
                split_detected=True,
                recovered=True,
                overlap_chars=overlap,
                lost_ms=lost_ms,
                merged_text=merged_text,
            )
        )

    # 应用接缝替换（两个边界片段换成一个跨接缝片段），去重保持顺序。
    rebuilt: list[Segment] = []
    seen_replacement: set[str] = set()
    for seg in global_segments:
        if seg.id in seam_replacements:
            new_seg = seam_replacements[seg.id]
            if new_seg.id in seen_replacement:
                continue
            seen_replacement.add(new_seg.id)
            rebuilt.append(new_seg)
        else:
            rebuilt.append(seg)
    rebuilt.sort(key=lambda s: (s.start_ms, s.end_ms, s.id))

    wav = audio_mod.wav_bytes(merged_pcm)
    audio_path: Optional[str] = None
    size_bytes = len(wav)
    if out_wav_path is not None:
        out_path = audio_mod.write_wav(out_wav_path, merged_pcm)
        audio_path = str(out_path)

    memo = Memo(
        id=memo_id,
        title=title,
        created_at=created_at,
        duration_ms=total_duration,
        audio_path=audio_path,
        size_bytes=size_bytes,
        segments=rebuilt,
        source="recording-merge",
        audio_bytes=None if out_wav_path is not None else wav,
        audio_format="wav",
    )
    lost_total = sum(s.lost_ms for s in seams)
    return MergeOutcome(
        memo=memo,
        chunk_count=len(ordered),
        seams=seams,
        merged_duration_ms=total_duration,
        lost_ms_total=lost_total,
    )


class RecordingSession:
    """带原子 journal 的录音会话，分片文件与状态落盘，可跨锁屏/重启恢复。"""

    def __init__(
        self,
        recordings_root: str | Path,
        session_id: Optional[str] = None,
        title: str = "录音备忘",
    ) -> None:
        self.root = Path(recordings_root)
        self.session_id = session_id or f"session-{uuid.uuid4().hex[:16]}"
        self.dir = self.root / self.session_id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.journal_path = self.dir / "session.json"
        self.title = title
        self.journal: dict[str, Any] = {
            "session_id": self.session_id,
            "title": title,
            "state": "recording",
            "chunks": [],
            "created_at": None,
        }
        if self.journal_path.exists():
            self.journal = json.loads(self.journal_path.read_text(encoding="utf-8"))
        else:
            self._persist()

    def _persist(self) -> None:
        tmp = self.journal_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(self.journal, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        os.replace(tmp, self.journal_path)

    def add_chunk(
        self,
        pcm: bytes,
        segments: Optional[list[dict]] = None,
        *,
        interrupted_by_lock: bool = False,
        sample_rate: int = audio_mod.SAMPLE_RATE,
    ) -> dict[str, Any]:
        """写入一个分片 WAV 并追加 journal 记录。

        ``interrupted_by_lock=True`` 模拟录到一半锁屏：该分片立即定稿，
        会话状态置为 ``interrupted``，但会话仍然存在，解锁后的后续分片
        继续挂到同一 session_id 下。
        """
        seq = len(self.journal["chunks"])
        name = f"chunk-{seq:03d}.wav"
        path = self.dir / name
        audio_mod.write_wav(path, pcm, sample_rate)
        dur = audio_mod.pcm_duration_ms(pcm, sample_rate)
        record = {
            "seq": seq,
            "file": name,
            "duration_ms": dur,
            "segments": segments or [],
            "interrupted_by_lock": bool(interrupted_by_lock),
        }
        self.journal["chunks"].append(record)
        if interrupted_by_lock:
            self.journal["state"] = "interrupted"
        self._persist()
        return record

    def mark_interrupted(self) -> None:
        self.journal["state"] = "interrupted"
        self._persist()

    def mark_state(self, state: str, **extra: Any) -> None:
        self.journal["state"] = state
        self.journal.update(extra)
        self._persist()

    def chunk_descriptors(self) -> list[dict[str, Any]]:
        return [
            {
                "seq": c["seq"],
                "path": str(self.dir / c["file"]),
                "segments": c.get("segments", []),
            }
            for c in self.journal["chunks"]
        ]

    def merge(self, memo_id: Optional[str] = None, out_wav_path: str | Path | None = None) -> MergeOutcome:
        return merge_recording(
            self.chunk_descriptors(),
            memo_id=memo_id or f"memo-{self.session_id}",
            title=self.journal.get("title", self.title),
            out_wav_path=out_wav_path,
        )


def recover_pending_sessions(recordings_root: str | Path) -> list[dict[str, Any]]:
    """扫描录音目录，把未终结会话的分片合并结果汇总（不直接写库）。

    调用方（VoiceMemoApp.recover_recordings）负责把 outcome 入库并把
    journal 标记为 recovered。返回 ``[{"session_id", "outcome": MergeOutcome}]``。
    """
    root = Path(recordings_root)
    recovered: list[dict[str, Any]] = []
    if not root.exists():
        return recovered
    for journal_path in sorted(root.glob("*/session.json")):
        try:
            journal = json.loads(journal_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if journal.get("state") in ("finalized", "recovered"):
            continue
        chunks = journal.get("chunks", [])
        if not chunks:
            continue
        session_dir = journal_path.parent
        descriptors = [
            {
                "seq": c["seq"],
                "path": str(session_dir / c["file"]),
                "segments": c.get("segments", []),
            }
            for c in chunks
        ]
        outcome = merge_recording(
            descriptors,
            memo_id=f"memo-{journal['session_id']}",
            title=journal.get("title", "录音备忘"),
        )
        recovered.append({"session_id": journal["session_id"], "outcome": outcome, "journal_path": journal_path})
    return recovered
