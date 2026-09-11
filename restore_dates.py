#!/usr/bin/env python3
"""
Restore creation dates that a metadata-losing transcode zeroed out, deriving
them from the filename or the containing folder.

The old recompress_mp4.sh left files with CreateDate = 0000:00:00 00:00:00.
Samsung/Android names the capture time into the file itself
(20240121_093426.mp4), and albums are foldered by date, so the information is
usually recoverable.

Only files whose dates are actually missing are touched, and only the
fixed-width time fields inside moov are written -- nothing is remuxed and no
byte moves. That makes the operation idempotent: re-running it is a no-op.
"""

import argparse
import datetime
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mp4meta

MONTHS = {m.lower(): i for i, m in enumerate(
    ["January", "February", "March", "April", "May", "June", "July",
     "August", "September", "October", "November", "December"], 1)}

# Ordered: the first pattern that yields a valid datetime wins. Filename
# evidence always beats folder evidence -- an album folder spans several days,
# so 2023.08.11/20230809_115059.mp4 must resolve to the 9th, not the 11th.
FILE_PATTERNS = [
    # WP_20140704_12_30_45_Pro.mp4
    ("filename", re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})_(\d{2})_(\d{2})_(\d{2})(?!\d)")),
    # 20240121_093426.mp4, VID_..., Screen_Recording_..., YouCut_...123 (millis)
    ("filename", re.compile(r"(?<!\d)((?:19|20)\d{2})(\d{2})(\d{2})[_-](\d{2})(\d{2})(\d{2})\d{0,3}(?!\d)")),
]

DATE_ONLY_FILE = [
    ("filename-date", re.compile(r"(?<!\d)((?:19|20)\d{2})[.\-_]?(\d{2})[.\-_]?(\d{2})(?!\d)")),
]

FOLDER_PATTERNS = [
    # 2024.01.22 Remarkables ... / 2024.01.2-24 Yi Ying (range: take the first day)
    ("folder", re.compile(r"(?<!\d)((?:19|20)\d{2})[.\-_](\d{1,2})[.\-_](\d{1,2})(?!\d)"), "ymd"),
    # Jah Ja 11.03.2024
    ("folder", re.compile(r"(?<!\d)(\d{1,2})[.\-_](\d{1,2})[.\-_]((?:19|20)\d{2})(?!\d)"), "dmy"),
    # 28.12.22 / 23.09.24 -- all two digits, order not stated by the name
    ("folder", re.compile(r"(?<!\d)(\d{1,2})[.\-_](\d{1,2})[.\-_](\d{2})(?!\d)"), "amb2"),
    # 2022.06 France 2022  -> month precision
    ("folder-month", re.compile(r"(?<!\d)((?:19|20)\d{2})[.\-_](\d{1,2})(?!\d)"), "ym"),
]

MONTH_NAME = re.compile(
    r"(?i)\b(" + "|".join(MONTHS) + r")\s+((?:19|20)\d{2})\b")


def _mk(y, mo, d, h=0, mi=0, s=0):
    try:
        return datetime.datetime(y, mo, d, h, mi, s)
    except ValueError:
        return None


def parse_datetime(rel_path, allow_folder=True):
    """
    Return (datetime, source, precision) or (None, None, None).

    precision: 'second' | 'day' | 'month'
    """
    name = os.path.basename(rel_path)
    folder = os.path.dirname(rel_path)

    for src, pat in FILE_PATTERNS:
        m = pat.search(name)
        if m:
            dt = _mk(*(int(g) for g in m.groups()))
            if dt:
                return dt, src, "second"

    for src, pat in DATE_ONLY_FILE:
        m = pat.search(name)
        if m:
            dt = _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if dt:
                return dt, src, "day"

    if not allow_folder:
        return None, None, None

    for src, pat, kind in FOLDER_PATTERNS:
        m = pat.search(folder)
        if not m:
            continue
        if kind == "ymd":
            dt = _mk(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            prec = "day"
        elif kind == "dmy":
            dt = _mk(int(m.group(3)), int(m.group(2)), int(m.group(1)))
            prec = "day"
        elif kind == "amb2":
            # Folder convention: yyyy-mm-dd where a 4-digit year is present
            # (handled above), otherwise dd-mm-yy. So 28.12.22 -> 2022-12-28
            # and 23.09.24 -> 2024-09-23. A future or impossible date means the
            # digits were not a date at all, so it is refused.
            d, mo, y = (int(g) for g in m.groups())
            dt = _mk(2000 + y, mo, d)
            if dt is None or dt.date() > datetime.date.today():
                continue
            prec = "day"
        else:
            dt = _mk(int(m.group(1)), int(m.group(2)), 1)
            prec = "month"
        if dt:
            return dt, src, prec

    m = MONTH_NAME.search(folder)
    if m:
        dt = _mk(int(m.group(2)), MONTHS[m.group(1).lower()], 1)
        if dt:
            return dt, "folder-month", "month"

    return None, None, None


def main():
    p = argparse.ArgumentParser(
        description="Restore zeroed video creation dates from filename/folder.")
    p.add_argument("--root", default="/home/romain/Documents/Perso/phone/sd")
    p.add_argument("--log", help="only consider paths listed here "
                                 "(default <root>/processed_videos.log)")
    p.add_argument("--scan", action="store_true",
                   help="walk --root instead of reading the log")
    p.add_argument("--dry-run", action="store_true", help="report only")
    p.add_argument("--no-folder", action="store_true",
                   help="use only filename evidence, never the folder")
    p.add_argument("--min-precision", choices=["second", "day", "month"],
                   default="day", help="skip guesses coarser than this")
    # store_true with default=True can never be switched off; BooleanOptionalAction
    # gives the --no-set-mtime that the help text implied existed.
    p.add_argument("--set-mtime", action=argparse.BooleanOptionalAction, default=True,
                   help="also set the file's modification time")
    p.add_argument("--skip-recent", type=int, default=120,
                   help="ignore files modified in the last N seconds "
                        "(avoids racing a running transcode)")
    args = p.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    rank = {"second": 0, "day": 1, "month": 2}
    limit = rank[args.min_precision]

    if args.scan:
        rels = []
        for dp, _, names in os.walk(args.root):
            for n in names:
                if n.lower().endswith((".mp4", ".mov")):
                    rels.append(os.path.relpath(os.path.join(dp, n), args.root))
    else:
        log = args.log or os.path.join(args.root, "processed_videos.log")
        with open(log) as f:
            rels = [l.strip() for l in f if l.strip()]

    seen, ordered = set(), []
    for r in rels:
        if r not in seen:
            seen.add(r)
            ordered.append(r)

    now = datetime.datetime.now().timestamp()
    counts = {"ok": 0, "missing_file": 0, "has_date": 0, "unparsed": 0,
              "too_coarse": 0, "skipped_recent": 0, "restored": 0, "error": 0}
    by_source = {}
    unparsed, restored = [], []

    for rel in ordered:
        full = os.path.join(args.root, rel)
        if not os.path.isfile(full):
            counts["missing_file"] += 1
            continue
        try:
            if now - os.path.getmtime(full) < args.skip_recent:
                counts["skipped_recent"] += 1
                print(f"  [busy]   {rel}")
                continue
            if not mp4meta.dates_missing(full):
                counts["has_date"] += 1
                continue
        except Exception as e:
            counts["error"] += 1
            print(f"  [error]  {rel}: {type(e).__name__}: {e}")
            continue

        dt, src, prec = parse_datetime(rel, allow_folder=not args.no_folder)
        if dt is None:
            counts["unparsed"] += 1
            unparsed.append(rel)
            continue
        if rank[prec] > limit:
            counts["too_coarse"] += 1
            unparsed.append(f"{rel}  (only {prec}: {dt:%Y-%m-%d})")
            continue

        by_source[src] = by_source.get(src, 0) + 1
        restored.append((rel, dt, src, prec))
        if args.dry_run:
            continue
        try:
            n = mp4meta.stamp_times(full, mp4meta.to_mp4_time(dt))
            if args.set_mtime:
                ts = dt.timestamp()
                os.utime(full, (ts, ts))
            counts["restored"] += 1
            print(f"  [set]    {rel}  ->  {dt:%Y-%m-%d %H:%M:%S}  ({src}, {n} boxes)")
        except Exception as e:
            counts["error"] += 1
            print(f"  [error]  {rel}: {type(e).__name__}: {e}")

    print("\n" + "=" * 62)
    if args.dry_run:
        print(f" WOULD RESTORE : {len(restored)}")
        for rel, dt, src, prec in restored[:15]:
            print(f"    {dt:%Y-%m-%d %H:%M:%S}  [{src}/{prec}]  {rel}")
        if len(restored) > 15:
            print(f"    ... and {len(restored) - 15} more")
    else:
        print(f" Restored      : {counts['restored']}")
    print(f" Already dated : {counts['has_date']}")
    print(f" No date found : {counts['unparsed']}   Too coarse: {counts['too_coarse']}")
    print(f" Not on disk   : {counts['missing_file']}   Busy: {counts['skipped_recent']}   Errors: {counts['error']}")
    if by_source:
        print(f" Evidence      : " + ", ".join(f"{k}={v}" for k, v in sorted(by_source.items())))
    if unparsed:
        print("\n Unresolved:")
        for u in unparsed[:20]:
            print(f"    {u}")
        if len(unparsed) > 20:
            print(f"    ... and {len(unparsed) - 20} more")
    print("=" * 62)


if __name__ == "__main__":
    main()
