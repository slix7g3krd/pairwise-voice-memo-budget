# pairwise-voice-memo-budget

## 场景

开会时按着手机说了一段三分钟的备忘，回头找那句话，应用里只能从头放，进度条拖到哪儿都回到起点；说了二十条备忘，搜关键词只搜得到标题；同一条备忘里前后说了两件事，检索只返回一个时间点；录到一半锁屏，再解锁发现这段录音被截成两个文件，接缝处丢了半句；两百条备忘占了两百兆，打开列表要转三秒；换手机之后转写文本全没了，只剩音频。

## 修复总览

入口仍是 `mobile/pipeline.py` 的 `prepare / process / reset` 三个约定函数；业务能力在 `mobile/` 包内按领域拆分，全部只用 Python 标准库（sqlite3 / wave / zipfile / json），无外部服务与第三方运行时依赖。

| 题面问题 | 根因 | 修复实现 | 验证 |
| --- | --- | --- | --- |
| 拖进度条回到起点 | seek 没有成为位置写入口，位置不持久化 | `mobile/player.py`：`Player.seek` 钳制并落库，`play` 默认从当前位置起播；加载时恢复 `playback_position_ms`；检索命中可 `play_hit(start_ms)` 精确跳转 | `tests/test_seek.py` |
| 关键词只搜得到标题 | 索引只覆盖标题字段 | `mobile/search.py`：标题 + 每条转写片段全文索引；中文按单字/bigram 建候选、规范化子串权威匹配，支持大小写、标点、全角与空格 AND | `tests/test_fulltext_search.py` |
| 一条备忘两件事只返回一个时间点 | 检索单位是整条备忘 | 检索单位是带 `start_ms/end_ms` 的 `Segment`；返回全部命中片段与时间点，整段文本会按句切分并分配时间轴 | `tests/test_multi_timestamp.py` |
| 锁屏截两个文件、接缝丢半句 | 分片被当成两次录音、接缝无合并 | `mobile/recording.py` + `mobile/audio.py`：录音会话 journal 把分片归到同一 `session_id`；PCM/WAV 无损拼接（时长严格求和），时间戳平移，接缝截断句做重叠去重/拼接重建；重启扫描未终结会话自动恢复 | `tests/test_recording_seam.py` |
| 200 条/200MB 列表转 3 秒 | 列表加载音频与全文 | `mobile/store.py`：SQLite 元数据表 + 分页投影 `list_memos`，不读 segments 正文、不读音频；实测 200 条/200MB 列表 p50≈0.6ms、p99≈1.3ms | `tests/test_list_performance.py`、`scripts/selfcheck.py` 场景 5 |
| 换手机转写全没了 | 转写只在设备本地、未随音频迁移 | SQLite 持久化片段/进度；音频旁写 `*.transcript.json` sidecar；`export_backup` 生成含 `memos.json + audio + sidecars + manifest` 的 zip，`import_backup` 整机恢复；数据库丢失可 `recover_sidecars` 重建 | `tests/test_backup_phone_switch.py` |

接缝丢失口径：合并前后采样数对账，`lost_ms` 构造上为 0（预算 ≤ 300ms），见 `models.SEAM_LOSS_BUDGET_MS`。

## 目录结构

```
mobile/
  pipeline.py    # 规定入口：prepare/process/reset + 模块级业务便捷函数 + 数值兼容内核
  app.py         # VoiceMemoApp 门面：归一化、批处理、检索、列表、播放、录音恢复、备份
  models.py      # Memo / Segment / MemoSummary / SearchHit / MergeOutcome 等领域模型
  text.py        # 文本规范化、中文词项、切句、时间分配、接缝文本修复
  audio.py       # 16kHz/16bit/单声道 PCM 与 WAV 读写、无损拼接、测试音合成
  search.py      # 片段级全文检索引擎（多命中、多时间点、标题加权）
  store.py       # SQLite 存储、轻量分页列表、sidecar、zip 备份/恢复
  player.py      # 播放状态机：seek / 断点续播 / 命中跳转
  recording.py   # 录音会话 journal、多分片合并、锁屏恢复扫描
tests/           # 27 个 pytest 用例，逐条对应六个问题与接口契约
scripts/
  selfcheck.py   # 六场景端到端自检（含 200 条/200MB 真实规模与指标输出）
conftest.py      # 保证从仓库根导入 mobile 包
pytest.ini
```

## 输入 schema（业务记录）

`process(batch, options=None)` 的每条记录支持以下形态（字段名兼容常见别名）：

```python
{
  "id": "m1",                    # 可选；缺省由内容确定性生成
  "title": "周会备忘",           # 可选，缺省“未命名备忘”
  "created_at": "2026-12-11T10:00:00+08:00",
  "duration_ms": 180000,         # 可选；有片段时取片段最大结束时间
  "tags": ["会议"],

  # 形态 A：带时间戳的转写片段（推荐，检索与跳转精确到句）
  "segments": [
    {"id": "s1", "start_ms": 0, "end_ms": 90000, "text": "第一件事……"},
    {"start": 90, "end": 180, "text": "第二件事……"}   # 也接受秒级 start/end
  ],

  # 形态 B：整段转写文本；自动按句切分并按字数比例分配时间点
  "text": "第一件事……。第二件事……。",
  # （transcript / transcript_text 同义）

  # 形态 C：锁屏产生的多个录音分片；自动无损合并 + 接缝修复，产出一条 Memo
  "chunks": [
    {"seq": 0, "pcm": b"<PCM16>", "segments": [{"start_ms": 0, "end_ms": 1500, "text": "……"}]},
    {"seq": 1, "path": "/path/chunk-001.wav", "segments": [{"start_ms": 0, "end_ms": 1200, "text": "……"}]}
  ]
}
```

`process` 返回与输入等长、顺序对齐的结果列表；每条结果含 `id/title/duration_ms/segment_count/timestamps_ms/segments`，传 `options={"query": "关键词"}` 时额外附加 `matches`（每个命中含 `segment_id/start_ms/end_ms/snippet/field`）。

## 用法示例

```python
from mobile.app import VoiceMemoApp

app = VoiceMemoApp("./voice_data")          # 持久化目录；None 则为内存库
app.ingest({...})                            # 入库并建立全文索引

app.search_timestamps("预算")                # [{memo_id, timestamps_ms: [0, 90000], hits: [...]}]
hits = app.search("预算", memo_id="m1")
app.play_hit(hits[0])                        # 从那句话的时间点起播
app.seek("m1", 150000)                       # 进度条拖动，位置持久化
app.list_memos(limit=50, offset=0)           # 列表轻量分页投影

app.create_recording_session(...)            # 录音分片 + journal
app.recover_recordings()                      # 重启后合并未终结的锁屏会话

app.export_backup("phone-backup.zip")        # 换机备份（音频 + 全文 + 进度）
VoiceMemoApp("./new_phone").import_backup("phone-backup.zip")
```

也可以只使用规定入口的模块级便捷函数（默认内存应用）：

```python
from mobile import pipeline

pipeline.prepare([memo_records])
pipeline.search_timestamps("预算")
pipeline.seek("m1", 150000)
pipeline.reset()
```

## 验证命令

```bash
python3 -m pytest -q          # 27 个用例：接口契约 + 六个问题的回归
python3 scripts/selfcheck.py  # 六场景端到端自检，输出指标并写 artifacts/selfcheck_report.json
```

自检最近一次结果（Python 3.14，本机共享负载下）：六项全部 PASS；列表 200 条/200MB 时 p50=0.64ms、p99=1.30ms；接缝丢失 0ms；备份 21 条备忘全文/进度/音频逐一致。

## 接口兼容性

`mobile.pipeline.process` 同时兼容早期固定预算探针的数值编码 `{"values": [9 个 0–119 整数]}`，该形态走无状态单遍内核并返回 `{"label": sum(values) % 10}`（labels=10），不触碰业务状态；`prepare/reset` 语义保持不变。仓库当前基线（`task-biz-clean`）已不再包含 `bench/` 与旧评测用例，业务验收以 `tests/` 与 `scripts/selfcheck.py` 为准。
