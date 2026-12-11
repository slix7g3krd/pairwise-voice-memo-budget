"""文本规范化、中文友好的切分/索引词项、句段时间分配与接缝文本修复。

不依赖任何第三方分词库：中文按字符 unigram + 相邻 bigram 建索引词项，
最终匹配以规范化后的子串判定为准，因此任意中文关键词/短语都能命中，
不会出现“只有标题能搜、正文搜不到”的问题。
"""

from __future__ import annotations

import re
import unicodedata
from typing import Iterable

# CJK 统一表意文字（含扩展 A 与兼容表意区）。
_CJK_CHAR = r"㐀-䶿一-鿿豈-﫿"
_CJK_RUN_RE = re.compile(rf"[{_CJK_CHAR}]+")
_ALNUM_RUN_RE = re.compile(r"[a-z0-9]+")
# 句末/停顿标点：用于把一整段转写切成可独立检索、独立给时间点的句段。
_SENTENCE_SPLIT_RE = re.compile(r"[。！？!?；;…\n\r]+")
_SENTENCE_END_CHARS = set("。！？!?；;…")

#: 接缝去重时最多考虑的重叠字符数，防止异常长重叠误合并。
MAX_SEAM_OVERLAP_CHARS = 40


def normalize(text: object) -> str:
    """NFKC + 大小写折叠 + 标点/空白归一为单空格。"""
    if text is None:
        return ""
    s = unicodedata.normalize("NFKC", str(text)).casefold()
    kept: list[str] = []
    for ch in s:
        if ch.isalnum() or _is_cjk(ch):
            kept.append(ch)
        else:
            kept.append(" ")
    return " ".join("".join(kept).split())


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0xF900 <= code <= 0xFAFF
    )


def compact(text: object) -> str:
    """去掉全部空白的规范化形式，中文短语与带空格英文短语都按连续子串匹配。"""
    return normalize(text).replace(" ", "")


def index_terms(text: object) -> set[str]:
    """生成索引词项：拉丁/数字整词 + CJK 单字与相邻二元组。"""
    normalized = normalize(text)
    terms: set[str] = set(_ALNUM_RUN_RE.findall(normalized))
    for run in _CJK_RUN_RE.findall(normalized):
        terms.update(run)  # 单字，保证单字关键词可检索
        for i in range(len(run) - 1):
            terms.add(run[i : i + 2])  # 相邻二元组，支撑短语候选收敛
    return terms


def query_terms(query: object) -> list[str]:
    """把用户查询拆成必须同时满足的紧凑词项（AND）。"""
    normalized = normalize(query)
    terms: list[str] = []
    for piece in normalized.split(" "):
        c = compact(piece)
        if c:
            terms.append(c)
    return terms


def matches_all(compact_text: str, terms: Iterable[str]) -> bool:
    return all(term in compact_text for term in terms)


def split_sentences(text: object) -> list[str]:
    """按句末标点/换行切句，去除空段与首尾空白。"""
    if text is None:
        return []
    parts = _SENTENCE_SPLIT_RE.split(str(text))
    return [p.strip() for p in parts if p and p.strip()]


def ends_with_sentence_terminal(text: object) -> bool:
    """原始文本（忽略尾部空白/引号）是否以句末标点结束。"""
    s = str(text or "").strip().rstrip("”’\"'）)】」』")
    if not s:
        return False
    return s[-1] in _SENTENCE_END_CHARS


def allocate_timestamps(texts: list[str], duration_ms: int) -> list[tuple[int, int]]:
    """没有逐句时间戳时，按各句字符量比例分配时间轴。

    返回与 ``texts`` 等长的 ``(start_ms, end_ms)``；保证首尾对齐、
    区间单调且（时长足够时）每个片段至少 1ms。
    """
    n = len(texts)
    if n == 0:
        return []
    duration = max(0, int(duration_ms))
    weights = [max(1, len(compact(t))) for t in texts]
    total_weight = sum(weights)
    boundaries = [0]
    acc = 0
    for w in weights[:-1]:
        acc += w
        boundaries.append(round(duration * acc / total_weight))
    boundaries.append(duration)

    spans: list[tuple[int, int]] = []
    for i in range(n):
        start = boundaries[i]
        end = boundaries[i + 1]
        if duration > 0 and end <= start:
            end = min(duration, start + 1)
        spans.append((start, end))
    # 修正最后一个区间，保证总时长严格对齐。
    if spans:
        s, _ = spans[-1]
        spans[-1] = (s, duration)
    return spans


def make_snippet(text: str, terms: list[str], width: int = 28) -> str:
    """围绕首个命中词截取上下文摘要（保留原始标点，便于阅读）。"""
    if not text:
        return ""
    lowered = text.casefold()
    pos = -1
    hit_len = 0
    for term in terms:
        # term 是紧凑形式；对中文通常可直接在原文小写串中找到。
        idx = lowered.find(term)
        if idx >= 0 and (pos < 0 or idx < pos):
            pos, hit_len = idx, len(term)
    if pos < 0:
        return text[: width * 2].strip()
    start = max(0, pos - width)
    end = min(len(text), pos + hit_len + width)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "…" + snippet
    if end < len(text):
        snippet = snippet + "…"
    return snippet


def reconcile_boundary(
    prev_text: object, next_text: object
) -> tuple[str, int, str]:
    """修复分片接缝处被截断的句子。

    返回 ``(合并后文本, 重叠字符数, 合并方式)``：
    - ``overlap``：两侧存在 ASR 重叠前缀/后缀，去重拼接；
    - ``concat``：两侧正好是一句话的前后半，直接拼接（中文不加空格）；
    - ``none``：任一侧为空，原样保留非空侧。
    """
    a = compact(prev_text)
    b = compact(next_text)
    if not a:
        return str(next_text or ""), 0, "none"
    if not b:
        return str(prev_text or ""), 0, "none"

    upper = min(len(a), len(b), MAX_SEAM_OVERLAP_CHARS)
    for length in range(upper, 0, -1):
        if a[-length:] == b[:length]:
            merged = a + b[length:]
            return merged, length, "overlap"
    return a + b, 0, "concat"
