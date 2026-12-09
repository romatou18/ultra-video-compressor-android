#!/usr/bin/env python3
"""
Convert animated GIFs to video in batch, and replace them.

GIF stores every frame losslessly in a 256-colour palette, so a few seconds of
footage routinely costs 5-25 MB. The same clip as modern video is 10-50x
smaller (measured -- see GIF_NOTES.md).

Per file:

    find     -> a local tree (--root) or straight off the phone over adb (--adb)
    inspect  -> really a GIF? animated? any transparent pixels?
    convert  -> ffmpeg at --fps, quality-targeted (no bitrate cap unless --max-bitrate)
    verify   -> decodes, geometry and duration match, genuinely smaller
    replace  -> the video lands beside the GIF carrying its date, THEN the GIF goes

Same shape as recompress.py, and re-uses its helpers.
"""

import argparse
import datetime
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cpulimit
import metaverify
from recompress import (_Fmt, adb, decodes_cleanly, human, load_skip_list,
                        open_log_for_append, parse_rate, parse_size)

PHONE_DIR = os.path.expanduser("~/Documents/Perso/phone")
INTERNAL = "/storage/emulated/0"
SD_CARD_RE = re.compile(r"^[0-9A-F]{4}-[0-9A-F]{4}$")
# A GIF with one of these next to it under the same name was very likely already
# converted by an earlier run (the old convert_gif_webm.sh kept the GIF when its
# `rm` was commented out). Converting again would leave two copies.
VIDEO_EXTS = (".mp4", ".webm", ".mkv", ".mov", ".m4v")


# ---------------------------------------------------------------- codecs
#
# Defaults come from a bake-off on GIFs from this library: size at equal VMAF,
# no bitrate cap. See GIF_NOTES.md for the numbers.
#
# HEVC is the default although AV1 is smaller: leaving GIF already saves ~97%,
# and AV1 only moves that to ~97.5%. HEVC is proven to play on this phone (it is
# what recompress.py pushes), and on big noisy GIFs that hit the bitrate cap it
# scored 5-7 VMAF above AV1 at the same rate.

CODECS = {
    #        container, default crf, label
    # crf = the median that lands on VMAF ~93 across the test set. GIFs shrink
    # 10-50x either way, so buying quality margin costs almost no space.
    "hevc": (".mp4",  25, "HEVC (libx265)"),       # 0.74x h264 at VMAF 93
    "av1":  (".mp4",  32, "AV1 (libsvtav1)"),      # 0.65x, smallest; test playback first
    "h264": (".mp4",  23, "H.264 (libx264)"),      # 1.00x, fastest, plays anywhere
    "vp9":  (".webm", 31, "VP9 (libvpx-vp9)"),     # 1.07x -- WebM lost here
}
DEFAULT_CODEC = "hevc"


def codec_args(name, crf, kbps=0):
    """Quality-targeted (CRF) encode; with kbps > 0 (--max-bitrate), capped.

    A fixed bitrate would be wrong for GIFs: most are small, flat and short, and
    an encoder told to spend 1500 kbps on them will, producing files several
    times bigger than they need to be. CRF lets easy clips come out tiny and
    gives busy ones what they need to look the same.

    No cap by default: a cap only ever bites on the big, busy GIFs, and there it
    costs sharpness. A 716x1080 noisy GIF held to 1500 kbps scored VMAF 71-79;
    it needed about 9 Mbps for 90, and was still 15x smaller than the GIF.
    """
    capped = kbps > 0
    rate, buf = f"{kbps}k", f"{kbps * 2}k"
    if name == "av1":
        # svt-av1 turns crf + maxrate into "capped CRF". Its default overshoot
        # let a 1500k cap land at 1789k; 10% keeps it under.
        return (["-c:v", "libsvtav1", "-preset", "6", "-crf", str(crf)]
                + (["-maxrate", rate] if capped else [])
                + ["-svtav1-params", "tune=0" + (":mbr-overshoot-pct=10" if capped else "")])
    if name == "hevc":
        return (["-c:v", "libx265", "-preset", "slow", "-crf", str(crf)]
                + (["-maxrate", rate, "-bufsize", buf] if capped else [])
                + ["-tag:v", "hvc1", "-x265-params", "log-level=error"])
    if name == "h264":
        return (["-c:v", "libx264", "-preset", "slow", "-crf", str(crf)]
                + (["-maxrate", rate, "-bufsize", buf] if capped else [])
                + ["-profile:v", "high"])
    if name == "vp9":
        # libvpx: -crf with -b:v N is "constrained quality" (N the ceiling);
        # with -b:v 0 it is pure constant quality.
        return ["-c:v", "libvpx-vp9", "-deadline", "good", "-cpu-used", "2",
                "-row-mt", "1", "-crf", str(crf), "-b:v", rate if capped else "0"]
    raise ValueError(name)


# ---------------------------------------------------------------- inspect

def sniff(path):
    """What the file really is. Apps happily save other formats as .gif -- the
    one ".gif" left in the SD mirror is an animated WebP."""
    with open(path, "rb") as f:
        head = f.read(12)
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if head[4:8] == b"ftyp":
        return "mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "webm/mkv"
    return "unknown"


def scan_frames(path):
    """One decode pass -> (frames, transparent, error).

    ffmpeg decodes GIF to bgra with the frames already composited, so a pixel
    with alpha < 255 is genuinely see-through in the displayed animation, not
    just a frame-diff optimisation.
    """
    r = subprocess.run(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "info", "-i", path,
         "-vf", "alphaextract,signalstats,metadata=print:key=lavfi.signalstats.YMIN",
         "-f", "null", "-"], capture_output=True, text=True)
    if r.returncode != 0:
        return 0, False, (r.stderr.strip().splitlines() or ["?"])[-1]
    mins = [int(x) for x in re.findall(r"lavfi\.signalstats\.YMIN=(\d+)", r.stderr)]
    return len(mins), any(m < 255 for m in mins), None


def gif_info(path):
    """(width, height, duration or None) from ffprobe."""
    probe = metaverify.ffprobe_json(path)
    st = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    try:
        dur = float(probe["format"]["duration"])
    except (KeyError, TypeError, ValueError):
        dur = None
    return int(st.get("width") or 0), int(st.get("height") or 0), dur


# ---------------------------------------------------------------- convert

def build_filter(w, h, fps, flatten):
    """Returns (filtergraph, is_complex).

    - fps=N resamples the GIF's per-frame delays onto a constant rate and keeps
      the final frame's hold (a 2 s pause at the end stays 2 s).
    - 4:2:0 needs even dimensions; drop the odd row/column rather than rescale,
      which would soften every pixel to save one.
    - RGB->YUV with BT.709, tagged as such. Left alone, swscale converts with
      BT.601 and tags nothing, and players assume BT.709 at HD sizes -- a
      visible colour shift on exactly the larger GIFs. The tags are set here
      with setparams: in ffmpeg 8 the frame's own properties override
      -color_primaries/-color_trc on the command line, which are silently lost.
    """
    tail = (f"crop={w & ~1}:{h & ~1}:0:0,"
            "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,"
            "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709:range=tv")
    if flatten:
        return (f"color=c={flatten}:s={w}x{h}:r={fps}[bg];"
                f"[0:v]fps={fps},format=rgba[fg];"
                f"[bg][fg]overlay=shortest=1,{tail}[v]"), True
    return f"fps={fps},{tail}", False


def encode(src, dst, args, w, h, mtime, flatten):
    ext = CODECS[args.codec][0]
    graph, complex_ = build_filter(w, h, args.fps, flatten)
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", src]
    cmd += ["-filter_complex", graph, "-map", "[v]"] if complex_ else ["-vf", graph]
    cmd += codec_args(args.codec, args.crf, args.max_bitrate // 1000)
    cmd += ["-an"]
    # GIFs carry no capture date, so MediaStore dates them by file mtime. An MP4
    # is dated by its creation_time instead -- so write the GIF's mtime there,
    # or the Gallery files the video under 1970 or under today.
    stamp = datetime.datetime.fromtimestamp(mtime, datetime.timezone.utc)
    cmd += ["-metadata", "creation_time=" + stamp.strftime("%Y-%m-%dT%H:%M:%S.000000Z")]
    if ext == ".mp4":
        cmd += ["-movflags", "+faststart"]
    cmd.append(dst)
    r = subprocess.run(cmd, capture_output=True, text=True)
    return r.returncode == 0, r.stderr.strip()


def verify(out, w, h, gif_dur, fps):
    """None if the output is a faithful rendition of the GIF, else the reason."""
    if not decodes_cleanly(out):
        return "output does not decode cleanly"
    probe = metaverify.ffprobe_json(out)
    st = next((s for s in probe.get("streams", []) if s.get("codec_type") == "video"), {})
    got = (int(st.get("width") or 0), int(st.get("height") or 0))
    if got != (w & ~1, h & ~1):
        return f"geometry {got[0]}x{got[1]}, expected {w & ~1}x{h & ~1}"
    if gif_dur:
        try:
            dur = float(probe["format"]["duration"])
        except (KeyError, TypeError, ValueError):
            return "output has no duration"
        # Resampling to a constant rate can move the end by up to a frame.
        if abs(dur - gif_dur) > max(2.0 / fps, 0.02 * gif_dur):
            return f"duration {dur:.2f}s, GIF is {gif_dur:.2f}s"
    return None


# ---------------------------------------------------------------- naming

def dest_for(gif_path, ext):
    return gif_path[:-len(".gif")] + ext


def local_siblings(gif_path):
    """Same-name videos already next to this GIF (case-insensitive)."""
    d, base = os.path.split(gif_path)
    stem = base[:-len(".gif")].lower()
    try:
        names = os.listdir(d or ".")
    except OSError:
        return []
    want = {stem + e for e in VIDEO_EXTS}
    return sorted(n for n in names if n.lower() in want)


# ---------------------------------------------------------------- phone

def sh(*words):
    """Quote for the device shell. adb joins its arguments with spaces and hands
    them to sh, so a path with a space, quote or $ must be quoted here."""
    return " ".join(shlex.quote(w) for w in words)


def remote_size(path):
    out = adb("shell", f"stat -c %s {sh(path)} 2>/dev/null").stdout.strip()
    return int(out) if out.isdigit() else None


def remote_siblings(gif_path):
    stem = gif_path[:-len(".gif")]
    exts = " ".join(VIDEO_EXTS + tuple(e.upper() for e in VIDEO_EXTS))
    r = adb("shell", f'for e in {exts}; do [ -e {sh(stem)}"$e" ] && echo "$e"; done; true')
    return sorted({os.path.basename(stem) + e.lower() for e in r.stdout.split()})


def media_scan(path):
    # Re-reads a new file, and drops the row of a deleted one -- without it the
    # Gallery shows a dead GIF thumbnail until something else triggers a scan.
    adb("shell", "content call --uri content://media --method scan_file --arg "
        + shlex.quote(path))


def phone_replace(local_file, remote_gif, remote_dest, mtime):
    """Put local_file on the phone as remote_dest, then delete remote_gif.

    The GIF is removed only once the new file is in place at its final name
    with the right byte count. Any failure leaves the phone as it was.
    """
    rdir, base = os.path.split(remote_dest)
    # Leading dot: MediaProvider does not index dotfiles, so a half-pushed temp
    # never shows up in the Gallery.
    tmp = f"{rdir}/.{base}.gif2video.tmp"
    size = os.path.getsize(local_file)

    state = adb("shell", f"[ -f {sh(remote_gif)} ] && echo GIF; "
                         f"[ -e {sh(remote_dest)} ] && echo DEST; true").stdout.split()
    if "GIF" not in state:
        return f"GIF is no longer on the phone: {remote_gif}"
    if "DEST" in state:
        return f"{remote_dest} already exists on the phone"

    r = adb("push", local_file, tmp)
    if r.returncode != 0:
        adb("shell", f"rm -f {sh(tmp)}")
        return f"adb push failed: {r.stderr.strip()[:200]}"
    # `[ -s ]` would pass a short write (card full, cable pulled); compare bytes.
    got = remote_size(tmp)
    if got != size:
        adb("shell", f"rm -f {sh(tmp)}")
        return f"short push: {got} of {size} bytes"

    # The remote path is NEW, so MediaProvider inserts a fresh row dated by mtime.
    # `touch -d @epoch`, never `touch -t`: toybox applies the CURRENT UTC offset to
    # -t, so dates from the other DST phase land an hour out.
    adb("shell", f"touch -d @{int(mtime)} {sh(tmp)}")
    mv = adb("shell", f"mv {sh(tmp)} {sh(remote_dest)} && echo MOVED")
    if mv.stdout.strip() != "MOVED" or remote_size(remote_dest) != size:
        adb("shell", f"rm -f {sh(tmp)}")
        return f"could not move into place: {mv.stderr.strip()[:200]}"

    rm = adb("shell", f"rm -f {sh(remote_gif)} && [ ! -e {sh(remote_gif)} ] && echo GONE")
    media_scan(remote_dest)
    media_scan(remote_gif)
    if rm.stdout.strip() != "GONE":
        return f"video is in place but the GIF could not be deleted: {remote_gif}"
    return None


def phone_problem():
    """None if exactly one authorised phone is reachable, else what is wrong."""
    r = adb("get-state")
    if r.returncode == 0 and r.stdout.strip() == "device":
        return None
    err = (r.stderr or r.stdout).strip()
    if "more than one" in err:
        return "several devices are attached -- pick one with --serial (see `adb devices`)"
    return (f"no phone over adb ({err or 'unknown state'}): plug it in, unlock it, accept "
            "the USB debugging prompt, then check `adb devices`")


def phone_serial():
    return adb("get-serialno").stdout.strip() or "phone"


def default_remote_roots():
    """Internal storage plus every SD card the phone has mounted."""
    roots = [INTERNAL]
    for name in adb("shell", "ls /storage").stdout.split():
        if SD_CARD_RE.match(name):
            roots.append(f"/storage/{name}")
    return roots


def find_remote(roots, min_size):
    """[(path, size, mtime)] for every *.gif on the phone under roots.

    Android/ is pruned: Android/data and Android/media hold app-private files
    (chat-app caches, Samsung's trash) that the apps expect to find unchanged.
    Dot-directories are pruned for the same reason, and dot-files are skipped
    so our own half-pushed temps are never picked up.
    """
    found = []
    for root in roots:
        cmd = (f"find {sh(root)} \\( -path {sh(root + '/Android')} -o -name '.*' \\) -prune"
               f" -o -type f -iname '*.gif' -exec stat -c '%s %Y %n' {{}} + 2>/dev/null; true")
        for line in adb("shell", cmd).stdout.splitlines():
            parts = line.rstrip("\r").split(" ", 2)
            if len(parts) != 3 or not parts[0].isdigit():
                continue
            size, mtime, path = int(parts[0]), int(parts[1]), parts[2]
            if size >= min_size:
                found.append((path, size, mtime))
    return sorted(found)


# ---------------------------------------------------------------- local

def find_local(root, min_size, prune):
    found = []
    for dirpath, dirnames, names in os.walk(root):
        dirnames[:] = [d for d in dirnames
                       if not d.startswith(".")
                       and not (dirpath == root and d == "Android")
                       and os.path.abspath(os.path.join(dirpath, d)) not in prune]
        for n in names:
            if n.startswith(".") or not n.lower().endswith(".gif"):
                continue
            full = os.path.join(dirpath, n)
            st = os.stat(full)
            if st.st_size >= min_size:
                found.append((full, st.st_size, st.st_mtime))
    return sorted(found)


def backup(gif, key, args):
    """Keep a copy of the original under --backup-dir, mirroring its path."""
    if not args.backup_dir:
        return
    dst = os.path.join(args.backup_dir, key.lstrip("/"))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    shutil.copy2(gif, dst)


# ---------------------------------------------------------------- pipeline

COMMIT_LOCK = threading.Lock()
STOP = threading.Event()        # Ctrl-C with GIFs in flight: replace nothing more


class LockedLog:
    """The processed-GIF log, safe to write from two workers at once."""

    def __init__(self, fh):
        self.fh, self.lock = fh, threading.Lock()

    def write(self, s):
        with self.lock:
            self.fh.write(s)

    def flush(self):
        with self.lock:
            self.fh.flush()

    def close(self):
        self.fh.close()


class ThreadOut:
    """Stand-in for sys.stdout with two GIFs in flight. A worker's prints go
    to its own buffer, and the main thread prints that buffer as one block when
    the GIF is finished, so the two GIFs' lines never interleave."""

    def __init__(self, real):
        self.real, self.tls = real, threading.local()

    def write(self, s):
        buf = getattr(self.tls, "buf", None)
        return (self.real if buf is None else buf).write(s)

    def flush(self):
        if getattr(self.tls, "buf", None) is None:
            self.real.flush()

    def __getattr__(self, name):
        return getattr(self.real, name)


class Item:
    """One GIF: where it lives, and how to address it in the log and on the phone."""

    def __init__(self, key, size, mtime, local=None, remote=None):
        self.key = key            # log entry: root-relative, or the device path
        self.size, self.mtime = size, mtime
        self.local = local        # path on this machine (None until pulled)
        self.remote = remote      # path on the phone, if it has one


def process(item, args, stats, log_fh):
    """Inspect, convert, verify, replace. Every early return leaves the GIF alone."""
    def done(reason=None):
        if reason:
            stats[reason] = stats.get(reason, 0) + 1
        if not args.dry_run:
            log_fh.write(item.key + "\n")
            log_fh.flush()

    ext = CODECS[args.codec][0]

    # Same-name video already there: probably converted by an earlier run.
    sib = local_siblings(item.local) if item.local else []
    if item.remote:
        sib += [f"{n} (on the phone)" for n in remote_siblings(item.remote)]
    if sib:
        print(f"  -> [SKIP] already has a same-name video beside it: {', '.join(sib)}")
        stats["sibling"] += 1           # not logged: settle it by hand, then re-run
        return

    # Locally, work beside the GIF so committing is a same-filesystem rename. A dry
    # run stays out of the library entirely, and --adb has nothing local to sit by.
    work_parent = args.work_dir or (None if args.adb or args.dry_run
                                    else os.path.dirname(item.local))
    work = tempfile.mkdtemp(dir=work_parent, prefix=".gif2video-")
    try:
        if args.adb:
            item.local = os.path.join(work, os.path.basename(item.remote))
            r = adb("pull", "-a", item.remote, item.local)
            if r.returncode != 0 or not os.path.exists(item.local) \
                    or os.path.getsize(item.local) != item.size:
                print(f"  -> [ERROR] pull failed: {r.stderr.strip()[:200]}")
                stats["failed"] += 1
                return

        kind = sniff(item.local)
        if kind != "gif":
            print(f"  -> [SKIP] not a GIF despite the name: it is {kind}")
            done("not_gif")
            return

        w, h, gif_dur = gif_info(item.local)
        frames, transparent, err = scan_frames(item.local)
        if err:
            print(f"  -> [ERROR] cannot decode: {err}")
            stats["failed"] += 1
            return
        if frames < 2:
            print("  -> [SKIP] a still image, not an animation")
            done("still")
            return
        if w < 2 or h < 2:
            print(f"  -> [SKIP] degenerate size {w}x{h}")
            done("still")
            return
        flatten = None
        if transparent:
            if args.transparency == "skip":
                print("  -> [SKIP] has transparent pixels; video cannot keep them"
                      " (--transparency black|white to flatten)")
                stats["transparent"] += 1    # not logged: the choice may change
                return
            flatten = args.transparency

        dur_txt = f"{gif_dur:.1f}s" if gif_dur else "?s"
        print(f"  -> GIF {w}x{h}, {frames} frames, {dur_txt}, {human(item.size)}"
              + (f", flattening transparency onto {flatten}" if flatten else ""))

        out = os.path.join(work, "out" + ext)
        t0 = time.time()
        ok, err = encode(item.local, out, args, w, h, item.mtime, flatten)
        if not ok:
            print(f"  -> [ERROR] encode failed: {err.splitlines()[-1] if err else '?'}")
            stats["failed"] += 1
            return
        bad = verify(out, w, h, gif_dur, args.fps)
        if bad:
            print(f"  -> [ERROR] verification failed: {bad}")
            stats["failed"] += 1
            return

        new_size = os.path.getsize(out)
        pct = (1 - new_size / item.size) * 100
        kbps = new_size * 8 / gif_dur / 1000 if gif_dur else 0
        capped = args.max_bitrate and kbps >= 0.9 * args.max_bitrate / 1000
        detail = (f"{human(item.size)} -> {human(new_size)} (-{pct:.0f}%, {kbps:.0f} kbps"
                  + (", held down by --max-bitrate" if capped else "")
                  + f", {time.time() - t0:.1f}s)")
        if pct < args.min_saving:
            print(f"  -> [SKIP] {detail} is under --min-saving {args.min_saving:.0f}%"
                  " -- keeping the GIF")
            done("nogain")
            return

        if args.dry_run:
            print(f"  -> [DRY] would replace: {detail}")
            stats["would"] += 1
            stats["saved"] += item.size - new_size
            return

        os.utime(out, (item.mtime, item.mtime))
        # One GIF at a time from here: "is the name free?" and "put the video
        # there" must not interleave with another worker's. a.gif and a.GIF both
        # become a.mp4, and without the lock both could pass the check.
        with COMMIT_LOCK:
            # After Ctrl-C a worker's ffmpeg may have died mid-scan, leaving
            # results that only look complete: never replace anything then.
            if STOP.is_set():
                print("  -> [STOPPED] interrupted before replacing -- GIF left alone")
                stats["interrupted"] += 1
                return
            backup(item.local, item.key, args)
            if args.adb:
                err = phone_replace(out, item.remote, dest_for(item.remote, ext), item.mtime)
                if err:
                    print(f"  -> [ERROR] {err}")
                    stats["failed"] += 1
                    return
            else:
                if item.remote:
                    # Phone first: if the push fails the local GIF stays, so the next
                    # run still finds it and retries. The other order would strand the
                    # phone's copy as a GIF forever.
                    err = phone_replace(out, item.remote, dest_for(item.remote, ext),
                                        item.mtime)
                    if err:
                        print(f"  -> [ERROR] phone: {err} -- local GIF left alone")
                        stats["failed"] += 1
                        return
                    print("  -> phone updated")
                dest = dest_for(item.local, ext)
                if os.path.exists(dest):
                    print(f"  -> [ERROR] {dest} appeared during the run -- GIF left alone")
                    stats["failed"] += 1
                    return
                if args.work_dir:
                    move_into_place(out, dest)
                else:
                    os.replace(out, dest)
                os.unlink(item.local)

        print(f"  -> [OK] {detail}")
        stats["done"] += 1
        stats["saved"] += item.size - new_size
        done()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def move_into_place(src, dst):
    """--work-dir may be on another filesystem: stage beside dst, then rename, so
    a crash leaves no half-written video under the real name."""
    stage = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".gif2video-staging")
    try:
        shutil.copy2(src, stage)
        os.replace(stage, dst)
    finally:
        if os.path.exists(stage):
            os.unlink(stage)


# ---------------------------------------------------------------- cli

EPILOG = """
examples
--------

1. STRAIGHT OFF THE PHONE -- internal storage and SD card, no local copy needed

     adb devices                                    # confirm the phone is there

     ./gif2video.py --adb --dry-run --limit 10      # convert 10 into temp, report, touch nothing
     ./gif2video.py --adb --limit 3 --backup-dir ~/gif-originals   # trial; keep the GIFs here
     ./gif2video.py --adb --backup-dir ~/gif-originals 2>&1 | tee ~/gif2video.log

   Only one area:  --remote-root /storage/emulated/0/Download  (repeatable)

2. A LOCAL TREE -- e.g. the SD-card mirror, optionally mirrored back to the phone

     ./gif2video.py --root ~/Documents/Perso/phone/sd --dry-run
     ./gif2video.py --root ~/Documents/Perso/phone/sd --push

   --push replaces the phone's copy at --sd-base/<same relative path> first, and
   only then the local one, so a failed push leaves both untouched.

worth knowing
-------------

  * Replacing is GIF -> same name with a new extension (.mp4 / .webm), carrying
    the GIF's date (file mtime + MP4 creation_time) so the Gallery keeps it in
    the same place on the timeline.

  * Videos do not loop in the Gallery the way GIFs do.

  * Left alone, and reported: transparent GIFs (see --transparency), stills,
    files that are not really GIFs, and GIFs that already have a same-name video
    beside them.

  * It resumes: finished and permanently-skipped files go to the log, so
    Ctrl-C and re-run picks up where it stopped.
"""


def run_parallel(batch, of, args, stats, log_fh):
    """process() on two GIFs at a time. Each worker counts into its own Counter
    and prints into its own buffer; only this (main) thread merges and prints."""
    out = ThreadOut(sys.stdout)
    sys.stdout = out

    def one(n, item):
        out.tls.buf, local = io.StringIO(), Counter()
        try:
            if STOP.is_set():
                local["interrupted"] += 1
            else:
                process(item, args, local, log_fh)
        except Exception as e:
            print(f"  -> [ERROR] {type(e).__name__}: {e}")
            local["failed"] += 1
        finally:
            if STOP.is_set() and local["failed"]:
                # Its ffmpeg/adb got the Ctrl-C too: not a real failure.
                local["interrupted"] += local.pop("failed")
                print("  -> interrupted; it is redone next run")
            text, out.tls.buf = out.tls.buf.getvalue(), None
        return n, item, text, local

    reported = set()

    def report(fut):
        n, item, text, local = fut.result()
        out.real.write(f"\n[{n}/{of}] {item.key}\n{text}")
        stats.update(local)
        reported.add(fut)

    print(f" Converting {args.parallel} GIFs at a time; each report prints when "
          "that GIF is done.")
    pool = ThreadPoolExecutor(max_workers=args.parallel)
    futs = [pool.submit(one, n, item) for n, item in batch]
    try:
        for fut in as_completed(futs):
            report(fut)
    except KeyboardInterrupt:
        # Ctrl-C also reached the GIFs' ffmpeg/adb (same process group), so the
        # ones in flight fail fast and stay unlogged: the next run redoes them.
        STOP.set()
        print("\ninterrupted -- waiting for the GIFs in progress to stop")
        pool.shutdown(wait=True, cancel_futures=True)
        for fut in futs:
            if fut.done() and not fut.cancelled() and fut not in reported:
                report(fut)
    finally:
        pool.shutdown(wait=True)
        sys.stdout = out.real


def main():
    p = argparse.ArgumentParser(
        prog="gif2video.py",
        description="Convert animated GIFs to small video files and replace them, "
                    "locally or straight on the phone over adb.",
        epilog=EPILOG, formatter_class=_Fmt)

    g = p.add_argument_group("where the GIFs are")
    g.add_argument("--adb", action="store_true",
                   help="work directly on the connected phone over adb")
    g.add_argument("--remote-root", action="append", metavar="PATH",
                   help="phone directory to scan with --adb; repeatable "
                        f"(default {INTERNAL} plus every SD card)")
    g.add_argument("--root", help="local directory to scan instead of the phone")
    g.add_argument("--push", action="store_true",
                   help="with --root: also replace the phone's copy at --sd-base/<relative path>")
    g.add_argument("--sd-base", default="/storage/7D57-5762",
                   help="where --root sits on the phone, for --push")
    g.add_argument("--serial", help="adb device serial, when more than one is attached")

    g = p.add_argument_group("which GIFs")
    g.add_argument("--min-size", type=parse_size, default="100K",
                   help="ignore GIFs smaller than this; binary units")
    g.add_argument("--transparency", choices=["skip", "black", "white"], default="skip",
                   help="video has no alpha channel: leave transparent GIFs alone, or "
                        "flatten them onto this colour")

    g = p.add_argument_group("encoding")
    g.add_argument("--codec", choices=list(CODECS), default=DEFAULT_CODEC,
                   help="hevc: proven on this phone, best on big noisy GIFs. av1: ~12-18%% "
                        "smaller output on typical GIFs, but check your Gallery plays it. "
                        "See GIF_NOTES.md")
    g.add_argument("--fps", type=float, default=20.0, help="output frame rate")
    g.add_argument("--max-bitrate", type=parse_rate, default="0",
                   help="optional ceiling, e.g. 3M; 0 = none, quality alone decides. A cap "
                        "only bites on big, busy GIFs, and there it costs sharpness")
    g.add_argument("--crf", type=int,
                   help="quality, lower = better (default depends on --codec: "
                        + ", ".join(f"{k} {v[1]}" for k, v in CODECS.items()) + ")")
    g.add_argument("--min-saving", type=float, default=25.0,
                   help="percent smaller the video must be, or the GIF is kept")

    g = p.add_argument_group("run control")
    g.add_argument("--backup-dir", help="keep each replaced GIF here, mirroring its path")
    g.add_argument("--work-dir", help="scratch space (default: beside the GIF locally, "
                                      "system temp with --adb)")
    g.add_argument("--log", help="processed-GIF log; makes runs resumable (default "
                                 "<root>/processed_gifs.log, or one per phone serial "
                                 f"in {PHONE_DIR})")
    g.add_argument("--limit", type=int, help="process at most N GIFs this run")
    g.add_argument("--parallel", type=int, choices=[1, 2], default=2, metavar="N",
                   help="GIFs converted at once, 1 or 2. One GIF cannot keep "
                        "the CPU busy: decoding it is single-threaded and x265 has few "
                        "rows to share out on small frames. With 2, each GIF's report "
                        "prints when it finishes")
    g.add_argument("--dry-run", action="store_true",
                   help="convert into temp and report the saving; replaces nothing, "
                        "writes no log")
    g.add_argument("--threads", type=int, default=0, metavar="N",
                   help="logical CPUs every ffmpeg may use in total, at low priority, so "
                        "the desktop stays responsive; 0 = all but two (%d of %d here)"
                        % (cpulimit.default(), cpulimit.total()))

    args = p.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    # Every ffmpeg started from now on (worker threads included) inherits this.
    args.threads = cpulimit.resolve(args.threads)
    cpulimit.limit_current_thread(args.threads)

    if args.adb == bool(args.root):
        p.error("give exactly one of --adb (the phone) or --root DIR (a local tree)")
    if args.push and not args.root:
        p.error("--push goes with --root; --adb already works on the phone")
    if args.fps <= 0:
        p.error("--fps must be positive")
    if args.crf is None:
        args.crf = CODECS[args.codec][1]

    for tool in ("ffmpeg", "ffprobe") + (("adb",) if args.adb or args.push else ()):
        if not shutil.which(tool):
            raise SystemExit(f"missing required tool: {tool}")
    if args.serial:
        os.environ["ANDROID_SERIAL"] = args.serial    # every adb call honours it
    if args.adb or args.push:
        problem = phone_problem()
        if problem:
            raise SystemExit(problem)
    for d in (args.work_dir, args.backup_dir):
        if d:
            os.makedirs(d, exist_ok=True)

    if args.adb:
        roots = args.remote_root or default_remote_roots()
        base = PHONE_DIR if os.path.isdir(PHONE_DIR) else os.getcwd()
        args.log = args.log or os.path.join(base, f"processed_gifs_{phone_serial()}.log")
        log_root = "/"
    else:
        roots = None
        args.root = os.path.abspath(args.root)
        args.log = args.log or os.path.join(args.root, "processed_gifs.log")
        log_root = args.root

    print("=" * 60)
    print(f" Source:  {'phone: ' + ', '.join(roots) if args.adb else args.root}"
          + (f"  (+ phone at {args.sd_base})" if args.push else ""))
    print(f" Output:  {CODECS[args.codec][2]} {CODECS[args.codec][0]}, crf {args.crf}, "
          f"{args.fps:g} fps, "
          + (f"<= {args.max_bitrate // 1000} kbps" if args.max_bitrate else "no bitrate cap"))
    print(f" Keep if: >= {args.min_saving:.0f}% smaller; GIFs >= {human(args.min_size)};"
          f" transparency: {args.transparency}")
    print(f" Mode:    {'DRY RUN (nothing replaced)' if args.dry_run else 'REPLACE'}"
          + (f", originals kept in {args.backup_dir}" if args.backup_dir else ""))
    print(f" Log:     {args.log}")
    print("=" * 60)

    seen, counts = load_skip_list([args.log], log_root)
    for path, n in counts:
        print(f" Skip list: {n} entries from {path}")

    if args.adb:
        print(" Searching the phone...")
        items = [Item(path, size, mtime, remote=path)
                 for path, size, mtime in find_remote(roots, args.min_size)]
    else:
        prune = {os.path.abspath(d) for d in (args.backup_dir, args.work_dir) if d}
        items = []
        for path, size, mtime in find_local(args.root, args.min_size, prune):
            rel = os.path.relpath(path, args.root)
            remote = f"{args.sd_base}/{rel}" if args.push else None
            items.append(Item(rel, size, mtime, local=path, remote=remote))
    todo = [it for it in items if os.path.normpath(it.key.lstrip("/") if args.adb else it.key)
            not in seen]
    total = sum(it.size for it in todo)
    print(f" Found {len(items)} GIF(s) >= {human(args.min_size)};"
          f" {len(todo)} to do ({human(total)})")

    stats = Counter(done=0, saved=0, failed=0, would=0, nogain=0, still=0,
                    not_gif=0, transparent=0, sibling=0, interrupted=0)
    log_fh = LockedLog(open(os.devnull, "a") if args.dry_run
                       else open_log_for_append(args.log))
    batch = list(enumerate(todo, 1))[:args.limit] if args.limit else list(enumerate(todo, 1))
    try:
        if args.parallel > 1 and len(batch) > 1:
            run_parallel(batch, len(todo), args, stats, log_fh)
        else:
            for n, item in batch:
                print(f"\n[{n}/{len(todo)}] {item.key}")
                try:
                    process(item, args, stats, log_fh)
                except KeyboardInterrupt:
                    print("\ninterrupted")
                    break
                except Exception as e:
                    print(f"  -> [ERROR] {type(e).__name__}: {e}")
                    stats["failed"] += 1
    finally:
        log_fh.close()

    print("\n" + "=" * 60)
    if args.dry_run:
        print(f" Would replace : {stats['would']}   (would save {human(stats['saved'])})")
    else:
        print(f" Replaced      : {stats['done']}   (saved {human(stats['saved'])})")
    print(f" Kept as GIF   : {stats['nogain']} no gain, {stats['still']} stills,"
          f" {stats['not_gif']} not really GIFs")
    if stats["transparent"]:
        print(f" Transparent   : {stats['transparent']} left alone"
              " (re-run with --transparency black|white to convert them)")
    if stats["sibling"]:
        print(f" Same-name video already beside the GIF: {stats['sibling']}"
              " (left alone -- likely converted before; check and delete by hand)")
    if stats["interrupted"]:
        print(f" Interrupted   : {stats['interrupted']} in progress at Ctrl-C"
              " (left alone, redone next run)")
    print(f" Errors        : {stats['failed']}")
    print("=" * 60)


if __name__ == "__main__":
    main()
