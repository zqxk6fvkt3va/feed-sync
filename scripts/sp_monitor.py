#!/usr/bin/env python3
"""
sweet-pornstars.com monitor - pure JSON API, no scraping, no antibot.

  /api/updates/feed/            -> last 3 days, all scenes
  /api/scene/<model>/<slug>/    -> full detail (actors, tags, categories, images[])

Each new scene is posted as: one info message + one photo album.
The API's video/trailer field is always empty, so trailers are skipped.

Quiet when nothing is new. Exit 0 either way.
"""
import json, os, sys, time
from datetime import datetime, timezone

import requests

from _gh_state import h as hid, load_state, save_state, acquire_lock, release_lock

SITE = "https://sweet-pornstars.com"
STATE_NAME = "scenes.json"
CHAT = os.environ.get("SP_CHAT_ID", "") or os.environ.get("XT_CHAT_ID", "")
MAX_ITEMS = int(os.environ.get("SP_MAX", "12"))
TOKEN = os.environ.get("TORR_BOT_TOKEN", "")
OWNER = os.environ.get("TORR_OWNER_ID", "").strip()
ALLOWED_CHATS = {x for x in (OWNER, CHAT) if x}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
API = f"https://api.telegram.org/bot{TOKEN}"

try:
    from html import escape as esc
except ImportError:
    import html as _h
    esc = _h.escape


def tg(method, files=None, **payload):
    """True only when Telegram accepted the message."""
    target = str(payload.get("chat_id", ""))
    if target not in ALLOWED_CHATS:
        print(f"TG_BLOCKED: chat {target!r} is not the owner", file=sys.stderr)
        return False
    for attempt in range(4):
        try:
            js = requests.post(f"{API}/{method}", data=payload, files=files,
                               timeout=90).json()
        except Exception as e:
            print(f"TG_NET {method}: {type(e).__name__}", file=sys.stderr)
            time.sleep(3 * (attempt + 1))
            continue
        if js.get("ok"):
            return True
        if js.get("error_code") == 429:
            wait = int(js.get("parameters", {}).get("retry_after", 5)) + 2
            if wait > 30:
                print(f"TG_RATELIMIT {method}: retry_after={wait}s, giving up",
                      file=sys.stderr)
                return False
            time.sleep(wait)
            continue
        print(f"TG_ERROR {method}: {js.get('description')}", file=sys.stderr)
        return False
    return False


def grab(url):
    try:
        b = requests.get(url, headers={"User-Agent": UA}, timeout=45).content
    except Exception:
        return None
    return b if len(b) > 4096 else None


def album(urls, caption, max_photos=12, max_singles=3):
    """Real media groups; True if at least one chunk landed."""
    blobs, seen = [], set()
    for u in urls[:max_photos]:
        b = grab(u)
        if not b or hash(b) in seen:
            continue
        seen.add(hash(b))
        blobs.append(b)

    delivered = False
    singles_left = max_singles
    for start in range(0, len(blobs), 10):
        chunk = blobs[start:start + 10]
        if not chunk:
            continue
        files = {f"p{i}": (f"p{i}.jpg", b, "image/jpeg") for i, b in enumerate(chunk)}
        media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(chunk))]
        if start == 0:
            media[0]["caption"] = caption
            media[0]["parse_mode"] = "HTML"
        if tg("sendMediaGroup", files=files, chat_id=CHAT,
              media=json.dumps(media), disable_notification="true"):
            delivered = True
            time.sleep(2.5)
            continue
        for i, b in enumerate(chunk):
            if singles_left <= 0:
                break
            singles_left -= 1
            if tg("sendPhoto", files={"photo": ("p.jpg", b, "image/jpeg")},
                  chat_id=CHAT, disable_notification="true",
                  caption=(caption if i == 0 else None),
                  parse_mode=("HTML" if i == 0 else None)):
                delivered = True
            time.sleep(2.5)
        time.sleep(2.5)
    return delivered


def feed(s):
    r = s.get(f"{SITE}/api/updates/feed/", timeout=40)
    r.raise_for_status()
    return [sc for day in r.json().get("dates", []) for sc in day.get("scenes", [])]


def detail(s, sc):
    u = f"{SITE}/api/scene/{sc['slug_parent']}/{sc['slug']}/"
    d = s.get(u, timeout=40).json()
    imgs = [SITE + i["image"] for i in d.get("images", [])]
    if not imgs and d.get("poster", {}).get("image"):
        imgs = [SITE + d["poster"]["image"]]
    return {
        "actors": ", ".join(a["model_name"] for a in d.get("actors", []) or []),
        "pornstars": ", ".join(a["model_name"] for a in d.get("pornstars", []) or []),
        "tags": [t["name"] for t in d.get("tags", [])][:12],
        "cats": ", ".join(c["pagetitle"] for c in d.get("categories", [])),
        "images": imgs,
        "site": (d.get("site") or {}).get("site_name", ""),
        "page": f"{SITE}/{sc['slug_parent']}/{sc['slug']}/",
    }


def main():
    lock = acquire_lock()
    if lock is None:
        print("another run holds the lock, skipping", file=sys.stderr)
        return 0
    try:
        return _run()
    finally:
        release_lock()


def _run():
    s = requests.Session()
    s.headers.update({"User-Agent": UA, "Accept": "application/json"})

    try:
        scenes = feed(s)
    except Exception as e:
        print(f"SP_ERROR: feed failed: {e}", file=sys.stderr)
        return 2

    seen = load_state(STATE_NAME)          # {sha256(id)[:32]: iso date}
    new = [x for x in scenes if hid(x["id"]) not in seen]
    if not new:
        return 0
    new = new[:MAX_ITEMS]

    items = []
    for sc in new:
        try:
            items.append({**sc, **detail(s, sc)})
        except Exception as e:
            print(f"skip {sc['id']}: {e}", file=sys.stderr)
        time.sleep(0.4)

    if not items:
        return 0

    now = datetime.now(timezone.utc).date().isoformat()
    sent = 0
    for i, o in enumerate(items, 1):
        title = o.get("pagetitle") or o["slug"]
        lines = [
            f'🎬 <b>{i}. <a href="{o["page"]}">{esc(title)}</a></b>',
            f'🏷 {esc(o["site"])}' if o["site"] else "",
            f'👤 {esc(o["pornstars"] or o["actors"])}' if (o["pornstars"] or o["actors"]) else "",
            f'📂 {esc(o["cats"])}' if o["cats"] else "",
            f'🔖 {esc(", ".join(o["tags"]))}' if o["tags"] else "",
            f'🔗 <a href="{o["page"]}">صفحه</a>',
        ]
        tg("sendMessage", chat_id=CHAT, text="\n".join(x for x in lines if x),
           parse_mode="HTML", disable_web_page_preview="true")
        time.sleep(2)
        if album(o["images"], f'{i}. <a href="{o["page"]}">{esc(title)}</a>',
                 max_photos=12, max_singles=3):
            sent += 1
        seen[hid(o["id"])] = now
        save_state(STATE_NAME, seen)        # incremental: a mid-run kill is safe
        time.sleep(1.5)

    print(f"delivered {sent}/{len(items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
