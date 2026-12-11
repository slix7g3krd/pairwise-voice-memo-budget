"""播放状态机：进度条 seek 与断点续播。

旧缺陷根因：拖动进度条只更新了 UI 上的滑块位置，没有把目标位置交给播放器
也没有持久化，播放仍从 0 开始。这里把 ``seek`` 做成唯一的位置写入口：

- ``seek(memo_id, ms)`` 钳制到 ``[0, duration]``，立即改写当前位置并落库；
- ``play`` 默认从“当前位置”起播（即拖到哪儿就从哪儿放）；
- 暂停/停止/播完都会把位置持久化，重新打开同一条备忘时从上次位置续播；
- 检索命中的时间点可直接 ``play_at(hit.start_ms)``，做到“搜到那句话，
  点一下就从那句话开始放”。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .models import Memo, SearchHit
from .store import MemoStore


@dataclass
class PlayerState:
    memo_id: Optional[str] = None
    position_ms: int = 0
    duration_ms: int = 0
    playing: bool = False

    def to_dict(self) -> dict:
        return {
            "memo_id": self.memo_id,
            "position_ms": int(self.position_ms),
            "duration_ms": int(self.duration_ms),
            "playing": self.playing,
        }


class Player:
    def __init__(self, store: MemoStore) -> None:
        self.store = store
        self.state = PlayerState()
        self._memo: Optional[Memo] = None

    # ---------- 加载 / 定位 ----------
    def load(self, memo_id: str, *, resume: bool = True) -> Memo:
        memo = self.store.get_memo(memo_id)
        if memo is None:
            raise KeyError(f"备忘不存在: {memo_id}")
        self._memo = memo
        self.state.memo_id = memo.id
        self.state.duration_ms = max(0, int(memo.duration_ms))
        # 关键修复：加载时恢复持久化的播放位置（旧实现恒为 0）。
        self.state.position_ms = (
            max(0, min(int(memo.playback_position_ms), self.state.duration_ms))
            if resume
            else 0
        )
        self.state.playing = False
        return memo

    def seek(self, position_ms: int, *, persist: bool = True) -> int:
        """拖动进度条：设置播放位置并持久化，返回钳制后的实际位置。"""
        if self.state.memo_id is None or self._memo is None:
            raise RuntimeError("尚未加载备忘，不能 seek；请先 load(memo_id)")
        target = int(position_ms)
        target = max(0, min(target, self.state.duration_ms))
        self.state.position_ms = target
        if persist:
            self.store.update_position(self.state.memo_id, target)
            self._memo.playback_position_ms = target
        return target

    def play_at(self, position_ms: int) -> int:
        """从指定时间点起播（检索命中跳转）。"""
        self.seek(position_ms)
        self.state.playing = True
        return self.state.position_ms

    def play(self, from_ms: Optional[int] = None) -> PlayerState:
        if self.state.memo_id is None:
            raise RuntimeError("尚未加载备忘")
        if from_ms is not None:
            self.seek(from_ms)
        # 没有显式指定起点时，从当前（可能是 seek/续播恢复的）位置播放。
        if self.state.position_ms >= self.state.duration_ms and self.state.duration_ms > 0:
            # 已播完再按播放：回到开头，符合常见播放器行为。
            self.seek(0)
        self.state.playing = True
        return self.snapshot()

    def pause(self, *, persist: bool = True) -> PlayerState:
        self.state.playing = False
        if persist and self.state.memo_id is not None:
            self.store.update_position(self.state.memo_id, self.state.position_ms)
        return self.snapshot()

    def stop(self) -> PlayerState:
        """停止但保留位置（下次打开可续播）；需要从头播放请显式 seek(0)。"""
        self.state.playing = False
        if self.state.memo_id is not None:
            self.store.update_position(self.state.memo_id, self.state.position_ms)
        return self.snapshot()

    def advance(self, delta_ms: int) -> PlayerState:
        """推进播放时钟（测试与无 UI 的流水线用）；到结尾自动暂停并落库。"""
        if not self.state.playing:
            return self.snapshot()
        new_pos = self.state.position_ms + max(0, int(delta_ms))
        reached_end = self.state.duration_ms > 0 and new_pos >= self.state.duration_ms
        self.state.position_ms = min(new_pos, self.state.duration_ms)
        if reached_end:
            self.state.playing = False
            if self.state.memo_id is not None:
                self.store.update_position(self.state.memo_id, self.state.duration_ms)
        return self.snapshot()

    def jump_to_hit(self, hit: SearchHit) -> PlayerState:
        """搜索结果 → 直接跳到该片段的起始时间并播放。"""
        if self.state.memo_id != hit.memo_id:
            self.load(hit.memo_id)
        self.play_at(hit.start_ms)
        return self.snapshot()

    def snapshot(self) -> PlayerState:
        return PlayerState(
            memo_id=self.state.memo_id,
            position_ms=self.state.position_ms,
            duration_ms=self.state.duration_ms,
            playing=self.state.playing,
        )
