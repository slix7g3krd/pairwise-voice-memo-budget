"""片段级全文检索引擎。

修复点：
1. 索引范围是“标题 + 每条转写片段全文”，不再只搜标题；
2. 检索单位是带时间戳的 Segment，一条备忘里的两件事位于不同片段时，
   会返回多个带 ``start_ms`` 的命中（而不是整条备忘只给一个时间点）；
3. 命中可直接驱动播放器跳转到对应时间点。
"""

from __future__ import annotations

from collections import defaultdict
from typing import Optional

from .models import Memo, SearchHit, Segment
from .text import compact, index_terms, make_snippet, query_terms


class SearchEngine:
    def __init__(self) -> None:
        # segment_id -> 规范化正文
        self._seg_text: dict[str, str] = {}
        # segment_id -> 原始片段（保留原文与时间戳）
        self._raw_segments: dict[str, Segment] = {}
        # segment_id -> (memo_id, memo_title)
        self._seg_meta: dict[str, tuple[str, str]] = {}
        self._seg_order: dict[str, int] = {}
        # 索引词项 -> 片段集合（候选收敛用，最终仍以子串判定为准）
        self._postings: dict[str, set[str]] = defaultdict(set)
        # memo_id -> 规范化标题
        self._title_text: dict[str, str] = {}
        self._title_postings: dict[str, set[str]] = defaultdict(set)
        self._memo_order: dict[str, int] = {}
        self._memo_title: dict[str, str] = {}
        self._order_seq = 0

    # ---------- 索引维护 ----------
    def add_memo(self, memo: Memo) -> None:
        if memo.id not in self._memo_order:
            self._memo_order[memo.id] = self._order_seq
            self._order_seq += 1
        self._memo_title[memo.id] = memo.title

        title_compact = compact(memo.title)
        self._title_text[memo.id] = title_compact
        for term in index_terms(memo.title):
            self._title_postings[term].add(memo.id)

        for seq, seg in enumerate(memo.ordered_segments()):
            self._index_segment(memo.id, memo.title, seg, seq)

    def _index_segment(self, memo_id: str, title: str, seg: Segment, seq: int) -> None:
        self._seg_text[seg.id] = compact(seg.text)
        self._raw_segments[seg.id] = seg
        self._seg_meta[seg.id] = (memo_id, title)
        self._seg_order[seg.id] = seq
        for term in index_terms(seg.text):
            self._postings[term].add(seg.id)

    def remove_memo(self, memo_id: str) -> None:
        sids = [sid for sid, (mid, _) in self._seg_meta.items() if mid == memo_id]
        for sid in sids:
            text = self._seg_text.pop(sid, "")
            self._raw_segments.pop(sid, None)
            self._seg_meta.pop(sid, None)
            self._seg_order.pop(sid, None)
            for term in index_terms(text):
                bucket = self._postings.get(term)
                if bucket is not None:
                    bucket.discard(sid)
        self._title_text.pop(memo_id, None)
        self._memo_title.pop(memo_id, None)
        self._memo_order.pop(memo_id, None)
        for bucket in self._title_postings.values():
            bucket.discard(memo_id)

    def clear(self) -> None:
        self._seg_text.clear()
        self._raw_segments.clear()
        self._seg_meta.clear()
        self._seg_order.clear()
        self._postings.clear()
        self._title_text.clear()
        self._title_postings.clear()
        self._memo_order.clear()
        self._memo_title.clear()
        self._order_seq = 0

    # ---------- 查询 ----------
    def _candidate_segments(self, terms: list[str]) -> set[str]:
        candidates: Optional[set[str]] = None
        for term in terms:
            keys = index_terms(term) or {term}
            bucket: set[str] = set()
            for key in keys:
                bucket |= self._postings.get(key, set())
            if not bucket:
                return set()
            candidates = bucket if candidates is None else candidates & bucket
            if not candidates:
                return set()
        return candidates if candidates is not None else set(self._seg_text)

    def _candidate_titles(self, terms: list[str]) -> set[str]:
        candidates: Optional[set[str]] = None
        for term in terms:
            keys = index_terms(term) or {term}
            bucket: set[str] = set()
            for key in keys:
                bucket |= self._title_postings.get(key, set())
            if not bucket:
                return set()
            candidates = bucket if candidates is None else candidates & bucket
        return candidates if candidates is not None else set(self._title_text)

    def search(
        self,
        query: str,
        memo_id: Optional[str] = None,
        limit: Optional[int] = None,
        include_title: bool = True,
    ) -> list[SearchHit]:
        """返回全部命中片段（含标题命中），按相关性/时间排序。

        ``memo_id`` 限定在单条备忘内检索（用于批处理时给每条结果附加命中）。
        """
        terms = query_terms(query)
        if not terms:
            return []

        hits: list[SearchHit] = []

        # 1) 正文片段命中：候选收敛后做权威子串判定。
        for sid in self._candidate_segments(terms):
            mid, title = self._seg_meta[sid]
            if memo_id is not None and mid != memo_id:
                continue
            text_c = self._seg_text[sid]
            if not all(t in text_c for t in terms):
                continue
            seg = self._raw_segments.get(sid)
            if seg is None:
                continue
            score = self._score(text_c, terms)
            hits.append(
                SearchHit(
                    memo_id=mid,
                    memo_title=title,
                    segment_id=sid,
                    start_ms=seg.start_ms,
                    end_ms=seg.end_ms,
                    text=seg.text,
                    snippet=make_snippet(seg.text, terms),
                    field="transcript",
                    score=score,
                )
            )

        # 2) 标题命中：标题是独立可搜字段（修复前唯一能搜到的地方）。
        if include_title:
            for mid in self._candidate_titles(terms):
                if memo_id is not None and mid != memo_id:
                    continue
                title_c = self._title_text[mid]
                if not all(t in title_c for t in terms):
                    continue
                title = self._memo_title.get(mid, mid)
                score = self._score(title_c, terms) + 100.0  # 标题命中加权
                hits.append(
                    SearchHit(
                        memo_id=mid,
                        memo_title=title,
                        segment_id=None,
                        start_ms=0,
                        end_ms=0,
                        text=title,
                        snippet=title,
                        field="title",
                        score=score,
                    )
                )

        hits.sort(
            key=lambda h: (
                -h.score,
                self._memo_order.get(h.memo_id, 0),
                h.start_ms,
                h.segment_id or "",
            )
        )
        if limit is not None:
            hits = hits[: max(0, int(limit))]
        return hits

    @staticmethod
    def _score(compact_text: str, terms: list[str]) -> float:
        score = 0.0
        for term in terms:
            score += compact_text.count(term) * 10.0
            pos = compact_text.find(term)
            if pos >= 0:
                score += max(0.0, 5.0 - pos / 20.0)  # 越靠前略高
        return score

    def group_by_memo(self, hits: list[SearchHit]) -> dict[str, list[SearchHit]]:
        grouped: dict[str, list[SearchHit]] = defaultdict(list)
        for hit in hits:
            grouped[hit.memo_id].append(hit)
        for mid in grouped:
            grouped[mid].sort(key=lambda h: (h.start_ms, h.segment_id or ""))
        return dict(grouped)

    def timestamps_by_memo(self, query: str) -> list[dict]:
        """业务最关心的返回形态：每条备忘命中了哪些时间点。"""
        grouped = self.group_by_memo(self.search(query))
        result = []
        for mid, memo_hits in grouped.items():
            transcript_ts = [h.start_ms for h in memo_hits if h.field == "transcript"]
            result.append(
                {
                    "memo_id": mid,
                    "title": memo_hits[0].memo_title,
                    "timestamps_ms": transcript_ts or [h.start_ms for h in memo_hits],
                    "hits": [h.to_dict() for h in memo_hits],
                }
            )
        result.sort(key=lambda item: self._memo_order.get(item["memo_id"], 0))
        return result
