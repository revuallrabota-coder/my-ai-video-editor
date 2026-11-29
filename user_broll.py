"""Place explicitly described source clips over confirmed speech, never concatenate them."""
import re
from pathlib import Path
from speech_review import _retake_key

def plan_inserts(specs,words,duration):
    keys=[_retake_key(w[2]) for w in words]
    slots=[]
    missing=[]
    for spec in specs:
        path,phrase,length,source_start=spec[:4]
        if phrase.lower()=="авто":
            # Prefer a spoken invitation to show details. Never place an
            # unidentified source clip at an arbitrary point in the speech.
            priority=("вблизи","крупным планом","покажу","посмотрите","цвета","оттенки","кисточка","консистенция")
            matches=[]
            for candidate in priority:
                anchor=[_retake_key(w) for w in candidate.split()]
                matches=[i for i in range(len(keys)-len(anchor)+1) if keys[i:i+len(anchor)]==anchor]
                if matches:break
            if not matches:
                matches=[i for i,k in enumerate(keys) if k.startswith(("цвет","оттен","флакон","кист","консистен","гел","лак"))]
        else:
            anchor=[_retake_key(w) for w in phrase.split() if _retake_key(w)]
            matches=[i for i in range(len(keys)-len(anchor)+1) if anchor and keys[i:i+len(anchor)]==anchor]
        if not matches and phrase.lower()!="авто":
            # Topic wording may be inflected: match meaningful word stems.
            wanted=[_retake_key(w)[:4] for w in phrase.split() if len(_retake_key(w))>=4]
            matches=[i for i,k in enumerate(keys) if any(k.startswith(w) for w in wanted)]
        if not matches:
            missing.append(phrase);continue
        t=max(0.,float(words[matches[0]][0]))
        for match in matches:
            candidate=max(0.,float(words[match][0]))
            if candidate+length<=duration and all(candidate>=b+1 or candidate+length+1<=a for a,b,*_ in slots):
                t=candidate
                break
        # Multiple clips on the same anchor play in sequence, not over each other.
        for a,b,*_ in sorted(slots):
            if t<b and t+length>a:t=b+1 if b+1+length<=duration else b
        end=min(float(duration),t+length)
        if end-t<.5:
            missing.append(phrase);continue
        slots.append((t,end,Path(path),source_start,phrase))
    return sorted(slots),missing

def render_inserts(base,output,specs,words,quality):
    from telegram_editor import duration_and_audio,execute
    from export_profiles import get_export_profile
    duration,_=duration_and_audio(base)
    prepared=[];visual_missing=[]
    for spec in specs:
        path,phrase,length,source_start=spec[:4]
        visual=spec[4] if len(spec)>4 else None
        count=max(1,min(6,int(spec[5]))) if len(spec)>5 else 1
        source_duration,_=duration_and_audio(path)
        if visual:
            from visual_broll import choose_visual_starts
            starts=choose_visual_starts(path,visual,length,source_duration,count)
        else:
            starts=[source_start+i*length for i in range(count)
                    if source_start+i*length+0.5<=source_duration]
        if len(starts)<count:
            visual_missing.append(phrase+f" (подходящих фрагментов {len(starts)} из {count})")
        for start in starts:
            prepared.append((path,phrase,length,start))
    slots,missing=plan_inserts(prepared,words,duration)
    missing.extend(visual_missing)
    if not slots:return base,0,missing
    p=get_export_profile(quality)
    args=["ffmpeg","-hide_banner","-loglevel","error","-y","-threads","2","-i",str(base)]
    filters=["[0:v]setpts=PTS-STARTPTS[v0]"]
    rendered=0
    for start,end,path,source_start,phrase in slots:
        source_duration,_=duration_and_audio(path)
        length=min(end-start,source_duration-source_start)
        if length<.5:
            missing.append(phrase);continue
        rendered+=1
        i=rendered
        args+=["-ss",f"{source_start:.3f}","-t",f"{length:.3f}","-threads","2","-i",str(path)]
        # Full-frame silent cutaway; preserve the main audio and timeline.
        filters.append(f"[{i}:v]setpts=PTS-STARTPTS,fps=30,scale={p.dimensions}:force_original_aspect_ratio=increase,crop={p.dimensions},setsar=1,format=yuv420p,setpts=PTS+{start:.3f}/TB[b{i}]")
        filters.append(f"[v{i-1}][b{i}]overlay=0:0:eof_action=pass:repeatlast=0:enable='gte(t,{start:.3f})*lt(t,{start+length:.3f})'[v{i}]")
    if not rendered:return base,0,missing
    args+=["-filter_complex_threads","1","-filter_complex",";".join(filters),
           "-map",f"[v{rendered}]","-map","0:a?","-c:a","copy","-c:v","libx264",
           "-preset","veryfast","-crf","15","-threads","2","-pix_fmt","yuv420p",
           "-movflags","+faststart",str(output)]
    execute(args)
    return output,rendered,missing
