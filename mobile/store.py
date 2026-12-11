"""备忘持久化存储与换机迁移。

针对两个数据类缺陷：
- “200 条 / 200MB，打开列表转三秒”：列表只走 memos 元数据表的分页投影，
  不读取 segments 正文、更不读音频文件；
- “换手机后转写文本全没了，只剩音频”：转写片段与元数据落在 SQLite，
  并在音频旁边写 ``*.transcript.json`` sidecar；同时提供 zip 备份/恢复
  （``export_backup`` / ``import_backup``），音频与全文转写一起迁移。

仅使用标准库 sqlite3 / zipfile / json，无外部服务依赖。
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .models import Memo, MemoSummary, Segment

SCHEMA = """
CREATE TABLE IF NOT EXISTS memos (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '',
    duration_ms INTEGER DEFAULT 0,
    audio_path TEXT,
    size_bytes INTEGER DEFAULT 0,
    playback_position_ms INTEGER DEFAULT 0,
    tags_json TEXT DEFAULT '[]',
    source TEXT DEFAULT 'recording',
    segment_count INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_memos_created ON memos(created_at DESC);
CREATE TABLE IF NOT EXISTS segments (
    id TEXT PRIMARY KEY,
    memo_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    text TEXT NOT NULL,
    FOREIGN KEY (memo_id) REFERENCES memos(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_segments_memo_time ON segments(memo_id, start_ms);
"""

BACKUP_MANIFEST = "voice-memo-backup/manifest.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class MemoStore:
    def __init__(self, data_dir: str | Path | None = None) -> None:
        self.data_dir: Optional[Path] = Path(data_dir) if data_dir else None
        if self.data_dir is not None:
            self.data_dir.mkdir(parents=True, exist_ok=True)
            self.audio_dir = self.data_dir / "audio"
            self.sidecar_dir = self.data_dir / "transcripts"
            self.recordings_dir = self.data_dir / "recordings"
            self.audio_dir.mkdir(exist_ok=True)
            self.sidecar_dir.mkdir(exist_ok=True)
            self.recordings_dir.mkdir(exist_ok=True)
            db_path = self.data_dir / "memos.db"
            self.conn = sqlite3.connect(str(db_path))
        else:
            self.audio_dir = None  # type: ignore[assignment]
            self.sidecar_dir = None  # type: ignore[assignment]
            self.recordings_dir = None  # type: ignore[assignment]
            self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    # ---------- 写入 ----------
    def upsert_memo(self, memo: Memo) -> None:
        """事务化写入一条备忘及其全部片段，并刷新便携 sidecar。"""
        if not memo.updated_at:
            memo.updated_at = now_iso()
        if not memo.created_at:
            memo.created_at = memo.updated_at

        # 若带内存 WAV 字节且有数据目录，先落盘成音频文件。
        if memo.audio_bytes is not None and self.audio_dir is not None:
            target = self.audio_dir / f"{memo.id}.wav"
            target.write_bytes(memo.audio_bytes)
            memo.audio_path = f"audio/{target.name}"
            memo.size_bytes = len(memo.audio_bytes)
            memo.audio_bytes = None

        segs = memo.ordered_segments()
        try:
            with self.conn:
                self.conn.execute(
                    """
                    INSERT INTO memos (id, title, created_at, updated_at, duration_ms,
                        audio_path, size_bytes, playback_position_ms, tags_json, source,
                        segment_count)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        title=excluded.title,
                        created_at=excluded.created_at,
                        updated_at=excluded.updated_at,
                        duration_ms=excluded.duration_ms,
                        audio_path=excluded.audio_path,
                        size_bytes=excluded.size_bytes,
                        playback_position_ms=excluded.playback_position_ms,
                        tags_json=excluded.tags_json,
                        source=excluded.source,
                        segment_count=excluded.segment_count
                    """,
                    (
                        memo.id,
                        memo.title,
                        memo.created_at,
                        memo.updated_at,
                        int(memo.duration_ms),
                        memo.audio_path,
                        int(memo.size_bytes),
                        int(memo.playback_position_ms),
                        json.dumps(list(memo.tags), ensure_ascii=False),
                        memo.source,
                        len(segs),
                    ),
                )
                self.conn.execute("DELETE FROM segments WHERE memo_id=?", (memo.id,))
                self.conn.executemany(
                    """
                    INSERT INTO segments (id, memo_id, seq, start_ms, end_ms, text)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (s.id, memo.id, seq, int(s.start_ms), int(s.end_ms), s.text)
                        for seq, s in enumerate(segs)
                    ],
                )
        except sqlite3.Error:
            raise

        self._write_sidecar(memo)

    def update_position(self, memo_id: str, position_ms: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE memos SET playback_position_ms=? WHERE id=?",
                (max(0, int(position_ms)), memo_id),
            )
        # 同步刷新 sidecar，保证外部拷贝/备份外的直接文件迁移也带进度。
        memo = self.get_memo(memo_id)
        if memo is not None:
            self._write_sidecar(memo)

    def delete_memo(self, memo_id: str, remove_files: bool = False) -> None:
        memo = self.get_memo(memo_id)
        with self.conn:
            self.conn.execute("DELETE FROM memos WHERE id=?", (memo_id,))
        if remove_files and memo is not None:
            self._remove_memo_files(memo)

    def _remove_memo_files(self, memo: Memo) -> None:
        if self.data_dir and memo.audio_path:
            p = self.data_dir / memo.audio_path
            p.unlink(missing_ok=True)
            (Path(str(p) + ".transcript.json")).unlink(missing_ok=True)
        if self.sidecar_dir:
            (self.sidecar_dir / f"{memo.id}.json").unlink(missing_ok=True)

    def clear(self) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM segments")
            self.conn.execute("DELETE FROM memos")

    # ---------- 读取 ----------
    def _row_to_summary(self, row: sqlite3.Row) -> MemoSummary:
        return MemoSummary(
            id=row["id"],
            title=row["title"],
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            duration_ms=int(row["duration_ms"] or 0),
            size_bytes=int(row["size_bytes"] or 0),
            segment_count=int(row["segment_count"] or 0),
            playback_position_ms=int(row["playback_position_ms"] or 0),
            tags=json.loads(row["tags_json"] or "[]"),
            has_audio=bool(row["audio_path"]),
        )

    def list_memos(
        self,
        limit: int = 50,
        offset: int = 0,
        tag: Optional[str] = None,
        sort: str = "created_desc",
    ) -> tuple[list[MemoSummary], int]:
        """列表分页投影：只查 memos 表，绝不触碰 segments/音频。"""
        where = ""
        params: list = []
        if tag:
            where = "WHERE tags_json LIKE ?"
            params.append(f'%"{tag}"%')
        order = {
            "created_desc": "created_at DESC, id DESC",
            "created_asc": "created_at ASC, id ASC",
            "duration_desc": "duration_ms DESC, id DESC",
            "title_asc": "title ASC, id ASC",
        }.get(sort, "created_at DESC, id DESC")

        total = int(
            self.conn.execute(f"SELECT COUNT(*) AS c FROM memos {where}", params)
            .fetchone()["c"]
        )
        rows = self.conn.execute(
            f"SELECT * FROM memos {where} ORDER BY {order} LIMIT ? OFFSET ?",
            [*params, max(0, int(limit)), max(0, int(offset))],
        ).fetchall()
        return [self._row_to_summary(r) for r in rows], total

    def get_memo(self, memo_id: str) -> Optional[Memo]:
        row = self.conn.execute("SELECT * FROM memos WHERE id=?", (memo_id,)).fetchone()
        if row is None:
            return None
        seg_rows = self.conn.execute(
            "SELECT * FROM segments WHERE memo_id=? ORDER BY seq, start_ms",
            (memo_id,),
        ).fetchall()
        return Memo(
            id=row["id"],
            title=row["title"],
            created_at=row["created_at"] or "",
            updated_at=row["updated_at"] or "",
            duration_ms=int(row["duration_ms"] or 0),
            audio_path=row["audio_path"],
            size_bytes=int(row["size_bytes"] or 0),
            playback_position_ms=int(row["playback_position_ms"] or 0),
            tags=json.loads(row["tags_json"] or "[]"),
            source=row["source"] or "recording",
            segments=[
                Segment(
                    id=s["id"],
                    start_ms=int(s["start_ms"]),
                    end_ms=int(s["end_ms"]),
                    text=s["text"],
                )
                for s in seg_rows
            ],
        )

    def all_memos(self) -> list[Memo]:
        rows = self.conn.execute(
            "SELECT id FROM memos ORDER BY created_at DESC, id DESC"
        ).fetchall()
        return [m for row in rows if (m := self.get_memo(row["id"])) is not None]

    def count(self) -> int:
        return int(self.conn.execute("SELECT COUNT(*) AS c FROM memos").fetchone()["c"])

    def total_audio_bytes(self) -> int:
        return int(
            self.conn.execute("SELECT COALESCE(SUM(size_bytes),0) AS s FROM memos")
            .fetchone()["s"]
        )

    # ---------- Sidecar（音频旁边的便携转写副本） ----------
    def _sidecar_path_for(self, memo: Memo) -> Optional[Path]:
        if self.data_dir is None:
            return None
        if memo.audio_path:
            return self.data_dir / f"{memo.audio_path}.transcript.json"
        return self.sidecar_dir / f"{memo.id}.json"

    def _write_sidecar(self, memo: Memo) -> None:
        path = self._sidecar_path_for(memo)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(memo.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp, path)

    def rebuild_from_sidecars(self) -> list[str]:
        """新设备/数据库丢失时，从音频旁的 sidecar 恢复全部转写。

        返回恢复的备忘 id 列表。这是“只剩音频”之外的第二条数据保全通道：
        只要迁移时带上了 sidecar（或整个数据目录），转写就不会丢。
        """
        restored: list[str] = []
        if self.data_dir is None:
            return restored
        candidates = list(self.audio_dir.glob("*.transcript.json"))
        candidates += list(self.sidecar_dir.glob("*.json"))
        for path in candidates:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                memo = Memo.from_dict(data)
            except (json.JSONDecodeError, KeyError, TypeError, OSError):
                continue
            if self.get_memo(memo.id) is None:
                self.upsert_memo(memo)
                restored.append(memo.id)
        return restored

    # ---------- 备份 / 换机迁移 ----------
    def export_backup(self, dest: str | Path) -> Path:
        """导出换机备份包（zip）：清单 + 全量转写 JSON + 音频 + sidecar。"""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        memos = self.all_memos()
        manifest = {
            "format": "voice-memo-backup",
            "version": 1,
            "exported_at": now_iso(),
            "memo_count": len(memos),
            "includes": ["memos.json", "audio", "sidecars"],
        }
        with zipfile.ZipFile(dest, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr(BACKUP_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr(
                "voice-memo-backup/memos.json",
                json.dumps([m.to_dict() for m in memos], ensure_ascii=False),
            )
            for memo in memos:
                if memo.audio_path:
                    src = self.data_dir / memo.audio_path if self.data_dir else None
                    if src is not None and src.exists():
                        zf.write(src, f"voice-memo-backup/{memo.audio_path}")
                sidecar = self._sidecar_path_for(memo)
                if sidecar is not None and sidecar.exists():
                    zf.write(
                        sidecar,
                        f"voice-memo-backup/sidecars/{memo.id}.json",
                    )
        return dest

    def import_backup(self, src: str | Path, mode: str = "merge") -> dict:
        """从备份包恢复到本 store（通常是一台新手机的空数据目录）。

        mode="replace" 先清空现有元数据；mode="merge" 按 id 覆盖合并。
        返回 ``{"memos": n, "audio_files": n, "mode": mode}``。
        """
        src = Path(src)
        if not src.exists():
            raise FileNotFoundError(f"备份包不存在: {src}")
        if mode == "replace":
            self.clear()

        audio_files = 0
        with zipfile.ZipFile(src, "r") as zf:
            names = zf.namelist()
            if "voice-memo-backup/memos.json" not in names:
                raise ValueError("不是有效的语音备忘备份包（缺少 memos.json）")
            raw = zf.read("voice-memo-backup/memos.json").decode("utf-8")
            memos_data = json.loads(raw)

            # 先还原音频文件（防 zip slip：只允许落在 audio/ 下的相对路径）。
            for name in names:
                if not name.startswith("voice-memo-backup/audio/"):
                    continue
                rel = name[len("voice-memo-backup/") :]
                target = (self.data_dir / rel) if self.data_dir else None
                if target is None:
                    continue
                if ".." in Path(rel).parts or not str(target).startswith(str(self.data_dir)):
                    raise ValueError(f"备份包含非法路径: {name}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src_f, open(target, "wb") as out_f:
                    shutil.copyfileobj(src_f, out_f)
                audio_files += 1

            for data in memos_data:
                memo = Memo.from_dict(data)
                # 备份里的 audio_path 是相对数据目录的路径，还原后保持可用。
                self.upsert_memo(memo)

        return {"memos": len(memos_data), "audio_files": audio_files, "mode": mode}
