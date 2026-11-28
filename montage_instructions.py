"""Plain Russian montage directions. No command syntax or required timecodes."""
import re

ORDINALS=("перв","втор","трет","четверт","пят","шест","седьм","восьм","девят","десят","одиннадцат","двенадцат")
def normalize(s):
    return s.lower().replace("ё","е").replace("гель-лак","гель лак")

def clip_number(text):
    s=normalize(text)
    m=re.search(r"(?:видео|ролик|вставка|речь)\s*№?\s*(\d{1,2})\b|\b(\d{1,2})[- ]?(?:е|ой|ий|ое)?\s+(?:видео|ролик)",s)
    if m:return int(m.group(1) or m.group(2))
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
    if re.search(r"продолжение (?:речи|разговора)|основн\w* (?:реч|видео)|\bречь\b|оставь целиком",s) and not re.search(r"встав|покажи|ставь|нарез|перебив",s):
        return index,"main","",2.5,0.,None
    if not re.search(r"встав|покаж|ставь|поставь|нарез|перебив|добав|открыва|откручива|нанош",s):return None
    m=re.search(r"(?:когда|в момент,?\s*когда)\s+я\s+(?:говорю|рассказываю|произношу|скажу|сказываю)\s*(?:про|о|об)?\s*(.+?)(?:[,.;]|\s+а\s+|\s+покажи|\s+поставь|\s+я там|$)",s)
    quote=re.search(r"[«\"]([^»\"]{1,120})[»\"]",s)
    anchor=(quote.group(1) if quote else m.group(1).strip() if m else "авто")
    # Visual descriptions are separate from speech anchors.
    visual=visual_label(re.split(r"покажи|я там|где я|как я",s)[-1]) or visual_label(s)
    seconds=2.5
    length=re.search(r"\b([123](?:[.,]\d)?)\s*секунд",s)
    if length:seconds=min(3.,max(.5,float(length.group(1).replace(",","."))))
    return index,"insert",anchor,seconds,0.,visual
