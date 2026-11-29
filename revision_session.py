"""Owner-only intake for direct uploads and bounded post-export sound revisions."""
import json
import re
import time
from pathlib import Path
from montage_instructions import parse_direction, requested_insert_count, clip_number
from bot_api_editor import call_api,send_text

def keyboard(token,owner,text,rows):
    return call_api(token,"sendMessage",{"chat_id":owner,"text":text,
        "reply_markup":json.dumps({"keyboard":rows,"resize_keyboard":True,"one_time_keyboard":False},ensure_ascii=False)})

def messages(token,owner,min_id,seconds):
    deadline=time.monotonic()+seconds
    offset=None
    while time.monotonic()<deadline:
        args={"timeout":15,"limit":30,"allowed_updates":'["message"]'}
        if offset is not None:args["offset"]=offset
        for update in call_api(token,"getUpdates",args,timeout=35):
            offset=update["update_id"]+1
            m=update.get("message",{})
            if m.get("from",{}).get("id")==owner and m.get("chat",{}).get("id")==owner and m.get("chat",{}).get("type")=="private" and m.get("message_id",0)>min_id:
                yield str(m.get("text","")).strip()

def collect_local_roles(token,owner,clips,names=None):
    if len(clips)<=1:return clips,[]
    roles={1:None}
    listing="\n".join(f"{i}. {names[i-1] if names and i<=len(names) else p.name}" for i,p in enumerate(clips,1))
    selected=2
    prompt=keyboard(token,owner,"🎞️ Исходники получены. По умолчанию первое видео — основная речь. Если речь в другом файле, назначь его основным, а первое — вставкой.\n"+listing+
        "\nОпиши, что сделать с каждым дополнительным видео. Например: «Второе видео вставь после слов «покажу вблизи», покажи открытые флаконы». Или «Второе видео — продолжение речи».",
        [[f"Настроить монтаж видео {i}"] for i in range(1,len(clips)+1)]+[["Начать монтаж","Отмена"]])
    for text in messages(token,owner,prompt["message_id"],1800):
        s=text.lower().strip()
        if s in ("отмена","/cancel"):raise ValueError("Монтаж отменён.")
        if s in ("начать монтаж","готово","/montage"):
            pending=[i for i in range(2,len(clips)+1) if i not in roles]
            if pending:
                send_text(token,owner,"Сначала опиши назначение видео №"+", ".join(map(str,pending))+".")
                continue
            mains=[p for i,p in enumerate(clips,1) if roles.get(i) is None]
            if not mains:send_text(token,owner,"Оставь хотя бы одно основное видео.");continue
            call_api(token,"sendMessage",{"chat_id":owner,"text":"✅ Назначение видео сохранено. Начинаю обработку.","reply_markup":'{"remove_keyboard":true}'})
            return mains,[roles[i] for i in sorted(roles) if roles[i] is not None]
        choice=re.fullmatch(r"настроить монтаж видео\s+(\d{1,2})",s)
        if choice:
            selected=int(choice.group(1))
            if not 1<=selected<=len(clips):
                selected=2
                send_text(token,owner,"Такого номера видео нет.")
            else:send_text(token,owner,f"✏️ Видео №{selected}: опиши пожелания. Например «Нарежь несколько вставок с цветами гель-лаков» или «Продолжение речи».")
            continue
        if clip_number(text) is None and not s.startswith("/"):
            text=f"Видео {selected}: "+text
            s=text.lower().strip()
        m=re.fullmatch(r"(?:вставка|речь)\s+(\d{1,2})(?:\s+(.+))?",s)
        if m:
            index=int(m.group(1))
            direction=(index,"main" if s.startswith("речь") else "insert",m.group(2) or "авто",2.5,0.,None)
        else:direction=parse_direction(text)
        if not direction:
            send_text(token,owner,"Напиши, что сделать с конкретным видео, например «Вставка 2 вблизи».")
            continue
        index,role,anchor,length,start,visual=direction
        if not 1<=index<=len(clips):send_text(token,owner,"Такого номера видео нет.");continue
        count=requested_insert_count(text)
        if s.startswith("видео ") and "ориентир" in s and roles.get(index) and count==1:
            previous=roles[index]
            count=previous[5] if len(previous)>5 else 1
            if visual is None:visual=previous[4] if len(previous)>4 else None
        roles[index]=None if role=="main" else (clips[index-1],anchor,length,start,visual,count)
        pending=[i for i in range(2,len(clips)+1) if i not in roles]
        selected=pending[0] if pending else index
        send_text(token,owner,f"✅ Видео №{index}: "+("продолжение речи" if role=="main" else f"вставок до {count}, по {length:g} сек., ориентир «{anchor}».")+(f" Теперь настрой видео №{selected}." if pending else " Можно начать монтаж."))
    raise TimeoutError("Не указано назначение дополнительных видео за 30 минут.")

def parse_sound_revision(text,words,duration):
    """Return (start,end,strength) for all FX, not the original voice."""
    s=text.lower().replace("ё","е")
    if not re.search(r"звук|эффект|щелч|шум|громч|тише|громк|музык|пищ|поп",s):return None
    if not re.search(r"убер|убра|удал|отключ|без |тише|уменьш|приглуш|слишком",s):return None
    strength=.35 if re.search(r"тише|уменьш|приглуш|слишком",s) and not re.search(r"убер|удал|отключ|без ",s) else 0.
    m=re.search(r"(?:с\s*)?(\d+(?:[.,]\d+)?)\s*(?:сек(?:унд[ыу]?)?\.?\s*)?(?:по|до|[-–])\s*(\d+(?:[.,]\d+)?)",s)
    if m:
        a,b=(float(v.replace(",",".")) for v in m.groups())
    else:
        q=re.search(r'[«"]([^»"]+)[»"]',s)
        if q:
            from speech_review import _retake_key
            wanted=[_retake_key(w) for w in q.group(1).split()]
            keys=[_retake_key(w[2]) for w in words]
            matches=[i for i in range(len(keys)-len(wanted)+1) if wanted and keys[i:i+len(wanted)]==wanted]
            if len(matches)!=1:raise ValueError("Фраза не найдена или повторяется. Укажи секунды в готовом видео.")
            i=matches[0];a=max(0.,words[i][0]-.2);b=min(duration,words[i+len(wanted)-1][1]+.5)
        else:
            if re.search(r"на момент|на слов|когда |в начале|в конце|переход",s) and not re.search(r"все |всех |целиком",s):
                raise ValueError("Для отдельного момента укажи фразу в кавычках или секунды, например «Убери звук с 12 по 15 секунду».")
            a,b=0.,duration
    if not 0<=a<b<=duration+.1:raise ValueError("Укажи интервал в пределах готового ролика.")
    # Current stem preserves voice; cannot independently isolate categories.
    if re.search(r"только (?:звук|щелч|музык)|оставь (?:другие|остальные) звуки|только субтитр",s):
        raise ValueError("Пока можно убрать все наложенные звуки на выбранном участке, сохранив речь; отдельные категории не разделены.")
    return a,min(b,duration),strength

def revise_audio(video,clean,output,edits):
    import subprocess
    # Crossfade over 20 ms to avoid clicks. Original video packets are copied.
    expression="1"
    for a,b,g in edits:
        fade=min(.02,(b-a)/2)
        weight=f"if(between(t,{a:.6f},{b:.6f}),1-({1-g:.6f})*min(1,min((t-{a:.6f})/{fade:.6f},({b:.6f}-t)/{fade:.6f})),1)"
        expression=f"min({expression},{weight})"
    # aeval uses sample-level time and avoids volume's frame boundary clicks.
    graph=f"[0:a]aresample=48000, aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS,aeval=exprs='val(0)*({expression})|val(1)*({expression})'[mixed];[1:a]aresample=48000,aformat=channel_layouts=stereo,asetpts=PTS-STARTPTS,aeval=exprs='val(0)*(1-({expression}))|val(1)*(1-({expression}))'[voice];[mixed][voice]amix=inputs=2:normalize=0:duration=first[a]"
    subprocess.run(["ffmpeg","-v","error","-y","-i",str(video),"-i",str(clean),"-filter_complex",graph,"-map","0:v:0","-map","[a]","-c:v","copy","-c:a","aac","-b:a","192k","-movflags","+faststart",str(output)],check=True,timeout=180)

def audio_revision_session(token,owner,original,folder,on_ready=None,render_version=None,source_clips=(),inserts=()):
    """Keep only this job's local master and clean voice during a short review."""
    from telegram_editor import duration_and_audio
    from telegram_delivery import telegram_copy,send_video_to_telegram
    duration,_=duration_and_audio(original)
    words=json.loads((folder/"words.json").read_text(encoding="utf-8"))
    clean=folder/"voice.wav"
    prompt=keyboard(token,owner,"✏️ Редактирование в течение 20 минут без повторной загрузки. Напиши «Убери вставку», «Сделай несколько вставок из второго и третьего видео с цветами гель-лаков», «Убери все звуки» или «Сделай эффекты тише». Если всё нравится, нажми «Всё готово».",
        [["✏️ Внести правки","Всё готово"]])
    current_inserts=list(inserts)
    current_video=original
    current_clean=clean
    if on_ready is not None:on_ready()
    edits=[]
    revision=0
    try:
        for text in messages(token,owner,prompt["message_id"],1200):
            s=text.lower().strip()
            if s in ("всё готово","все готово","готово","/cancel","отмена"):
                break
            if s=="✏️ внести правки":
                send_text(token,owner,"Опиши правку вставок или звука обычными словами. Для отдельного момента укажи фразу в кавычках или секунды.")
                continue
            try:
                from montage_instructions import revision_insert_plan
                plan=revision_insert_plan(text,source_clips,current_inserts) if render_version else None
                if plan is not None:
                    revision+=1
                    new_folder=folder/f"visual-{revision}"
                    new_folder.mkdir(exist_ok=True)
                    new_video=new_folder/"master.mp4"
                    send_text(token,owner,"🎬 Исправляю видеовставки. Сохраняю подтверждённую речь, титры и настройки.")
                    stats=render_version(new_video,plan,new_folder)
                    if not new_video.is_file() or new_video.stat().st_size<1000:
                        raise RuntimeError("No revised video")
                    if plan and not stats.get("user_insert_count"):
                        raise ValueError("Подходящие кадры или фразы не найдены. Предыдущий ролик сохранён.")
                    new_clean=new_folder/"voice.wav"
                    final=new_video
                    if edits:
                        final=new_folder/"mixed.mp4"
                        revise_audio(new_video,new_clean,final,edits)
                    copy=new_folder/"telegram.mp4"
                    telegram=telegram_copy(final,copy)
                    send_video_to_telegram(token,owner,telegram,"🎬 Reels · правка "+str(revision)+". Вставки из исходников: "+str(stats.get("user_insert_count",0)))
                    current_video,current_clean,current_inserts=new_video,new_clean,plan
                    if stats.get("user_insert_missing"):
                        send_text(token,owner,"⚠️ Не все вставки найдены: "+", ".join(stats["user_insert_missing"])[:300])
                    continue
                edit=parse_sound_revision(text,words,duration)
                if edit is None:
                    send_text(token,owner,"Доступны изменения твоих видеовставок и звуковых эффектов. Правки субтитров и других настроек пока не поддерживаются.")
                    continue
                candidate=edits+[edit]
                # Limit resources and expression size in a single job.
                if len(candidate)>12:send_text(token,owner,"Лимит правок этого задания достигнут.");break
                revision+=1
                revised=folder/f"revision-{revision}.mp4"
                copy=folder/f"telegram-revision-{revision}.mp4"
                send_text(token,owner,"🎧 Исправляю только звук. Предыдущий ролик остаётся в чате.")
                revise_audio(current_video,current_clean,revised,candidate)
                telegram=telegram_copy(revised,copy)
                send_video_to_telegram(token,owner,telegram,"🎬 Reels · правка "+str(revision)+". Видеоряд сохранён; звуковые акценты изменены.")
                edits=candidate
                revised.unlink(missing_ok=True);copy.unlink(missing_ok=True)
            except Exception as exc:
                send_text(token,owner,str(exc)[:180] if isinstance(exc,ValueError) else "Не удалось отправить правку. Предыдущая версия не изменена.")
    finally:
        call_api(token,"sendMessage",{"chat_id":owner,"text":"✅ Редактирование завершено. Все отправленные версии остались в чате.","reply_markup":'{"remove_keyboard":true}'})


def recover_speech_source(token,owner,clips,attempted,names=None):
    """Let the owner choose a different source while the originals still exist."""
    candidates=[(i,p) for i,p in enumerate(clips,1) if p not in attempted]
    if not candidates:return None
    listing="\n".join(f"{i}. {names[i-1] if names and i<=len(names) else p.name}" for i,p in candidates)
    prompt=keyboard(token,owner,"⚠️ В выбранной основной дорожке не удалось распознать речь даже повторно. Исходники ещё на сервере. Выбери видео, где ты говоришь. Прежнее основное видео не будет включено в речь.\n"+listing,
                    [[f"Речь {i}"] for i,_ in candidates]+[["Отмена"]])
    for text in messages(token,owner,prompt["message_id"],600):
        if text.lower() in ("отмена","/cancel"):return None
        index=clip_number(text)
        for i,path in candidates:
            if i==index:
                call_api(token,"sendMessage",{"chat_id":owner,"text":f"✅ Проверяю речь в видео №{i}.","reply_markup":'{"remove_keyboard":true}'})
                return path
        send_text(token,owner,"Выбери один из предложенных файлов кнопкой «Речь».")
    return None
