#!/usr/bin/env python3
"""Turn SGPC's Sri Harmandir Sahib kirtan duty PDF into per-day carousel JSON.

SGPC publishes the current fortnight's list (English) at a fixed URL. Each of the
8 numbered columns is one ragi jatha's assignment for the day; most columns hold
two time slots (a morning one and an afternoon/evening one). Slot timings change
with the season, so they are read from the PDF header, never hard-coded.

Usage (from the repo root):
    python ragi/build.py                       # download the current PDF and build
    python ragi/build.py --pdf duty_en.pdf     # build from a local PDF
    python ragi/build.py --dry-run             # parse and print, write nothing

Output:
    ragi/days/YYYY-MM-DD.json   one carousel per date (what the app reads)
    ragi/index.json             period, dates available, source info
    ragi/source/<from>_<to>.pdf the PDF each build came from

Exit codes: 0 ok · 3 download failed · 5 PDF layout not understood (nothing written)
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pdfplumber

HERE = Path(__file__).resolve().parent
SOURCE_URL = "https://hs.sgpc.net/kirtan_duty_english_pdf.php"
SCHEMA_VERSION = 1

TIME_RANGE = re.compile(r"(\d{1,2})-(\d{2})-?\s+to\s+(?:(\d{1,2})-(\d{2})|till)", re.I)
DATE_CELL = re.compile(r"^(\d{2})\.(\d{2})\.(\d{4})$")
PERIOD = re.compile(r"From\s+(\d{2})-(\d{2})-(\d{4})\s+To\s+(\d{2})-(\d{2})-(\d{4})", re.I)


class LayoutError(Exception):
    """The PDF doesn't look like the duty list this parser was written for."""


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #

def _slot_from_words(words: list[dict]) -> dict | None:
    text = " ".join(w["text"] for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])))
    m = TIME_RANGE.search(text)
    if not m:
        return None
    low = text.lower()
    if "assa" in low or "asa" in low.split():
        label = "Asa Di Vaar"
    elif "sodar" in low:
        label = "Sodar"
    elif "aarti" in low:
        label = "Aarti"
    elif "completion" in low:
        label = "Till completion"
    else:
        label = next((k for k in ("Morning", "Noon", "Evening", "Night") if k.lower() in low), "")
    return {
        "start_12h": (int(m.group(1)), int(m.group(2))),
        "end_12h": (int(m.group(3)), int(m.group(4))) if m.group(3) else None,
        "label": label,
        "broadcast": "broadcasting" in low,
        "raw": text,
    }


def _nearest(columns: dict[int, float], x_mid: float) -> int:
    return min(columns, key=lambda c: abs(columns[c] - x_mid))


def parse_pdf(data: bytes) -> dict:
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        if len(pdf.pages) != 1:
            raise LayoutError(f"expected 1 page, got {len(pdf.pages)}")
        words = pdf.pages[0].extract_words()

    full_text = " ".join(w["text"] for w in words)
    pm = PERIOD.search(full_text)
    if not pm:
        raise LayoutError("period line ('From dd-mm-yyyy To dd-mm-yyyy') not found")
    g = list(map(int, pm.groups()))
    period = (date(g[2], g[1], g[0]), date(g[5], g[4], g[3]))

    # Column-number rows ("1 2 3 4" and "5 6 7 8") start each block.
    rows: dict[int, list[dict]] = {}
    for w in words:
        rows.setdefault(round(w["top"]), []).append(w)
    number_rows = [
        (top, {int(w["text"]): (w["x0"] + w["x1"]) / 2 for w in ws})
        for top, ws in sorted(rows.items())
        if len(ws) == 4 and all(w["text"].isdigit() for w in ws)
    ]
    if len(number_rows) != 2:
        raise LayoutError(f"expected 2 column-number rows, found {len(number_rows)}")
    date_labels = sorted(w["top"] for w in words if w["text"] == "Date")
    if len(date_labels) != 2:
        raise LayoutError(f"expected 2 'Date' labels, found {len(date_labels)}")

    columns: dict[int, dict] = {}
    assignments: dict[date, dict[int, str]] = {}
    for b, (num_top, centers) in enumerate(number_rows):
        divider = date_labels[b]
        block_end = number_rows[1][0] if b == 0 else float("inf")
        block = [w for w in words if num_top + 2 < w["top"] < block_end]
        date_rows = sorted((w["top"], w) for w in block if DATE_CELL.match(w["text"]))
        if not date_rows:
            raise LayoutError(f"block {b + 1}: no date rows")
        first_row_top = date_rows[0][0]

        # Header: words between the number row and the first date row, split by
        # the "Date" label into the first and second slot of each column.
        header = [w for w in block if w["top"] < first_row_top - 2 and w["text"] != "Date"]
        for col in centers:
            mine = [w for w in header if _nearest(centers, (w["x0"] + w["x1"]) / 2) == col]
            above = [w for w in mine if w["top"] < divider]
            below = [w for w in mine if w["top"] > divider]
            first, second = _slot_from_words(above), _slot_from_words(below)
            if first is None:
                raise LayoutError(f"column {col}: no time range in header")
            # A column with one long slot (Asa Di Vaar) can have a stray
            # "Broadcasting" under the divider; it belongs to that one slot.
            if second is None and any(w["text"].lower() == "broadcasting" for w in below):
                first["broadcast"] = True
            columns[col] = {"slots": [s for s in (first, second) if s]}

        # Data rows: names share the date cell's line.
        for top, dw in date_rows:
            d, m, y = map(int, DATE_CELL.match(dw["text"]).groups())
            day = date(y, m, d)
            cells: dict[int, list[str]] = {c: [] for c in centers}
            for w in block:
                if abs(w["top"] - top) < 3 and w["x0"] > dw["x1"] + 5:
                    cells[_nearest(centers, (w["x0"] + w["x1"]) / 2)].append(w)
            for col, ws in cells.items():
                name = " ".join(w["text"] for w in sorted(ws, key=lambda w: w["x0"]))
                if not name:
                    raise LayoutError(f"{day}: column {col} is empty")
                assignments.setdefault(day, {})[col] = name

    if sorted(columns) != list(range(1, 9)):
        raise LayoutError(f"expected columns 1-8, got {sorted(columns)}")
    bad = [str(d) for d, cols in assignments.items() if len(cols) != 8]
    if bad:
        raise LayoutError(f"dates without 8 jathas: {bad}")
    _to_24h(columns)
    return {"period": period, "columns": columns, "assignments": assignments}


def _to_24h(columns: dict[int, dict]) -> None:
    """The PDF uses a 12-hour clock without am/pm. Walk the slots in day order
    (every first slot by column, then every second slot) and add 12 hours
    whenever the clock would go backwards."""
    ordered = [columns[c]["slots"][0] for c in sorted(columns)]
    ordered += [columns[c]["slots"][1] for c in sorted(columns) if len(columns[c]["slots"]) > 1]
    last = 0
    for slot in ordered:
        for key in ("start_12h", "end_12h"):
            hm = slot[key]
            if hm is None:
                slot[key.replace("_12h", "")] = None
                continue
            minutes = (hm[0] % 12) * 60 + hm[1]
            while minutes < last:
                minutes += 12 * 60
            last = minutes
            slot[key.replace("_12h", "")] = f"{minutes // 60 % 24:02d}:{minutes % 60:02d}"
        if slot["start"] and slot["end"] and slot["end"] <= slot["start"]:
            raise LayoutError(f"slot ends before it starts: {slot['raw']}")


# --------------------------------------------------------------------------- #
# Carousel JSON
# --------------------------------------------------------------------------- #

def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")


def initials(name: str) -> str:
    parts = [p for p in name.split() if p.lower() not in ("bhai", "bibi", "giani")]
    return "".join(p[0] for p in parts[:2]).upper()


def load_images(path: Path) -> dict[str, str]:
    """ragis.json maps a ragi's name (as printed in the PDF) to a photo URL."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {slug(k): v for k, v in data.items() if v and not k.startswith("_")}


def build_days(parsed: dict, images: dict[str, str], source: dict) -> dict[str, dict]:
    days = {}
    for day, cols in sorted(parsed["assignments"].items()):
        cards = []
        for col, name in cols.items():
            for slot in parsed["columns"][col]["slots"]:
                cards.append({
                    "start": slot["start"],
                    "end": slot["end"],             # null = until the day's last kirtan ends
                    "label": slot["label"],
                    "broadcast": slot["broadcast"],
                    "duty_column": col,
                    "ragi": {
                        "id": slug(name),
                        "name": name,
                        "image": images.get(slug(name)),   # null → show initials avatar
                        "initials": initials(name),
                    },
                })
        cards.sort(key=lambda c: c["start"])
        for i, c in enumerate(cards):
            c["position"] = i + 1
        days[day.isoformat()] = {
            "schema": SCHEMA_VERSION,
            "date": day.isoformat(),
            "timezone": "Asia/Kolkata",
            "place": "Sachkhand Sri Harmandir Sahib, Sri Amritsar",
            "card_count": len(cards),
            "cards": cards,
            "source": source,
        }
    return days


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #

def download(url: str) -> bytes:
    import requests

    r = requests.get(url, timeout=60, headers={"User-Agent": "akb-feed/1.0 (+github actions)"})
    r.raise_for_status()
    if not r.content.startswith(b"%PDF"):
        raise ValueError(f"not a PDF (content-type {r.headers.get('content-type')})")
    return r.content


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--pdf", help="local PDF instead of downloading")
    ap.add_argument("--url", default=SOURCE_URL)
    ap.add_argument("--out", default=str(HERE))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--show", help="print this date's carousel (YYYY-MM-DD)")
    args = ap.parse_args()
    out = Path(args.out)

    try:
        data = Path(args.pdf).read_bytes() if args.pdf else download(args.url)
    except Exception as e:
        print(f"ERROR: could not get the PDF: {e}", file=sys.stderr)
        return 3

    try:
        parsed = parse_pdf(data)
    except LayoutError as e:
        print(f"ERROR: PDF layout changed, nothing written: {e}", file=sys.stderr)
        return 5

    start, end = parsed["period"]
    sha = hashlib.sha256(data).hexdigest()
    source = {
        "url": args.url,
        "period": {"from": start.isoformat(), "to": end.isoformat()},
        "pdf_sha256": sha,
        "pdf": f"source/{start}_{end}.pdf",
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    days = build_days(parsed, load_images(out / "ragis.json"), source)

    print(f"Period {start} → {end}: {len(days)} days, "
          f"{len(next(iter(days.values()))['cards'])} cards per day")
    for col in sorted(parsed["columns"]):
        slots = ", ".join(f"{s['start']}–{s['end'] or 'end'} {s['label']}"
                          f"{' 📡' if s['broadcast'] else ''}"
                          for s in parsed["columns"][col]["slots"])
        print(f"  column {col}: {slots}")

    show = args.show or (date.today().isoformat() if date.today().isoformat() in days else None)
    if show and show in days:
        print(f"\n{show}:")
        for c in days[show]["cards"]:
            print(f"  {c['position']:>2}. {c['start']}–{c['end'] or '…':<5} "
                  f"{c['label']:<16} {c['ragi']['name']}")

    if args.dry_run:
        print("\nDry run: nothing written.")
        return 0

    # Rebuild when either input changes: a new PDF or edited photos in ragis.json.
    images_path = out / "ragis.json"
    build_key = hashlib.sha256(
        data + (images_path.read_bytes() if images_path.exists() else b"")).hexdigest()
    index_path = out / "index.json"
    old = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    if old.get("build_key") == build_key:
        print("PDF and ragis.json unchanged since last build; nothing to do.")
        return 0

    (out / "source").mkdir(parents=True, exist_ok=True)
    (out / source["pdf"]).write_bytes(data)
    for d, payload in days.items():
        write_json(out / "days" / f"{d}.json", payload)
    dates = sorted({p.stem for p in (out / "days").glob("*.json")})
    write_json(index_path, {
        "schema": SCHEMA_VERSION,
        "current_period": source["period"],
        "pdf_sha256": sha,
        "build_key": build_key,
        "dates": dates,
        "updated_at": source["built_at"],
    })
    print(f"Wrote {len(days)} day files and index.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
