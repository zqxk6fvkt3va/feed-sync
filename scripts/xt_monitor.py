#!/usr/bin/env python3
"""
xxxtorrent.net cron monitor.
Quiet when there is nothing new. When new torrents appear it posts:
  1. a collapsible numbered list (title link = torrent page, size, quality, info)
  2. one real photo album per torrent (sendMediaGroup by URL, cap 10 per group)
Delivers to the configured chat via the Telegram Bot API. No .torrent file is
ever sent; it is downloaded only to read the real content size and discarded.

Exit 0 on success (including "nothing new"); 2 if the antibot wall wins.
"""
import base64, io, json, os, random, re, sys, time
from datetime import datetime, timezone

import requests
from PIL import Image
import numpy as np

SITE = "https://xxxtorrent.net/"
CDN = "https://cdncontent.top/opentorrent/"
from _gh_state import h as hid, load_state, save_state, acquire_lock, release_lock
import _tg
from _tg import tg, prepare_photos, send_album

STATE_NAME = "xtorrents.json"
# seconds allowed for downloading one item's photos; past that we send what we have
PHOTO_BUDGET = float(os.environ.get("XT_PHOTO_BUDGET", "120"))
# whole-run budget; the job is cancelled at 25 min, so stop well before that
RUN_BUDGET = float(os.environ.get("XT_RUN_BUDGET", "1500"))
CHAT = os.environ.get("XT_CHAT_ID", "")
API = _tg.API

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
H = {"User-Agent": UA,
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
     "Upgrade-Insecure-Requests": "1",
     "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
API = _tg.API

try:
    from html import escape as esc
except ImportError:                                    # pragma: no cover
    import html as _h
    esc = _h.escape


# ------------------------------------------------------------- antibot
def solve_antibot(s, attempts=3):
    for _ in range(attempts):
        html = s.get(SITE, headers=H, timeout=25).text
        if "/antibot/index.php" not in html:
            return True
        try:
            static = re.search(r"data\s*=\s*'([^']+)'", html).group(1)
            cname = re.search(r'document\.cookie\s*=\s*"([A-Za-z0-9_]+)=', html).group(1)
            rowid = re.search(r"rowid=(\d+)", html).group(1)
            field = re.search(r"d\s*\+\s*'&([A-Za-z0-9]+)='\s*\+\s*s", html).group(1)
            ts = re.search(r"&date=(\d+)&hdc=", html).group(1)
        except AttributeError:
            time.sleep(3)
            continue
        u = html.replace('\\\\"', '"').replace("\\'", "'").replace('\\"', '"')
        cands = re.findall(r'src="(/antibot/img/(\d+)\.(?:jpg|png))"[^>]*?'
                           r"\(\s*'post'\s*,\s*data\s*,\s*'([^']+)'\)", u)
        if not cands:
            time.sleep(3)
            continue
        # country/ip are templated server-side per requester: hardcoding a
        # foreign IP makes the challenge reject the click (works locally,
        # fails on any other host such as a CI runner).
        cm = re.search(r"&country=([A-Z]{2})&ip=([\d.]+)&", html)
        country, ip = (cm.group(1), cm.group(2)) if cm else ("US", "0.0.0.0")
        data = (static + f"&country={country}&ip={ip}&v=9.070"
                f"&cid={ts}.{random.randint(1000, 9999)}&ptr={ip}"
                f"&w=1280&h=720&cw=1280&ch=720&co=24&pi=24&ref="
                f"&accept=text%2Fhtml%2Capplication%2Fxhtml%2Bxml"
                f"&tz=Europe%2FMoscow&ipdbc=&ipv4=&rct=&cookieoff=0")
        random.shuffle(cands)
        for _p, _i, tok in cands[:6]:
            r = s.post(SITE + "antibot/index.php",
                       data=data + f"&{field}=post&xxx={tok}&rowid={rowid}&gray=2",
                       headers={**H, "X-Requested-With": "XMLHttpRequest",
                                "Content-Type": "application/x-www-form-urlencoded;",
                                "Origin": SITE.rstrip("/"), "Referer": SITE},
                       timeout=25)
            try:
                js = r.json()
            except Exception:
                continue
            if isinstance(js.get("cookie"), str):
                s.cookies.set(cname, js["cookie"], domain="xxxtorrent.net", path="/")
                return True
        time.sleep(2)
    return False


# ------------------------------------------------------------- parsing
ROW_RE = re.compile(r'<div class="thumb-list__item video-thumb">(.*?)</div></div>', re.S)


def parse_listing(html):
    out = []
    for b in ROW_RE.findall(html):
        m = re.search(r'href="https://xxxtorrent\.net/(\d+)-f\.html"', b)
        if not m:
            continue
        n = re.search(r'video-thumb-info__name"[^>]*>([^<]*)<', b)
        s = re.search(r'beta-like">([^<]*)<', b)
        out.append({"id": m.group(1),
                    "title": (n.group(1).strip() if n else "unknown"),
                    "list_size": (s.group(1).strip() if s else "")})
    return out


def bdecode(b, i=0):
    c = b[i:i + 1]
    if c == b"d":
        i += 1; d = {}
        while b[i:i + 1] != b"e":
            k, i = bdecode(b, i); v, i = bdecode(b, i); d[k] = v
        return d, i + 1
    if c == b"l":
        i += 1; l = []
        while b[i:i + 1] != b"e":
            v, i = bdecode(b, i); l.append(v)
        return l, i + 1
    if c == b"i":
        j = b.index(b"e", i); return int(b[i + 1:j]), j + 1
    j = b.index(b":", i); n = int(b[i:j])
    return b[j + 1:j + 1 + n], j + 1 + n


def real_size(tid):
    r = requests.get(f"{CDN}torrent.php?id={tid}",
                     headers={"User-Agent": UA}, timeout=40)
    if r.status_code != 200 or not r.content.startswith(b"d"):
        return 0
    d, _ = bdecode(r.content)
    info = d.get(b"info", {})
    total = (sum(f.get(b"length", 0) for f in info.get(b"files", []))
             if b"files" in info else info.get(b"length", 0))
    return total or 0


def human(n):
    if not n:
        return "?"
    for u in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{int(n)} B" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def detail(s, tid):
    html = s.get(f"{SITE}{tid}-f.html", headers=H, timeout=30).text
    rows = dict(re.findall(r'<span class="post-b">([^<]+)</span>:\s*([^<]*)<', html))

    # Two shapes in the post body:
    #   <a class="postLink" href="viewer.html"><var class="postImg" title="thumb">  <- viewer holds the original
    #   <var class="postImg" title="https://i*.fastpic.org/big/....jpeg">            <- already a decent copy
    photos, seen = [], set()
    for m in re.finditer(
            r'(?:<a[^>]+href="(?P<href>[^"]+)"[^>]*class="postLink"[^>]*>)?\s*'
            r'<var class="postImg" title="(?P<src>[^"]+)"', html):
        ref = m.group("href") or m.group("src")
        if ref in seen:
            continue
        seen.add(ref)
        photos.append(ref)

    res = rows.get("Тип видео") or rows.get("Тип HD видео") or ""
    v = rows.get("Видео", "")
    codec = "H265" if "265" in v else ("H264" if "264" in v else "")
    return {"quality": " • ".join(x for x in (res.strip(), codec) if x),
            "studio": rows.get("Подсайт и сайт", ""),
            "actors": rows.get("В ролях", ""),
            "genre": rows.get("Жанр", ""),
            "duration": rows.get("Продолжительность", ""),
            "photos": photos}, html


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
    if not solve_antibot(s):
        print("XXTORRENT_ERROR: antibot not solved", file=sys.stderr)
        return 2

    # The listing does NOT order by id: page 1 can hold ids that are numerically
    # higher than page 4. Skimming two pages therefore misses most new uploads.
    # Walk pages until one comes back fully seen (or the page budget runs out),
    # and keep going across runs for anything still left over.
    seen = load_state(STATE_NAME)          # {sha256(id)[:32]: iso date}
    depth = int(os.environ.get("XT_PAGES", "12"))
    rows, by_id = [], {}

    for p in range(1, depth + 1):
        url = SITE if p == 1 else f"{SITE}page/{p}/"
        html = s.get(url, headers=H, timeout=30).text
        if "/antibot/index.php" in html:
            solve_antibot(s)
            html = s.get(url, headers=H, timeout=30).text
        got = parse_listing(html)
        if not got:
            print(f"page {p}: empty, stopping", file=sys.stderr)
            break
        fresh_here = 0
        for r in got:
            if r["id"] in by_id:
                continue
            by_id[r["id"]] = r
            rows.append(r)
            if hid(r["id"]) not in seen:
                fresh_here += 1
        print(f"page {p}: {len(got)} rows, {fresh_here} unseen", file=sys.stderr)
        # a whole page of already-seen items means we have caught up
        if fresh_here == 0 and p > 1:
            print(f"page {p} fully seen - caught up", file=sys.stderr)
            break
        time.sleep(1.2)                     # be polite to the site

    new = [r for r in rows if hid(r["id"]) not in seen]
    print(f"scanned {len(rows)} rows, {len(new)} unseen", file=sys.stderr)
    if not new:
        return 0

    # HARD CAP. Every item costs one message + 1-3 albums, so a big backlog is
    # what actually blows the 25-minute runner budget and the per-chat rate
    # limit. Six per run keeps a single run well under both.
    # The cap is a safety net, not the real limiter: RUN_BUDGET decides how much
    # fits in one run, and anything not reached simply stays unseen for the next
    # one. Set high so a backlog drains as fast as the clock allows.
    cap = int(os.environ.get("XT_MAX", "40"))
    todo = new[:cap]
    if len(new) > cap:
        print(f"{len(new) - cap} more items deferred to the next run",
              file=sys.stderr)

    def line_for(i, o):
        return (f'{i}. • <a href="{CDN}torrent.php?id={o["id"]}">{esc(o["title"])}</a>'
                f' — {o["size"]}'
                + (f' | {esc(o["quality"])}' if o["quality"] else "")
                + f' | <a href="{SITE}{o["id"]}-f.html">info</a>')

    items = []
    for r in todo:
        try:
            size = real_size(r["id"])
            info, _ = detail(s, r["id"])
        except Exception as e:
            print(f"skip {r['id']}: {e}", file=sys.stderr)
            continue
        items.append({**r, "size": human(size), **info})
        time.sleep(1.2)

    if not items:
        return 0

    # 1. the collapsible index, best effort (its failure must not stop the run)
    lines = [f"📦 <b>{len(items)} تورنت جدید</b>", "<blockquote expandable>"]
    lines += [line_for(i, o) for i, o in enumerate(items, 1)]
    lines.append("</blockquote>")
    if tg("sendMessage", chat_id=CHAT, text="\n".join(lines),
          parse_mode="HTML", disable_web_page_preview="true"):
        time.sleep(2.5)

    # 2. one album per item, marking each one as delivered the moment it lands.
    # A timeout or crash mid-way therefore never replays what already arrived.
    now = datetime.now(timezone.utc).date().isoformat()
    sent = 0
    run_started = time.time()
    for i, o in enumerate(items, 1):
        # Stop starting new items when the runner is nearly out of time. Anything
        # left stays unseen, so the next run picks it up instead of losing it.
        if time.time() - run_started > RUN_BUDGET:
            print(f"time budget hit, {len(items) - i + 1} items left for next run",
                  file=sys.stderr)
            break
        # every usable photo goes out; caps exist only inside the sender
        blobs = prepare_photos(o["photos"], deadline=PHOTO_BUDGET)
        if send_album(blobs, line_for(i, o)):
            sent += 1
            # ONLY mark delivered items as seen. Marking a failed one buries it
            # forever: the next run would treat it as done and never retry.
            seen[hid(o["id"])] = now
            save_state(STATE_NAME, seen)    # incremental: survives a mid-run kill
        else:
            print(f"not delivered, will retry: {o['id']}", file=sys.stderr)
        time.sleep(1.5)

    print(f"delivered {sent}/{len(items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
