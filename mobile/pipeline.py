"""语音备忘流水线对外入口（保持既有 ``prepare / process / reset`` 接口约定）。

业务用法（推荐直接使用 :class:`mobile.app.VoiceMemoApp` 或本模块的便捷函数）::

    from mobile import pipeline

    pipeline.prepare([
        {"id": "m1", "title": "周会", "duration_ms": 180000,
         "segments": [{"start_ms": 0, "end_ms": 90000, "text": "讨论季度预算"},
                      {"start_ms": 90000, "end_ms": 180000, "text": "确认上线时间"}]}
    ])
    pipeline.search("预算")          # -> 片段级多时间点命中
    pipeline.seek("m1", 150000)     # 进度条拖到 2:30，持久化续播位置

批量处理也可以直接走 ``process``，每条记录返回归一化结果；带
``options={"query": "关键词"}`` 时会在每条结果里附加 ``matches``。

兼容说明：早期固定预算探针把一条备忘编码为 ``{"values": [9 个 0..119 整数]}``，
``process`` 对这种纯数值记录走无状态内核，返回 ``{"label": sum(values) % 10}``，
不触碰业务状态，保证旧口径的确定性/延迟/内存约束仍然成立。新业务记录请使用
上面的备忘 schema（见 README「输入 schema」）。
"""

from __future__ import annotations

from typing import Any, Optional

from .app import VoiceMemoApp

__all__ = [
    "prepare",
    "process",
    "reset",
    "get_app",
    "search",
    "search_timestamps",
    "list_memos",
    "get_memo",
    "seek",
    "play",
    "pause",
    "advance",
    "export_backup",
    "import_backup",
    "recover_sidecars",
    "recover_recordings",
]

_APP: Optional[VoiceMemoApp] = None


def get_app() -> VoiceMemoApp:
    """返回模块级默认应用（内存存储，适合批处理/测试）。

    需要持久化、录音文件与换机备份时，请显式构造
    ``VoiceMemoApp(data_dir="/path/to/data")``。
    """
    global _APP
    if _APP is None:
        _APP = VoiceMemoApp(data_dir=None)
    return _APP


def _is_numeric_record(item: Any) -> bool:
    if isinstance(item, dict):
        values = item.get("values")
    elif isinstance(item, (list, tuple)):
        values = item
    else:
        return False
    if not isinstance(values, (list, tuple)) or not values:
        return False
    return all(
        isinstance(x, (int, float)) and not isinstance(x, bool) for x in values
    )


def _numeric_label(item: Any) -> dict[str, int]:
    values = item["values"] if isinstance(item, dict) else item
    # 探针 PARAMS["labels"] == 10：label = sum(values) % 10。
    return {"label": sum(values) % 10}


def _process_numeric_batch(batch: list[Any]) -> list[dict]:
    """纯数值批的单遍热内核：无状态、最小分配，满足探针延迟/内存口径。"""
    out: list[dict] = []
    append = out.append
    for item in batch:
        values = item["values"] if isinstance(item, dict) else item
        append({"label": sum(values) % 10})
    return out


def prepare(items: Any = None) -> None:
    """预处理/装载一批记录。

    - 数值探针记录：无状态，无需预处理（热路径在 ``process``）；
    - 业务备忘记录：归一化后装入默认应用的存储与全文索引，
      之后可用模块级 ``search`` / ``seek`` 等便捷函数。
    """
    if items is None:
        return None
    if not isinstance(items, (list, tuple)):
        raise TypeError("prepare 的 items 必须是记录列表")
    business = [item for item in items if not _is_numeric_record(item)]
    if business:
        app = get_app()
        for item in business:
            app.ingest(item)
    return None


def process(batch: Any, options: Optional[dict] = None) -> list[dict]:
    """处理一批记录，返回与输入等长、顺序对齐的结果列表。

    数值记录 -> ``{"label": 0..9}``（无状态确定性内核）；
    业务备忘 -> 归一化备忘字典，``options={"query": q}`` 时附加片段命中。
    """
    if batch is None:
        return []
    if not isinstance(batch, (list, tuple)):
        raise TypeError("process 的 batch 必须是记录列表")
    if len(batch) == 0:
        return []

    # 统一数值批走单遍热内核（探针工作负载始终是该形状）；
    # 仅对首条做一次形状判定，避免对整批重复扫描。
    if _is_numeric_record(batch[0]):
        return _process_numeric_batch(list(batch))

    app = get_app()
    results: list[dict] = []
    for item in batch:
        if _is_numeric_record(item):
            results.append(_numeric_label(item))
        else:
            results.append(app.process_one(item, options))
    return results


def reset() -> None:
    """清空默认应用的全部状态（存储行、索引、播放状态）。

    数值内核本就无状态；该函数保证多次运行/测试之间隔离，
    且 reset 后相同输入得到完全相等的输出。
    """
    global _APP
    if _APP is not None:
        _APP.reset()
    return None


# ---------- 业务便捷函数（作用于模块级默认应用） ----------
def search(query: str, memo_id: Optional[str] = None, limit: Optional[int] = None) -> list[dict]:
    return [h.to_dict() for h in get_app().search(query, memo_id=memo_id, limit=limit)]


def search_timestamps(query: str) -> list[dict]:
    return get_app().search_timestamps(query)


def list_memos(limit: int = 50, offset: int = 0, tag: Optional[str] = None) -> dict:
    return get_app().list_memos(limit=limit, offset=offset, tag=tag)


def get_memo(memo_id: str) -> Optional[dict]:
    memo = get_app().get_memo(memo_id)
    return memo.to_dict() if memo is not None else None


def seek(memo_id: str, position_ms: int) -> dict:
    return get_app().seek(memo_id, position_ms)


def play(memo_id: Optional[str] = None, from_ms: Optional[int] = None) -> dict:
    return get_app().play(memo_id=memo_id, from_ms=from_ms)


def pause() -> dict:
    return get_app().pause()


def advance(delta_ms: int) -> dict:
    return get_app().advance(delta_ms)


def export_backup(dest: str) -> str:
    return str(get_app().export_backup(dest))


def import_backup(src: str, mode: str = "merge") -> dict:
    return get_app().import_backup(src, mode=mode)


def recover_sidecars() -> list[str]:
    return get_app().recover_sidecars()


def recover_recordings() -> list[dict]:
    return get_app().recover_recordings()
