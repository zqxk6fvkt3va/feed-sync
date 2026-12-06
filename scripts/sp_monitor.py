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
import _tg
from _tg import tg, prepare_photos, send_album

SITE = "https://sweet-pornstars.com"
STATE_NAME = "scenes.json"
CHAT = os.environ.get("SP_CHAT_ID", "") or os.environ.get("XT_CHAT_ID", "")
MAX_ITEMS = int(os.environ.get("SP_MAX", "8"))
API = _tg.API

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
API = _tg.API

try:
    from html import escape as esc
except ImportError:
    import html as _h
    esc = _h.escape


def feed(s):
    r = s.get(f"{SITE}/api/updates/feed/", timeout=40)
    r.raise_for_status()
    return [sc for day in r.json().get("dates", []) for sc in day.get("scenes", [])]


def detail(s, sc):
    u = f"{SITE}/api/scene/{sc['slug_parent']}/{sc['slug']}/"
    d = s.get(u, timeout=40).json()
    imgs = [SITE + i["image"] for i in d.get("images", [])]

    # The site never exposes a video/trailer file, but it does expose the
    # producer's own watch page or trailer page. That is the most direct link
    # that exists, so use it instead of pretending there is a stream.
    link = ""
    try:
        lr = s.get(f"{SITE}/api/redirect/?galleryid={sc['id']}", timeout=25)
        if lr.ok:
            link = (lr.json() or {}).get("url", "") or ""
    except Exception:
        link = ""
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
        "watch": link,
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
            f'🔗 <a href="{o["page"]}">صفحه</a>'
            + (f' | <a href="{o["watch"]}">تماشا / تریلر</a>' if o.get("watch") else ""),
        ]
        tg("sendMessage", chat_id=CHAT, text="\n".join(x for x in lines if x),
           parse_mode="HTML", disable_web_page_preview="true")
        time.sleep(2)
        blobs = prepare_photos(o["images"])     # every usable photo, uncapped
        if send_album(blobs, f'{i}. <a href="{o["page"]}">{esc(title)}</a>'):
            sent += 1
        seen[hid(o["id"])] = now
        save_state(STATE_NAME, seen)        # incremental: a mid-run kill is safe
        time.sleep(1.5)

    print(f"delivered {sent}/{len(items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
