"""语音备忘修复后的移动端处理包。

公开入口保持 ``mobile.pipeline`` 的 ``prepare / process / reset`` 约定；
完整业务能力见 :class:`mobile.app.VoiceMemoApp`。
"""

from .app import VoiceMemoApp
from .models import Memo, MemoSummary, SearchHit, Segment
from .pipeline import advance, list_memos, pause, play, prepare, process, reset, search, seek

__all__ = [
    "VoiceMemoApp",
    "Memo",
    "MemoSummary",
    "SearchHit",
    "Segment",
    "prepare",
    "process",
    "reset",
    "search",
    "list_memos",
    "seek",
    "play",
    "pause",
    "advance",
]

__version__ = "2.0.0"
