"""Local, full-band neural speech cleanup before transcription and montage."""
from __future__ import annotations
import os
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

def _run(args, timeout=300):
    subprocess.run([str(a) for a in args],check=True,capture_output=True,timeout=timeout)

def enhance_source_voice(source: Path):
    """DeepFilterNet at original speed, preserve original video and duration.
    Never replace source with an empty or badly truncated audio track.
    """
    binary=os.environ.get("DEEP_FILTER_BIN") or shutil.which("deep-filter")
    if not binary or not Path(binary).is_file():
        raise RuntimeError("Нейросетевая очистка голоса недоступна на сервере. Монтаж с необработанным звуком не отправляю.")
    source=Path(source)
    with tempfile.TemporaryDirectory(prefix="voice_cleanup_",dir=source.parent) as tmp:
        root=Path(tmp)
        dry=root/"speech.wav"
        outdir=root/"enhanced"
        outdir.mkdir()
        common=["ffmpeg","-hide_banner","-loglevel","error","-y"]
        _run(common+["-i",source,"-map","0:a:0","-vn","-ac","1","-ar","48000","-af","highpass=f=65","-c:a","pcm_s16le",dry])
        with wave.open(str(dry),"rb") as audio:
            frames=audio.getnframes()
            rate=audio.getframerate()
        duration=frames/rate
        if duration<=0:raise ValueError("В исходнике нет звука.")
        padded=root/"speech-padded.wav"
        _run(common+["-i",dry,"-af","apad=pad_dur=0.25","-c:a","pcm_s16le",padded])
        _run([binary,"-D","-a","30","-o",outdir,padded],timeout=1200)
        outputs=list(outdir.glob("*.wav"))
        if len(outputs)!=1:raise RuntimeError("Нейросеть не создала одну очищенную дорожку.")
        cleaned=root/"neural-pcm.wav"
        _run(common+["-i",outputs[0],"-c:a","pcm_s16le",cleaned])
        with wave.open(str(cleaned),"rb") as audio:
            if audio.getframerate()!=48000 or audio.getnchannels()!=1 or audio.getnframes()<frames-4800:
                raise RuntimeError("Нейросеть вернула некорректную длительность звука.")
            import array
            peak=0
            while True:
                chunk=audio.readframes(48000)
                if not chunk:break
                samples=array.array("h",chunk)
                if samples:peak=max(peak,max(abs(x) for x in samples))
            if peak<32:raise RuntimeError("Нейросеть вернула почти пустую речь.")
        target=root/"clean-source.mp4"
        # Keep processing gentle: restore presence, don't amplify room rumble.
        eq=("apad,atrim=duration="+f"{duration:.6f}"+","
            "highpass=f=75,equalizer=f=240:t=q:w=0.9:g=-3,"
            "equalizer=f=2900:t=q:w=1:g=3.5,"
            "highshelf=f=5200:g=2,alimiter=limit=0.89:level=0:latency=1")
        _run(common+["-i",source,"-i",cleaned,"-map","0:v:0","-map","1:a:0",
                     "-c:v","copy","-af",eq,"-c:a","aac","-b:a","192k",
                     "-movflags","+faststart",target],timeout=600)
        if target.stat().st_size<1000:raise RuntimeError("Не удалось сохранить очищенный голос.")
        os.replace(target,source)
