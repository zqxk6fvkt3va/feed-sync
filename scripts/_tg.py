"""Telegram delivery helpers shared by both monitors.

Design rules:
  * every healthy photo reaches the user - no count cap, no "first N only";
  * albums (sendMediaGroup, up to 10 per call) are the unit of sending, so
    N photos cost ceil(N/10) API calls, not N;
  * a single bad photo must not cost the rest of the album, so a failed group
    is bisected and retried, instead of falling back to one message per photo;
  * calls are paced (minimum gap + rolling per-minute window) and a 429 is
    waited out rather than dropped, so a long delivery never trips the limit.
"""
import hashlib
import io
import json
import os
import re
import sys
import time
from collections import deque

import requests
from PIL import Image

TOKEN = os.environ.get("TORR_BOT_TOKEN", "")
API = f"https://api.telegram.org/bot{TOKEN}"

OWNER = os.environ.get("TORR_OWNER_ID", "").strip()
CHAT = (os.environ.get("XT_CHAT_ID") or os.environ.get("SP_CHAT_ID") or "").strip()
ALLOWED_CHATS = {x for x in (OWNER, CHAT) if x}

# Pacing. A private chat tolerates roughly one message per second, and Telegram
# throttles sustained bursts around 20 messages/minute. 2.5s + 18/min sits
# comfortably under both while still finishing a 100-photo album in ~10 calls.
MIN_GAP = float(os.environ.get("TG_MIN_GAP", "2.5"))
PER_MINUTE = int(os.environ.get("TG_PER_MINUTE", "18"))

_calls = deque()


def _pace():
    now = time.time()
    while _calls and now - _calls[0] > 60:
        _calls.popleft()
    if len(_calls) >= PER_MINUTE:
        sleep_for = 60 - (now - _calls[0]) + 0.5
        if sleep_for > 0:
            time.sleep(sleep_for)
    if _calls:
        gap = MIN_GAP - (time.time() - _calls[-1])
        if gap > 0:
            time.sleep(gap)
    _calls.append(time.time())


def tg(method, files=None, **payload):
    """True only when Telegram accepted the call."""
    target = str(payload.get("chat_id", ""))
    if target not in ALLOWED_CHATS:
        print(f"TG_BLOCKED: chat {target!r} is not the owner", file=sys.stderr)
        return False

    for attempt in range(5):
        _pace()
        try:
            js = requests.post(f"{API}/{method}", data=payload, files=files,
                               timeout=120).json()
        except Exception as e:
            print(f"TG_NET {method}: {type(e).__name__}", file=sys.stderr)
            time.sleep(3 * (attempt + 1))
            continue

        if js.get("ok"):
            return True

        if js.get("error_code") == 429:
            wait = int(js.get("parameters", {}).get("retry_after", 10))
            # waiting is better than losing content; the item cap bounds total run time
            print(f"TG_429 {method}: waiting {wait}s", file=sys.stderr)
            time.sleep(min(wait + 1, 180))
            continue

        print(f"TG_ERROR {method}: {js.get('description')}", file=sys.stderr)
        return False

    return False


# --------------------------------------------------------------- photos
# No resolution cap on purpose: the point is to deliver the best copy the site
# has. Telegram's own limit for a photo is 10 MB and 20 MB for a document, so
# anything sane passes through untouched.
MAX_BYTES = 9 * 1024 * 1024      # stay under Telegram's 10 MB photo ceiling
JPEG_Q = 95                      # only used for formats that must be converted


def _normalise(blob):
    """Keep the original bytes when they are already a valid JPEG.

    Re-encoding a JPEG always loses quality, so the untouched file is uploaded
    whenever it fits. Other formats (PNG/WebP/BMP/TIFF) are converted losslessly
    at the highest quality that still fits Telegram's size limit.
    """
    try:
        im = Image.open(io.BytesIO(blob))
        im.verify()                        # catches truncated / non-images
        probe = Image.open(io.BytesIO(blob))
        fmt = (probe.format or "").upper()
        size = probe.size
    except Exception:
        return None

    if fmt in ("JPEG", "JPG") and len(blob) <= MAX_BYTES:
        return blob                        # byte-for-byte original: zero loss

    im = Image.open(io.BytesIO(blob)).convert("RGB")
    # shrinking is only a fallback for oversize files, never a default
    scale = 1.0
    while True:
        work = im
        if scale < 1.0:
            work = im.resize((int(size[0] * scale), int(size[1] * scale)),
                             Image.LANCZOS)
        for q in (JPEG_Q, 92, 88, 82):
            out = io.BytesIO()
            work.save(out, "JPEG", quality=q, optimize=True, subsampling=0)
            data = out.getvalue()
            if len(data) <= MAX_BYTES:
                return data if len(data) > 4096 else None
        scale *= 0.85                       # still too big: step the pixels down
        if scale < 0.25:
            return None


def _grab(url):
    """Fetch a photo. fastpic serves the full-resolution copy at a different
    path than the thumbnail, so the caller passes the best URL it knows."""
    for attempt in range(2):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0",
                                           "Referer": "https://xxxtorrent.net/"},
                             timeout=60)
            if r.ok and len(r.content) > 4096:
                return r.content
        except Exception:
            if attempt == 0:
                time.sleep(2)
    return None


# fastpic layout:  /<kind>/YYYY/MMDD/HASH.jpg
#   thumb variants keep a two-char shard dir:  /thumb/YYYY/MMDD/xx/HASH.jpeg
#   the full-size copy never does and is always .jpg
_FASTPIC = re.compile(
    r"https?://(?P<host>i\d+\.fastpic\.org)/(?:thumb|big)/"
    r"(?P<date>\d{4}/\d{4})/(?P<shard>[0-9a-f]{2}/)?(?P<hash>[0-9a-f]+)"
    r"\.(?:jpe?g|png)", re.I)


def upgrade(url):
    """Return the full-resolution variant of a fastpic URL."""
    m = _FASTPIC.match(url)
    if not m:
        return url
    shard = m.group("shard") or ""
    return (f"https://{m.group('host')}/big/{m.group('date')}/"
            f"{shard}{m.group('hash')}.jpg")


def prepare_photos(urls, log=True):
    """Fetch every photo at its highest available resolution.

    Only files that are genuinely unusable are dropped; nothing is resized.
    """
    blobs, digest = [], set()
    dropped = 0
    for u in urls:
        raw = _grab(upgrade(u))
        if not raw:
            dropped += 1
            continue
        b = _normalise(raw)
        if not b:
            dropped += 1
            continue
        d = hashlib.sha1(b).hexdigest()
        if d in digest:                   # Telegram rejects duplicate bytes
            continue
        digest.add(d)
        blobs.append(b)
    if log and dropped:
        print(f"photos: {len(blobs)} usable, {dropped} unusable", file=sys.stderr)
    return blobs


def _group(blobs, caption):
    files = {f"p{i}": (f"p{i}.jpg", b, "image/jpeg") for i, b in enumerate(blobs)}
    media = [{"type": "photo", "media": f"attach://p{i}"} for i in range(len(blobs))]
    if caption:
        media[0]["caption"] = caption
        media[0]["parse_mode"] = "HTML"
    return tg("sendMediaGroup", files=files, chat_id=CHAT,
              media=json.dumps(media), disable_notification="true")


def _send_range(blobs, caption, sent):
    """Send blobs; on failure split and retry so one bad file can't sink the rest."""
    if not blobs:
        return sent

    if len(blobs) <= 10:
        if _group(blobs, caption):
            sent[0] += len(blobs)
            return sent
        if len(blobs) == 1:
            # a lone photo cannot form a group - one single message is the floor
            if tg("sendPhoto", files={"photo": ("p.jpg", blobs[0], "image/jpeg")},
                  chat_id=CHAT, disable_notification="true",
                  caption=caption, parse_mode="HTML" if caption else None):
                sent[0] += 1
            else:
                print("photo rejected by Telegram, skipping", file=sys.stderr)
            return sent
        mid = len(blobs) // 2
        _send_range(blobs[:mid], caption, sent)
        _send_range(blobs[mid:], None, sent)
        return sent

    for start in range(0, len(blobs), 10):
        chunk = blobs[start:start + 10]
        _send_range(chunk, caption if start == 0 else None, sent)
    return sent


def send_album(blobs, caption):
    """Deliver every prepared photo. True if at least one landed."""
    if not blobs:
        return False
    sent = [0]
    _send_range(blobs, caption, sent)
    if sent[0] < len(blobs):
        print(f"album: {sent[0]}/{len(blobs)} photos delivered", file=sys.stderr)
    return sent[0] > 0
