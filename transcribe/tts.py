"""SRT -> 语音：逐条 edge-tts 合成，按 cue 时间轴填静音，ffmpeg concat。

收敛自 edge-srt-to-speech 0.0.24（其 pin 的 edge-tts 6.1.17 已被 Edge 服务端 403，
且其 get_event_loop 写法在 Python 3.14 下崩溃），行为对齐原实现。
"""

import asyncio
import os
import random
import shutil
import subprocess
import tempfile
from pathlib import Path

import edge_tts
import pysrt

BATCH = 50  # ponytail: 与上游 parallel-batch-size 默认值一致，Edge 限流则调小
VOICE = "zh-CN-XiaoxiaoNeural"


def _seconds(t):
    return (t.hours * 60 + t.minutes) * 60 + t.seconds + t.milliseconds / 1000


def _duration(f: Path) -> float:
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=noprint_wrappers=1:nokey=1", str(f)])
    return float(out)


def _run_ffmpeg(args):
    subprocess.run(["ffmpeg", "-y", *args], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _silence(out: Path, duration: float):
    _run_ffmpeg(["-f", "lavfi", "-i", "anullsrc=cl=mono:r=24000",
                 "-t", str(duration), str(out)])


def _fit_length(f: Path, length: float):
    """音频超过 cue 时长则 atempo 加速，否则原样（对齐上游 ensure_audio_length）"""
    atempo = _duration(f) / length
    if atempo <= 1:
        return
    tmp = f.with_suffix(".tmp.mp3")
    _run_ffmpeg(["-i", str(f), "-filter:a", f"atempo={min(max(atempo, 0.5), 100)}",
                 str(tmp)])
    shutil.move(tmp, f)


async def _synth(text: str, voice: str, out: Path, duration: float):
    for attempt in range(6):
        try:
            await edge_tts.Communicate(text, voice=voice, rate="+0%",
                                       volume="+0%").save(str(out))
            break
        except edge_tts.exceptions.NoAudioReceived:
            out.write_bytes(b"")
            break
        except Exception:
            if attempt == 5:
                raise
            await asyncio.sleep(attempt + random.randint(1, 5))
    if out.stat().st_size > 0:
        _fit_length(out, duration)
    else:
        _silence(out, duration)


def srt_to_speech(srt_file: Path, out_file: Path, voice: str = VOICE):
    cues = pysrt.open(str(srt_file))
    if not cues:
        raise ValueError(f"empty srt: {srt_file}")

    async def run():
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            sem = asyncio.Semaphore(BATCH)
            total = len(cues)
            done = 0

            async def one(i: int, cue):
                nonlocal done
                async with sem:
                    await _synth(" ".join(cue.text.split("\n")), voice,
                                 td / f"{i}.mp3", _seconds(cue.duration))
                    done += 1
                    print(f"\r[{done}/{total}]", end="", flush=True)

            await asyncio.gather(*(one(i, c) for i, c in enumerate(cues)))
            print()

            parts, last_end = [], 0.0
            for i, cue in enumerate(cues):
                f = td / f"{i}.mp3"
                gap = _seconds(cue.start) - last_end
                if gap > 0.0001:
                    s = td / f"sil{i}.mp3"
                    _silence(s, gap)
                    parts.append(s)
                    last_end += _duration(s)
                parts.append(f)
                last_end += _duration(f)
            tail = _seconds(cues[-1].end) - last_end
            if tail > 0:
                s = td / "sil_final.mp3"
                _silence(s, tail)
                parts.append(s)

            lst = td / "list.txt"
            lst.write_text("".join(f"file '{p}'\n" for p in parts))
            _run_ffmpeg(["-f", "concat", "-safe", "0", "-i", str(lst),
                         "-c", "copy", str(out_file)])

    asyncio.run(run())
