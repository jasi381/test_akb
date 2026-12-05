# akb-feed

Two independent GitHub Actions that keep two JSON feeds fresh. The app reads each
one on its own from `raw.githubusercontent.com`.

| Feed | Workflow | Runs | Writes |
|---|---|---|---|
| Instagram carousels of [@akaal_purakh_ki_bani](https://www.instagram.com/akaal_purakh_ki_bani/) | `instagram.yml` | daily 07:11 IST | `instagram/posts.json`, `instagram/media/` |
| Sri Harmandir Sahib ragi duty | `ragi.yml` | daily 05:47 IST (commits only when SGPC posts a new PDF) | `ragi/days/*.json`, `ragi/index.json` |

## Reading from the app

```
BASE = https://raw.githubusercontent.com/<user>/<repo>/main

GET {BASE}/instagram/posts.json         → carousel posts, newest first
GET {BASE}/instagram/<slide.local>      → slide image (permanent copy)
GET {BASE}/ragi/days/2026-12-05.json    → that day's duty carousel (use the IST date)
GET {BASE}/ragi/index.json              → which dates exist
```

### `instagram/posts.json`

```json
{
  "schema": 2,
  "account": { "username": "akaal_purakh_ki_bani", "full_name": "AKB", "followers": 29987 },
  "updated_at": "2026-12-05T01:42:10+00:00",
  "post_count": 1,
  "posts": [{
    "shortcode": "DgjzhuuI3z2",
    "permalink": "https://www.instagram.com/p/DgjzhuuI3z2/",
    "taken_at": "2026-12-05T08:02:00+00:00",
    "caption": "…",
    "likes": 213,
    "slide_count": 3,
    "slides": [{ "index": 0, "url": "https://…cdninstagram…", "local": "media/DgjzhuuI3z2/0.jpg" }]
  }]
}
```

Only carousels are kept; videos, single images and video slides inside carousels
are skipped. Use `local`: the Instagram `url` is signed and expires.

### `ragi/days/<date>.json`

```json
{
  "date": "2026-12-05",
  "timezone": "Asia/Kolkata",
  "card_count": 15,
  "cards": [{
    "position": 2,
    "start": "03:55", "end": "07:00",
    "label": "Asa Di Vaar",
    "broadcast": true,
    "duty_column": 2,
    "ragi": { "id": "bhai-jujhar-singh", "name": "Bhai Jujhar Singh", "image": null, "initials": "JS" }
  }]
}
```

`end: null` on the last card means "until the day's kirtan completes". The current
card is the one where `start <= now(IST) < end`.

**Photos:** fill `ragi/ragis.json` (name exactly as printed in the PDF → image URL).
Pushing a change to that file triggers a rebuild; until a photo is added the app
shows `initials`.

## Local runs

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python instagram/fetch.py --dry-run
.venv/bin/python ragi/build.py --dry-run
```

## When something breaks

- **Instagram exit 3:** Instagram blocked the logged-out request (GitHub's datacenter
  IPs are often blocked). Cache is untouched. Fallback: run the same script daily
  from a home Mac with launchd and push the JSON.
- **Ragi exit 5:** SGPC changed the PDF layout. Nothing is written, so the app keeps
  the last good days. The error says which check failed.
