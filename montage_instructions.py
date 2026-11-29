"""Plain Russian montage directions. No command syntax or required timecodes."""
import re

ORDINALS=("перв","втор","трет","четверт","пят","шест","седьм","восьм","девят","десят","одиннадцат","двенадцат")
def normalize(s):
    return s.lower().replace("ё","е").replace("гель-лак","гель лак")

def clip_number(text):
    s=normalize(text)
    m=re.search(r"(?:видео|ролик|вставка|речь)\s*№?\s*(\d{1,2})\b|\b(\d{1,2})[- ]?(?:е|ой|ий|ое)?\s+(?:видео|ролик)",s)
    if m:return int(m.group(1) or m.group(2))
    m=re.search(r"\b(?:вставка|речь|видео|ролик)\s+(один|два|три|четыре|пять|шесть|семь|восемь|девять|десять|одиннадцать|двенадцать)\b",s)
    if m:return ("один","два","три","четыре","пять","шесть","семь","восемь","девять","десять","одиннадцать","двенадцать").index(m.group(1))+1
    for i,stem in enumerate(ORDINALS,1):
        if re.search(r"\b"+stem+r"\w*\s+(?:видео|ролик)",s):return i
    return None

def visual_label(text):
    s=normalize(text)
    if re.search(r"открыва|открыти|откручива|откручивани|достаю кист|отвинчива|вынимаю кист",s):
        return "open_bottle"
    if re.search(r"нанош|прокраш|крашу|покрываю|под кутикул",s):
        return "apply_polish"
    if re.search(r"оттен|цвет|палитр|несколько лаков|типс",s):
        return "colors"
    if re.search(r"кист|консистен|текстур|капл",s):
        return "brush"
    if re.search(r"ногт|маникюр|результат|близи|крупн",s):
        return "nails"
    return None

def parse_direction(text):
    """Return (index, role, speech_anchor, seconds, start, visual_label)."""
    s=normalize(text.strip())
    if s.startswith("/") or "https://" in s:return None
    index=clip_number(s)
    if index is None:return None
    if re.search(r"продолжение (?:речи|разговора)|основн\w* (?:реч|видео)|\bречь\b|оставь целиком",s) and not re.search(r"встав|покажи|ставь|нарез|нареж|перебив|налож|вырез|выборк",s):
        return index,"main","",2.5,0.,None
    if not re.search(r"встав|покаж|ставь|поставь|нарез|нареж|перебив|добав|открыва|открыти|откручива|нанош|ориентир|налож|вырез",s):return None
    m=re.search(r"(?:когда|в момент,?\s*когда)\s+я\s+(?:говорю|рассказываю|произношу|скажу|сказываю)\s*(?:про|о|об)?\s*(.+?)(?:[,.;]|\s+а\s+|\s+покажи|\s+поставь|\s+я там|$)",s)
    quote=re.search(r"[«\"]([^»\"]{1,120})[»\"]",s)
    anchor=(quote.group(1) if quote else m.group(1).strip() if m else "авто")
    # Visual descriptions are separate from speech anchors.
    visual=visual_label(re.split(r"покажи|я там|где я|как я",s)[-1]) or visual_label(s)
    seconds=2.5
    length=re.search(r"\b([123](?:[.,]\d)?)\s*секунд",s)
    if length:seconds=min(3.,max(.5,float(length.group(1).replace(",","."))))
    return index,"insert",anchor,seconds,0.,visual


def revision_insert_plan(text, clips, existing):
    """Replace/remove user cutaways without changing the confirmed speech."""
    s=normalize(text)
    if not re.search(r"встав|ставк|перебив|нарез|нареж",s):
        return None
    if re.search(r"звук|музык",s) and not re.search(r"видео|флакон|цвет|кадр|нарез|нареж",s):
        return None
    remove=bool(re.search(r"убер|удал|убра|без ",s))
    rebuild=bool(re.search(r"сделай|нареж|замени|добав|покажи|исправ|нов",s))
    if not remove and not rebuild:
        return None
    numbers=set()
    for i,stem in enumerate(ORDINALS,1):
        if re.search(r"\b"+stem+r"\w*\b",s):numbers.add(i)
    for m in re.finditer(r"(?:видео|ролик)\s*№?\s*(\d{1,2})\b",s):numbers.add(int(m.group(1)))
    if any(i<1 or i>len(clips) for i in numbers):
        raise ValueError("Указан номер видео, которого нет в проекте.")
    targets=[clips[i-1] for i in sorted(numbers)]
    if not targets and rebuild:
        targets=list(dict.fromkeys(spec[0] for spec in existing)) or list(clips[1:])
    if not rebuild:
        return [spec for spec in existing if targets and spec[0] not in targets]
    if not targets:
        raise ValueError("Нет дополнительного исходника. Укажи номер видео.")
    count=3 if re.search(r"несколько|двух.*тр[её]х|2\s*[-–]\s*3|три|трех",s) else 1
    length=2.5
    label=visual_label(s)
    if re.search(r"цвет|оттен|палитр",s):label="colors"
    quote=re.search(r"[«\"]([^»\"]+)[»\"]",s)
    anchor=quote.group(1) if quote else "авто"
    # Each requested clip gets at least one cutaway. Additional ones are split
    # over the same sources, never taken from the main audio track.
    count=max(count,len(targets))
    replacement=[]
    for n,path in enumerate(targets):
        number=sum(1 for i in range(count) if i%len(targets)==n)
        replacement.append((path,anchor,length,0.,label,number))
    return [spec for spec in existing if spec[0] not in targets]+replacement


def requested_insert_count(text):
    s=normalize(text)
    if re.search(r"несколько|двух.*трех|две\s+три|2\s*[-–]\s*3|три\s+(?:встав|фрагмент|кадр)",s):return 3
    if re.search(r"\b(?:два|две|2)\s+(?:встав|фрагмент|кадр)",s):return 2
    return 1
