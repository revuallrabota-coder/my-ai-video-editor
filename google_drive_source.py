"""Bounded downloads of explicitly shared Google Drive video files.
No OAuth, no API key, no arbitrary URL fetching.
"""
import re
import time
from pathlib import Path
from urllib.parse import urlsplit,parse_qs,urlencode,urljoin
from email.message import Message
from html.parser import HTMLParser
import requests

MAX_BYTES=3_000_000_000
SUFFIXES={".mp4",".mov",".m4v",".webm",".mkv"}
DOWNLOAD="https://drive.usercontent.google.com/download"

def drive_link(value):
    try:
        p=urlsplit(str(value).strip())
        if p.scheme!="https" or p.hostname!="drive.google.com" or p.username or p.password or p.port not in (None,443):return None
        q=parse_qs(p.query)
        m=re.fullmatch(r"/file/d/([A-Za-z0-9_-]{10,150})(?:/view|/preview|/edit)?/?",p.path)
        fid=m.group(1) if m else q.get("id",[""])[0] if p.path in ("/open","/uc") else ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{10,150}",fid):return None
        key=q.get("resourcekey",[""])[0]
        if key and not re.fullmatch(r"[A-Za-z0-9_-]{1,200}",key):return None
        return fid,key
    except ValueError:return None

def download_host(url):
    try:
        p=urlsplit(url);host=p.hostname or ""
        return p.scheme=="https" and not p.username and not p.password and p.port in (None,443) and (
            host in ("drive.google.com","drive.usercontent.google.com") or
            bool(re.fullmatch(r"(?:[a-z0-9-]+\.)+googleusercontent\.com",host)))
    except ValueError:return False

class Confirmation(HTMLParser):
    def __init__(self):
        super().__init__();self.active=False;self.fields={};self.action=""
    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag=="form":
            self.active=a.get("id")=="download-form"
            if self.active:self.action=a.get("action","")
        if tag=="input" and self.active and a.get("name") in ("id","export","confirm","uuid","resourcekey"):
            self.fields[a["name"]]=a.get("value","")
    def handle_endtag(self,tag):
        if tag=="form":self.active=False

def fetch_drive_video(link,folder,session=None,*,index=1,remaining=MAX_BYTES):
    parsed=drive_link(link)
    if not parsed:raise ValueError("Нужна ссылка на отдельный видеофайл Google Диска.")
    fid,key=parsed
    params={"id":fid,"export":"download","confirm":"t"}
    if key:params["resourcekey"]=key
    url=DOWNLOAD+"?"+urlencode(params)
    session=session or requests.Session()
    limit=min(MAX_BYTES,remaining)
    deadline=time.monotonic()+900
    folder.mkdir(parents=True,exist_ok=True)
    target=None
    confirmed=False
    try:
        for _ in range(8):
            if not download_host(url):raise ValueError("Google вернул неподдерживаемый адрес скачивания.")
            with session.get(url,stream=True,timeout=(15,60),allow_redirects=False,headers={"Accept-Encoding":"identity"}) as r:
                if r.is_redirect:
                    url=urljoin(url,r.headers.get("Location",""));continue
                if r.status_code!=200:
                    raise ValueError("Google Диск не разрешил скачивание. Проверь общий доступ и лимит скачиваний.")
                content_type=r.headers.get("Content-Type","").lower()
                if "text/html" in content_type:
                    if confirmed:raise ValueError("Google требует вход в аккаунт или ограничил скачивание. Проверь доступ по ссылке.")
                    data=bytearray()
                    for part in r.iter_content(16384):
                        data.extend(part)
                        if len(data)>256000:break
                    form=Confirmation();form.feed(data.decode("utf-8","replace"))
                    action=urljoin(url,form.action)
                    if not form.action or not download_host(action) or form.fields.get("id")!=fid or urlsplit(action).path!="/download":
                        raise ValueError("Google не предоставил файл. Включи доступ «Все, у кого есть ссылка»; проверь возможность скачивания.")
                    params.update({k:v for k,v in form.fields.items() if len(v)<=200})
                    if key:params["resourcekey"]=key
                    url=action.split("?")[0]+"?"+urlencode(params)
                    confirmed=True;continue
                msg=Message();msg["Content-Disposition"]=r.headers.get("Content-Disposition","")
                name=msg.get_filename() or ""
                ext=Path(name).suffix.lower()
                if ext not in SUFFIXES:
                    ext={"video/mp4":".mp4","video/quicktime":".mov","video/webm":".webm","video/x-matroska":".mkv"}.get(content_type.split(";")[0])
                if not ext:raise ValueError("Google Диск: нужен отдельный видеофайл MP4, MOV, M4V, WEBM или MKV.")
                size=r.headers.get("Content-Length","")
                expected=int(size) if size.isdigit() else None
                if expected is not None and not 4096<=expected<=limit:
                    raise ValueError("Общий размер исходников не должен превышать 3 ГБ.")
                target=folder/f"clip_{index:03d}{ext}"
                count=0
                with target.open("wb") as out:
                    for chunk in r.iter_content(1024*1024):
                        if not chunk:continue
                        count+=len(chunk)
                        if count>limit or time.monotonic()>deadline:
                            raise ValueError("Превышен размер или время скачивания Google Диска.")
                        out.write(chunk)
                if count<4096 or expected is not None and count!=expected:
                    raise ValueError("Google вернул неполное видео.")
                return target
        raise ValueError("Слишком много перенаправлений Google Диска.")
    except BaseException as exc:
        if target is not None:target.unlink(missing_ok=True)
        if isinstance(exc,requests.RequestException):
            raise ValueError("Скачивание с Google Диска прервалось. Попробуй снова.") from None
        raise
