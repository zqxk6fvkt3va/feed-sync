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

STATE_NAME = "xtorrents.json"
CHAT = os.environ.get("XT_CHAT_ID", "")


TOKEN = os.environ.get("TORR_BOT_TOKEN", "")

# Only the owner's chat may ever receive anything.
OWNER = os.environ.get("TORR_OWNER_ID", "").strip()
ALLOWED_CHATS = {x for x in (OWNER, CHAT) if x}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
H = {"User-Agent": UA,
     "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
     "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
     "Upgrade-Insecure-Requests": "1",
     "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate"}
API = f"https://api.telegram.org/bot{TOKEN}"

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
    photos = [p.replace("/big/", "/thumb/") for p in
              re.findall(r'<var class="postImg" title="([^"]+)"', html)]
    res = rows.get("Тип видео") or rows.get("Тип HD видео") or ""
    v = rows.get("Видео", "")
    codec = "H265" if "265" in v else ("H264" if "264" in v else "")
    return {"quality": " • ".join(x for x in (res.strip(), codec) if x),
            "studio": rows.get("Подсайт и сайт", ""),
            "actors": rows.get("В ролях", ""),
            "genre": rows.get("Жанр", ""),
            "duration": rows.get("Продолжительность", ""),
            "photos": photos}, html


# ------------------------------------------------------------- telegram
def tg(method, files=None, **payload):
    """True only when Telegram actually accepted the message.

    Callers use this to decide whether an item may be marked as delivered, so a
    400 (bad caption, broken media) must NOT be reported as success and must not
    be retried forever either.
    """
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
        code = js.get("error_code")
        if code == 429:
            # never sleep longer than a runner can afford; give up instead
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
    """Fetch a photo ourselves; fastpic blocks Telegram's own fetcher."""
    try:
        b = requests.get(url, headers={"User-Agent": UA}, timeout=40).content
    except Exception:
        return None
    if len(b) < 4096:                       # placeholder / dead thumb
        return None
    return b


def album(photos, caption, max_photos=12, max_singles=3):
    """Send real media groups. Returns True if at least one chunk landed."""
    seen_hash = set()
    blobs = []
    for p in photos[:max_photos]:
        b = grab(p)
        if not b:
            continue
        h = hash(b)
        if h in seen_hash:                  # Telegram rejects duplicate bytes
            continue
        seen_hash.add(h)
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
        # One bad photo kills the whole group. Fall back to a FEW singles only:
        # a full 10-photo fallback would multiply the message count and trip the
        # per-chat rate limit.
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

    rows = []
    for p in (1, 2):
        url = SITE if p == 1 else f"{SITE}page/{p}/"
        html = s.get(url, headers=H, timeout=30).text
        if "/antibot/index.php" in html:
            solve_antibot(s)
            html = s.get(url, headers=H, timeout=30).text
        rows += parse_listing(html)

    seen = load_state(STATE_NAME)          # {sha256(id)[:32]: iso date}
    new = [r for r in rows if hid(r["id"]) not in seen]
    if not new:
        return 0

    # HARD CAP. Every item costs one message + 1-3 albums, so a big backlog is
    # what actually blows the 25-minute runner budget and the per-chat rate
    # limit. Six per run keeps a single run well under both.
    cap = int(os.environ.get("XT_MAX", "6"))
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
    for i, o in enumerate(items, 1):
        cap_text = line_for(i, o)
        if album(o["photos"], cap_text, max_photos=12, max_singles=3):
            sent += 1
        seen[hid(o["id"])] = now
        save_state(STATE_NAME, seen)        # incremental: survives a mid-run kill
        time.sleep(1.5)

    print(f"delivered {sent}/{len(items)}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
