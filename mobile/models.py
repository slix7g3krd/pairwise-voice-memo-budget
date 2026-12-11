"""语音备忘领域模型。

所有时间单位统一为毫秒（ms），音频采样统一为 16kHz / 16bit / 单声道 PCM，
跨模块只依赖这些约定，避免秒/毫秒混用导致的时间点错位。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

#: 录音接缝保护时长上限（毫秒）。锁屏切分后，接缝处可接受的最大丢失。
SEAM_LOSS_BUDGET_MS = 300

#: 统一音频参数（与标准语音备忘采样率一致，纯标准库即可合成/合并 WAV）。
SAMPLE_RATE = 16000
SAMPLE_WIDTH = 2  # 16-bit
CHANNELS = 1
BYTES_PER_MS = SAMPLE_RATE * SAMPLE_WIDTH * CHANNELS // 1000  # 32 字节/毫秒


@dataclass
class Segment:
    """一段带时间戳的转写片段（检索与跳转的最小单位）。

    ``start_ms`` / ``end_ms`` 是相对整条逻辑备忘时间轴的位置；
    跨录音分片合并后，时间戳已经加上分片偏移，接缝重建片段会跨越两个分片。
    """

    id: str
    start_ms: int
    end_ms: int
    text: str

    @property
    def duration_ms(self) -> int:
        return max(0, int(self.end_ms) - int(self.start_ms))

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "start_ms": int(self.start_ms),
            "end_ms": int(self.end_ms),
            "text": self.text,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Segment":
        return cls(
            id=str(data["id"]),
            start_ms=int(data.get("start_ms", data.get("start", 0))),
            end_ms=int(data.get("end_ms", data.get("end", 0))),
            text=str(data.get("text", "")),
        )


@dataclass
class Memo:
    """一条逻辑备忘。

    锁屏可能把一次录音落成多个音频分片，但它们在领域层始终归属于同一个
    ``Memo``（通过录音会话 journal 关联并合并），不会变成两条备忘。
    """

    id: str
    title: str
    created_at: str = ""
    updated_at: str = ""
    duration_ms: int = 0
    audio_path: Optional[str] = None
    size_bytes: int = 0
    playback_position_ms: int = 0
    tags: list[str] = field(default_factory=list)
    source: str = "recording"
    segments: list[Segment] = field(default_factory=list)
    #: 合并阶段产生的 WAV 字节（仅内存传递，不落数据库；持久化时写入 audio_path）。
    audio_bytes: Optional[bytes] = field(default=None, compare=False, repr=False)
    audio_format: str = "wav"

    def ordered_segments(self) -> list[Segment]:
        return sorted(self.segments, key=lambda s: (s.start_ms, s.end_ms, s.id))

    def transcript(self) -> str:
        return "".join(s.text for s in self.ordered_segments())

    def to_dict(self, include_audio_bytes: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "duration_ms": int(self.duration_ms),
            "audio_path": self.audio_path,
            "size_bytes": int(self.size_bytes),
            "playback_position_ms": int(self.playback_position_ms),
            "tags": list(self.tags),
            "source": self.source,
            "segment_count": len(self.segments),
            "segments": [s.to_dict() for s in self.ordered_segments()],
        }
        if include_audio_bytes:
            data["audio_bytes"] = self.audio_bytes
            data["audio_format"] = self.audio_format
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Memo":
        return cls(
            id=str(data["id"]),
            title=str(data.get("title", "未命名备忘")),
            created_at=str(data.get("created_at", "")),
            updated_at=str(data.get("updated_at", "")),
            duration_ms=int(data.get("duration_ms", 0)),
            audio_path=data.get("audio_path"),
            size_bytes=int(data.get("size_bytes", 0)),
            playback_position_ms=int(data.get("playback_position_ms", 0)),
            tags=list(data.get("tags", []) or []),
            source=str(data.get("source", "recording")),
            segments=[Segment.from_dict(s) for s in data.get("segments", []) or []],
        )


@dataclass
class MemoSummary:
    """列表页一行的轻量视图：不含转写正文、不读音频字节。

    200 条 / 200MB 场景下列表只查这张元数据投影，因此打开列表不再
    把音频或全文转写拉进进程。
    """

    id: str
    title: str
    created_at: str
    updated_at: str
    duration_ms: int
    size_bytes: int
    segment_count: int
    playback_position_ms: int
    tags: list[str]
    has_audio: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "duration_ms": int(self.duration_ms),
            "size_bytes": int(self.size_bytes),
            "segment_count": int(self.segment_count),
            "playback_position_ms": int(self.playback_position_ms),
            "tags": list(self.tags),
            "has_audio": bool(self.has_audio),
        }


@dataclass
class SearchHit:
    """一条检索命中：精确到转写片段与时间点。"""

    memo_id: str
    memo_title: str
    start_ms: int
    end_ms: int
    text: str
    snippet: str
    field: str = "transcript"  # transcript | title
    segment_id: Optional[str] = None
    score: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "memo_id": self.memo_id,
            "memo_title": self.memo_title,
            "segment_id": self.segment_id,
            "field": self.field,
            "start_ms": int(self.start_ms),
            "end_ms": int(self.end_ms),
            "text": self.text,
            "snippet": self.snippet,
            "score": float(self.score),
        }


@dataclass
class SeamReport:
    """单个分片接缝的处理报告。"""

    after_chunk_seq: int
    boundary_ms: int
    split_detected: bool
    recovered: bool
    overlap_chars: int
    lost_ms: int
    merged_text: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "after_chunk_seq": self.after_chunk_seq,
            "boundary_ms": int(self.boundary_ms),
            "split_detected": self.split_detected,
            "recovered": self.recovered,
            "overlap_chars": int(self.overlap_chars),
            "lost_ms": int(self.lost_ms),
            "merged_text": self.merged_text,
        }


@dataclass
class MergeOutcome:
    """一次多分片合并的结果。"""

    memo: Memo
    chunk_count: int
    seams: list[SeamReport] = field(default_factory=list)
    merged_duration_ms: int = 0
    lost_ms_total: int = 0

    def report_dict(self) -> dict[str, Any]:
        return {
            "memo_id": self.memo.id,
            "chunk_count": self.chunk_count,
            "merged_duration_ms": int(self.merged_duration_ms),
            "lost_ms_total": int(self.lost_ms_total),
            "seams": [s.to_dict() for s in self.seams],
        }
