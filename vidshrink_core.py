"""
vidshrink core: scan a folder of videos, recompress a selection in a batch that
can be paused, stopped and resumed (even after closing the app), then apply a
keep / replace decision per file once you have reviewed the results.

No GUI imports here: the CLI (vidshrink.py) and the Qt wizard (vidshrink_gui.py)
both drive this module. Portable to Windows: no /dev assumptions outside the
VA-API backend, no shell, ffmpeg found on PATH or via VIDSHRINK_FFMPEG_DIR.

Lifecycle of one file in a job:

    pending -> running -> done      (staged output waiting for your decision)
                       -> failed    (ffmpeg error / verification failed)
    done + decision -> applied      (keep original | keep smaller | keep both)

A job is one JSON file, rewritten atomically after every state change, so a
crash, a Ctrl-C or closing the window loses at most the file in progress --
which simply restarts on resume.
"""

import concurrent.futures
import datetime
import errno
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid

try:                                    # cross-platform process suspend
    import psutil
except ImportError:
    psutil = None
try:                                    # cross-platform recycle bin
    from send2trash import send2trash
except ImportError:
    send2trash = None

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:                                    # atom-level metadata carry for MOV/MP4 sources
    import mp4meta
except ImportError:
    mp4meta = None

APP = "vidshrink"
IS_WINDOWS = os.name == "nt"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0


# =============================================================== ffmpeg access

_ffmpeg_dir = os.environ.get("VIDSHRINK_FFMPEG_DIR") or None


def set_ffmpeg_dir(path):
    """Use ffmpeg/ffprobe from this folder instead of PATH (Windows installs)."""
    global _ffmpeg_dir
    _ffmpeg_dir = path or None
    _probe_cache.clear()


def tool(name):
    exe = name + (".exe" if IS_WINDOWS else "")
    if _ffmpeg_dir:
        cand = os.path.join(_ffmpeg_dir, exe)
        if os.path.exists(cand):
            return cand
    return shutil.which(name) or name


import cpulimit  # noqa: E402 -- CPU budget shared with recompress/gif2video

_tls = threading.local()      # .runner is set on a Runner's worker threads


def _tls_limited():
    return getattr(_tls, "limited", False)


def run(cmd, timeout=None):
    owner = getattr(_tls, "runner", None)
    if owner is not None:
        # Inside a batch (VMAF, decode check, output probe): the runner tracks the
        # process so pause freezes it and stop kills it, like the encodes.
        return owner._run_tracked(cmd, timeout)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                          errors="replace", stdin=subprocess.DEVNULL,
                          creationflags=NO_WINDOW, timeout=timeout)


def ffmpeg_problem():
    """None if ffmpeg and ffprobe both run, else a human-readable reason."""
    for name in ("ffmpeg", "ffprobe"):
        try:
            r = run([tool(name), "-version"], timeout=20)
        except (OSError, subprocess.TimeoutExpired) as e:
            return f"{name} not found ({e}). Install ffmpeg, or point vidshrink at its folder."
        if r.returncode != 0:
            return f"{name} does not run: {r.stderr.strip()[:200]}"
    return None


# =============================================================== small helpers

def human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def hms(secs):
    secs = int(secs or 0)
    h, rem = divmod(secs, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([KMGT]?)i?B?\s*$", re.I)


def parse_size(text):
    """'500K', '20M', '1.5G' -> bytes (binary units)."""
    m = SIZE_RE.match(str(text))
    if not m:
        raise ValueError(f"bad size {text!r}")
    return int(float(m.group(1)) * {"": 1, "K": 1 << 10, "M": 1 << 20,
                                     "G": 1 << 30, "T": 1 << 40}[m.group(2).upper()])


def data_dir():
    """Where job files live: %APPDATA%\\vidshrink or ~/.local/share/vidshrink."""
    if IS_WINDOWS:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")
    d = os.path.join(base, APP, "jobs")
    os.makedirs(d, exist_ok=True)
    return d


def atomic_write_json(path, obj):
    d = os.path.dirname(path)
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, indent=1)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def move_file(src, dst):
    """Rename when possible; across filesystems copy beside dst then rename, so
    dst never exists half-written."""
    try:
        os.replace(src, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    stage = dst + ".vidshrink-part"
    try:
        shutil.copy2(src, stage)
        os.replace(stage, dst)
    finally:
        if os.path.exists(stage):
            os.unlink(stage)
    os.unlink(src)


def unique_path(path):
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(f"{stem} ({n}){ext}"):
        n += 1
    return f"{stem} ({n}){ext}"


def _hide_on_windows(path):
    """Dot-folders are only hidden by convention on Linux; on Windows set the attribute."""
    if IS_WINDOWS and os.path.basename(path) == ".vidshrink" and os.path.isdir(path):
        try:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(str(path), 0x02)   # HIDDEN
        except Exception:          # noqa: BLE001 -- cosmetic only
            pass


def discard_mode():
    return "trash" if send2trash else "delete"


def discard(path, mode=None):
    """Send to the recycle bin when possible, else delete."""
    mode = mode or discard_mode()
    if mode == "trash":
        if not send2trash:
            raise RuntimeError("recycle bin unavailable (pip install send2trash)")
        send2trash(os.path.abspath(path))
    else:
        os.remove(path)


# =============================================================== probing

VIDEO_EXTS = (".avi", ".mov", ".mp4", ".m4v", ".3gp", ".3g2", ".mpg", ".mpeg", ".mpe",
              ".vob", ".mts", ".m2ts", ".ts", ".mod", ".tod", ".mkv", ".webm", ".wmv",
              ".asf", ".flv", ".f4v", ".dv", ".divx", ".xvid", ".ogv", ".rm", ".rmvb", ".mxf")

# Already modern: recompressing these rarely pays, so they start unselected.
EFFICIENT_CODECS = frozenset({"hevc", "av1", "vp9", "vvc"})

CODEC_LABELS = {
    "mjpeg": "Motion JPEG (old cameras)", "mpeg4": "MPEG-4 Part 2 (DivX/Xvid/old phones)",
    "h263": "H.263 (old phones)", "h264": "H.264 / AVC", "mpeg2video": "MPEG-2 (DVD/camcorder)",
    "mpeg1video": "MPEG-1", "msmpeg4v1": "MS MPEG-4 v1", "msmpeg4v2": "MS MPEG-4 v2",
    "msmpeg4v3": "MS MPEG-4 v3 (DivX 3)", "wmv1": "WMV 7", "wmv2": "WMV 8", "wmv3": "WMV 9",
    "vc1": "VC-1", "dvvideo": "DV (camcorder)", "flv1": "Sorenson Spark (FLV)",
    "svq1": "Sorenson Video", "svq3": "Sorenson Video 3", "theora": "Theora", "vp8": "VP8",
    "vp6f": "VP6 (FLV)", "rv40": "RealVideo 4", "rv30": "RealVideo 3", "cinepak": "Cinepak",
    "indeo5": "Indeo 5", "prores": "ProRes", "rawvideo": "Uncompressed", "hevc": "H.265 / HEVC",
    "av1": "AV1", "vp9": "VP9", "vvc": "H.266 / VVC",
}


def _fps(st):
    for key in ("avg_frame_rate", "r_frame_rate"):
        num, _, den = (st.get(key) or "0/0").partition("/")
        try:
            f = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if 0 < f < 1000:
            return round(f, 3)
    return 0.0


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


# Why a file is not in the list. Every examined file gets exactly one of these, so a
# scan's result can be accounted for -- a silent drop is what made results vary.
REJECT_REASONS = {
    "not_media": "not recognised as media (other content, or badly damaged)",
    "no_video": "media without a video stream (audio only, or cover art only)",
    "too_short": "too short (under 0.3 s: a still image or a stub)",
    "unreadable": "could not be read (I/O error, permission, timeout)",
}
# ffprobe messages that mean "this is not (intact) media", as opposed to a read failure
_NOT_MEDIA = ("Invalid data found", "moov atom not found", "could not find codec parameters",
              "End of file", "Unknown format", "not a supported format")


def display_transpose(video):
    """The rotation ffmpeg's autorotate bakes in, as a GPU transpose direction:
    "" (upright), "clock", "cclock" or "reversal"; None for a mirrored matrix or an
    angle that is not a multiple of 90, which only the CPU path (autorotate) does.
    With frames in video memory ffmpeg skips autorotate silently, so the GPU path
    must apply this itself."""
    sd = next((d for d in video.get("side_data_list") or []
               if d.get("side_data_type") == "Display Matrix"), None)
    if not sd:
        return ""
    try:
        m = [int(v) for row in (sd.get("displaymatrix") or "").strip().splitlines()
             for v in row.partition(":")[2].split()]
        rot = round(float(sd.get("rotation", 0))) % 360
    except ValueError:
        return None
    if len(m) == 9 and m[0] * m[4] - m[1] * m[3] < 0:
        return None
    return {0: "", 270: "clock", 90: "cclock", 180: "reversal"}.get(rot)


def probe(path, root=None):
    """Media facts for one file, or None when it holds no real video stream."""
    return probe_ex(path, root)[0]


def probe_ex(path, root=None, timeout=120):
    """(info, None) for a video, else (None, (reason, detail)) with a REJECT_REASONS key.

    Extensions lie: on this machine '.mod' matched 2,795 Go module files and
    '.mts' matched TypeScript declarations. Only ffprobe finding a video stream
    that is not cover art counts.
    """
    try:
        r = run([tool("ffprobe"), "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", path], timeout=timeout)
        data = json.loads(r.stdout or "{}")
    except subprocess.TimeoutExpired:
        return None, ("unreadable", f"ffprobe timed out after {timeout} s")
    except (OSError, ValueError) as e:
        return None, ("unreadable", str(e))
    streams = data.get("streams") or []
    if not streams and r.returncode != 0:
        msg = (r.stderr or "").strip().splitlines()
        last = msg[-1] if msg else f"ffprobe exit code {r.returncode}"
        if last.startswith(path + ":"):
            last = last[len(path) + 1:].strip()
        kind = "not_media" if any(k.lower() in last.lower() for k in _NOT_MEDIA) else "unreadable"
        return None, (kind, last)
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not (s.get("disposition") or {}).get("attached_pic")), None)
    if not video:
        kinds = sorted({s.get("codec_type") or "?" for s in streams})
        return None, ("no_video", "streams: " + ", ".join(kinds) if kinds else "no streams")
    fmt = data.get("format") or {}
    try:
        duration = float(fmt.get("duration") or video.get("duration") or 0)
    except ValueError:
        duration = 0.0
    if duration < 0.3:
        return None, ("too_short", f"{duration:.2f} s")   # a still image with a video name
    try:
        st = os.stat(path)
    except OSError as e:
        return None, ("unreadable", str(e))
    tags = dict(fmt.get("tags") or {})
    for s in streams:
        for k, v in (s.get("tags") or {}).items():
            tags.setdefault(k, v)
    pix = video.get("pix_fmt") or ""
    audio = []
    for s in streams:
        if s.get("codec_type") != "audio":
            continue
        audio.append({"codec": s.get("codec_name") or "unknown",
                      "channels": _int(s.get("channels")) or 2,
                      "rate": _int(s.get("sample_rate")),
                      "bitrate": _int(s.get("bit_rate"))})
    return {
        "rel": os.path.relpath(path, root) if root else path,
        "ext": os.path.splitext(path)[1].lower(),
        "size": st.st_size,
        "mtime": st.st_mtime,
        "duration": duration,
        "container": fmt.get("format_name") or "",
        "vcodec": video.get("codec_name") or "unknown",
        "width": _int(video.get("width")),
        "height": _int(video.get("height")),
        "fps": _fps(video),
        "frames": _int(video.get("nb_frames")),
        "pix_fmt": pix,
        "ten_bit": bool(re.search(r"(p10|p12|10le|12le|10be)", pix)),
        "full_range": pix.startswith("yuvj") or video.get("color_range") == "pc",
        "interlaced": (video.get("field_order") or "") in ("tt", "bb", "tb", "bt"),
        "orient": display_transpose(video),
        "vbitrate": _int(video.get("bit_rate")),
        "bitrate": _int(fmt.get("bit_rate")) or int(st.st_size * 8 / duration),
        "audio": audio,
        "timecode": tags.get("timecode"),
        "creation_time": tags.get("creation_time"),
    }, None


def scan(root, recursive=True, progress=None, cancel=None, workers=8, skip_dirs=(),
         exts=VIDEO_EXTS, min_size=0, report=None):
    """Probe the files under root that match the criteria.

    Examined: not hidden, extension in exts, at least min_size bytes. Each examined
    file ends up either in the returned list or in report["rejected"] with a reason;
    files that could not be read are retried once, one at a time, with a longer
    timeout (a busy USB disk or phone mount times out under parallel load).
    progress(done, total, rel) runs on worker threads; cancel is a threading.Event.
    """
    root = os.path.abspath(root)
    skip = {os.path.abspath(d) for d in skip_dirs}
    exts = tuple(e.lower() for e in exts)
    rep = report if report is not None else {}
    rep.update(root=root, recursive=recursive, exts=list(exts), min_size=min_size,
               examined=0, small=0, other_type=0, hidden=0, hidden_dirs=0,
               rejected=[], cancelled=False, retried=0)
    paths = []
    for dirpath, dirnames, names in os.walk(root):
        # Dot-directories hold our own staging (.vidshrink) and app junk.
        keep = []
        for d in sorted(dirnames):
            if d.startswith(".") or os.path.abspath(os.path.join(dirpath, d)) in skip:
                rep["hidden_dirs"] += 1
            else:
                keep.append(d)
        dirnames[:] = keep
        for n in sorted(names):
            if n.startswith("."):
                rep["hidden"] += 1
            elif not n.lower().endswith(exts):
                rep["other_type"] += 1
            else:
                full = os.path.join(dirpath, n)
                try:
                    small = os.path.getsize(full) < min_size
                except OSError:
                    small = False
                if small:
                    rep["small"] += 1
                else:
                    paths.append(full)
        if not recursive:
            break
    rep["examined"] = len(paths)
    found, failed, done = [], [], 0

    def take(path, res):
        info, why = res
        if info:
            found.append(info)
        else:
            failed.append((path, why))

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(probe_ex, p, root): p for p in paths}
        for fut in concurrent.futures.as_completed(futs):
            done += 1
            take(futs[fut], fut.result())
            if progress:
                progress(done, len(paths), os.path.relpath(futs[fut], root))
            if cancel is not None and cancel.is_set():
                rep["cancelled"] = True
                for f in futs:
                    f.cancel()
                break
    for path, why in list(failed):
        if why[0] == "unreadable" and not rep["cancelled"]:
            if cancel is not None and cancel.is_set():
                rep["cancelled"] = True
                break
            rep["retried"] += 1
            res = probe_ex(path, root, timeout=300)
            failed.remove((path, why))
            take(path, res)
    rep["rejected"] = sorted(([os.path.relpath(p, root), r, d] for p, (r, d) in failed),
                             key=lambda x: x[0].lower())
    found.sort(key=lambda i: i["rel"].lower())
    return found


def describe_exts(exts):
    exts = sorted(set(exts))
    if set(exts) >= set(VIDEO_EXTS):
        return f"any of the {len(VIDEO_EXTS)} video types"
    missing = sorted(set(VIDEO_EXTS) - set(exts))
    if len(missing) < len(exts):
        return "any video type except " + " ".join(missing)
    return " ".join(exts) if exts else "(no file types)"


def scan_summary(rep, n_found):
    """Plain-language account of a scan: the criteria, and where every file went."""
    where = "including subfolders" if rep.get("recursive", True) else "this folder only"
    lines = [f"Folder: {rep['root']} ({where})",
             f"Examined {rep['examined']} file(s): type {describe_exts(rep['exts'])}"
             + (f", at least {human(rep['min_size'])}" if rep.get("min_size") else "")]
    by = {}
    for _, reason, _ in rep.get("rejected", []):
        by[reason] = by.get(reason, 0) + 1
    lines.append(f"  {n_found} video(s) found")
    for reason, label in REJECT_REASONS.items():
        if by.get(reason):
            lines.append(f"  {by[reason]} {label}")
    skipped = [(rep.get("small", 0), f"smaller than {human(rep.get('min_size', 0))}"),
               (rep.get("other_type", 0), "other file types"),
               (rep.get("hidden", 0), "hidden files"),
               (rep.get("hidden_dirs", 0), "hidden folders (incl. .vidshrink staging)")]
    skipped = [f"{n} {what}" for n, what in skipped if n]
    if skipped:
        lines.append("Not examined: " + ", ".join(skipped))
    if rep.get("retried"):
        lines.append(f"{rep['retried']} file(s) failed the first read and were read again, "
                     "slowly, one at a time")
    if rep.get("cancelled"):
        lines.append("CANCELLED: the counts above are partial")
    return lines


def summarize(infos):
    """{codec: (count, bytes)} for the analysis page."""
    out = {}
    for i in infos:
        c, b = out.get(i["vcodec"], (0, 0))
        out[i["vcodec"]] = (c + 1, b + i["size"])
    return dict(sorted(out.items(), key=lambda kv: -kv[1][1]))


# =============================================================== targets & encoders

TARGETS = {
    "hevc":     {"label": "H.265 / HEVC  (.mp4)", "codec": "hevc", "ext": ".mp4", "audio": "aac",
                 "blurb": "Plays almost everywhere (phones, TVs, VLC). Windows' own player "
                          "needs the HEVC extension."},
    "av1":      {"label": "AV1 · SVT-AV1  (.mp4)", "codec": "av1", "ext": ".mp4", "audio": "aac",
                 "blurb": "Smallest files, and SVT-AV1 is fast. Needs a recent player/device "
                          "(Android 10+, VLC, browsers)."},
    "av1-webm": {"label": "AV1 · SVT-AV1  (.webm)", "codec": "av1", "ext": ".webm", "audio": "opus",
                 "blurb": "AV1 in WebM with Opus audio: ideal for web/browsers."},
    "vp9-webm": {"label": "VP9  (.webm)", "codec": "vp9", "ext": ".webm", "audio": "opus",
                 "blurb": "Open format, plays in browsers. Larger and slower than AV1."},
}

ENCODERS = {   # (codec, backend) -> ffmpeg encoder
    ("hevc", "cpu"): "libx265", ("hevc", "nvenc"): "hevc_nvenc",
    ("hevc", "qsv"): "hevc_qsv", ("hevc", "vaapi"): "hevc_vaapi",
    ("av1", "cpu"): "libsvtav1", ("av1", "nvenc"): "av1_nvenc",
    ("av1", "qsv"): "av1_qsv", ("av1", "vaapi"): "av1_vaapi",
    ("vp9", "cpu"): "libvpx-vp9", ("vp9", "qsv"): "vp9_qsv", ("vp9", "vaapi"): "vp9_vaapi",
}
BACKEND_LABELS = {"cpu": "Software", "nvenc": "NVIDIA NVENC", "qsv": "Intel QuickSync",
                  "vaapi": "VA-API"}
def intel_render_node():
    """The Intel GPU's render node. With the NVIDIA driver loaded there are two
    (renderD128/129 here), numbered in driver probe order, so find it by driver
    instead of assuming D128."""
    root = "/sys/class/drm"
    nodes = sorted(n for n in os.listdir(root) if n.startswith("renderD")) \
        if os.path.isdir(root) else []
    for n in nodes:
        drv = os.path.basename(os.path.realpath(f"{root}/{n}/device/driver"))
        if drv in ("i915", "xe"):
            return f"/dev/dri/{n}"
    return "/dev/dri/renderD128"


VAAPI_DEVICE = intel_render_node()
HWACCEL = {"qsv": "qsv", "vaapi": "vaapi", "nvenc": "cuda"}   # backend -> -hwaccel

# Quality number per (codec, backend): each encoder's OWN scale, lower = better.
# x265 22/25/28 is the anchor; libsvtav1 (preset 8, tune VQ), libvpx-vp9 and
# hevc_qsv were matched to it at equal VMAF on Canon 6D MOV and AVCHD camcorder
# footage, and SVT-AV1 also on phone, GoPro and Canon 1080p clips (see
# VIDSHRINK_NOTES.md). hevc_nvenc: QSV + 3.5, the offset measured at equal VMAF on
# phone, GoPro and Canon 1080p clips. vaapi and av1/vp9 on qsv are educated guesses.
QUALITY = {
    ("hevc", "cpu"):   {"high": 22, "balanced": 25, "small": 28},
    ("av1", "cpu"):    {"high": 31, "balanced": 37, "small": 43},
    ("vp9", "cpu"):    {"high": 34, "balanced": 40, "small": 46},
    ("hevc", "qsv"):   {"high": 21, "balanced": 24, "small": 27},
    ("av1", "qsv"):    {"high": 21, "balanced": 24, "small": 27},
    ("vp9", "qsv"):    {"high": 21, "balanced": 24, "small": 27},
    ("hevc", "nvenc"): {"high": 24, "balanced": 27, "small": 30},
    ("av1", "nvenc"):  {"high": 26, "balanced": 30, "small": 34},
    ("hevc", "vaapi"): {"high": 22, "balanced": 25, "small": 28},
    ("av1", "vaapi"):  {"high": 26, "balanced": 30, "small": 34},
    ("vp9", "vaapi"):  {"high": 40, "balanced": 60, "small": 80},
}
SPEED = {   # backend/codec -> {fast, balanced, thorough}
    ("hevc", "cpu"): {"fast": "fast", "balanced": "medium", "thorough": "slow"},
    # SVT-AV1: 10 is ~2x faster than 8 but 13-22% bigger at equal VMAF; 6 is 4-6%
    # smaller than 8 and 1.6-2.7x slower (VIDSHRINK_NOTES.md).
    ("av1", "cpu"):  {"fast": "10", "balanced": "8", "thorough": "6"},
    ("vp9", "cpu"):  {"fast": "4", "balanced": "2", "thorough": "1"},
    "nvenc":         {"fast": "p3", "balanced": "p5", "thorough": "p7"},
    "qsv":           {"fast": "faster", "balanced": "medium", "thorough": "slower"},
}

_probe_cache = {}


def _smoke(codec, backend):
    """Prove an encoder by encoding real frames -- presence in `ffmpeg -encoders`
    proves nothing (a listed NVENC with no driver is the usual case)."""
    if backend == "vaapi" and (IS_WINDOWS or not os.path.exists(VAAPI_DEVICE)):
        return False
    pre, tail = [], "format=nv12"
    if backend == "vaapi":
        pre, tail = ["-vaapi_device", VAAPI_DEVICE], "format=nv12,hwupload"
    elif backend == "cpu":
        tail = "format=yuv420p"
    try:
        r = run([tool("ffmpeg"), "-v", "error", "-nostdin", *pre, "-f", "lavfi",
                 "-i", "testsrc2=s=320x240:d=0.4", "-vf", tail,
                 "-c:v", ENCODERS[(codec, backend)], "-f", "null", "-"], timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def available_backends(codec):
    """Usable backends for a codec, software first (smallest files)."""
    key = ("backends", codec)
    if key not in _probe_cache:
        _probe_cache[key] = [b for b in ("cpu", "qsv", "nvenc", "vaapi")
                             if (codec, b) in ENCODERS and _smoke(codec, b)]
    return _probe_cache[key]


def quality_value(settings):
    codec = TARGETS[settings["target"]]["codec"]
    if settings.get("quality") == "custom" and settings.get("quality_value"):
        return int(settings["quality_value"])
    table = QUALITY.get((codec, settings["backend"])) or QUALITY[(codec, "cpu")]
    return table[settings.get("quality") or "balanced"]


def video_filters(info, settings, backend):
    """Filter chain: deinterlace, downscale, even dimensions, pixel format."""
    f = []
    if info.get("interlaced") and settings.get("deinterlace", True):
        # send_frame keeps the frame count, so durations and VMAF stay aligned.
        f.append("bwdif=mode=send_frame")
    w, h = info.get("width") or 0, info.get("height") or 0
    max_h = int(settings.get("max_height") or 0)
    if max_h and h > max_h:
        f.append(f"scale=-2:{max_h}:flags=lanczos")
    elif w % 2 or h % 2:
        # 4:2:0 needs even sizes; drop the odd row/column instead of resampling.
        f.append("crop=trunc(iw/2)*2:trunc(ih/2)*2:0:0")
    ten = info.get("ten_bit") and backend != "vaapi"
    if info.get("full_range"):
        # Canon DSLRs record full-range (yuvj420p). Convert explicitly to limited
        # range so every player shows the same blacks and whites.
        f.append("scale=in_range=full:out_range=limited")
    if backend == "vaapi":
        f.append("format=nv12,hwupload")
    elif backend in ("qsv",):
        f.append("format=p010le" if ten else "format=nv12")
    else:
        f.append("format=yuv420p10le" if ten and backend == "cpu" else
                 "format=p010le" if ten else "format=yuv420p")
    return f


# Source codecs decoded on the GPU for the all-GPU path: H.264, HEVC, MPEG-2,
# VP8, VP9 (Gen9+) and AV1 (Gen12+). VP8 checked on this Tiger Lake: 51 dB PSNR
# against the CPU decode on both QSV and VA-API.
# MJPEG is left out on purpose. The GPU does decode it, but the full-range
# levels of Canon/camera MJPEG come out wrong on the GPU path (1% luma 29
# instead of 42, 27 dB PSNR against the CPU reference), so it stays on the CPU
# path with its explicit full-to-limited conversion. MPEG-4 Part 2, H.263 and
# WMV have no GPU decoder and always take the CPU path.
HW_DECODE = frozenset({"h264", "hevc", "mpeg2video", "vp8", "vp9", "av1"})


def gpu_filters(info, settings, backend):
    """Filters for a pipeline where frames never leave video memory -- decode,
    rotate, scale, range-convert and encode all on the GPU -- or None when this
    file needs the CPU path. QSV and VA-API only, Linux only (what was tested).

    On a 1080x2400 phone clip it took hevc_qsv from 212% CPU to 16% at the same
    speed (the hardware encoder sets the pace). The GPU's full->limited range
    conversion matched the CPU's to the level (VIDSHRINK_NOTES.md). Not used for
    interlaced sources: bwdif is what the VMAF reference applies, and the GPU
    deinterlacers differ from it.
    """
    if IS_WINDOWS or backend not in ("qsv", "vaapi", "nvenc"):
        return None
    orient = info.get("orient")            # absent in batches analysed before this
    if info.get("vcodec") not in HW_DECODE or orient is None:
        return None
    if info.get("interlaced") and settings.get("deinterlace", True):
        return None
    w, h = info.get("width") or 0, info.get("height") or 0
    if not (w and h) or w % 2 or h % 2:
        return None                        # the CPU path crops the odd row/column
    opts = []
    max_h = int(settings.get("max_height") or 0)
    if max_h and h > max_h:
        if orient in ("clock", "cclock"):
            return None                    # keep the CPU path's exact sizing
        opts += [f"w={int(round(w * max_h / h / 2)) * 2}", f"h={max_h}"]
    if backend == "nvenc":
        # No CUDA filters in this ffmpeg: only a file needing none -- upright, limited
        # range, no downscale -- stays in video memory (NVDEC -> NVENC, 2.6x less CPU
        # than decoding on the CPU, same speed). The rest decode on the GPU and come
        # back to system memory for the CPU filters (hw_decode_args). On CUDA frames
        # autorotate is skipped silently and the rotation tag dropped (measured).
        return [] if not (orient or opts or info.get("full_range")) else None
    if info.get("full_range"):
        opts.append("out_range=limited")   # same policy as video_filters()
    if backend == "qsv":
        f = [f"vpp_qsv=transpose={orient}"] if orient else []
        return f + (["vpp_qsv=" + ":".join(opts)] if opts else [])
    if info.get("ten_bit"):
        opts.append("format=nv12")         # 8-bit on VA-API, as on the CPU-decode path
    f = [f"transpose_vaapi=dir={orient}"] if orient else []
    return f + (["scale_vaapi=" + ":".join(opts)] if opts else [])


def hw_decode_args(info, settings, codec, backend):
    """Decode on a GPU whose frames come back to system memory (one copy each).

    SVT-AV1: the encoder runs on the CPU, and the cores that would have decoded go
    to it -- 5-7% faster on Canon 6D and phone H.264. NVENC, for files the all-GPU
    path cannot take (rotated, full range, downscaled): NVDEC decodes, the CPU
    filters, NVENC encodes -- 2.4 s of CPU instead of 5.5 s on a 10 s 1080p clip at
    the same speed. Nothing gained behind bwdif, so not for interlaced sources."""
    if IS_WINDOWS or not ((backend == "cpu" and codec == "av1") or backend == "nvenc"):
        return []
    if info.get("vcodec") not in HW_DECODE:
        return []
    if info.get("interlaced") and settings.get("deinterlace", True):
        return []
    if backend == "nvenc":
        return ["-hwaccel", "cuda"]       # NVENC working implies the CUDA decoder does
    if "vaapi_ok" not in _probe_cache:   # one probe per run, not per encode
        _probe_cache["vaapi_ok"] = os.path.exists(VAAPI_DEVICE) and _smoke("hevc", "vaapi")
    if not _probe_cache["vaapi_ok"]:
        return []
    return ["-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE]


def video_args(codec, backend, q, speed, ten_bit, ext):
    enc = ENCODERS[(codec, backend)]
    if backend == "cpu":
        p = SPEED[(codec, "cpu")][speed]
        if codec == "hevc":
            a = ["-c:v", enc, "-preset", p, "-crf", str(q), "-x265-params", "log-level=error"]
        elif codec == "av1":
            # tune=0: SVT-AV1's visual-quality tuning. Its default (PSNR) is the tuning
            # that rewards smoothing away texture (see VIDSHRINK_NOTES.md).
            a = ["-c:v", enc, "-preset", p, "-crf", str(q), "-svtav1-params", "tune=0"]
        else:
            a = ["-c:v", enc, "-deadline", "good", "-cpu-used", p, "-row-mt", "1",
                 "-crf", str(q), "-b:v", "0"]
    elif backend == "nvenc":
        # -b:v 0 is required with -cq, or a default bitrate cap silently applies.
        a = ["-c:v", enc, "-preset", SPEED["nvenc"][speed], "-tune", "hq", "-rc", "vbr",
             "-cq", str(q), "-b:v", "0", "-spatial_aq", "1", "-temporal_aq", "1"]
        if codec == "hevc":
            a += ["-bf", "3"]
        if codec == "hevc" and ten_bit:
            a += ["-profile:v", "main10"]
    elif backend == "qsv":
        a = ["-c:v", enc, "-preset", SPEED["qsv"][speed], "-global_quality", str(q)]
        if codec == "hevc" and ten_bit:
            a += ["-profile:v", "main10"]
    else:
        a = ["-c:v", enc, "-rc_mode", "CQP", "-qp", str(q)]
    if codec == "hevc" and ext == ".mp4":
        a += ["-tag:v", "hvc1"]           # Apple/Android want hvc1, not hev1
    return a


AUDIO_COPYABLE = {"aac": {"aac"}, "opus": {"opus", "vorbis"}}


def audio_args(info, settings, target):
    """Per-stream audio plan. Uncompressed PCM (Canon: 1.5 Mbps) is the big win;
    already-small lossy tracks (AMR at 12 kbps) must not be inflated."""
    args, notes, idx = [], [], 0
    cap = int(settings.get("audio_kbps") or 160)
    kind = target["audio"]
    for a in info.get("audio") or []:
        if a["codec"] in ("unknown", "none"):
            notes.append("an undecodable audio track was dropped")
            continue
        ch = max(1, min(a["channels"], 8))
        src_k = a["bitrate"] // 1000 if a["bitrate"] else 0
        if a["codec"] in AUDIO_COPYABLE[kind] and (not src_k or src_k <= cap * 1.1):
            args += [f"-c:a:{idx}", "copy"]
        else:
            per = (96 if kind == "aac" else 64) if ch == 1 else (cap if ch == 2 else 48 * ch)
            want = min(per, cap * max(1, ch // 2))
            if src_k and not a["codec"].startswith("pcm") and a["codec"] not in ("flac", "alac"):
                want = min(want, max(32 if ch == 1 else 48, int(src_k * 1.25)))
            if kind == "aac":
                args += [f"-c:a:{idx}", "aac", f"-b:a:{idx}", f"{want}k"]
            else:
                args += [f"-c:a:{idx}", "libopus", f"-b:a:{idx}", f"{want}k"]
                if ch > 2:
                    args += [f"-mapping_family:a:{idx}", "1"]
        idx += 1
    return args, idx, notes


def capture_time(info, path):
    """UTC ISO time for creation_time when the source has none (AVI, MPG...).

    MOV/MP4 carry their own creation_time and ffmpeg copies it; for the rest,
    exiftool's DateTimeOriginal (AVCHD and Canon AVI keep one) beats the file
    mtime, which is all that is left otherwise.
    """
    ct = info.get("creation_time") or ""
    if ct and not ct.startswith(("1904", "1970", "0000")):
        return None                       # ffmpeg copies it with -map_metadata
    if shutil.which("exiftool"):
        try:
            r = run(["exiftool", "-j", "-n", "-DateTimeOriginal", "-CreateDate",
                     "-MediaCreateDate", path], timeout=60)
            rec = (json.loads(r.stdout or "[]") or [{}])[0]
        except (OSError, ValueError, subprocess.TimeoutExpired):
            rec = {}
        for key in ("DateTimeOriginal", "CreateDate", "MediaCreateDate"):
            val = str(rec.get(key) or "")
            m = re.match(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)(?:\.\d+)?([+-]\d\d:\d\d|Z)?", val)
            if not m or m.group(1) in ("0000", "1904", "1970"):
                continue
            y, mo, d, hh, mi, ss = (int(x) for x in m.groups()[:6])
            dt = datetime.datetime(y, mo, d, hh, mi, ss)
            tz = m.group(7)
            if tz:
                off = (datetime.timezone.utc if tz == "Z" else datetime.timezone(
                    datetime.timedelta(hours=int(tz[:3]), minutes=int(tz[0] + tz[4:]))))
                dt = dt.replace(tzinfo=off)
            else:
                dt = dt.astimezone()       # naive camera clock: assume this machine's zone
            return dt.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    dt = datetime.datetime.fromtimestamp(info["mtime"], datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


# One retry step on each encoder's own scale: roughly 25-35% smaller output.
RETRY_STEP = {"hevc": 3, "av1": 6, "vp9": 6}


def quality_max(codec, backend):
    """Highest (worst) value the encoder accepts; retries never go past it."""
    if codec == "vp9" and backend == "vaapi":
        return 255
    if backend == "cpu":
        return {"hevc": 51, "av1": 63, "vp9": 63}[codec]
    return 51


def build_command(src, dst, info, settings, q=None, gpu=True):
    """gpu=False forces the CPU-decode path (the retry when a GPU pipeline fails)."""
    target = TARGETS[settings["target"]]
    codec, backend = target["codec"], settings["backend"]
    q = quality_value(settings) if q is None else q
    speed = settings.get("speed") or "balanced"
    chain = gpu_filters(info, settings, backend) if gpu else None
    if chain is not None:
        pre = ["-noautorotate", "-hwaccel", HWACCEL[backend],
               *(["-hwaccel_device", VAAPI_DEVICE] if backend == "vaapi" else []),
               "-hwaccel_output_format", HWACCEL[backend]]
        vf = chain
    else:
        pre = ["-vaapi_device", VAAPI_DEVICE] if backend == "vaapi" else []
        if gpu:
            pre += hw_decode_args(info, settings, codec, backend)
        vf = video_filters(info, settings, backend)
    aargs, n_audio, notes = audio_args(info, settings, target)
    cmd = [tool("ffmpeg"), "-nostdin", "-y", "-hide_banner", "-loglevel", "error",
           "-progress", "pipe:1", "-nostats", *pre, "-i", src, "-map", "0:v:0"]
    # Map only the audio tracks we planned for; subtitles/data are dropped (AVCHD's
    # PGS date overlay, for one, cannot go into MP4 and would fail the mux).
    kept = [k for k, a in enumerate(info.get("audio") or [])
            if a["codec"] not in ("unknown", "none")]
    for k in kept:
        cmd += ["-map", f"0:a:{k}"]
    cmd += [*(["-vf", ",".join(vf)] if vf else []),
            *video_args(codec, backend, q, speed, info.get("ten_bit"), target["ext"]),
            *aargs, "-map_metadata", "0", "-map_chapters", "-1"]
    if target["ext"] == ".mp4":
        cmd += ["-movflags", "+faststart+use_metadata_tags"]
        if info.get("timecode"):
            cmd += ["-timecode", info["timecode"]]
    ct = capture_time(info, src)
    if ct:
        cmd += ["-metadata", f"creation_time={ct}"]
    cmd.append(dst)
    return cmd, notes


# =============================================================== verification & quality

def decodes_cleanly(path):
    r = run([tool("ffmpeg"), "-v", "error", "-nostdin", "-i", path, "-f", "null", "-"])
    return r.returncode == 0 and not r.stderr.strip()


def vmaf_model_arg():
    """Model path if the distro ships one, else libvmaf's built-in model."""
    for p in ("/usr/share/model/vmaf_v0.6.1.json", "/usr/local/share/model/vmaf_v0.6.1.json"):
        if os.path.exists(p):
            return f"model=path={p}"
    return "model=version=vmaf_v0.6.1"


def vmaf_available():
    if "vmaf" not in _probe_cache:
        r = run([tool("ffmpeg"), "-hide_banner", "-filters"])
        _probe_cache["vmaf"] = "libvmaf" in r.stdout
    return _probe_cache["vmaf"]


def measure_vmaf(src, out, info, out_info, settings, window=15.0):
    """VMAF of out vs src over `window` seconds from the middle, selected by
    FRAME INDEX with regenerated timestamps -- the lessons from recompress.py:
    timestamp-based windows on VFR sources pair the wrong frames and report a
    plausible, wrong number (95 measured as 21)."""
    # Same geometry AND the same range conversion as the encode: comparing a
    # full-range reference with a limited-range output scores the level shift
    # as damage on every Canon file.
    ref = [f for f in video_filters(info, settings, "cpu") if not f.startswith("format=")]
    # The encode's own crop/downscale already gives the output size; this final
    # scale is a pass-through then, and only a safety net otherwise. (Rescaling
    # instead of cropping misaligned every pixel: a 1-px crop scored VMAF 61.)
    ref.append(f"scale={out_info['width']}:{out_info['height']}:flags=bicubic")
    fps = info.get("fps") or 30
    total = int(info.get("duration", 0) * fps)
    need = int(window * fps)
    sel = ""
    if window > 0 and total > need * 1.2:
        a = (total - need) // 2
        sel = f"select='between(n\\,{a}\\,{a + need})',"
    chain = ",".join(ref + ["format=yuv420p"])
    lav = (f"[0:v]{sel}format=yuv420p,setpts=N/FRAME_RATE/TB[d];"
           f"[1:v]{chain},{sel}setpts=N/FRAME_RATE/TB[r];"
           f"[d][r]libvmaf={vmaf_model_arg()}:n_threads={cpulimit.usable()}")
    r = run([tool("ffmpeg"), "-nostdin", "-loglevel", "info", "-i", out, "-i", src,
             "-lavfi", lav, "-f", "null", "-"])
    hits = re.findall(r"VMAF score: ([0-9.]+)", r.stderr)
    return round(float(hits[-1]), 2) if hits else None


def carry_metadata(src, out, info):
    """MOV/MP4 -> MP4: graft vendor atoms (Canon CNTH/CNCV..., Samsung, GoPro),
    trailer boxes and per-track dates with recompress.py's mp4meta. Best effort:
    a failure is noted, never fatal. Then restore the file mtime."""
    notes = []
    if mp4meta and out.endswith(".mp4") and "mov" in info.get("container", ""):
        try:
            g = mp4meta.graft(src, out)
            t = mp4meta.graft_trailers(src, out)
            mp4meta.restore_times(src, out)
            kept = g["grafted"] + t["grafted"]
            if kept:
                notes.append("kept vendor metadata: " + ", ".join(kept))
        except Exception as e:            # noqa: BLE001 -- metadata must never sink an encode
            notes.append(f"vendor metadata not carried ({type(e).__name__}: {e})")
    st = os.stat(src)
    os.utime(out, (st.st_atime, st.st_mtime))
    return notes


# =============================================================== process control

def _suspend(proc):
    if psutil:
        psutil.Process(proc.pid).suspend()
    elif IS_WINDOWS:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x0800, False, proc.pid)   # SUSPEND_RESUME
        ctypes.windll.ntdll.NtSuspendProcess(h)
        ctypes.windll.kernel32.CloseHandle(h)
    else:
        os.kill(proc.pid, signal.SIGSTOP)


def _resume(proc):
    if psutil:
        psutil.Process(proc.pid).resume()
    elif IS_WINDOWS:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x0800, False, proc.pid)
        ctypes.windll.ntdll.NtResumeProcess(h)
        ctypes.windll.kernel32.CloseHandle(h)
    else:
        os.kill(proc.pid, signal.SIGCONT)


# =============================================================== jobs

class JobBusy(RuntimeError):
    """The batch is being encoded by another process (CLI or another window)."""


def _pid_alive(pid):
    if pid <= 0:
        return False
    if psutil:
        return psutil.pid_exists(pid)
    if IS_WINDOWS:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
        ctypes.windll.kernel32.CloseHandle(h)
        return code.value == 259                                     # STILL_ACTIVE
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


DEFAULT_SETTINGS = {
    "target": "hevc", "backend": "cpu", "quality": "balanced", "quality_value": None,
    "speed": "balanced", "max_height": 0, "deinterlace": True, "audio_kbps": 160,
    "measure_vmaf": True, "verify_decode": True,
    # A setting that shrinks a Canon MOV by 63% made a noisy AVCHD clip 17% BIGGER
    # (measured). Below this saving, re-encode with stronger compression...
    "min_saving": 20,
    # ...at most this many more times.
    "retries": 2,
    # Files encoded at once; 0 = automatic (parallel_for).
    "parallel": 0,
    # Logical CPUs every encode, decode and VMAF may use, shared by the files
    # encoded at once; 0 = all but two, so the desktop keeps a free core.
    "cpu_threads": 0,
}

MAX_PARALLEL = 2
# Measured 1 vs 2 files at once (i7-11850H, turbo on; VIDSHRINK_NOTES.md). One
# software encode cannot fill 16 threads below 1080p: SVT-AV1 p8 640x480 1.45x
# throughput with two, 720p50 1.38x, 1080x2400 1.22x; x265 medium 640x480 1.59x.
# The iGPU encoders gain only 1.12-1.18x from a second stream, but a whole batch
# gains 1.4-1.5x: one file's VMAF and checks (CPU) overlap the next file's encode.
# NVENC (RTX A3000): 4 files 96 s one at a time, 65 s two at once (1.48x), the
# same overlap effect.
AUTO_PARALLEL = {"cpu": 2, "qsv": 2, "vaapi": 2, "nvenc": 2}


def parallel_for(settings):
    """How many files a batch with these settings encodes at once."""
    n = int(settings.get("parallel") or 0)
    if n <= 0:
        n = AUTO_PARALLEL.get(settings.get("backend"), 1)
    return max(1, min(n, MAX_PARALLEL))
DECISIONS = ("keep_original", "keep_smaller", "keep_both")
DECISION_LABELS = {None: "— undecided —", "keep_original": "Keep original",
                   "keep_smaller": "Keep smaller", "keep_both": "Keep both"}


def auto_name(source_root, settings):
    """The name a batch gets when the user does not give one."""
    return (f"{os.path.basename(source_root) or source_root} → "
            f"{TARGETS[settings['target']]['label'].split('(')[0].strip()}")


class Job:
    """One batch. Persisted as JSON in data_dir(); outputs staged under
    <source>/.vidshrink/<id>/ (same filesystem, so 'replace' is a rename)."""

    def __init__(self, data):
        self.data = data
        self.lock = threading.RLock()

    # ---- construction / persistence
    @classmethod
    def create(cls, source_root, infos, settings, name=None, staging_root=None):
        source_root = os.path.abspath(source_root)
        jid = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        s = dict(DEFAULT_SETTINGS, **(settings or {}))
        data = {
            "id": jid, "version": 1,
            "name": name or auto_name(source_root, s),
            "created": time.strftime("%Y-%m-%d %H:%M"),
            "source_root": source_root,
            "staging_root": os.path.abspath(staging_root) if staging_root
            else os.path.join(source_root, ".vidshrink", jid),
            "settings": s,
            "items": [{"rel": i["rel"], "size": i["size"], "mtime": i["mtime"], "info": i,
                       "status": "pending", "error": None, "out": None, "out_size": None,
                       "out_info": None, "secs": None, "vmaf": None, "notes": [],
                       "decision": None, "applied": None, "final": None} for i in infos],
        }
        job = cls(data)
        job.save()
        return job

    @property
    def id(self):
        return self.data["id"]

    @property
    def path(self):
        return os.path.join(data_dir(), self.id + ".json")

    @property
    def items(self):
        return self.data["items"]

    @property
    def settings(self):
        return self.data["settings"]

    def save(self):
        with self.lock:
            atomic_write_json(self.path, self.data)

    @classmethod
    def load(cls, jid_or_path):
        path = jid_or_path if os.path.isfile(jid_or_path) else \
            os.path.join(data_dir(), jid_or_path + ".json")
        with open(path, encoding="utf-8") as f:
            return cls(json.load(f))

    @staticmethod
    def list_all():
        jobs = []
        for n in sorted(os.listdir(data_dir()), reverse=True):
            if n.endswith(".json") and not n.startswith("."):
                try:
                    jobs.append(Job.load(os.path.join(data_dir(), n)))
                except (OSError, ValueError, KeyError):
                    continue
        return jobs

    @staticmethod
    def find(ref):
        """By exact id, id prefix, or name."""
        jobs = Job.list_all()
        for test in (lambda j: j.id == ref, lambda j: j.id.startswith(ref),
                     lambda j: j.data["name"] == ref):
            hits = [j for j in jobs if test(j)]
            if len(hits) == 1:
                return hits[0]
        raise LookupError(f"no unique job matches {ref!r}")

    # ---- one encoder per batch, across processes
    #
    # Without this, merely *looking* at a batch from a second process (the CLI's
    # `status`, or the GUI opened while the CLI encodes) ran recover(), reset the
    # live file to pending and deleted its partial output from under ffmpeg.

    @property
    def lock_path(self):
        return os.path.join(data_dir(), self.id + ".lock")

    def lock_holder(self):
        """PID of the live process encoding this batch, or None."""
        try:
            with open(self.lock_path, encoding="utf-8") as f:
                pid = int(f.read().strip() or 0)
        except (OSError, ValueError):
            return None
        return pid if _pid_alive(pid) else None

    def busy_elsewhere(self):
        pid = self.lock_holder()
        return pid is not None and pid != os.getpid()

    def acquire(self):
        for _ in range(2):
            try:
                fd = os.open(self.lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                pid = self.lock_holder()
                if pid is not None and pid != os.getpid():
                    raise JobBusy(f"this batch is already running (process {pid})") from None
                try:
                    os.unlink(self.lock_path)          # stale: its owner died
                except OSError:
                    pass
                continue
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            return
        raise JobBusy("could not take the batch lock")

    def release(self):
        try:
            if self.lock_holder() in (None, os.getpid()):
                os.unlink(self.lock_path)
        except OSError:
            pass

    def recover(self):
        """A 'running' item after a crash or app close goes back to pending; its
        partial output is removed. Only the lock holder may call this."""
        changed = False
        for it in self.items:
            if it["status"] == "running":
                it["status"] = "pending"
                changed = True
        for root, _, names in os.walk(self.data["staging_root"]):
            for n in names:
                if ".part." in n:
                    try:
                        os.unlink(os.path.join(root, n))
                    except OSError:
                        pass
        if changed:
            self.save()

    def delete(self):
        """Forget the job: unapplied staged outputs and the job file go."""
        if self.busy_elsewhere():
            raise JobBusy("stop the running batch before deleting it")
        shutil.rmtree(self.data["staging_root"], ignore_errors=True)
        parent = os.path.dirname(self.data["staging_root"])
        if os.path.basename(parent) == ".vidshrink":
            try:
                os.rmdir(parent)
            except OSError:
                pass
        if os.path.exists(self.path):
            os.unlink(self.path)

    # ---- paths & stats
    def src_path(self, it):
        return os.path.join(self.data["source_root"], it["rel"])

    def item_target(self, it):
        """The output format of this item: the one it was encoded with, if it was."""
        return it.get("target") or self.settings["target"]

    def staged_path(self, it):
        if it.get("out"):
            return os.path.join(self.data["staging_root"], it["out"])
        stem = os.path.splitext(it["rel"])[0]
        if os.path.normcase(stem) in self._clashing_stems():
            stem = it["rel"]        # clip.avi + clip.mov -> clip.avi.mp4, clip.mov.mp4
        return os.path.join(self.data["staging_root"], stem + TARGETS[self.item_target(it)]["ext"])

    def _clashing_stems(self):
        """Stems shared by two sources in this batch. They would stage to the same
        file (and, encoded at once, write the same .part). The final name at apply
        comes from the source path, so only the staging name changes."""
        if getattr(self, "_clash", None) is None:
            seen, clash = set(), set()
            for x in self.items:
                k = os.path.normcase(os.path.splitext(x["rel"])[0])
                (clash if k in seen else seen).add(k)
            self._clash = clash
        return self._clash

    def change_settings(self, settings, redo_done=False):
        """New output settings for what is left of the batch.

        Pending and failed files get the new settings. Files already encoded but not
        yet applied keep their output (and remember its format) unless redo_done, in
        which case that output is deleted and they are queued again. Applied files are
        history. The caller must have stopped encoding.
        """
        if self.busy_elsewhere():
            raise JobBusy("this batch is being encoded by another process; stop it first")
        old = dict(self.settings)
        redone = 0
        for it in self.items:
            if it["applied"]:
                continue
            if it["status"] == "done" and not redo_done:
                it.setdefault("target", old["target"])
                continue
            if it["status"] == "done":
                try:
                    os.unlink(self.staged_path(it))
                except OSError:
                    pass
                redone += 1
            if it["status"] in ("done", "failed", "running"):
                it.update(status="pending", error=None, out=None, out_size=None, out_info=None,
                          secs=None, vmaf=None, notes=[], decision=None, final=None,
                          attempts=[], q=None)
                it.pop("target", None)
        self.data.setdefault("history", []).append(
            {"until": time.strftime("%Y-%m-%d %H:%M"), "settings": old})
        self.data["settings"] = dict(DEFAULT_SETTINGS, **settings)
        if self.data["name"] == auto_name(self.data["source_root"], old):
            self.data["name"] = auto_name(self.data["source_root"], self.data["settings"])
        self.save()
        return redone

    def counts(self):
        c = {"pending": 0, "running": 0, "done": 0, "failed": 0, "applied": 0,
             "undecided": 0, "total": len(self.items)}
        live = self.lock_holder() is not None
        for it in self.items:
            if it["applied"]:
                c["applied"] += 1
            else:
                st = it["status"]
                if st == "running" and not live:
                    st = "pending"                 # orphaned by a crash or closed app
                c[st] = c.get(st, 0) + 1
                if it["status"] == "done" and not it["decision"]:
                    c["undecided"] += 1
        return c

    def state(self):
        c = self.counts()
        if c["pending"] or c["running"]:
            return "in progress" if c["done"] or c["failed"] or c["applied"] else "not started"
        if c["done"]:
            return "awaiting review"
        return "finished"

    def totals(self):
        src = sum(it["size"] for it in self.items if it["status"] == "done")
        out = sum(it["out_size"] or 0 for it in self.items if it["status"] == "done")
        return src, out


# =============================================================== the runner

class Runner:
    """Encodes a job's pending items, up to parallel_for(settings) files at once.

    pause()/resume() freeze every running ffmpeg in place (SIGSTOP / NtSuspend):
    encodes, VMAF measurements and checks alike, so nothing is lost. stop() kills
    them; the files in progress go back to pending and restart next time. All
    three are safe to call from another thread.

    Events passed to on_event (a dict, from a worker thread). Per-file events carry
    "slot" (0..workers-1), the worker running that file:
      start, item_start, progress, measuring, retry, item_done, item_failed,
      paused, resumed, stopped, finished
    """

    def __init__(self, job, on_event=None, workers=None, threads=None):
        self.job = job
        self.on_event = on_event or (lambda e: None)
        self.workers = workers          # None: parallel_for(job.settings)
        self.threads = cpulimit.resolve(threads if threads is not None
                                        else job.settings.get("cpu_threads"))
        self._stop = threading.Event()
        self._paused = threading.Event()
        self._wake = threading.Event()
        self._procs = set()             # every live child: encodes, VMAF, checks
        self._plock = threading.Lock()  # guards _procs, pause clock and progress
        self._paused_total = 0.0
        self._paused_at = None
        self._prog = {}                 # slot -> [seconds encoded, speed]
        self._done_dur = 0.0
        self._total_dur = 1.0

    # ---- control
    def pause(self):
        with self._plock:
            if self._paused.is_set():
                return
            self._paused.set()
            self._wake.clear()               # idle workers now block instead of spinning
            self._paused_at = time.time()
            for p in list(self._procs):
                self._signal(p, _suspend)
        self.on_event({"type": "paused"})

    def resume(self):
        with self._plock:
            if not self._paused.is_set():
                return
            self._paused.clear()
            if self._paused_at:
                self._paused_total += time.time() - self._paused_at
                self._paused_at = None
            for p in list(self._procs):
                self._signal(p, _resume)
        self._wake.set()
        self.on_event({"type": "resumed"})

    def stop(self):
        self._stop.set()
        with self._plock:
            for p in list(self._procs):
                if self._paused.is_set():
                    self._signal(p, _resume)
                try:
                    p.kill()
                except OSError:
                    pass
        self._wake.set()

    @property
    def paused(self):
        return self._paused.is_set()

    @staticmethod
    def _signal(proc, fn):
        if proc.poll() is None:
            try:
                fn(proc)
            except Exception:          # noqa: BLE001 -- gone already, or no psutil on Windows
                pass

    def _paused_clock(self):
        """Seconds spent paused since the runner was made (including now)."""
        with self._plock:
            now = time.time() - self._paused_at if self._paused_at else 0.0
            return self._paused_total + now

    # ---- child processes
    def _spawn(self, cmd, **kw):
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                             errors="replace", creationflags=NO_WINDOW, **kw)
        if not _tls_limited():
            cpulimit.limit_process(p.pid, self.threads)    # Windows: no per-thread limit
        with self._plock:
            self._procs.add(p)
            if self._stop.is_set():
                p.kill()
            elif self._paused.is_set():       # paused while it was being set up
                self._signal(p, _suspend)
        return p

    def _reap(self, p):
        with self._plock:
            self._procs.discard(p)

    def _run_tracked(self, cmd, timeout=None):
        """subprocess.run() for a worker thread: pausable and stoppable. Time spent
        paused does not count toward the timeout."""
        p = self._spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        budget = timeout
        try:
            while True:
                try:
                    out, err = p.communicate(timeout=1.0)
                    break
                except subprocess.TimeoutExpired:
                    if budget is not None and not self._paused.is_set():
                        budget -= 1.0
                        if budget <= 0:
                            p.kill()
                            p.communicate()
                            raise
        finally:
            self._reap(p)
        return subprocess.CompletedProcess(cmd, p.returncode, out, err)

    # ---- main loop
    def run(self):
        job = self.job
        job.acquire()                          # raises JobBusy if another process has it
        try:
            self._run()
        finally:
            job.release()

    def _run(self):
        job = self.job
        job.recover()
        todo = [it for it in job.items if it["status"] == "pending" and not it["applied"]]
        self._total_dur = sum(it["info"].get("duration") or 0 for it in todo) or 1.0
        workers = max(1, min(self.workers or parallel_for(job.settings), len(todo) or 1))
        self.on_event({"type": "start", "todo": len(todo), "total_duration": self._total_dur,
                       "workers": workers, "threads": self.threads})
        queue = list(enumerate(todo, 1))
        qlock = threading.Lock()

        def worker(slot):
            _tls.runner = self
            # Every ffmpeg this thread starts (encode, VMAF, checks) inherits it.
            _tls.limited = cpulimit.limit_current_thread(self.threads)
            try:
                while True:
                    while self._paused.is_set() and not self._stop.is_set():
                        self._wake.wait(0.5)
                    if self._stop.is_set():
                        return
                    with qlock:
                        if not queue:
                            return
                        n, it = queue.pop(0)
                    with self._plock:
                        done_dur = self._done_dur
                    self.on_event({"type": "item_start", "slot": slot, "rel": it["rel"],
                                   "n": n, "of": len(todo), "done_duration": done_dur,
                                   "total_duration": self._total_dur})
                    try:
                        self._encode(it, slot)
                    except Exception as e:     # noqa: BLE001 -- one bad file must not end the batch
                        self._fail(it, f"internal error: {type(e).__name__}: {e}", slot)
                    with self._plock:
                        self._done_dur += it["info"].get("duration") or 0
                        self._prog.pop(slot, None)
            finally:
                _tls.runner = None

        threads = [threading.Thread(target=worker, args=(k,), daemon=True,
                                    name=f"vidshrink-worker-{k}") for k in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stopped = self._stop.is_set()
        self.on_event({"type": "stopped" if stopped else "finished",
                       "counts": job.counts()})

    def _set(self, it, save=True, **kw):
        """Change an item under the job lock: two workers save the same JSON."""
        with self.job.lock:
            it.update(kw)
            if save:
                self.job.save()

    def _encode(self, it, slot):
        job = self.job
        src = job.src_path(it)
        if not os.path.exists(src):
            return self._fail(it, "source file is gone", slot)
        st = os.stat(src)
        if st.st_size != it["size"] or abs(st.st_mtime - it["mtime"]) > 2:
            fresh = probe(src, job.data["source_root"])     # changed since analysis
            if not fresh:
                return self._fail(it, "source no longer has a readable video stream", slot)
            self._set(it, save=False, info=fresh, size=fresh["size"], mtime=fresh["mtime"])
        final = job.staged_path(it)
        os.makedirs(os.path.dirname(final), exist_ok=True)
        _hide_on_windows(os.path.dirname(job.data["staging_root"]))
        stem, ext = os.path.splitext(final)
        part = f"{stem}.part{ext}"
        info, s = it["info"], job.settings

        q = quality_value(s)
        codec = TARGETS[s["target"]]["codec"]
        step = RETRY_STEP[codec]
        q_max = quality_max(codec, s["backend"])
        floor = 1 - float(s.get("min_saving") or 0) / 100
        tries = 1 + int(s.get("retries") or 0)
        self._set(it, status="running", error=None, notes=[], attempts=[])
        dur = info.get("duration") or 0
        t0, p0 = time.time(), self._paused_clock()
        gpu = True
        attempts = []
        for attempt in range(tries):
            cmd, notes = build_command(src, part, info, s, q, gpu=gpu)
            ok = self._ffmpeg(cmd, it, part, dur, slot, can_retry="-hwaccel" in cmd)
            if ok == "retry":                 # the GPU could not take this file
                gpu = False
                cmd, notes = build_command(src, part, info, s, q, gpu=False)
                ok = self._ffmpeg(cmd, it, part, dur, slot)
            notes = list(notes)
            if not gpu:
                notes.append("the GPU could not decode this file; decoded on the CPU")
            self._set(it, save=False, notes=notes)
            if not ok:
                return None                   # stopped or failed (already recorded)
            size_now = os.path.getsize(part)
            attempts.append([q, size_now])
            self._set(it, save=False, attempts=list(attempts))
            next_q = min(q + step, q_max)
            if size_now <= it["size"] * floor or attempt == tries - 1 or next_q == q:
                break
            self.on_event({"type": "retry", "slot": slot, "rel": it["rel"], "q": q,
                           "next_q": next_q, "size": it["size"], "out_size": size_now})
            q = next_q
        if len(attempts) > 1:
            notes.append("re-encoded with stronger compression to reach the minimum "
                         "saving: " + ", ".join(f"q{a}={human(b)}" for a, b in attempts))
        self._set(it, save=False, q=q, notes=notes)
        return self._finish(it, src, part, final, info, st, t0, p0, slot)

    def _ffmpeg(self, cmd, it, part, dur, slot, can_retry=False):
        """Run one encode. True on success; on stop/failure records it, False.
        With can_retry a failure is not recorded: it returns "retry" instead."""
        tail = []

        def drain(stream):
            for line in stream:
                tail.append(line.rstrip())
                del tail[:-30]

        proc = self._spawn(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        th = threading.Thread(target=drain, args=(proc.stderr,), daemon=True)
        th.start()
        block = {}
        pos = 0.0
        try:
            for line in proc.stdout:
                k, _, v = line.strip().partition("=")
                block[k] = v
                if k != "progress":
                    continue
                try:     # N/A or NOPTS (huge negative) while the encoder flushes: keep the last
                    t = int(block.get("out_time_us") or "")
                    if t >= 0:
                        pos = max(pos, t / 1e6)
                except ValueError:
                    pass
                speed = block.get("speed", "").rstrip("x")
                try:
                    speed = float(speed)
                except ValueError:
                    speed = 0.0
                self._progress(it, slot, pos, dur, speed, block.get("fps"))
                block = {}
            rc = proc.wait()
        finally:
            self._reap(proc)
        th.join(timeout=5)
        with self._plock:
            if slot in self._prog:
                self._prog[slot][1] = 0.0     # not encoding any more (checks, VMAF next)

        if self._stop.is_set():
            return self._requeue(it, part)
        if rc != 0 or not os.path.exists(part):
            if os.path.exists(part):
                os.unlink(part)
            if can_retry:
                return "retry"
            self._fail(it, (tail[-1] if tail else f"ffmpeg exited with {rc}"), slot)
            return False
        return True

    def _progress(self, it, slot, pos, dur, speed, fps):
        """Per-file fraction, batch fraction, and an ETA from every file in flight:
        what is left of the batch over the sum of their speeds."""
        with self._plock:
            self._prog[slot] = [pos, speed]
            flight = sum(v[0] for v in self._prog.values())
            rate = sum(v[1] for v in self._prog.values())
            left = self._total_dur - self._done_dur - flight
            overall = min((self._done_dur + flight) / self._total_dur, 1.0)
        self.on_event({"type": "progress", "slot": slot, "rel": it["rel"],
                       "fraction": min(pos / dur, 1.0) if dur else 0.0,
                       "fps": fps, "speed": speed, "overall": overall,
                       "eta": max(left, 0.0) / rate if rate > 0 else None})

    def _requeue(self, it, part):
        """Stopped mid-file: the partial output goes, the file waits for next time."""
        if os.path.exists(part):
            os.unlink(part)
        self._set(it, status="pending")
        return False

    def _finish(self, it, src, part, final, info, st, t0, p0, slot):
        job, s = self.job, self.job.settings
        dur = info.get("duration") or 0
        # ---- verify, carry metadata, measure. A stop kills these checks too: a
        # killed check is a stop, not a verdict on the file.
        out_info = probe(part)
        if self._stop.is_set():
            return self._requeue(it, part)
        if not out_info:
            os.unlink(part)
            return self._fail(it, "output has no readable video stream", slot)
        if dur and abs(out_info["duration"] - dur) > max(1.0, 0.02 * dur):
            os.unlink(part)
            return self._fail(it, f"duration {out_info['duration']:.1f}s, source {dur:.1f}s", slot)
        if s.get("verify_decode", True):
            clean = decodes_cleanly(part)
            if self._stop.is_set():
                return self._requeue(it, part)
            if not clean:
                os.unlink(part)
                return self._fail(it, "output does not decode cleanly", slot)
        notes = list(it["notes"]) + carry_metadata(src, part, info)
        vmaf = None
        if s.get("measure_vmaf") and vmaf_available():
            self.on_event({"type": "measuring", "slot": slot, "rel": it["rel"]})
            vmaf = measure_vmaf(src, part, info, out_info, s)
            if self._stop.is_set():
                return self._requeue(it, part)
        os.replace(part, final)
        os.utime(final, (st.st_atime, st.st_mtime))
        out_info = probe(final) or out_info
        secs = time.time() - t0 - (self._paused_clock() - p0)
        self._set(it, status="done", target=job.settings["target"], notes=notes, vmaf=vmaf,
                  out=os.path.relpath(final, job.data["staging_root"]),
                  out_size=os.path.getsize(final), out_info=out_info, secs=round(secs, 1))
        self.on_event({"type": "item_done", "slot": slot, "rel": it["rel"], "size": it["size"],
                       "out_size": it["out_size"], "vmaf": it["vmaf"], "secs": it["secs"]})
        return None

    def _fail(self, it, why, slot=None):
        self._set(it, status="failed", error=why)
        self.on_event({"type": "item_failed", "slot": slot, "rel": it["rel"], "error": why})


# =============================================================== applying decisions

def resolve(it):
    d = it.get("decision")
    if d == "keep_smaller":
        return "keep_new" if (it.get("out_size") or 1 << 62) < it["size"] else "keep_original"
    return d


def plan(job):
    """What apply() would do: list of (item, action) plus bytes freed."""
    actions, freed = [], 0
    for it in job.items:
        if it["status"] != "done" or it["applied"] or not it["decision"]:
            continue
        act = resolve(it)
        actions.append((it, act))
        if act == "keep_new":
            freed += it["size"] - it["out_size"]
        elif act == "keep_both":
            freed -= it["out_size"]
    return actions, freed


def apply_decisions(job, mode=None, on_event=None):
    """Carry out every recorded decision. Returns (done, errors, bytes_freed).

    keep_original -> staged output deleted
    keep_new      -> video takes the original's place (same folder, same name with
                     the new extension); the original goes to the recycle bin
                     (or is deleted with mode='delete')
    keep_both     -> video saved beside the original as <name>.<codec>.<ext>
    """
    on_event = on_event or (lambda e: None)
    mode = mode or discard_mode()
    if job.busy_elsewhere():
        raise JobBusy("this batch is still encoding in another process; stop it first")
    actions, _ = plan(job)
    done, errors, freed = 0, [], 0
    for n, (it, act) in enumerate(actions, 1):
        src, staged = job.src_path(it), job.staged_path(it)
        tgt = TARGETS[job.item_target(it)]
        tag, ext = tgt["codec"], tgt["ext"]
        on_event({"type": "apply", "rel": it["rel"], "n": n, "of": len(actions), "action": act})
        try:
            if not os.path.exists(staged) or os.path.getsize(staged) != it["out_size"]:
                raise RuntimeError("staged output is missing or changed")
            if act == "keep_original":
                os.unlink(staged)
                it.update(applied="kept original", final=src)
            elif act == "keep_both":
                dest = unique_path(os.path.splitext(src)[0] + f".{tag}{ext}")
                move_file(staged, dest)
                it.update(applied="kept both", final=dest)
                freed -= it["out_size"]
            else:
                if not os.path.exists(src):
                    raise RuntimeError("original is gone")
                dest = os.path.splitext(src)[0] + ext
                if os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(src)):
                    discard(src, mode)    # same name: the original must leave first
                    move_file(staged, dest)
                else:
                    if os.path.exists(dest):
                        dest = unique_path(os.path.splitext(src)[0] + f".{tag}{ext}")
                    move_file(staged, dest)
                    try:
                        discard(src, mode)
                    except Exception:
                        move_file(dest, staged)   # undo: leave both exactly as they were
                        raise
                it.update(applied="replaced", final=dest)
                freed += it["size"] - it["out_size"]
            it["error"] = None
            done += 1
        except Exception as e:             # noqa: BLE001 -- report and continue
            why = str(e)
            if mode == "trash" and (type(e).__name__ == "TrashPermissionError"
                                    or why.endswith(": ''")):
                why = ("the recycle bin is not available on this drive (network share, "
                       "tmpfs...); nothing was changed -- apply again with permanent deletion")
            errors.append((it["rel"], why))
            it["error"] = f"apply failed: {why}"
        job.save()
    # Tidy empty staging folders.
    root = job.data["staging_root"]
    if os.path.isdir(root):
        for d, _, _ in sorted(os.walk(root), key=lambda x: -len(x[0])):
            try:
                os.rmdir(d)
            except OSError:
                pass
        parent = os.path.dirname(root)
        if os.path.basename(parent) == ".vidshrink":
            try:
                os.rmdir(parent)
            except OSError:
                pass
    return done, errors, freed


# =============================================================== previews

def frame_png(path, at, width=640, deinterlace=False):
    """One frame as PNG bytes (for side-by-side review), or None."""
    vf = (["bwdif=mode=send_frame"] if deinterlace else []) + [
        "scale='trunc(iw*sar/2)*2':ih", "setsar=1", f"scale={width}:-2"]   # square pixels
    try:
        r = subprocess.run([tool("ffmpeg"), "-v", "error", "-nostdin", "-ss", f"{at:.3f}",
                            "-i", path, "-frames:v", "1", "-vf", ",".join(vf),
                            "-f", "image2pipe", "-c:v", "png", "-"],
                           capture_output=True, stdin=subprocess.DEVNULL,
                           creationflags=NO_WINDOW, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return r.stdout if r.returncode == 0 and r.stdout else None


def open_in_player(path):
    """Open with the system's default application."""
    if IS_WINDOWS:
        os.startfile(path)                  # noqa: S606 -- user-initiated
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
