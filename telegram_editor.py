"""Одноразовый Telegram-видеомонтажёр для GitHub Actions.

Workflow запускается вручную. После появления запущенного задания
владелец отправляет видео в чат с ботом. Видео обрабатывается один раз,
результат возвращается в тот же чат, после чего программа завершается.

Секреты загружаются только из переменных окружения GitHub Actions.
Никаких токенов и видео в Git-репозиторий не записывается.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from telethon import TelegramClient, events


LOG = logging.getLogger("editor")
MAX_BYTES = 1024 * 1024 * 1024  # 1 GiB
MAX_SECONDS = 600  # общий лимит проекта: 10 минут
WAIT_SECONDS = 900
SIZE = "720:1280"  # тестовая версия: разумный размер для бесплатного CPU
DEFAULT_COLOR = "#E8A0C0"


@dataclass
class Segment:
    start: float
    end: float


def _safe_process_memory(pid: int) -> str:
    """Best-effort ffmpeg resource counters without filenames or private inputs."""
    try:
        status=Path(f"/proc/{pid}/status").read_text(errors="replace")
        used=next((line.split(":")[1].strip() for line in status.splitlines()
                   if line.startswith("VmRSS:")),"?")
        with open("/proc/meminfo",encoding="ascii") as handle:
            avail=next((line.split(":")[1].strip() for line in handle
                        if line.startswith("MemAvailable:")),"?")
        disk=shutil.disk_usage(tempfile.gettempdir())
        return f"rss={used},mem_available={avail},disk_free_mb={disk.free//1048576}"
    except (OSError,ValueError):
        return "resource counters unavailable"


def execute(command: Sequence[str], *, allow_failure: bool = False) -> subprocess.CompletedProcess:
    """Report FFmpeg liveness to GitHub every 30 seconds.

    Previously subprocess.run(capture_output=True) could be silent for tens of
    minutes. A killed GitHub runner then left absolutely no diagnostic trace.
    Do not log command arguments or local user-file paths.
    """
    cmd=list(command)
    name=Path(cmd[0]).name if cmd else "subprocess"
    started=time.monotonic()
    process=subprocess.Popen(
        cmd,stdout=subprocess.PIPE,stderr=subprocess.PIPE,
        text=True,encoding="utf-8",errors="replace",
    )
    while True:
        try:
            stdout,stderr=process.communicate(timeout=30)
            break
        except subprocess.TimeoutExpired:
            elapsed=round(time.monotonic()-started)
            LOG.warning("Media process still active: %s after %ss (%s)",
                        name,elapsed,_safe_process_memory(process.pid))
            # A single stuck encoding pass should never consume the entire
            # GitHub Actions 90-minute limit without an actionable error.
            if elapsed>25*60:
                process.kill()
                process.communicate()
                raise TimeoutError(
                    f"{name}: одна операция длится более 25 минут; "
                    "смотри последние замеры памяти и диска в журнале GitHub."
                )
    result=subprocess.CompletedProcess(cmd,process.returncode,stdout,stderr)
    if result.returncode != 0 and not allow_failure:
        # FFmpeg stderr can explain codec/filter/OOM errors. It never includes
        # environment secrets because arguments are deliberately not logged.
        tail=(stderr or "").strip()[-1400:]
        LOG.error("Media process %s exited %s after %.1fs: %s",
                  name,result.returncode,time.monotonic()-started,tail)
        raise RuntimeError(
            "Не удалось обработать видео: ошибка "+name+
            f" (код {result.returncode}). Проверь последние строки журнала."
        )
    LOG.info("Media process %s completed in %.1fs",name,time.monotonic()-started)
    return result


def media_info(path: Path) -> dict:
    result = execute([
        "ffprobe", "-v", "error", "-show_format", "-show_streams",
        "-of", "json", str(path),
    ])
    return json.loads(result.stdout)


def duration_and_audio(path: Path) -> tuple[float, bool]:
    data = media_info(path)
    duration = float(data.get("format", {}).get("duration", 0))
    has_video = any(s.get("codec_type") == "video" for s in data.get("streams", []))
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    if not has_video or duration <= 0:
        raise ValueError("В файле не найдена корректная видеодорожка.")
    if duration > MAX_SECONDS:
        raise ValueError("Видео должно быть не длиннее 10 минут.")
    return duration, has_audio


def parse_silences(stderr: str, duration: float) -> list[Segment]:
    gaps: list[Segment] = []
    start = None
    for line in stderr.splitlines():
        match_start = re.search(r"silence_start:\s*([0-9.]+)", line)
        if match_start:
            start = float(match_start.group(1))
        match_end = re.search(r"silence_end:\s*([0-9.]+)", line)
        if match_end and start is not None:
            end = float(match_end.group(1))
            if end - start >= 0.65:
                gaps.append(Segment(max(0.0, start), min(duration, end)))
            start = None
    if start is not None:
        gaps.append(Segment(max(0.0, start), duration))
    return gaps


def ranges_to_keep(silences: list[Segment], duration: float) -> list[Segment]:
    """Убирает только длительные тихие промежутки, с запасом для дыхания."""
    removed: list[Segment] = []
    for gap in silences:
        a = max(0.0, gap.start + 0.18)
        b = min(duration, gap.end - 0.18)
        if b - a >= 0.35:
            removed.append(Segment(a, b))
    removed.sort(key=lambda s: s.start)
    kept: list[Segment] = []
    cursor = 0.0
    for gap in removed:
        if gap.start > cursor + 0.28:
            kept.append(Segment(cursor, gap.start))
        cursor = max(cursor, gap.end)
    if duration - cursor > 0.28:
        kept.append(Segment(cursor, duration))
    if not kept:
        return [Segment(0.0, duration)]
    kept_duration = sum(x.end - x.start for x in kept)
    # Если распознавание тишины ошибочно сочло почти всё видео тишиной,
    # не превращаем исходное выступление в пару секунд.
    if kept_duration < duration * 0.35 or len(kept) > 85:
        return [Segment(0.0, duration)]
    return kept


def get_speech_keep_ranges(
    words: Sequence[tuple[float,float,str]],
    duration: float, mode: str = "tight",
) -> list[Segment]:
    """Remove actual between-word pauses, even with noisy room sound.

    Word boundaries from Whisper are more reliable for talking-head reels
    than a fixed dB threshold on a noisy nail-salon recording. Leave short
    natural breaths, protect both sides of every word, and avoid jumpy 0.1s
    fragments. The original speech is NEVER deleted or time-stretched here;
    playback speed is handled separately by atempo.
    """
    if mode not in ("off","gentle","balanced","tight"):
        raise ValueError("Неверная настройка удаления пауз.")
    duration=float(duration)
    if duration<=0:
        raise ValueError("Некорректная длительность.")
    if mode=="off":
        return [Segment(0.0,duration)]
    if not words:
        raise ValueError("Нет распознанной речи. Не отправляю простую склейку вместо разговорного монтажа.")
    threshold,pad={
        "gentle":(.85,.24),
        "balanced":(.52,.16),
        "tight":(.32,.11),
    }[mode]
    ordered=sorted(
        (max(0.,float(a)),min(duration,float(b))) for a,b,t in words
        if b>a and str(t).strip() and a<duration
    )
    if not ordered:
        raise ValueError("Нет корректных таймкодов речи.")
    # Merge overlapping speech windows so we never cut inside a word.
    merged=[]
    for a,b in ordered:
        if merged and a<=merged[-1][1]:
            merged[-1]=(merged[-1][0],max(merged[-1][1],b))
        else:
            merged.append((a,b))
    removals=[]
    if merged[0][0]>threshold:
        removals.append((0.0,max(0.,merged[0][0]-pad)))
    for (_,last_end),(next_start,_) in zip(merged,merged[1:]):
        gap=next_start-last_end
        if gap>=threshold and gap>2*pad+.08:
            removals.append((last_end+pad,next_start-pad))
    if duration-merged[-1][1]>threshold:
        removals.append((min(duration,merged[-1][1]+pad),duration))
    kept=[]
    cursor=0.0
    for left,right in removals:
        if left>cursor:
            kept.append(Segment(cursor,left))
        cursor=max(cursor,right)
    if duration>cursor:
        kept.append(Segment(cursor,duration))
    if not kept:
        raise ValueError("Не осталось подтверждённой речи для монтажа.")
    return kept



def exclude_speech_repeats(ranges: Sequence[Segment], cuts: Sequence[tuple[float,float]]) -> list[Segment]:
    """Subtract source retakes from both audio and video selection."""
    result=list(ranges)
    for left,right in sorted(cuts):
        if right<=left:
            continue
        next_ranges=[]
        for seg in result:
            if right<=seg.start or left>=seg.end:
                next_ranges.append(seg)
                continue
            if left>seg.start:
                next_ranges.append(Segment(seg.start,left))
            if right<seg.end:
                next_ranges.append(Segment(right,seg.end))
        result=next_ranges
    if not result:
        raise ValueError("После удаления повторов не осталось видео.")
    return result


def get_keep_ranges(path: Path, duration: float, has_audio: bool) -> list[Segment]:
    if not has_audio:
        return [Segment(0.0, duration)]
    result = execute([
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
        "-vn", "-af", "silencedetect=noise=-32dB:d=0.65",
        "-f", "null", "-",
    ], allow_failure=True)
    return ranges_to_keep(parse_silences(result.stderr, duration), duration)


def audio_filterchain(profile: str) -> str:
    """Без платных API: чистка фона, сглаживание скачков и громкость речи.

    balanced — бережно, по умолчанию; strong — более агрессивно;
    off — пропуск любых эффектов (сохранение оригинальной дорожки).
    """
    if profile == "off":
        return ""
    if profile == "balanced":
        return (
            "aresample=48000,highpass=f=85,lowpass=f=14500,"
            "afftdn=nr=18:nf=-40:tn=1:ad=0.8,"
            "equalizer=f=220:t=q:w=0.9:g=-2,"
            "equalizer=f=3200:t=q:w=0.9:g=2.5,"
            "acompressor=threshold=0.09:ratio=2.2:attack=12:release=150:makeup=1,"
            "loudnorm=I=-16:TP=-2:LRA=7,aresample=48000,"
            "alimiter=limit=0.85:level=0:latency=1"
        )
    if profile == "neural_post":
        return (
            "aresample=48000,acompressor=threshold=0.10:ratio=2:attack=15:release=150:makeup=1,"
            "loudnorm=I=-16:TP=-2:LRA=7,aresample=48000,"
            "alimiter=limit=0.89:level=0:latency=1"
        )
    if profile == "strong":
        return (
            "aresample=48000,highpass=f=100,lowpass=f=12500,"
            "afftdn=nr=26:nf=-37:tn=1:ad=0.85,"
            "equalizer=f=250:t=q:w=0.9:g=-3,"
            "equalizer=f=3200:t=q:w=0.9:g=3,"
            "acompressor=threshold=0.075:ratio=2.8:attack=10:release=160:makeup=1,"
            "loudnorm=I=-16:TP=-2:LRA=7,aresample=48000,"
            "alimiter=limit=0.85:level=0:latency=1"
        )
    raise ValueError("Неизвестный режим улучшения звука.")


def base_video(
    path: Path, output: Path, ranges: list[Segment], has_audio: bool,
    audio_profile: str = "balanced",
    speed: float = 1.0,
    filter_style: str = "none",
    quality: str = "high",
    intermediate: bool = False,
) -> None:
    """Собрать видео без потерь от лишнего сжатия на промежуточном этапе."""
    from export_profiles import get_export_profile
    profile = get_export_profile(quality)
    if not 0.8 <= speed <= 1.5:
        raise ValueError("Скорость должна быть от 0.8 до 1.5.")
    from video_filters import video_filter_chain
    extra_filters = video_filter_chain(filter_style)

    if not ranges:
        raise ValueError("Не осталось фрагментов речи для монтажа.")
    # A moved hook is rendered in chronological groups, then concatenated
    # in the requested order. Keep the normal one-stream path for each group.
    if any(a.end>b.start+.0001 for a,b in zip(ranges,ranges[1:])):
        groups=[]
        for item in ranges:
            if not groups or groups[-1][-1].end>item.start+.0001:groups.append([])
            groups[-1].append(item)
        with tempfile.TemporaryDirectory(prefix="ordered_hook_") as tmp:
            folder=Path(tmp)
            files=[]
            for i,group in enumerate(groups):
                part=folder/f"part-{i}.mp4"
                base_video(path,part,group,has_audio,audio_profile,speed,filter_style,quality,intermediate)
                files.append(part)
            manifest=folder/"parts.txt"
            manifest.write_text("".join(f"file '{part.name}'\n" for part in files),encoding="utf-8")
            execute(["ffmpeg","-hide_banner","-loglevel","error","-y","-f","concat","-safe","0","-i",str(manifest),
                     "-map","0:v:0","-map","0:a?","-c","copy","-movflags","+faststart",str(output)])
        return
    # A filtergraph with a separate trim/atrim branch for every pause-cut
    # queues full-resolution frames in multiple branches. On the hosted
    # runner that allowed FFmpeg RSS to grow beyond 7 GB in 30 seconds.
    # Select only the required frames/samples from ONE decoded stream.
    selection = "+".join(
        f"gte(t,{fragment.start:.3f})*lt(t,{fragment.end:.3f})"
        for fragment in ranges
    )
    LOG.info("Single-stream edit decision, %d speech segments, %s export",
             len(ranges), profile.name)
    filters: list[str] = [
        "[0:v]setpts=PTS-STARTPTS,fps=30,"
        f"select='{selection}',setpts=N/(30*TB)[vjoined]"
    ]
    if has_audio:
        filters.append(
            "[0:a]asetpts=PTS-STARTPTS,"
            f"aselect='{selection}',asetpts=N/SR/TB[ajoined]"
        )

    video_source = "[vjoined]"
    audio_source = "[ajoined]"
    if abs(speed - 1.0) > 0.001:
        filters.append(f"{video_source}setpts=(PTS-STARTPTS)/{speed:.3f}[vtempo]")
        video_source = "[vtempo]"
        if has_audio:
            filters.append(f"{audio_source}atempo={speed:.3f}[atempo]")
            audio_source = "[atempo]"

    if has_audio:
        sound_filters = audio_filterchain(audio_profile)
        if sound_filters:
            filters.append(f"{audio_source}{sound_filters}[aclean]")
            audio_source = "[aclean]"

    video_filters = (
        f"scale={profile.dimensions}:force_original_aspect_ratio=decrease:flags=lanczos,"
        f"pad={profile.dimensions}:(ow-iw)/2:(oh-ih)/2:color=0x1a1426,"
        "setsar=1,fps=30"
    )
    if extra_filters:
        video_filters += "," + extra_filters
    video_filters += ",format=yuv420p"
    filters.append(f"{video_source}{video_filters}[vout]")

    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "2", "-i", str(path),
        "-filter_complex_threads", "1",
        "-filter_threads", "2",
        "-filter_complex", ";".join(filters),
        "-map", "[vout]", "-c:v", "libx264", "-preset", profile.preset,
        "-threads", "2",
        "-crf", str(min(12, profile.crf) if intermediate else profile.crf),
        "-pix_fmt", "yuv420p",
    ]
    if has_audio:
        args.extend(["-map", audio_source, "-c:a", "aac", "-b:a", profile.audio_bitrate])
    else:
        args.append("-an")
    args.extend(["-movflags", "+faststart", str(output)])
    execute(args)


def ass_time(seconds: float) -> str:
    centiseconds = max(0, int(seconds * 100))
    hours, rem = divmod(centiseconds, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02}:{secs:02}.{cs:02}"


def clean_ass_text(word: str) -> str:
    # Не даём тексту речи превратиться в управляющие ASS-теги.
    return word.replace("\\", "").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def ass_color(hex_color: str) -> str:
    if not re.fullmatch(r"#[0-9a-fA-F]{6}", hex_color):
        hex_color = DEFAULT_COLOR
    rgb = hex_color[1:]
    return f"&H{rgb[4:6]}{rgb[2:4]}{rgb[0:2]}&".upper()


def transcribe_words(
    video_path: Path,
    model_size: str = "small",
    language: str = "ru",
) -> list[tuple[float, float, str]]:
    """Более точная расшифровка речи для предварительной проверки.

    В отличие от старой base-модели: small/medium, подсказка русского
    языка и предварительная очистка аудио перед распознаванием.
    Только локальное распознавание: никаких внешних платных API.
    """
    from functools import lru_cache
    from faster_whisper import WhisperModel

    if model_size not in ("tiny", "base", "small", "medium"):
        raise ValueError("Поддерживаются модели tiny, base, small и medium.")
    if language not in ("ru", "auto"):
        raise ValueError("Язык может быть ru или auto.")

    @lru_cache(maxsize=2)
    def load_model(name: str):
        return WhisperModel(name, device="cpu", compute_type="int8")

    duration, has_audio = duration_and_audio(video_path)
    if not has_audio:
        return []

    with tempfile.TemporaryDirectory(prefix="recognition_") as tmp:
        cleaned = Path(tmp) / "speech.wav"
        # Для распознавания используем очищенную дорожку, но
        # исходная речь в готовом видео сохраняется, не заменяется.
        execute([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000",
            "-af", "highpass=f=80,lowpass=f=7500,afftdn=nr=10:nf=-40",
            "-c:a", "pcm_s16le", str(cleaned),
        ])
        LOG.info("Whisper %s, язык=%s: распознавание речи", model_size, language)
        model = load_model(model_size)
        def recognize(path, vad):
            segments, _ = model.transcribe(
                str(path), language=None if language == "auto" else language,
                beam_size=5, best_of=5, vad_filter=vad,
                **({"vad_parameters":{"min_silence_duration_ms":450}} if vad else {}),
                word_timestamps=True, condition_on_previous_text=False,
                no_speech_threshold=0.6,
            )
            result=[]
            for segment in segments:
                if not vad and getattr(segment,"no_speech_prob",0)>0.6 and getattr(segment,"avg_logprob",-1)<-0.8:
                    continue
                if segment.words:
                    for token in segment.words:
                        word=clean_ass_text(token.word)
                        if word and token.end>token.start:
                            result.append((float(token.start),float(token.end),word))
                elif segment.text.strip() and segment.end>segment.start:
                    result.append((float(segment.start),float(segment.end),clean_ass_text(segment.text)))
            return result
        result=recognize(cleaned,True)
        if not result:
            # Do not let an over-aggressive denoiser or speech detector
            # discard a quiet original. Use an unfiltered, gain-adjusted copy
            # for recognition only; never fabricate captions for digital silence.
            import wave
            import numpy as np
            raw=Path(tmp)/"original-speech.wav"
            execute(["ffmpeg","-v","error","-y","-i",str(video_path),
                     "-vn","-ac","1","-ar","16000","-c:a","pcm_s16le",str(raw)])
            with wave.open(str(raw),"rb") as wav:
                samples=np.frombuffer(wav.readframes(wav.getnframes()),dtype="<i2").astype(np.float32)
            peak=float(np.max(np.abs(samples))) if len(samples) else 0.
            LOG.info("Speech fallback: original audio peak %.1f / 32768",peak)
            if peak>=32:
                gain=min(20.,max(1.,16000./peak))
                fallback=raw
                if gain>1.05:
                    fallback=Path(tmp)/"amplified.wav"
                    execute(["ffmpeg","-v","error","-y","-i",str(raw),
                             "-af",f"volume={gain:.4f}","-c:a","pcm_s16le",str(fallback)])
                LOG.info("Speech fallback: unfiltered audio, gain %.2f, VAD on",gain)
                result=recognize(fallback,True)
                if not result:
                    LOG.info("Speech fallback: VAD off; transcript requires review")
                    result=recognize(fallback,False)
        # Убираем явные дубли по почти одинаковым временным отметкам.
        deduplicated = []
        for item in result:
            if deduplicated and abs(item[0]-deduplicated[-1][0]) < 0.035 and item[2] == deduplicated[-1][2]:
                continue
            deduplicated.append(item)
        LOG.info("Распознано слов/фраз: %d", len(deduplicated))
        return deduplicated


def write_ass(
    video_path: Path, output_ass: Path, color: str,
    style: str = "signature", hook: str = "",
    caption_position: str = "middle", font_profile: str = "elegant",
    words_override: list[tuple[float, float, str]] | None = None,
    caption_animation: str = "word_pop",
    hook_position: str = "start",
    small_font_profile: str = "modern",
    caption_variant: str = "editorial",
    background_style: str = "occasional",
    animation_style: str = "float",
    top_title: str = "",
    top_title_mode: str = "auto",
    subject_side: str = "center",
) -> int:
    words = words_override if words_override is not None else transcribe_words(video_path)
    from reels_effects import add_hook_to_ass
    from top_video_title import append_top_title

    def save_subtitles(content: str, *, placement: str | None = None) -> int:
        seconds, _ = duration_and_audio(video_path)
        accent_color = (
            "#F0443E" if style == "contrast" and color == "auto" else
            "#FFFFFF" if style == "classic" and color == "auto" else color
        )
        complete = add_hook_to_ass(
            content, hook, position=hook_position if placement is None else placement,
            duration=seconds,
            color=accent_color, font_profile=font_profile,
            y_center=(290 if top_title.strip()
                      and top_title_mode in ("intro","always") else 202),
        )
        complete = append_top_title(
            complete, top_title, top_title_mode,
            seconds, color=accent_color,
            studio_scene=(caption_position=="studio"),
        )
        output_ass.write_text(complete, encoding="utf-8")
        return sum(line.startswith("Dialogue: ") for line in complete.splitlines())


    if style == "reference_dynamic" or caption_animation == "reference_dynamic":
        from reference_cascade_captions import build_reference_cascade_ass
        content, count = build_reference_cascade_ass(
            words, color=color,
            caption_position=caption_position, font_profile=font_profile,
            small_font_profile=small_font_profile,
            caption_variant=caption_variant,
            background_style=background_style,
            animation_style=animation_style,
            intro_animated=(top_title_mode=="auto"),
            intro_title=hook if hook_position in ("start","both") else "",
            subject_side=subject_side,
        )
        # The giant intro already displays the starting hook; avoid duplication.
        return save_subtitles(
            content,
            placement=("end" if hook_position in ("end","both") else "off")
                if top_title_mode=="auto" else hook_position,
        )

    if caption_animation == "word_pop":
        from word_captions import build_word_pop_ass
        content, count = build_word_pop_ass(
            words, style=style, color=color, hook="",
            caption_position=caption_position, font_profile=font_profile,
        )
        return save_subtitles(content)
    if caption_animation != "phrase_float":
        raise ValueError("Неизвестная анимация субтитров.")

    if style == "signature":
        from signature_captions import build_signature_ass
        content, count = build_signature_ass(
            words, color=color, hook="",
            caption_position=caption_position, font_profile=font_profile,
        )
        return save_subtitles(content)
    if style == "contrast":
        from contrast_captions import build_contrast_ass
        content, count = build_contrast_ass(
            words, hook="", accent_color=color,
            caption_position=caption_position, font_profile=font_profile,
        )
        return save_subtitles(content)
    if style != "classic":
        raise ValueError("Неизвестный стиль субтитров.")

    header = (
        "[Script Info]\nScriptType: v4.00+\nPlayResX: 720\nPlayResY: 1280\n"
        "WrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour,"
        " OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut,"
        " ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow,"
        " Alignment, MarginL, MarginR, MarginV, Encoding\n"
        "Style: Main,DejaVu Sans,50,&H00FFFFFF,&H000000FF,"
        "&H002C1739,&H80000000,1,0,0,0,100,100,0,0,1,3,2,2,55,55,235,1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    active_color = ass_color(color)
    events = []
    groups = []
    group = []
    for word in words:
        if group and (len(group) >= 4 or word[1] - group[0][0] > 2.2
                      or sum(len(w[2]) for w in group) > 23):
            groups.append(group)
            group = []
        group.append(word)
    if group:
        groups.append(group)

    for group in groups:
        for idx, (start, end, word) in enumerate(group):
            next_start = group[idx+1][0] if idx+1 < len(group) else group[-1][1]
            shown_until = max(end, next_start)
            if shown_until <= start:
                continue
            text = []
            for j, (_, _, token) in enumerate(group):
                if j == idx:
                    text.append(r"{\c" + active_color + r"\fscx110\fscy110}" + token + r"{\r}")
                else:
                    text.append(token)
            line = " ".join(text)
            events.append(
                f"Dialogue: 0,{ass_time(start)},{ass_time(shown_until)},"
                f"Main,,0,0,0,,{line}\n"
            )
    return save_subtitles(header + "".join(events))


def burn_subtitles(
    input_path: Path, ass_path: Path, output_path: Path,
    quality: str = "high",
) -> None:
    from export_profiles import get_export_profile
    profile = get_export_profile(quality)
    args = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-threads", "2", "-i", str(input_path),
        "-filter_threads", "2", "-vf", f"ass={ass_path}",
        "-c:v", "libx264", "-preset", profile.preset,
        "-threads", "2", "-crf", str(profile.crf),
        "-pix_fmt", "yuv420p", "-c:a", "copy",
        "-movflags", "+faststart", str(output_path),
    ]
    execute(args)


def edit_video(
    original: Path, output: Path, mode: str, color: str,
    audio_profile: str = "balanced",
    subtitle_style: str = "signature",
    hook: str = "",
    speed: float = 1.0,
    filter_style: str = "none",
    caption_position: str = "middle",
    font_profile: str = "elegant",
    words_override: list[tuple[float, float, str]] | None = None,
    caption_animation: str = "word_pop",
    sound_effects: str = "off",
    emoji_mode: str = "off",
    hook_position: str = "start",
    quality: str = "high",
    subtitle_delay: float = 0.0,
    small_font_profile: str = "modern",
    caption_variant: str = "editorial",
    background_style: str = "occasional",
    animation_style: str = "float",
    subtitle_sfx: str = "off",
    insert_style: str = "off",
    insert_density: str = "balanced",
    insert_sound: str = "on",
    private_assets = None,
    top_title: str = "",
    top_title_mode: str = "auto",
    pause_removal: str = "tight",
    subject_layout: str = "standard",
    talk_scene: str = "off",
    guide_effect: str = "off",
    repeat_cuts: Sequence[tuple[float,float]] = (),
    user_inserts=(),
    revision_dir=None,
    intro_bounds=None,
    caption_words_override=None,
) -> dict:
    from reels_effects import apply_effects, validate_effects
    from speech_review import map_words_to_ranges, shift_word_timestamps
    validate_effects(sound_effects, emoji_mode, hook_position)
    from portrait_caption_layer import check_layout
    subject_layout = check_layout(subject_layout)
    from talking_scene_styles import validate_talk_scene, render_scene, append_scene_ornaments
    talk_scene = validate_talk_scene(talk_scene)

    duration, has_audio = duration_and_audio(original)
    ranges = ([Segment(0.0, duration)] if mode == "captions"
              else get_speech_keep_ranges(words_override,duration,pause_removal)
              if words_override is not None
              else get_keep_ranges(original,duration,has_audio))
    if repeat_cuts:
        ranges=exclude_speech_repeats(ranges,repeat_cuts)
    if intro_bounds:
        from speech_review import move_ranges_first
        ranges=move_ranges_first(ranges,intro_bounds)
    with tempfile.TemporaryDirectory(prefix="editor_") as directory:
        folder=Path(directory)
        work = folder / "joined.mp4"
        staged = folder / "with_subtitles.mp4"
        base_video(
            original, work, ranges, has_audio,
            audio_profile=audio_profile, speed=speed, filter_style=filter_style,
            quality=quality, intermediate=True,
        )
        words = (
            map_words_to_ranges(caption_words_override if caption_words_override is not None else words_override, ranges, speed)
            if words_override is not None else
            (transcribe_words(work) if has_audio and mode != "cuts" else [])
        )
        work_duration, _ = duration_and_audio(work)
        user_count,user_missing=0,[]
        if user_inserts:
            from user_broll import render_inserts
            work,user_count,user_missing=render_inserts(work,folder/"user_cutaways.mp4",user_inserts,words,quality)
        words = shift_word_timestamps(words, subtitle_delay, work_duration)
        video_for_titles = work
        if talk_scene != "off":
            video_for_titles = folder / "talking_canvas.mp4"
            render_scene(work, video_for_titles, talk_scene, quality=quality)
        subtitle_events = 0
        if mode != "cuts" and has_audio:
            from portrait_caption_layer import choose_text_side
            subject_side = choose_text_side(work) if talk_scene == "off" and subject_layout == "beside" else "center"
            ass = folder / "captions.ass"
            subtitle_events = write_ass(
                work, ass, color, style=subtitle_style, hook=hook,
                caption_position="studio" if talk_scene!="off" else caption_position,
                font_profile=font_profile,
                words_override=words, caption_animation=caption_animation,
                hook_position=hook_position,
                small_font_profile=small_font_profile,
                caption_variant=caption_variant,
                background_style=background_style,
                animation_style=animation_style,
                top_title=top_title, top_title_mode=top_title_mode,
                subject_side=subject_side,
            )
            if subtitle_events:
                if talk_scene!="off" and insert_style!="off":
                    append_scene_ornaments(ass, words, talk_scene)
                burn_subtitles(video_for_titles, ass, staged, quality=quality)
                if talk_scene=="off" and subject_layout != "standard":
                    from portrait_caption_layer import protect_subject
                    masked = folder / "foreground_protected.mp4"
                    protect_subject(work, staged, masked, quality=quality)
                    staged = masked
            else:
                video_for_titles.replace(staged)
        else:
            video_for_titles.replace(staged)

        # Звуковые акценты и эмодзи накладываются только после одобрения
        # слов, чтобы не менять тайминги подписи и не заглушить речь.
        effect_stats=apply_effects(
            staged, output, words,
            sound=sound_effects, emoji=emoji_mode,
            caption_position="top" if talk_scene!="off" else caption_position,
            quality=quality,
            caption_sound=subtitle_sfx,
            # Studio styles use their own floating picture inserts from real
            # footage, rather than giant white legacy full-screen cards.
            # Respect the user's explicit insert switch in every style.
            insert_style=insert_style,
            insert_density=insert_density,
            insert_sound=insert_sound,
            private_assets=private_assets,
            font_profile=font_profile, small_font_profile=small_font_profile,
            animation_style=animation_style,
            studio_mode=(talk_scene!="off"),
            studio_scene=talk_scene,
            guide_effect=guide_effect,
            revision_dir=revision_dir,
            insert_source=(work if talk_scene!="off" else None),
        )
    return {
        "user_insert_count":user_count,"user_insert_missing":user_missing,
        "before": round(duration, 1),
        "after": round(sum(s.end-s.start for s in ranges) / speed, 1),
        "subtitle_events": subtitle_events,
        "subtitle_delay": round(subtitle_delay, 2),
        "talk_scene": talk_scene,
        "filter_applied": filter_style,
        **effect_stats,
    }

async def main() -> None:
    required = ["TELEGRAM_API_ID", "TELEGRAM_API_HASH", "TELEGRAM_BOT_TOKEN", "OWNER_TELEGRAM_ID"]
    if any(not os.environ.get(k) for k in required):
        raise RuntimeError(
            "Нужны четыре секрета GitHub Actions: "
            + ", ".join(k for k in required if not os.environ.get(k))
        )
    api_id = int(os.environ["TELEGRAM_API_ID"])
    api_hash = os.environ["TELEGRAM_API_HASH"]
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    owner_id = int(os.environ["OWNER_TELEGRAM_ID"])
    mode = os.environ.get("MONTAGE_MODE", "auto")
    color = os.environ.get("SUBTITLE_COLOR", DEFAULT_COLOR)
    audio_profile = os.environ.get("AUDIO_PROFILE", "balanced")
    audio_filterchain(audio_profile)  # early validation
    subtitle_style = os.environ.get("SUBTITLE_STYLE", "signature")
    if subtitle_style not in ("signature", "classic", "contrast"):
        raise ValueError("Неверный стиль субтитров.")
    hook = os.environ.get("HOOK_TEXT", "").strip()[:70]
    if mode not in ("auto", "captions", "cuts"):
        raise ValueError("Неподдерживаемый режим.")
    done = asyncio.Event()
    busy = False

    client = TelegramClient("telegram_editor_session", api_id, api_hash)
    await client.start(bot_token=token)
    try:
        LOG.info("Бот подключён. Ожидание нового видео владельца (%s секунд).", WAIT_SECONDS)

        @client.on(events.NewMessage(incoming=True))
        async def on_message(event):
            nonlocal busy
            if event.sender_id != owner_id or not event.is_private:
                return
            if event.raw_text and event.raw_text.strip().lower() in ("/start", "/help"):
                await event.respond(
                    "🎬 Чтобы смонтировать ролик, сначала запусти задание "
                    "«Монтаж через Telegram» в GitHub Actions. "
                    "Затем пришли сюда видео до 1 ГБ и длительностью до 10 минут."
                )
                return
            if busy or not event.file:
                return
            mime = (event.file.mime_type or "").lower()
            if not (mime.startswith("video/") or (event.file.name or "").lower().endswith((".mov",".mp4",".m4v"))):
                await event.respond("Пожалуйста, пришли видео MP4 или MOV.")
                return
            if event.file.size and event.file.size > MAX_BYTES:
                await event.respond("Видео больше 1 ГБ. Пришли файл поменьше.")
                return
            busy = True
            try:
                await event.respond("📥 Видео получено, загружаю и начинаю монтаж…")
                with tempfile.TemporaryDirectory(prefix="telegram_video_") as directory:
                    folder = Path(directory)
                    original = folder / ("source.mov" if "quicktime" in mime else "source.mp4")
                    result = folder / "reels_ready.mp4"
                    downloaded = await event.download_media(file=str(original))
                    if not downloaded or not original.exists():
                        raise RuntimeError("Telegram не передал исходный файл.")
                    if original.stat().st_size > MAX_BYTES:
                        raise ValueError("Файл больше 1 ГБ.")
                    await event.respond("✂️ Нарезаю видео и оформляю субтитры. Оригинальная речь сохранится.")
                    details = await asyncio.to_thread(
                        edit_video, original, result, mode, color, audio_profile,
                        subtitle_style, hook
                    )
                    await client.send_file(
                        event.chat_id, str(result), supports_streaming=True,
                        caption=(
                            "✅ Reels готов! 🎬\n"
                            f"Длительность: {details['before']} → {details['after']} сек.\n"
                            "Оригинальная речь сохранена."
                        ),
                    )
            except Exception as exc:
                LOG.exception("Монтаж завершился ошибкой")
                safe = str(exc) if isinstance(exc, ValueError) else "Монтаж не завершился. Открой журнал Actions."
                await event.respond("⚠️ " + safe[:300])
            finally:
                done.set()

        try:
            await asyncio.wait_for(done.wait(), timeout=WAIT_SECONDS)
        except asyncio.TimeoutError:
            LOG.info("Время ожидания нового видео закончилось. Завершаем задание.")
    finally:
        await client.disconnect()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main())
