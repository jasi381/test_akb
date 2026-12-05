#!/usr/bin/env python3
"""Cache the carousel posts of a public Instagram account in instagram/posts.json.

Runs logged out (no Instagram account needed) using Instaloader. Designed for a
once-a-day cron: it scans only recent posts, keeps carousels (skipping videos and
single images), merges them into the existing JSON by shortcode, and never
overwrites good data after a block.

Usage (from the repo root):
    python instagram/fetch.py --dry-run         # fetch + print, write nothing
    python instagram/fetch.py                   # incremental update (last 3 days)
    python instagram/fetch.py --days 30         # one-off backfill of 30 days
    python instagram/fetch.py --save-media      # also download slide images

Exit codes:
    0  success (file written, or dry run finished)
    3  Instagram blocked, throttled or returned an empty timeline (file untouched)
    4  account missing or private (file untouched)
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import instaloader
from instaloader.exceptions import (
    BadResponseException,
    ConnectionException,
    LoginRequiredException,
    PrivateProfileNotFollowedException,
    ProfileNotExistsException,
    QueryReturnedForbiddenException,
    TooManyRequestsException,
)

HERE = Path(__file__).resolve().parent
DEFAULT_USERNAME = "akaal_purakh_ki_bani"
SCHEMA_VERSION = 2


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #

def make_loader() -> instaloader.Instaloader:
    # Metadata only: we never let Instaloader write files itself.
    return instaloader.Instaloader(
        download_pictures=False,
        download_videos=False,
        download_video_thumbnails=False,
        download_geotags=False,
        download_comments=False,
        save_metadata=False,
        compress_json=False,
        quiet=True,
        max_connection_attempts=2,
    )


def carousel_to_dict(post: instaloader.Post) -> dict | None:
    """Image slides of a carousel post, or None if it has no image slides."""
    slides = [
        {"index": i, "url": node.display_url, "local": None}
        for i, node in enumerate(post.get_sidecar_nodes())
        if not node.is_video
    ]
    if not slides:
        return None
    return {
        "shortcode": post.shortcode,
        "permalink": f"https://www.instagram.com/p/{post.shortcode}/",
        "taken_at": post.date_utc.replace(tzinfo=timezone.utc).isoformat(),
        "caption": post.caption or "",
        "hashtags": post.caption_hashtags,
        "likes": post.likes,
        "comments": post.comments,
        "slide_count": len(slides),
        "slides": slides,  # "url" is a signed CDN link that expires; "local" is permanent
    }


def fetch_carousels(loader, username: str, since: datetime | None, max_posts: int):
    """Return (account, [carousel, ...] newest first, scanned [(date, type, code)])."""
    profile = instaloader.Profile.from_username(loader.context, username)
    if profile.is_private:
        raise PrivateProfileNotFollowedException(f"@{username} is private")

    account = {
        "username": profile.username,
        "full_name": profile.full_name,
        "biography": profile.biography,
        "followers": profile.followers,
        "profile_pic_url": profile.profile_pic_url,
    }

    carousels, scanned, old_streak = [], [], 0
    for index, post in enumerate(profile.get_posts()):
        taken = post.date_utc.replace(tzinfo=timezone.utc)
        scanned.append((taken, post.typename, post.shortcode))
        # Pinned posts (up to 3) sit at the top regardless of date. Logged out,
        # Instaloader can't always tell they're pinned, so old posts in the first
        # 3 slots never end the scan. After that, stop after 3 old posts in a row.
        if since and taken < since:
            if post.is_pinned or index < 3:
                continue
            old_streak += 1
            if old_streak >= 3:
                break
            continue
        old_streak = 0
        if post.typename == "GraphSidecar":
            item = carousel_to_dict(post)
            if item:
                carousels.append(item)
                if len(carousels) >= max_posts:
                    break
        time.sleep(1.5)  # stay gentle; anonymous access is heavily throttled
    return account, carousels, scanned


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #

def load_cache(path: Path) -> dict:
    if path.exists():
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("schema") == SCHEMA_VERSION:
            return data
    return {"schema": SCHEMA_VERSION, "account": None, "updated_at": None, "posts": []}


def merge(cache: dict, account: dict, fresh: list[dict]) -> tuple[dict, int, int]:
    by_code = {p["shortcode"]: p for p in cache.get("posts", [])}
    added = updated = 0
    for p in fresh:
        old = by_code.get(p["shortcode"])
        if old is None:
            added += 1
        else:
            updated += 1
            old_local = {s["index"]: s.get("local") for s in old.get("slides", [])}
            for s in p["slides"]:
                s["local"] = s["local"] or old_local.get(s["index"])
        by_code[p["shortcode"]] = p
    posts = sorted(by_code.values(), key=lambda p: p["taken_at"], reverse=True)
    return {
        "schema": SCHEMA_VERSION,
        "account": account,
        "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "post_count": len(posts),
        "posts": posts,
    }, added, updated


def save_media(posts: list[dict], media_dir: Path) -> None:
    """Download every slide to media/<shortcode>/<index>.jpg (skips existing files)."""
    import requests

    for p in posts:
        folder = media_dir / p["shortcode"]
        folder.mkdir(parents=True, exist_ok=True)
        for s in p["slides"]:
            target = folder / f"{s['index']}.jpg"
            if not target.exists():
                r = requests.get(s["url"], timeout=30)
                r.raise_for_status()
                target.write_bytes(r.content)
                time.sleep(0.5)
            s["local"] = target.relative_to(media_dir.parent).as_posix()


def write_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--username", default=os.environ.get("IG_USERNAME", DEFAULT_USERNAME))
    ap.add_argument("--out", default=str(HERE / "posts.json"))
    ap.add_argument("--days", type=int, default=3, help="scan window in days (default 3)")
    ap.add_argument("--max-posts", type=int, default=50, help="max carousels per run")
    ap.add_argument("--save-media", action="store_true", help="download slides to media/")
    ap.add_argument("--dry-run", action="store_true", help="fetch and print, write nothing")
    args = ap.parse_args()

    out = Path(args.out)
    since = datetime.now(timezone.utc) - timedelta(days=args.days)

    print(f"Fetching carousels of @{args.username} since {since:%Y-%m-%d %H:%M} UTC")
    try:
        account, fresh, scanned = fetch_carousels(make_loader(), args.username, since,
                                                  args.max_posts)
    except (ProfileNotExistsException, PrivateProfileNotFollowedException) as e:
        print(f"ERROR: account unavailable: {e}", file=sys.stderr)
        print("Note: Instagram also answers 404 to logged-out requests it refuses to serve, "
              "so this can be a block rather than a missing account.", file=sys.stderr)
        return 4
    except (TooManyRequestsException, QueryReturnedForbiddenException,
            LoginRequiredException, ConnectionException, BadResponseException) as e:
        print(f"ERROR: Instagram blocked or throttled this request: {e}", file=sys.stderr)
        print("Cache left untouched. Try again later or from a home connection.", file=sys.stderr)
        return 3

    print(f"Account: {account['full_name']} (@{account['username']}), "
          f"{account['followers']} followers")
    if not scanned:
        # A public account with posts never yields an empty timeline; this is
        # Instagram refusing the logged-out request, not "no new posts".
        print("ERROR: Instagram returned an empty timeline (logged-out limit). "
              "Cache left untouched.", file=sys.stderr)
        return 3

    kinds = {"GraphSidecar": "carousel", "GraphVideo": "video", "GraphImage": "image"}
    print(f"Scanned {len(scanned)} post(s):")
    for taken, typename, code in scanned[:10]:
        print(f"  {taken:%Y-%m-%d %H:%M}  {kinds.get(typename, typename):<8} {code}")

    print(f"Kept {len(fresh)} carousel(s):")
    for p in fresh[:10]:
        cap = " ".join(p["caption"].split())[:50]
        print(f"  {p['taken_at'][:16]}  {p['slide_count']} slides  {p['shortcode']}  {cap}")

    cache = load_cache(out)
    if args.save_media and not args.dry_run:
        save_media(fresh, out.parent / "media")

    merged, added, updated = merge(cache, account, fresh)
    print(f"Merge: {added} new, {updated} updated, {merged['post_count']} total in cache")

    if args.dry_run:
        print("Dry run: nothing written.")
        return 0
    write_atomic(out, merged)
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
