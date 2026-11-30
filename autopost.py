#!/usr/bin/env python3
"""
Radio IFM - hourly Facebook news autoposter.

Every run:
  1. Reads the RSS/Atom feeds listed in config.json (Tunisia + World).
  2. Skips anything already posted (tracked in state.json).
  3. Publishes ONE post to the Facebook Page via the Graph API:
       - mode "bulletin": a short news bulletin (N Tunisia + M World headlines)
       - mode "single":   the newest unseen story, as a link post
  4. Saves what it posted so nothing is ever posted twice.

Standard library only - no pip install needed.

Required environment variables (never put them in the code):
  FB_PAGE_ID            numeric id of the Radio IFM Facebook Page
  FB_PAGE_ACCESS_TOKEN  long-lived Page access token (pages_manage_posts)

Usage:
  python autopost.py            # post for real
  python autopost.py --dry-run  # print what would be posted, post nothing
"""
import argparse
import datetime as dt
import email.utils
import hashlib
import html
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
CONFIG_PATH = HERE / "config.json"
STATE_PATH = HERE / "state.json"
UA = "Mozilla/5.0 (compatible; IFM-NewsBot/1.0)"
ATOM = "{http://www.w3.org/2005/Atom}"


# ---------------------------------------------------------------- helpers
def log(*a):
    print(f"[{dt.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}]", *a, flush=True)


def clean(text, limit=None):
    text = html.unescape(re.sub(r"<[^>]+>", " ", text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    if limit and len(text) > limit:
        text = text[: limit - 1].rsplit(" ", 1)[0] + "…"
    return text


def parse_date(s):
    if not s:
        return None
    s = s.strip()
    try:
        d = email.utils.parsedate_to_datetime(s)          # RSS (RFC 822)
    except (TypeError, ValueError):
        try:
            d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))  # Atom (ISO)
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d


def item_id(link, title):
    return hashlib.sha1((link or title).strip().encode()).hexdigest()[:16]


def norm_title(t):
    return re.sub(r"\W+", "", t.lower())[:80]


# ---------------------------------------------------------------- feeds
def fetch_feed(url, timeout=20):
    if url.startswith("file://"):                       # local testing
        return Path(url[7:]).read_bytes()
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def parse_feed(raw, source_name, category):
    root = ET.fromstring(raw)
    items = []
    # RSS 2.0
    for it in root.iter("item"):
        items.append({
            "title": clean(it.findtext("title")),
            "link": (it.findtext("link") or "").strip(),
            "summary": clean(it.findtext("description")),
            "date": parse_date(it.findtext("pubDate") or it.findtext("{http://purl.org/dc/elements/1.1/}date")),
        })
    # Atom
    for en in root.iter(f"{ATOM}entry"):
        link = ""
        for l in en.findall(f"{ATOM}link"):
            if l.get("rel", "alternate") == "alternate":
                link = l.get("href", "")
                break
        items.append({
            "title": clean(en.findtext(f"{ATOM}title")),
            "link": link.strip(),
            "summary": clean(en.findtext(f"{ATOM}summary") or en.findtext(f"{ATOM}content")),
            "date": parse_date(en.findtext(f"{ATOM}published") or en.findtext(f"{ATOM}updated")),
        })
    for i in items:
        i["source"] = source_name
        i["category"] = category
        i["id"] = item_id(i["link"], i["title"])
    return [i for i in items if i["title"] and i["link"]]


def collect(cfg):
    now = dt.datetime.now(dt.timezone.utc)
    max_age = dt.timedelta(hours=cfg.get("max_age_hours", 6))
    block = [w.lower() for w in cfg.get("blocked_keywords", [])]
    out = {"tunisia": [], "world": []}
    for category in out:
        for src in cfg["sources"].get(category, []):
            if not src.get("enabled", True):
                continue
            try:
                items = parse_feed(fetch_feed(src["url"]), src["name"], category)
                log(f"{src['name']}: {len(items)} items")
            except Exception as e:                       # one bad feed must not stop the bot
                log(f"WARNING feed failed: {src['name']} ({src['url']}): {e}")
                continue
            for i in items:
                if i["date"] and now - i["date"] > max_age:
                    continue
                if any(w in i["title"].lower() for w in block):
                    continue
                i["priority"] = src.get("priority", 0)
                out[category].append(i)
    epoch = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)
    for category in out:
        out[category].sort(key=lambda i: (i["priority"], i["date"] or epoch), reverse=True)
    return out


# ---------------------------------------------------------------- state
def load_state():
    if STATE_PATH.exists():
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    return {"posted_ids": [], "posted_titles": [], "history": []}


def save_state(state):
    state["posted_ids"] = state["posted_ids"][-3000:]
    state["posted_titles"] = state["posted_titles"][-3000:]
    state["history"] = state["history"][-500:]
    STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")


def unseen(items, state, n):
    seen_ids, seen_titles = set(state["posted_ids"]), set(state["posted_titles"])
    picked, titles = [], set()
    for i in items:
        t = norm_title(i["title"])
        if i["id"] in seen_ids or t in seen_titles or t in titles:   # same story from 2 outlets
            continue
        picked.append(i)
        titles.add(t)
        if len(picked) >= n:
            break
    return picked


# ---------------------------------------------------------------- compose
def compose_bulletin(cfg, tn, world):
    t = cfg["text"]
    tz = dt.timezone(dt.timedelta(hours=cfg.get("utc_offset_hours", 1)))
    hour = dt.datetime.now(tz).strftime("%H:%M")
    lines = [t["header"].format(hour=hour), ""]
    if tn:
        lines.append(t["tunisia_title"])
        lines += [f"{t['bullet']} {i['title']}" + (f"\n   🔗 {i['link']}" if cfg.get("links_in_bulletin", True) else "") for i in tn]
        lines.append("")
    if world:
        lines.append(t["world_title"])
        lines += [f"{t['bullet']} {i['title']}" + (f"\n   🔗 {i['link']}" if cfg.get("links_in_bulletin", True) else "") for i in world]
        lines.append("")
    lines.append(t["footer"])
    if t.get("hashtags"):
        lines += ["", t["hashtags"]]
    # Link preview: the first Tunisia story (or first world story)
    preview = (tn or world)[0]["link"]
    return "\n".join(lines).strip(), preview


def compose_single(cfg, item):
    t = cfg["text"]
    label = t["tunisia_title"] if item["category"] == "tunisia" else t["world_title"]
    parts = [label, "", f"📌 {item['title']}"]
    if cfg.get("include_summary") and item["summary"]:
        parts += ["", clean(item["summary"], cfg.get("summary_max_chars", 220))]
    parts += ["", t["footer"]]
    if t.get("hashtags"):
        parts += ["", t["hashtags"]]
    return "\n".join(parts), item["link"]


# ---------------------------------------------------------------- facebook
def post_to_facebook(cfg, message, link):
    page_id = os.environ.get("FB_PAGE_ID")
    token = os.environ.get("FB_PAGE_ACCESS_TOKEN")
    if not page_id or not token:
        sys.exit("ERROR: set FB_PAGE_ID and FB_PAGE_ACCESS_TOKEN environment variables.")
    url = f"https://graph.facebook.com/{cfg.get('graph_api_version', 'v27.0')}/{page_id}/feed"
    data = {"message": message, "access_token": token}
    if link:
        data["link"] = link
    req = urllib.request.Request(url, data=urllib.parse.urlencode(data).encode(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        sys.exit(f"ERROR Facebook API {e.code}: {body}")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="show the post, don't publish")
    args = ap.parse_args()

    cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    state = load_state()
    news = collect(cfg)

    if cfg.get("mode", "bulletin") == "single":
        pool = unseen(news["tunisia"], state, 1) or unseen(news["world"], state, 1)
        # alternate Tunisia / World each hour when both have news
        last = state["history"][-1]["category"] if state["history"] else "world"
        if last == "tunisia":
            pool = unseen(news["world"], state, 1) or pool
        if not pool:
            log("No new stories - nothing posted this hour.")
            return
        chosen = pool
        message, link = compose_single(cfg, chosen[0])
        category = chosen[0]["category"]
    else:
        tn = unseen(news["tunisia"], state, cfg.get("tunisia_per_post", 3))
        world = unseen(news["world"], state, cfg.get("world_per_post", 2))
        chosen = tn + world
        if len(chosen) < cfg.get("min_stories", 1):
            log("Not enough new stories - nothing posted this hour.")
            return
        message, link = compose_bulletin(cfg, tn, world)
        category = "bulletin"

    print("-" * 60 + f"\n{message}\n[link preview: {link}]\n" + "-" * 60)
    if args.dry_run:
        log("Dry run - not posted, state not changed.")
        return

    res = post_to_facebook(cfg, message, link)
    log(f"Posted ✅ id={res.get('id')}")
    for i in chosen:
        state["posted_ids"].append(i["id"])
        state["posted_titles"].append(norm_title(i["title"]))
    state["history"].append({"at": dt.datetime.now(dt.timezone.utc).isoformat(),
                             "post_id": res.get("id"), "category": category,
                             "titles": [i["title"] for i in chosen]})
    save_state(state)


if __name__ == "__main__":
    main()
