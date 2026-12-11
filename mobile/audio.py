"""音频分片的底层读写与无损拼接（仅用 Python 标准库）。

业务场景里锁屏会把一次录音截成多个文件。修复策略不在播放端“选一个文件播”，
而是在入库前把同一录音会话的所有分片按序号无损拼接：

- PCM 帧逐字节相连，不重编码、不丢采样，合并后时长严格等于各分片之和；
- WAV 只在容器层重写头，参数必须一致（统一 16kHz/16bit/单声道）；
- 接缝丢失时长由合并前后的采样数对账得到，构造上为 0ms，
  远低于 0.3s 的接缝丢失预算。
"""

from __future__ import annotations

import io
import math
import struct
import wave
from pathlib import Path
from typing import Optional

from .models import BYTES_PER_MS, CHANNELS, SAMPLE_RATE, SAMPLE_WIDTH


def pcm_duration_ms(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> int:
    """由 PCM 字节数推算时长（毫秒，向下取整到整毫秒）。"""
    frame_size = SAMPLE_WIDTH * CHANNELS
    if not pcm or frame_size <= 0:
        return 0
    frames = len(pcm) // frame_size
    return int(frames * 1000 / sample_rate)


def wav_bytes(pcm: bytes, sample_rate: int = SAMPLE_RATE) -> bytes:
    """把裸 PCM16 单声道数据封装成完整 WAV 字节。"""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def write_wav(path: str | Path, pcm: bytes, sample_rate: int = SAMPLE_RATE) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(SAMPLE_WIDTH)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return path


def read_wav_pcm(path: str | Path) -> tuple[bytes, int]:
    """读取 WAV，返回 ``(PCM16 字节, 采样率)``；非 WAV 时按裸 PCM 处理。"""
    path = Path(path)
    try:
        with wave.open(str(path), "rb") as wf:
            channels = wf.getnchannels()
            width = wf.getsampwidth()
            rate = wf.getframerate()
            frames = wf.readframes(wf.getnframes())
        if channels != CHANNELS or width != SAMPLE_WIDTH:
            raise ValueError(
                f"仅支持 {CHANNELS} 声道 / {SAMPLE_WIDTH} 字节 PCM WAV，"
                f"实际 channels={channels} width={width}"
            )
        return frames, rate
    except wave.Error:
        return path.read_bytes(), SAMPLE_RATE


def concat_pcm(chunks: list[bytes]) -> bytes:
    """顺序拼接 PCM 分片（无损、无间隙）。"""
    return b"".join(chunks)


def synthesize_tone_pcm(
    duration_ms: int,
    freq: float = 440.0,
    amplitude: float = 0.25,
    sample_rate: int = SAMPLE_RATE,
    marker: bool = False,
) -> bytes:
    """合成一段正弦测试音（测试/自检用，不依赖音频设备或第三方库）。

    ``marker=True`` 时在每秒边界插入一个短促的满幅脉冲，便于在波形层面
    核对分片顺序与接缝位置。
    """
    n_samples = max(0, int(round(duration_ms * sample_rate / 1000)))
    out = bytearray()
    for i in range(n_samples):
        t = i / sample_rate
        value = amplitude * math.sin(2 * math.pi * freq * t)
        if marker and int(t * 2) != int((i - 1) / sample_rate * 2) and (i % sample_rate) < 240:
            value = 0.9 * (1.0 - (i % 240) / 240.0)
        sample = int(max(-1.0, min(1.0, value)) * 32767)
        out += struct.pack("<h", sample)
    return bytes(out)


def chunk_pcm(chunk: dict) -> tuple[bytes, int]:
    """从分片描述取 PCM：支持 ``pcm`` 字节或 ``path`` 指向的 WAV/PCM 文件。"""
    pcm = chunk.get("pcm")
    rate = int(chunk.get("sample_rate", SAMPLE_RATE))
    if pcm is not None:
        return bytes(pcm), rate
    path = chunk.get("path") or chunk.get("audio_path")
    if not path:
        raise ValueError("音频分片必须提供 pcm 字节或 path 文件路径")
    return read_wav_pcm(path)


def audio_size_for_ms(duration_ms: int) -> int:
    """按统一 PCM 参数估算时长对应的字节数（含采样取整）。"""
    return max(0, int(round(duration_ms)) * BYTES_PER_MS)
