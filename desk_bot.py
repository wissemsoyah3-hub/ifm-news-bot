#!/usr/bin/env python3
"""
IFM News desk bot - Telegram approval workflow.

Every hour it proposes one new story on Telegram. You reply with a photo
(and optionally a corrected headline), it renders the IFM template and shows
a preview with buttons. Nothing is posted to Facebook without your tap on ✅.

Telegram commands:
  /next       propose another story now
  /template   (as caption of an image sent as FILE) replace the template
  /font       (as caption of a .ttf/.otf sent as FILE) replace the font
  /status     show what is waiting

Env: TELEGRAM_BOT_TOKEN, FB_PAGE_ID, FB_PAGE_ACCESS_TOKEN, RUN_MINUTES (default 54)
"""
import json, os, re, sys, time, uuid
import urllib.parse, urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import autopost            # reuses feed fetching / dedup helpers
import render

STATE = HERE / "desk_state.json"
WORK = HERE / "work"
WORK.mkdir(exist_ok=True)
ASSETS_DIR = HERE / "assets"
ASSETS_DIR.mkdir(exist_ok=True)
ASSETS = HERE / "assets"
TG = "https://api.telegram.org/bot" + os.environ["TELEGRAM_BOT_TOKEN"]
TG_FILE = "https://api.telegram.org/file/bot" + os.environ["TELEGRAM_BOT_TOKEN"]
GRAPH = "https://graph.facebook.com/v27.0"
RUN_SECONDS = int(os.environ.get("RUN_MINUTES", "54")) * 60
HASHTAGS = "#IFM_NEWS #تونس"

DESK_CFG = {
    "max_age_hours": 6,
    "blocked_keywords": [],
    "sources": {
        "tunisia": [{"name": "Google News تونس", "priority": 1,
                     "url": "https://news.google.com/rss/search?q=%D8%AA%D9%88%D9%86%D8%B3+when:6h&hl=ar&gl=TN&ceid=TN:ar"}],
        "world": [{"name": "BBC Arabic", "url": "https://feeds.bbci.co.uk/arabic/rss.xml"},
                  {"name": "France 24 عربي", "url": "https://www.france24.com/ar/rss"}],
    },
}


# ------------------------------------------------------------------ helpers
def log(*a):
    print(time.strftime("[%H:%M:%S]"), *a, flush=True)


def tg(method, files=None, **params):
    data = {k: (json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for k, v in params.items()}
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for k, v in data.items():
            body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
        for k, (name, blob) in files.items():
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{name}"\r\n'
                     f"Content-Type: application/octet-stream\r\n\r\n").encode() + blob + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(f"{TG}/{method}", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    else:
        req = urllib.request.Request(f"{TG}/{method}", data=urllib.parse.urlencode(data).encode())
    with urllib.request.urlopen(req, timeout=70) as r:
        return json.loads(r.read())["result"]


def tg_download(file_id):
    path = tg("getFile", file_id=file_id)["file_path"]
    with urllib.request.urlopen(f"{TG_FILE}/{path}", timeout=60) as r:
        return r.read()


def fb_post_photo(image_path, caption):
    boundary = uuid.uuid4().hex
    fields = {"message": caption, "access_token": os.environ["FB_PAGE_ACCESS_TOKEN"]}
    body = b""
    for k, v in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    body += (f'--{boundary}\r\nContent-Disposition: form-data; name="source"; filename="post.jpg"\r\n'
             "Content-Type: image/jpeg\r\n\r\n").encode() + Path(image_path).read_bytes() + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(f"{GRAPH}/{os.environ['FB_PAGE_ID']}/photos", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        return {"error": e.read().decode(errors="replace")}


def load():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))
    return {"chat_id": None, "offset": 0, "pending": None, "posted_ids": [],
            "posted_titles": [], "history": [], "last_proposal": 0}


def save(s):
    s["posted_ids"] = s["posted_ids"][-3000:]
    s["posted_titles"] = s["posted_titles"][-3000:]
    s["history"] = s["history"][-300:]
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")


def source_name(it):
    m = re.search(r"\s+[-–|]\s+([^-–|]{2,40})$", it["title"])
    return m.group(1).strip() if m else it["source"]


def clean_title(t):
    return re.sub(r"\s+[-–|]\s+[^-–|]{2,40}$", "", t).strip()   # drop " - Source name"


# ------------------------------------------------------------------ workflow
def ai_write(it):
    """Ask Claude to write an IFM headline + caption in its own words. Falls back to the feed title."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    fallback = {"headline": clean_title(it["title"]), "caption": clean_title(it["title"])}
    if not key:
        return fallback
    prompt = (
        "أنت محرر في إذاعة IFM التونسية. اعتمادًا فقط على المعلومات التالية، اكتب بأسلوبك الخاص "
        "وبالعربية الفصحى المبسطة:\n"
        "1) عنوانًا قصيرًا (8 إلى 12 كلمة) للتصميم.\n"
        "2) نصًا للمنشور من جملتين أو ثلاث جمل، محايدًا ودقيقًا.\n"
        "لا تنسخ الصياغة الأصلية، ولا تضف أي معلومة غير موجودة أدناه، ولا تذكر اسم المصدر.\n"
        'أجب بصيغة JSON فقط: {"headline": "...", "caption": "..."}\n\n'
        f"العنوان: {it['title']}\nالملخص: {it.get('summary', '')[:1200]}"
    )
    body = json.dumps({"model": os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5"), "max_tokens": 600,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", data=body, headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            text = json.loads(r.read())["content"][0]["text"]
        data = json.loads(text[text.index("{"): text.rindex("}") + 1])
        if data.get("headline") and data.get("caption"):
            return {"headline": data["headline"].strip(), "caption": data["caption"].strip()}
    except Exception as e:
        log("AI writer error:", e)
    return fallback


def propose(s):
    news = autopost.collect(DESK_CFG)
    pool = autopost.unseen(news["tunisia"], s, 1) or autopost.unseen(news["world"], s, 1)
    s["last_proposal"] = time.time()
    if not pool:
        tg("sendMessage", chat_id=s["chat_id"], text="ℹ️ لا توجد أخبار جديدة حاليًا.")
        return
    it = pool[0]
    w = ai_write(it)
    s["pending"] = {"id": it["id"], "title": it["title"], "headline": w["headline"], "caption": w["caption"],
                    "link": it["link"], "source": it["source"], "category": it["category"],
                    "preview": None}
    tg("sendMessage", chat_id=s["chat_id"], disable_web_page_preview=True,
       text=(f"📰 خبر جديد ({'تونس' if it['category'] == 'tunisia' else 'العالم'})\n\n"
             f"العنوان المقترح:\n{s['pending']['headline']}\n\n"
             f"نص المنشور:\n{s['pending']['caption']}\n\n"
             "📷 أرسل صورة لهذا الخبر.\n✏️ أو أرسل نصًا لتعديل العنوان.\n/next لخبر آخر"),
       reply_markup={"inline_keyboard": [[{"text": "⏭ تخطي", "callback_data": "skip"}]]})


def make_preview(s):
    p = s["pending"]
    out = WORK / "preview.jpg"
    render.render(p["photo"], p["headline"], out)
    p["preview"] = str(out)
    tg("sendPhoto", files={"photo": ("preview.jpg", out.read_bytes())}, chat_id=s["chat_id"],
       caption=f"{p.get('caption') or p['headline']}\n\n{HASHTAGS}\n\nهل أنشر هذا على صفحة IFM News؟",
       reply_markup={"inline_keyboard": [[{"text": "✅ نشر", "callback_data": "post"},
                                          {"text": "❌ إلغاء", "callback_data": "skip"}]]})


def mark_done(s, posted_id=None):
    p = s["pending"]
    s["posted_ids"].append(p["id"])
    s["posted_titles"].append(autopost.norm_title(p["title"]))
    s["history"].append({"at": time.strftime("%Y-%m-%dT%H:%M:%S"), "headline": p["headline"],
                         "fb_id": posted_id})
    s["pending"] = None


def handle(s, u):
    if "callback_query" in u:
        cq = u["callback_query"]
        if cq["message"]["chat"]["id"] != s["chat_id"]:
            return
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        if not s["pending"]:
            return
        if cq["data"] == "post" and s["pending"].get("preview"):
            caption = f"{s['pending'].get('caption') or s['pending']['headline']}\n\n{HASHTAGS}"
            res = fb_post_photo(s["pending"]["preview"], caption)
            if "error" in res:
                tg("sendMessage", chat_id=s["chat_id"], text=f"⚠️ فشل النشر:\n{res['error'][:500]}")
                return
            mark_done(s, res.get("post_id") or res.get("id"))
            tg("sendMessage", chat_id=s["chat_id"], text="✅ تم النشر على IFM News.")
        elif cq["data"] == "skip":
            mark_done(s)
            tg("sendMessage", chat_id=s["chat_id"], text="⏭ تم التخطي. /next لخبر آخر.")
        return

    m = u.get("message")
    if not m:
        return
    chat = m["chat"]["id"]
    if s["chat_id"] is None and m.get("text", "").startswith("/start"):
        s["chat_id"] = chat                         # first /start becomes the owner
        tg("sendMessage", chat_id=chat, text="👋 مرحبًا! سأقترح عليك خبرًا كل ساعة. /next لخبر الآن.")
        return
    if chat != s["chat_id"]:
        return                                      # ignore everyone else
    text = (m.get("text") or m.get("caption") or "").strip()

    if "document" in m and text.startswith("/template"):
        (ASSETS / "template.png").write_bytes(tg_download(m["document"]["file_id"]))
        tg("sendMessage", chat_id=chat, text="✅ تم تحديث القالب.")
    elif "document" in m and text.startswith("/font"):
        ext = ".otf" if m["document"].get("file_name", "").lower().endswith(".otf") else ".ttf"
        for old in ("font.ttf", "font.otf"):
            (ASSETS / old).unlink(missing_ok=True)
        (ASSETS / f"font{ext}").write_bytes(tg_download(m["document"]["file_id"]))
        tg("sendMessage", chat_id=chat, text="✅ تم تحديث الخط.")
    elif text.startswith("/next"):
        if s["pending"]:
            mark_done(s)
        propose(s)
    elif text.startswith("/status"):
        p = s["pending"]
        tg("sendMessage", chat_id=chat, text=f"في الانتظار: {p['headline']}" if p else "لا شيء في الانتظار.")
    elif ("photo" in m or ("document" in m and m["document"].get("mime_type", "").startswith("image/"))) and s["pending"]:
        fid = m["photo"][-1]["file_id"] if "photo" in m else m["document"]["file_id"]
        photo = WORK / "photo.jpg"
        photo.write_bytes(tg_download(fid))
        s["pending"]["photo"] = str(photo)
        if text and not text.startswith("/"):
            s["pending"]["headline"] = text
        make_preview(s)
    elif text and not text.startswith("/") and s["pending"]:
        s["pending"]["headline"] = text
        if s["pending"].get("photo"):
            make_preview(s)
        else:
            tg("sendMessage", chat_id=chat, text="✏️ تم تعديل العنوان. أرسل الصورة الآن.")


def main():
    s = load()
    start = time.time()
    while time.time() - start < RUN_SECONDS:
        try:
            ups = tg("getUpdates", offset=s["offset"], timeout=50,
                     allowed_updates=["message", "callback_query"])
        except Exception as e:
            log("getUpdates error:", e); time.sleep(5); continue
        for u in ups:
            s["offset"] = u["update_id"] + 1
            try:
                handle(s, u)
            except Exception as e:
                log("handle error:", e)
                if s.get("chat_id"):
                    try:
                        tg("sendMessage", chat_id=s["chat_id"], text=f"⚠️ خطأ: {e}")
                    except Exception:
                        pass
        if s["chat_id"] and not s["pending"] and time.time() - s.get("last_proposal", 0) > 3300:
            try:
                propose(s)
            except Exception as e:
                log("propose error:", e)
        save(s)
    save(s)
    log("run finished")


if __name__ == "__main__":
    main()
