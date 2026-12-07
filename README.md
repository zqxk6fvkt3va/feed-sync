# feed-sync

Small scheduled jobs that watch a couple of feeds and push new items to a private
Telegram bot. Runs entirely on GitHub Actions, no server required.

## Layout

- `scripts/xt_monitor.py` — solves a click-captcha on an HTML listing, reads the
  real torrent size from the `.torrent` in memory, posts a digest + photo albums.
- `scripts/sp_monitor.py` — pulls a JSON API, posts one info message + one album
  per new item.
- `scripts/_gh_state.py` — stores the "already seen" set in `state/*.json` through
  the Contents API. Only `sha256(id)` is persisted, never titles or raw ids.
- `.github/workflows/sync.yml` — runs both every 2 hours.

## Secrets

| name | purpose |
|---|---|
| `TORR_BOT_TOKEN` | Telegram bot token |
| `TORR_OWNER_ID` | the only chat allowed to receive anything |
| `STATE_TOKEN` | fine-grained PAT with `Contents: read & write`, used to commit state |

No chat id is ever accepted from a caller: `tg()` refuses anything outside
`ALLOWED_CHATS`.

<!-- trigger 1796560076 -->
<!-- t1796564698 -->

<!-- 2026-12-07T12:39:54Z -->
