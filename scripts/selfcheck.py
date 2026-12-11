#!/usr/bin/env python3
"""语音备忘六项业务缺陷的端到端自检（零第三方依赖）。

逐项复现题面场景并断言修复行为：
  1. 三分钟备忘拖动进度条 -> 从拖动位置播放且重开续播；
  2. 20 条备忘关键词 -> 命中转写正文（不只标题）；
  3. 一条备忘两件事 -> 返回两个不同时间点；
  4. 锁屏截成两个文件 -> 合并为一条备忘、接缝半句恢复、丢失 <= 0.3s；
  5. 200 条 / 200MB -> 列表分页投影的 p50/p99 延迟与内存；
  6. 换手机 -> zip 备份把转写/进度/音频完整迁移，sidecar 可救回数据库丢失。

运行：python3 scripts/selfcheck.py [--keep]
退出码 0 表示六项全部通过；报告写入 artifacts/selfcheck_report.json。
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
import tempfile
import time
import tracemalloc
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from mobile.app import VoiceMemoApp  # noqa: E402
from mobile.audio import synthesize_tone_pcm  # noqa: E402
from mobile.models import Memo, Segment  # noqa: E402

CHECKS: list[dict] = []


def check(name: str, ok: bool, detail: str, **metrics) -> bool:
    entry = {"name": name, "pass": bool(ok), "detail": detail, "metrics": metrics}
    CHECKS.append(entry)
    flag = "PASS" if ok else "FAIL"
    print(f"[{flag}] {name} — {detail}")
    for k, v in metrics.items():
        print(f"        {k}: {v}")
    if not ok:
        raise AssertionError(f"{name} 未通过: {detail}")
    return ok


def timed(fn, *args, **kwargs):
    t0 = time.perf_counter()
    result = fn(*args, **kwargs)
    return result, (time.perf_counter() - t0) * 1000.0


# ---------------------------------------------------------------- 场景 1
def scenario_seek(work: Path) -> dict:
    app = VoiceMemoApp(work / "phone-seek")
    app.ingest(
        {
            "id": "memo-3min",
            "title": "三分钟会议备忘",
            "duration_ms": 180000,
            "segments": [
                {"start_ms": 0, "end_ms": 90000, "text": "开头同步季度进度。"},
                {"start_ms": 90000, "end_ms": 180000, "text": "后半段确认上线时间。"},
            ],
        }
    )
    app.load_player("memo-3min")
    pos = app.seek("memo-3min", 150000)["position_ms"]
    snap = app.play()
    advanced = app.advance(2000)
    app.player.pause()
    app.close()

    app2 = VoiceMemoApp(work / "phone-seek")
    resumed = app2.load_player("memo-3min")
    app2.close()

    ok = pos == 150000 and snap["position_ms"] == 150000 and advanced["position_ms"] == 152000 and resumed["position_ms"] == 152000
    check(
        "1/6 进度条 seek 与断点续播",
        ok,
        "拖到 2:30 后从 150000ms 起播，推进 2s 后暂停；重开同一数据目录恢复到 152000ms",
        seek_position_ms=pos,
        resumed_position_ms=resumed["position_ms"],
    )
    return {"seek_ms": pos, "resumed_ms": resumed["position_ms"]}


# ---------------------------------------------------------------- 场景 2
def scenario_fulltext(work: Path) -> dict:
    app = VoiceMemoApp(work / "phone-search")
    for i in range(20):
        text = (
            f"第 {i} 条会议记录：日常排期与进度同步。"
            if i != 7
            else "第 7 条会议记录：灯塔项目联调环境就绪，周五验证关键词召回。"
        )
        app.ingest({"id": f"m{i:02d}", "title": f"周会记录第{i + 1}条", "text": text, "duration_ms": 60000})
    hits = app.search("灯塔项目")
    body = [h for h in hits if h.field == "transcript"]
    title_hits = app.search("周会记录第8条")  # 标题本身可搜
    ok = len(body) == 1 and body[0].memo_id == "m07" and bool(title_hits)
    check(
        "2/6 二十条备忘全文关键词检索",
        ok,
        "关键词“灯塔项目”只出现在 m07 正文，精确命中正文片段；标题关键词同样可搜",
        total_hits=len(hits),
        transcript_hits=len(body),
        title_hits=len(title_hits),
    )
    return {"transcript_hits": len(body)}


# ---------------------------------------------------------------- 场景 3
def scenario_multi_timestamp(work: Path) -> dict:
    app = VoiceMemoApp(work / "phone-multi")
    app.ingest(
        {
            "id": "two-topics",
            "title": "一条备忘两件事",
            "duration_ms": 180000,
            "segments": [
                {"id": "a", "start_ms": 0, "end_ms": 90000, "text": "上午讨论预算审批，预算表发出。"},
                {"id": "b", "start_ms": 90000, "end_ms": 180000, "text": "下午确认预算到账与采购安排。"},
            ],
        }
    )
    grouped = app.search_timestamps("预算")
    ts = grouped[0]["timestamps_ms"] if grouped else []
    hits = app.search("预算", memo_id="two-topics")
    ok = ts == [0, 90000] and len([h for h in hits if h.field == "transcript"]) == 2
    check(
        "3/6 同一备忘多时间点返回",
        ok,
        "“预算”在前后两件事中各出现一次，返回两个片段时间点 [0ms, 90000ms]，并可分别跳转",
        timestamps_ms=ts,
        hit_count=len(hits),
    )
    return {"timestamps_ms": ts}


# ---------------------------------------------------------------- 场景 4
def scenario_seam(work: Path) -> dict:
    app = VoiceMemoApp(work / "phone-recording")
    session = app.create_recording_session(session_id="lock-session", title="开会三分钟")
    session.add_chunk(
        synthesize_tone_pcm(1500, freq=330),
        segments=[
            {"start_ms": 0, "end_ms": 800, "text": "今天周会同步了季度进度"},
            {"start_ms": 800, "end_ms": 1500, "text": "另外预算的事我们明天"},
        ],
        interrupted_by_lock=True,
    )
    session.add_chunk(
        synthesize_tone_pcm(1200, freq=440),
        segments=[
            {"start_ms": 0, "end_ms": 700, "text": "三点开会对齐细节"},
            {"start_ms": 700, "end_ms": 1200, "text": "记得把合同带过来"},
        ],
    )
    reports = app.recover_recordings()
    memo = app.get_memo("memo-lock-session")
    hits = app.search("预算", memo_id="memo-lock-session")
    seam = reports[0]["seams"][0] if reports else {}
    chunk_files = list((app.store.recordings_dir / "lock-session").glob("chunk-*.wav"))
    ok = (
        len(reports) == 1
        and app.store.count() == 1
        and len(chunk_files) == 2  # 两个原始分片仍在
        and memo is not None
        and memo.duration_ms == 2700
        and seam.get("lost_ms", 999) <= 300
        and "预算的事我们明天三点开会" in "".join(s.text for s in memo.segments)
        and len(hits) == 1
        and hits[0].start_ms == 800
        and hits[0].end_ms == 2200
    )
    check(
        "4/6 锁屏截分合并与接缝半句恢复",
        ok,
        "两个分片经 session journal 归并为一条备忘（2700ms 无损拼接），接缝重建出完整句，"
        "接缝丢失 0ms（预算 ≤300ms），跨接缝片段 [800,2200] 可被“预算”检索到",
        chunk_files=len(chunk_files),
        memo_count=app.store.count(),
        merged_duration_ms=memo.duration_ms if memo else None,
        seam_lost_ms=seam.get("lost_ms"),
        seam_text=seam.get("merged_text"),
        seam_hit_range_ms=[hits[0].start_ms, hits[0].end_ms] if hits else None,
    )
    return {"seam_lost_ms": seam.get("lost_ms", 0)}


# ---------------------------------------------------------------- 场景 5
def scenario_scale(work: Path, n: int = 200, audio_kib: int = 1024) -> dict:
    data_dir = work / "phone-scale"
    app = VoiceMemoApp(data_dir)
    block = bytes(((j * 7 + 3) & 0xFF) for j in range(65536))  # 64KiB 确定性块
    payload = block * (audio_kib * 1024 // len(block))        # 每条约 1MiB

    for i in range(n):
        segments = [
            Segment(
                id=f"big{i:03d}-s{j}",
                start_ms=j * 22500,
                end_ms=(j + 1) * 22500,
                text=f"第 {i} 条备忘第 {j} 段：项目排期、预算与上线计划讨论内容。",
            )
            for j in range(8)
        ]
        app.store.upsert_memo(
            Memo(
                id=f"big{i:03d}",
                title=f"大型会议备忘 {i:03d}",
                created_at=f"2026-12-11T{i // 60:02d}:{i % 60:02d}:00+08:00",
                duration_ms=180000,
                tags=["会议"] if i % 2 else [],
                segments=segments,
                audio_bytes=payload,
            )
        )
    app._reindex()

    audio_bytes = sum(p.stat().st_size for p in (data_dir / "audio").glob("*.wav"))
    total_mb = audio_bytes / (1024 * 1024)

    for _ in range(20):
        app.list_memos(limit=50, offset=0)
    lat: list[float] = []
    tracemalloc.start()
    try:
        for _ in range(100):
            t0 = time.perf_counter()
            page = app.list_memos(limit=50, offset=0)
            lat.append((time.perf_counter() - t0) * 1000.0)
        _cur, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    lat.sort()
    p50 = statistics.median(lat)
    p99 = lat[min(len(lat) - 1, int(round(0.99 * (len(lat) - 1))))]
    peak_mb = peak / (1024 * 1024)
    first, first_ms = timed(app.list_memos, limit=50, offset=0)

    ok = (
        page["total"] == n
        and len(page["items"]) == 50
        and all("segments" not in item for item in page["items"])
        and abs(total_mb - n * audio_kib / 1024) < 1.0
        and p99 < 300.0
        and first_ms < 200.0
        and peak_mb < 64.0
    )
    check(
        "5/6 200 条 / 200MB 列表性能",
        ok,
        f"{n} 条备忘、音频文件合计 {total_mb:.1f}MB；列表只查元数据分页投影，"
        f"稳态 p50={p50:.2f}ms p99={p99:.2f}ms，单次={first_ms:.2f}ms，tracemalloc 峰值 {peak_mb:.2f}MB（旧体感约 3000ms）",
        memo_count=page["total"],
        audio_total_mb=round(total_mb, 1),
        list_p50_ms=round(p50, 3),
        list_p99_ms=round(p99, 3),
        list_first_ms=round(first_ms, 3),
        peak_mb=round(peak_mb, 2),
    )
    return {"p50_ms": round(p50, 3), "p99_ms": round(p99, 3), "peak_mb": round(peak_mb, 2), "audio_mb": round(total_mb, 1)}


# ---------------------------------------------------------------- 场景 6
def scenario_migration(work: Path) -> dict:
    old_dir = work / "old-phone"
    old = VoiceMemoApp(old_dir)
    for i in range(20):
        old.ingest(
            {
                "id": f"mig{i:02d}",
                "title": f"换机备忘 {i:02d}",
                "duration_ms": 120000,
                "segments": [
                    {"start_ms": 0, "end_ms": 60000, "text": f"备忘 {i} 第一段，预算关键词。"},
                    {"start_ms": 60000, "end_ms": 120000, "text": f"备忘 {i} 第二段，上线安排。"},
                ],
            }
        )
        old.seek(f"mig{i:02d}", 2000 + i)
    old.ingest(
        {
            "id": "mig-audio",
            "title": "带音频的备忘",
            "chunks": [
                {"pcm": synthesize_tone_pcm(900), "segments": [
                    {"start_ms": 0, "end_ms": 900, "text": "音频分片一，预算"}]},
                {"pcm": synthesize_tone_pcm(700), "segments": [
                    {"start_ms": 0, "end_ms": 700, "text": "音频分片二，会议"}]},
            ],
        }
    )
    backup = work / "backup.zip"
    export_ms = timed(old.export_backup, backup)[1]
    old_ids = {m.id: m for m in old.store.all_memos()}
    old.close()

    new_dir = work / "new-phone"
    new = VoiceMemoApp(new_dir)
    imp = timed(new.import_backup, backup)[0]
    new_ids = {m.id: m for m in new.store.all_memos()}
    same_text = all(
        [(s.start_ms, s.end_ms, s.text) for s in new_ids[mid].ordered_segments()]
        == [(s.start_ms, s.end_ms, s.text) for s in old_ids[mid].ordered_segments()]
        and new_ids[mid].playback_position_ms == old_ids[mid].playback_position_ms
        for mid in old_ids
    )
    search_ok = len(new.search_timestamps("预算")) == 21

    # 第三条恢复通道：拷贝数据目录但丢失数据库，靠音频旁 sidecar 重建。
    rec_dir = work / "recovered-phone"
    shutil.copytree(old_dir, rec_dir)
    for suffix in ("", "-wal", "-shm"):
        (rec_dir / f"memos.db{suffix}").unlink(missing_ok=True)
    recovered = VoiceMemoApp(rec_dir)
    restored = recovered.recover_sidecars()
    sidecar_ok = len(restored) == 21 and recovered.store.count() == 21

    with zipfile.ZipFile(backup) as zf:
        bundle_ok = "voice-memo-backup/memos.json" in zf.namelist()

    ok = imp["memos"] == 21 and same_text and search_ok and sidecar_ok and bundle_ok
    check(
        "6/6 换手机转写迁移与恢复",
        ok,
        f"备份包 {backup.stat().st_size / 1024:.0f}KB（导出 {export_ms:.0f}ms）导入新手机：21 条备忘的"
        "全文/时间戳/播放进度逐条一致，新手机检索可用；数据库丢失时 21 条全部由 sidecar 重建",
        backup_memos=imp["memos"],
        text_and_position_match=same_text,
        search_on_new_phone=search_ok,
        sidecar_restored=len(restored),
        bundle_has_transcript=bundle_ok,
    )
    new.close()
    recovered.close()
    return {"migrated": imp["memos"], "sidecar_restored": len(restored)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep", action="store_true", help="保留临时工作目录")
    args = parser.parse_args()

    work = Path(tempfile.mkdtemp(prefix="voice-memo-selfcheck-"))
    print(f"工作目录: {work}")
    started = time.time()
    summary: dict = {"work_dir": str(work), "checks": CHECKS, "metrics": {}}
    try:
        summary["metrics"]["seek"] = scenario_seek(work)
        summary["metrics"]["fulltext"] = scenario_fulltext(work)
        summary["metrics"]["multi_timestamp"] = scenario_multi_timestamp(work)
        summary["metrics"]["seam"] = scenario_seam(work)
        summary["metrics"]["scale"] = scenario_scale(work)
        summary["metrics"]["migration"] = scenario_migration(work)
    except Exception as exc:  # noqa: BLE001
        summary["fatal"] = repr(exc)
        print(f"\n自检中断: {exc!r}")
        _write_report(summary)
        if not args.keep:
            shutil.rmtree(work, ignore_errors=True)
        return 1

    summary["elapsed_sec"] = round(time.time() - started, 2)
    passed = sum(1 for c in CHECKS if c["pass"])
    summary["passed"] = f"{passed}/{len(CHECKS)}"
    print(f"\n全部六项场景通过（{passed}/{len(CHECKS)}），耗时 {summary['elapsed_sec']}s")
    report_path = _write_report(summary)
    print(f"报告已写入: {report_path}")
    if not args.keep:
        shutil.rmtree(work, ignore_errors=True)
        print(f"临时目录已清理: {work}")
    else:
        print(f"临时目录已保留: {work}")
    return 0


def _write_report(summary: dict) -> Path:
    report_dir = ROOT / "artifacts"
    report_dir.mkdir(exist_ok=True)
    path = report_dir / "selfcheck_report.json"
    path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


if __name__ == "__main__":
    raise SystemExit(main())
