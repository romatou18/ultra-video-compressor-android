#!/usr/bin/env python3
"""
Recompress phone videos to HEVC (hardware accelerated) or AV1 (SVT-AV1), without
losing container metadata.

Replaces recompress_mp4.sh. Per file the pipeline is:

    extract  -> sidecar JSON + raw vendor atoms
    encode   -> ffmpeg (HEVC: nvenc / qsv / vaapi / libx265; AV1: libsvtav1)
    reapply  -> graft vendor udta atoms ffmpeg cannot re-emit
    verify   -> exiftool tag diff + structural invariants
    commit   -> only if verification passed

Nothing is overwritten until verification passes. Default mode writes to a
separate output tree; --in-place reproduces the original script's behaviour.
"""

import argparse
import errno
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cpulimit
import mp4meta
import metaverify


# ---------------------------------------------------------------- encoders

class Encoder:
    def __init__(self, name, label, input_args, video_args, tag="hvc1", fallback=None):
        self.name, self.label = name, label
        self.input_args, self.video_args = input_args, video_args
        self.tag = tag              # MP4 sample-entry tag to force, or None
        self.fallback = fallback    # same encoder fed from a CPU decode, tried if this fails
        self.fell_back = False      # set by encode() when it had to use the fallback


def intel_render_node():
    """The Intel GPU's render node. With the NVIDIA driver loaded there are two
    (renderD128/129 here), numbered in driver probe order -- and the NVIDIA card
    already took card0 -- so find it by driver instead of assuming D128."""
    nodes = sorted(n for n in os.listdir("/sys/class/drm") if n.startswith("renderD")) \
        if os.path.isdir("/sys/class/drm") else []
    for n in nodes:
        drv = os.path.basename(os.path.realpath(f"/sys/class/drm/{n}/device/driver"))
        if drv in ("i915", "xe"):
            return f"/dev/dri/{n}"
    return "/dev/dri/renderD128"


VAAPI_DEVICE = intel_render_node()


def display_transpose(probe):
    """The rotation ffmpeg's autorotate would bake in, as a GPU transpose direction:
    "" (upright), "clock", "cclock" or "reversal".

    None for anything a GPU transpose cannot reproduce -- a mirrored display matrix,
    an angle that is not a multiple of 90 -- and for no video stream at all. Those
    stay on the CPU path, where autorotate handles every case. This matters: with
    frames in video memory ffmpeg skips autorotate SILENTLY, and the output comes
    out sideways with the rotation tag gone (measured on a Samsung clip).
    """
    st = next((x for x in probe.get("streams", []) if x.get("codec_type") == "video"), None)
    if st is None:
        return None
    sd = next((d for d in st.get("side_data_list") or []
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
        return None                                   # mirrored
    return {0: "", 270: "clock", 90: "cclock", 180: "reversal"}.get(rot)


# Quality-search bounds on each codec's OWN scale (lower = better quality).
# HEVC: the hand-verified band on this library (README). AV1: SVT-AV1 CRF (preset 8,
# tune VQ), matched to hevc_qsv 24/28/32 at equal VMAF on phone, GoPro, Canon and
# camcorder footage (~37/47/56), then rounded toward quality. One AV1 step of 4 is
# about half a QSV step of 4, so the VMAF gate lands closer to its target. See
# "AV1 with SVT-AV1" in the README for the measurements.
QUALITY_DEFAULTS = {
    "hevc": {"cq": 28, "min_cq": 24, "max_cq": 32, "cq_step": 4},
    "av1":  {"cq": 46, "min_cq": 36, "max_cq": 54, "cq_step": 4},
}
# NVENC's -cq is a scale of its own. Matched to hevc_qsv at equal VMAF on the
# phone, GoPro and Canon 1080p clips (README "Encoder selection"): NVENC cq = QSV
# gq + 3.5 to 4, rounded toward quality. At equal VMAF its files were 4-5% bigger
# on phone footage, 12% on GoPro, 34% on a near-static Canon scene -- in exchange
# for ~3x the speed. Used when NVENC is the encoder and --cq/--min-cq/--max-cq are
# not given.
ENCODER_QUALITY = {"nvenc": {"cq": 31, "min_cq": 27, "max_cq": 35, "cq_step": 4}}
SVT_PRESET = 8


def _ffmpeg_ok(args):
    r = subprocess.run(["ffmpeg", "-v", "error", "-nostdin", *args],
                       capture_output=True, text=True)
    return r.returncode == 0


def _smoke(codec, extra_in=(), extra_out=()):
    """Actually encode one frame -- presence in -encoders proves nothing. 256x256:
    hevc_nvenc refuses 128x128 ("Frame dimensions are less than the minimum")."""
    return _ffmpeg_ok([*extra_in, "-f", "lavfi", "-i", "color=s=256x256:d=1",
                       "-c:v", codec, *extra_out, "-f", "null", "-"])


def build_encoder(name, cq, ten_bit, svt_preset=SVT_PRESET, gpu=None):
    """gpu: display_transpose() of the source to let the video stay on the GPU
    between decoder and encoder, or None for the CPU-decode path. Every GPU
    variant carries its CPU-decode twin as .fallback.

    Measured on a 20 s 1080x2400 Samsung clip (i7-11850H, UHD 750, turbo off):
      hevc_qsv   CPU decode+rotate, upload   14.8 s  212% CPU
                 all on the GPU              14.6 s   16% CPU
      hevc_vaapi CPU decode, hwupload        11.8 s  236% CPU
                 all on the GPU              11.7 s   17% CPU
      libsvtav1  CPU decode                  19.1 s
                 VA-API decode               18.4 s  (frees CPU for the encoder)
    The hardware encoder sets the pace, so the GPU pipeline does not shorten the
    encode; it stops spending two CPU cores on decoding and copying frames.
    """
    if name == "svt":
        # tune=0 is SVT's visual-quality tuning. The default (PSNR) is the one that
        # rewards smoothing; androidVideo measured VQ keeping more local contrast at
        # the same size, and so did the calibration here (README).
        # No lp=: SVT's automatic level of parallelism (5 on 16 threads) already
        # keeps all 8 physical cores busy at 1080p; lp=6 measured 5-9% SLOWER.
        pix = "yuv420p10le" if ten_bit else "yuv420p"
        label = f"SVT-AV1 (libsvtav1 preset {svt_preset}, tune VQ)"
        args = ["-c:v", "libsvtav1", "-preset", str(svt_preset), "-crf", str(cq),
                "-svtav1-params", "tune=0", "-pix_fmt", pix]
        cpu = Encoder("svt", label, [], args, tag=None)
        if gpu is None or not _vaapi_ok():
            return cpu
        # The encoder runs on the CPU, so frames must come back to system memory:
        # one copy per frame, cheaper than decoding them on cores SVT wants. ffmpeg
        # falls back to software decoding by itself for a codec the GPU lacks, and
        # autorotate still applies because the frames arrive in system memory.
        return Encoder("svt", label + ", VA-API decode",
                       ["-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE],
                       args, tag=None, fallback=cpu)

    if name == "nvenc":
        pix = "p010le" if ten_bit else "yuv420p"
        out = ["-c:v", "hevc_nvenc", "-preset", "p5", "-tune", "hq",
               "-rc", "vbr", "-cq", str(cq), "-b:v", "0", "-bf", "3",
               "-spatial_aq", "1", "-temporal_aq", "1"]
        prof = ["-profile:v", "main10"] if ten_bit else []
        # Decode on the GPU but hand frames back in system memory so ffmpeg's
        # autorotate filter can bake in the display matrix. A codec NVDEC lacks is
        # decoded in software by ffmpeg itself.
        copy = Encoder("nvenc", "NVIDIA NVENC (hevc_nvenc), CUDA decode", ["-hwaccel", "cuda"],
                       out + ["-pix_fmt", pix] + prof)
        if gpu != "":
            return copy
        # Upright source: NVDEC -> NVENC without leaving video memory. Same wall time
        # (NVENC sets the pace), 2.6x less CPU on 1080p, 2.6x on 4K 10-bit (measured).
        # Only when upright: this ffmpeg has no CUDA filters to rotate with, and on
        # CUDA frames autorotate is skipped SILENTLY and the rotation tag dropped
        # (measured). Full range survives (yuvj420p/pc in, pc out, same levels as the
        # copy-back and QSV paths); 10-bit stays P010.
        return Encoder("nvenc", "NVIDIA NVENC (hevc_nvenc), decode + encode on the GPU",
                       ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"], out + prof,
                       fallback=copy)

    if name == "qsv":
        # global_quality is QSV's own scale, NOT x265 CRF, and lower means better.
        # Measured on a 20.2 Mbps 1080p source from this library:
        #   gq20 -> 22.0 Mbps (LARGER than the source)   gq24 -> 11.6 Mbps (-43%)
        #   gq28 ->  5.8 Mbps (-71%)                     gq32 ->  3.1 Mbps (-85%)
        # The old `max(cq - 4, 1)` lowered the number, i.e. raised quality, so the
        # default --cq 24 became gq20 and inflated every file it touched. --cq now
        # maps straight through on every encoder: it is the encoder's own quality
        # number, and the caller chooses it.
        args = ["-c:v", "hevc_qsv", "-preset", "slow", "-global_quality", str(cq)]
        cpu = Encoder("qsv", "Intel QuickSync (hevc_qsv)", [], args)
        if gpu is None:
            return cpu
        # Zero-copy: QSV decode -> vpp_qsv rotate -> hevc_qsv, all in video memory.
        # 10-bit stays P010 end to end; full range stays full range (verified).
        return Encoder("qsv", "Intel QuickSync (hevc_qsv), decode + rotate + encode on the GPU",
                       ["-noautorotate", "-hwaccel", "qsv", "-hwaccel_output_format", "qsv"],
                       (["-vf", f"vpp_qsv=transpose={gpu}"] if gpu else []) + args,
                       fallback=cpu)

    if name == "vaapi":
        args = ["-c:v", "hevc_vaapi", "-rc_mode", "CQP", "-global_quality", str(cq)]
        cpu = Encoder("vaapi", "VA-API (hevc_vaapi)", ["-vaapi_device", VAAPI_DEVICE],
                      ["-vf", "format=nv12,hwupload"] + args)
        if gpu is None:
            return cpu
        # Zero-copy as above. Unlike the hwupload path (nv12, 8-bit), a 10-bit
        # source stays P010 and is encoded Main 10.
        return Encoder("vaapi", "VA-API (hevc_vaapi), decode + rotate + encode on the GPU",
                       ["-noautorotate", "-hwaccel", "vaapi", "-hwaccel_device", VAAPI_DEVICE,
                        "-hwaccel_output_format", "vaapi"],
                       (["-vf", f"transpose_vaapi=dir={gpu}"] if gpu else []) + args,
                       fallback=cpu)

    pix = "yuv420p10le" if ten_bit else "yuv420p"
    return Encoder("cpu", "CPU software (libx265)", [],
                   ["-c:v", "libx265", "-preset", "slow", "-crf", str(cq),
                    "-pix_fmt", pix])


_vaapi_cache = []


def _vaapi_ok():
    """VA-API usable at all (device + a working driver). Per-codec decode support is
    not probed: ffmpeg decodes in software when the GPU lacks the codec."""
    if not _vaapi_cache:
        _vaapi_cache.append(_probe("vaapi"))
    return _vaapi_cache[0]


def detect_encoder(preferred, cq, codec="hevc"):
    """Return the first working encoder, honouring an explicit preference."""
    if codec == "av1":
        # SVT-AV1 is software-only; the hardware choices below are HEVC encoders.
        if preferred not in ("auto", "cpu"):
            raise SystemExit("--codec av1 always uses SVT-AV1 (software); "
                             "--encoder only picks the HEVC encoder")
        if not _smoke("libsvtav1", extra_out=["-preset", "12"]):
            raise SystemExit("this ffmpeg has no working libsvtav1 encoder")
        return "svt"
    if preferred != "auto":
        if preferred != "cpu" and not _probe(preferred):
            raise SystemExit(f"encoder {preferred!r} requested but not usable on this machine")
        return preferred

    # QSV before NVENC: at equal VMAF NVENC's files were 4-34% bigger (most on calm
    # footage), and this tool exists to reclaim space. NVENC is ~3x faster: ask for
    # it with --encoder nvenc.
    for cand in ("qsv", "nvenc", "vaapi"):
        if _probe(cand):
            return cand
    return "cpu"


_probe_results = {}


def _probe(name):
    if name not in _probe_results:
        _probe_results[name] = _probe_uncached(name)
    return _probe_results[name]


def _probe_uncached(name):
    if name == "nvenc":
        # Without a loaded proprietary driver there is no /dev/nvidia*, and the
        # CUDA context creation that NVENC needs cannot succeed.
        if not any(n.startswith("nvidia") for n in os.listdir("/dev")):
            return False
        return _smoke("hevc_nvenc")
    if name == "qsv":
        return os.path.exists(VAAPI_DEVICE) and _smoke("hevc_qsv")
    if name == "vaapi":
        return os.path.exists(VAAPI_DEVICE) and _smoke(
            "hevc_vaapi",
            extra_in=["-vaapi_device", VAAPI_DEVICE],
            extra_out=["-vf", "format=nv12,hwupload"],
        )
    return True


# ---------------------------------------------------------------- helpers

SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGT]?)B?$", re.I)
_MULT = {"": 1, "K": 1 << 10, "M": 1 << 20, "G": 1 << 30, "T": 1 << 40}


def parse_size(text):
    """Byte sizes use binary multipliers (40M = 40 MiB)."""
    m = SIZE_RE.match(str(text).strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad size {text!r}")
    return int(float(m.group(1)) * _MULT[m.group(2).upper()])


def parse_rate(text):
    """Bit rates use decimal multipliers (10M = 10 Mbps), as quoted by ffprobe."""
    m = SIZE_RE.match(str(text).strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad rate {text!r}")
    dec = {"": 1, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
    return int(float(m.group(1)) * dec[m.group(2).upper()])


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024


# Larger frames compress better per pixel, so the "worth recompressing" bar does
# not scale linearly with pixel count. Exponent 0.66 is exactly what maps the two
# points Romain specified -- 12 Mbps at 1080p and 30 Mbps at 4K -- onto one curve:
#   (3840*2160)/(1920*1080) = 4 pixels;  4**0.66 = 2.50;  12 * 2.50 = 30 Mbps.
# Frame rate enters as sqrt(fps/30): 60fps needs more bits, but not twice as many.
PIXEL_EXPONENT = 0.66
REF_PIXELS = 1920 * 1080


def video_geometry(probe):
    """(width, height, fps) of the first video stream, or (0, 0, 30.0)."""
    for st in probe.get("streams", []):
        if st.get("codec_type") != "video":
            continue
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
        fps = 30.0
        num, _, den = (st.get("r_frame_rate") or "30/1").partition("/")
        try:
            d = float(den or 1)
            if d:
                fps = float(num) / d
        except ValueError:
            pass
        return w, h, (fps if 0 < fps < 1000 else 30.0)
    return 0, 0, 30.0


def candidate_threshold(probe, args):
    """Bitrate below which recompressing is not worth it, scaled to frame size.

    --min-bitrate is the bar *at 1080p30*; other resolutions are derived. A flat
    bar either spares 4K files that are badly bloated or churns through 720p
    files that are already lean.
    """
    w, h, fps = video_geometry(probe)
    if not (w and h) or args.no_bitrate_scaling:
        return float(args.min_bitrate)
    return args.min_bitrate * (w * h / REF_PIXELS) ** PIXEL_EXPONENT * (fps / 30.0) ** 0.5


def source_is_ten_bit(probe):
    for s in probe.get("streams", []):
        if s.get("codec_type") == "video":
            return "10" in (s.get("pix_fmt") or "")
    return False


def stream_plan(probe):
    """
    Decide stream mapping. Returns (map_args, timecode).

    A tmcd track cannot be stream-copied -- ffmpeg has no tag for codec 'none'
    and refuses to write the header. Its value is carried by -timecode instead,
    which builds an equivalent track. Other data streams (GoPro GPMF telemetry)
    copy fine.
    """
    maps = ["-map", "0:v:0", "-map", "0:a?"]
    timecode, copied_data = None, False
    for st in probe.get("streams", []):
        tags = st.get("tags") or {}
        if timecode is None and tags.get("timecode"):
            timecode = tags["timecode"]
        if st.get("codec_type") == "data" and st.get("codec_tag_string") != "tmcd":
            maps += ["-map", f"0:{st['index']}"]
            copied_data = True
    if copied_data:
        maps += ["-c:d", "copy"]
    return maps, timecode


def encode(src, dst, enc, audio_bitrate, maps, timecode=None, suppress_location=False):
    """Run ffmpeg. Returns (ok, stderr). A GPU pipeline that fails (a codec or
    profile the GPU cannot decode, a driver hiccup) is retried with the encoder's
    CPU-decode twin, and enc.fell_back records it so later attempts skip the GPU."""
    ok, err = _encode(src, dst, enc, audio_bitrate, maps, timecode, suppress_location)
    if not ok and enc.fallback is not None:
        last = err.splitlines()[-1] if err else "?"
        print(f"  -> [NOTE] GPU pipeline failed ({last[:120]}); retrying with CPU decode")
        enc.fell_back = True
        ok, err = _encode(src, dst, enc.fallback, audio_bitrate, maps, timecode,
                          suppress_location)
    return ok, err


def _encode(src, dst, enc, audio_bitrate, maps, timecode=None, suppress_location=False):
    """One ffmpeg run. Retries once without extra streams."""
    meta = ["-map_metadata", "0",
            "-map_metadata:s:v", "0:s:v",
            "-map_metadata:s:a", "0:s:a",
            "-movflags", "use_metadata_tags"]
    if suppress_location:
        # The original GPS atom is grafted back verbatim afterwards; letting
        # ffmpeg also emit its lossy 'loci' would leave two disagreeing copies.
        meta += ["-metadata", "location=", "-metadata", "location-eng="]
    if timecode:
        meta += ["-timecode", timecode]

    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error",
           *enc.input_args, "-i", src,
           *maps, *enc.video_args,
           "-c:a", "aac", "-b:a", audio_bitrate,
           *(["-tag:v", enc.tag] if enc.tag else []), *meta, dst]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 and "-c:d" in maps:
        # A data stream the container will not take; drop them and retry.
        base = ["-map", "0:v:0", "-map", "0:a?"]
        return _encode(src, dst, enc, audio_bitrate, base, timecode, suppress_location)
    return r.returncode == 0, r.stderr.strip()


def decodes_cleanly(path):
    return _ffmpeg_ok(["-i", path, "-f", "null", "-"])


# Measured, not guessed. Scoring every frame (n_subsample=1) against a known
# ladder, vs subsampling, on a 24s 1080p clip:
#
#   N    error vs exact      time
#   1    0.000               9.1-9.7s
#   5    -0.029..+0.021      7.1-7.3s
#   10   +0.567..+1.402      6.7-6.9s
#
# Subsampling is nearly pointless here because the cost is decoding both streams,
# not scoring them -- N=10 buys 1.4x. And its error is biased *optimistic*: at
# cq34 it reported 94.87 against a true 93.47, i.e. it would pass a file that the
# 94 gate should reject. A gate that lies in the permissive direction is worse
# than no gate, so exact scoring is the default.
SUBSAMPLE_DEFAULT = 1


def media_duration(path):
    try:
        return float(ffprobe_duration_cache.setdefault(
            path, metaverify.ffprobe_json(path)["format"]["duration"]))
    except (KeyError, ValueError, TypeError):
        return None


ffprobe_duration_cache = {}


def measure_vmaf(ref, dst, args):
    """VMAF of dst against ref, sampled from the middle of the file.

    Windowing is done by FRAME INDEX, never by timestamp. These phone sources are
    VFR and a re-encode does not reproduce their exact PTS, so both `-ss` and the
    trim filter select different frames from each input and VMAF collapses -- a
    24s clip that truly scores 95.34 came out as 21.19 that way. Frame counts do
    match exactly, so index selection stays aligned.

    The middle is used, not the opening: phone clips often start on a static or
    settling shot that encodes easily, which would bias the gate optimistically --
    the one direction a quality gate must not err in.
    """
    lav_extra, window = "", []
    frames = fps = None
    if args.vmaf_sample > 0:
        try:
            st = next(x for x in metaverify.ffprobe_json(ref)["streams"]
                      if x.get("codec_type") == "video")
            frames = int(st.get("nb_frames") or 0)
            num, _, den = (st.get("r_frame_rate") or "30/1").partition("/")
            fps = float(num) / float(den or 1)
        except (StopIteration, KeyError, ValueError, ZeroDivisionError):
            frames = fps = None
        need = int(args.vmaf_sample * (fps or 30))
        if frames and frames > need:
            a = (frames - need) // 2
            lav_extra = f"select='between(n\\,{a}\\,{a + need})',"
        else:
            # No frame count to work from: fall back to the opening N seconds,
            # which is the only other window guaranteed to align on frame 0.
            window = ["-t", f"{args.vmaf_sample:g}"]
    # setpts=N/FRAME_RATE/TB, never PTS-STARTPTS. libvmaf pairs frames through
    # ffmpeg's framesync, which matches on TIMESTAMP -- and these sources are VFR,
    # so a re-encode carries different PTS and framesync silently pairs the wrong
    # frames. Regenerating uniform timestamps from the frame index forces
    # index-to-index pairing. Measured on one paragliding clip whose frames are
    # provably identical (RMSE ~0.02 at every sampled index): PTS-STARTPTS scored
    # 40.17 with a median of 15.84, uniform PTS scored 97.48. The naive form does
    # not fail loudly -- it just reports a plausible-looking wrong number.
    lav = (f"[0:v]{lav_extra}setpts=N/FRAME_RATE/TB[d];"
           f"[1:v]{lav_extra}setpts=N/FRAME_RATE/TB[r];"
           f"[d][r]libvmaf=model=path={args.vmaf_model}"
           f":n_threads={cpulimit.usable()}:n_subsample={args.vmaf_subsample}")
    # -loglevel info is load-bearing: libvmaf logs the score at INFO, so
    # -loglevel error swallows it *and still exits 0*, which reads as "no score"
    # rather than as a failure.
    r = subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "info",
                        *window, "-i", dst, *window, "-i", ref,
                        "-lavfi", lav, "-f", "null", "-"],
                       capture_output=True, text=True)
    hits = re.findall(r"VMAF score: ([0-9.]+)", r.stderr)
    return float(hits[-1]) if hits else None


def vmaf_available(args):
    """Probe once at startup; a missing libvmaf must not fail a whole batch."""
    if args.vmaf_target <= 0:
        return False
    if not os.path.exists(args.vmaf_model):
        print(f" [WARN] VMAF model missing at {args.vmaf_model} -- quality gate OFF")
        return False
    r = subprocess.run(["ffmpeg", "-hide_banner", "-filters"],
                       capture_output=True, text=True)
    if "libvmaf" not in r.stdout:
        print(" [WARN] this ffmpeg has no libvmaf -- quality gate OFF")
        return False
    return True


def write_sidecar(src, path):
    """Persist everything needed to re-apply metadata even if src is gone."""
    moov, _, _, _ = mp4meta.read_moov(src)
    atoms = mp4meta.udta_children(moov)
    payload = {
        "source": os.path.abspath(src),
        "size": os.path.getsize(src),
        "mtime": os.path.getmtime(src),
        "top_level_boxes": mp4meta.top_level_types(src),
        "udta_atoms": {t: raw.hex() for t, raw in atoms.items()},
        "trailer_boxes": {t: b.hex() for t, b in mp4meta.trailer_boxes(src).items()},
        "exiftool": metaverify.exiftool_dump(src),
        "ffprobe": metaverify.ffprobe_json(src),
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(payload, f, indent=1, sort_keys=True)


def normalise_log_entry(line, root):
    """
    Canonicalise one log line to a path relative to root, or None to skip it.

    The log is shared with the old shell script and may be hand-edited, so
    tolerate blank lines, comments, CRLF, "./" prefixes and absolute paths
    rather than silently treating a malformed line as an unknown file.
    """
    entry = line.strip().lstrip("\ufeff")
    if not entry or entry.startswith("#"):
        return None
    if os.path.isabs(entry):
        try:
            entry = os.path.relpath(entry, root)
        except ValueError:
            return None
    entry = os.path.normpath(entry)
    return None if entry.startswith("..") else entry


def load_skip_list(paths, root):
    """Union of already-processed paths from every readable log. Returns
    (set, per-file counts)."""
    seen, counts = set(), []
    for path in paths:
        if not path or not os.path.exists(path):
            continue
        n = 0
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                entry = normalise_log_entry(line, root)
                if entry:
                    seen.add(entry)
                    n += 1
        counts.append((path, n))
    return seen, counts


def open_log_for_append(path):
    """
    Append-safe: if the file lacks a trailing newline, the first append would
    be glued onto the last entry. Fix that before writing anything.
    """
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    if os.path.exists(path) and os.path.getsize(path):
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            needs_nl = f.read(1) != b"\n"
        if needs_nl:
            with open(path, "a", encoding="utf-8") as f:
                f.write("\n")
    return open(path, "a", encoding="utf-8")


# ---------------------------------------------------------------- review queue
#
# A file that cannot meet either target even at the cq bounds is NOT committed and
# NOT marked done. It is parked here so the batch keeps moving -- an unattended
# 1,800-file run must never sit waiting on a human -- and the decision is taken
# later in one sitting via --review.

def load_queue(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_queue(path, q):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(q, f, indent=1, sort_keys=True)
    os.replace(tmp, path)          # never leave a half-written queue behind


def queue_file(args, rel, reason, detail):
    q = load_queue(args.review_queue)
    prev = q.get(rel, {})
    q[rel] = {"reason": reason, "status": "pending", "codec": args.codec,
              "queued_at": time.strftime("%Y-%m-%d %H:%M:%S"),
              "decision": prev.get("decision"), **detail}
    save_queue(args.review_queue, q)


def review(args):
    """Work through parked files interactively. Records decisions; encodes nothing.

    Deliberately separate from encoding so a review can happen while a batch is
    still running -- the next normal run picks the decisions up.
    """
    q = load_queue(args.review_queue)
    pending = {k: v for k, v in q.items() if v.get("status") == "pending"}
    if not pending:
        print(f"nothing awaiting review in {args.review_queue}")
        return
    print(f"{len(pending)} file(s) awaiting a decision\n")
    for rel, e in sorted(pending.items()):
        print("=" * 70)
        print(f" {rel}")
        print(f"   reason      : {e['reason']} "
              + ("(cannot hit the size target)" if e["reason"] == "saving"
                 else "(cannot hit the quality target)"))
        print(f"   original    : {human(e['orig_size'])}")
        print(f"   codec       : {e.get('codec', 'hevc')} (cq numbers are on its scale)")
        best = e.get("best_vmaf")
        print(f"   best attempt: cq{e['best_cq']}  {human(e['best_size'])}"
              f"  -{e['saving_pct']:.0f}%" + (f"  VMAF {best}" if best else ""))
        for c, z, v in e.get("attempts", []):
            print(f"      cq{c:<3} {human(z):>9}" + (f"  VMAF {v:.2f}" if v else ""))
        while True:
            try:
                ans = input("   [k]eep original / [a]ccept best / [r]etry cqNN / [d]efer > ").strip()
            except EOFError:
                ans = "d"
            if not ans or ans[0] not in "kard":
                print("   pick k, a, r or d")
                continue
            c = ans[0]
            if c == "d":
                print("   -> left pending")
                break
            if c == "k":
                q[rel].update(status="decided", decision={"action": "keep"})
                print("   -> will keep the original untouched")
                break
            if c == "a":
                q[rel].update(status="decided",
                              decision={"action": "accept", "cq": e["best_cq"],
                                        "codec": e.get("codec", "hevc")})
                print(f"   -> will commit the cq{e['best_cq']} encode as-is")
                break
            digits = "".join(ch for ch in ans if ch.isdigit())
            if not digits:
                print("   retry needs a cq, e.g. 'r26'")
                continue
            q[rel].update(status="decided",
                          decision={"action": "retry", "cq": int(digits),
                                    "codec": e.get("codec", "hevc")})
            print(f"   -> will re-encode at cq{digits}, gates still applied")
            break
        save_queue(args.review_queue, q)
    ready = sum(1 for v in q.values() if v.get("status") == "decided")
    print("=" * 70)
    print(f"{ready} decision(s) recorded. They are applied on the next normal run.")


def adb(*args, capture=True):
    return subprocess.run(["adb", *args], capture_output=capture,
                          text=True, stdin=subprocess.DEVNULL)


# ---------------------------------------------------------------- pipeline

def process(src, rel, args, enc_name, stats, log_fh, override=None):
    probe = metaverify.ffprobe_json(src)
    try:
        bitrate = int(probe["format"]["bit_rate"])
    except (KeyError, ValueError):
        print(f"  -> [SKIP] unreadable bitrate")
        return

    threshold = candidate_threshold(probe, args)
    if bitrate < threshold:
        w, h, fps = video_geometry(probe)
        print(f"  -> [SKIP] {bitrate/1e6:.1f} Mbps below the {threshold/1e6:.1f} Mbps bar"
              f" for {w}x{h}@{fps:.0f}")
        return

    orig_size = os.path.getsize(src)
    # GPU pipeline (or hardware decode for SVT-AV1) unless the rotation is one only
    # autorotate can do; dropped for the rest of this file if it ever fails.
    gpu = [display_transpose(probe)]
    label = build_encoder(enc_name, args.cq, False, args.svt_preset, gpu[0]).label
    print(f"  -> {bitrate/1e6:.1f} Mbps, {human(orig_size)} -- encoding with {label}")

    if args.dry_run:
        stats["would"] += 1
        return

    sidecar = os.path.join(args.sidecar_dir, rel + ".meta.json")
    write_sidecar(src, sidecar)

    # Encode beside the final destination so committing is a same-filesystem
    # rename(2). The old default put temps in tempfile's dir -- /tmp, which is
    # tmpfs here while the library is on btrfs -- so every --in-place commit was
    # a cross-device copy+delete over an irreplaceable original, and every encode
    # buffered a 400 MB file through RAM.
    dest = src if args.in_place else os.path.join(args.out_dir, rel)
    work_parent = args.work_dir or os.path.dirname(dest)
    os.makedirs(work_parent, exist_ok=True)
    work = tempfile.mkdtemp(dir=work_parent, prefix=".vcomp-")
    tmp = os.path.join(work, "out.mp4")
    try:
        src_atoms = set(mp4meta.udta_children(mp4meta.read_moov(src)[0]))
        maps, timecode = stream_plan(probe)
        t0 = time.time()

        # A single quality number cannot serve this library. These sources are
        # already lossy h264, so a high-quality target spends its bits preserving
        # h264 artifacts: measured on one 1080p file, cq24 came out 41% LARGER
        # than the source while another deflated 43% at the same setting. So try
        # the requested quality first and step down only as far as needed to clear
        # --min-saving. Quality-first, with the encoder proving the result.
        floor = 1.0 - args.min_saving / 100.0
        cq_try, attempts, new_size = args.cq, [], None
        # A reviewed file skips the search entirely: Romain already chose the cq,
        # so re-deriving it would just risk landing somewhere else.
        forced = override.get("cq") if override else None
        if forced:
            cq_try = forced
        while True:
            enc = build_encoder(enc_name, cq_try, source_is_ten_bit(probe), args.svt_preset,
                                gpu[0])
            ok, err = encode(src, tmp, enc, args.audio_bitrate, maps, timecode,
                             suppress_location=bool(src_atoms & mp4meta.GPS_ATOMS))
            if enc.fell_back:
                gpu[0] = None
            if not ok:
                print(f"  -> [ERROR] encode failed: {err.splitlines()[-1] if err else '?'}")
                stats["failed"] += 1
                return
            if not decodes_cleanly(tmp):
                print("  -> [ERROR] output failed integrity check")
                stats["failed"] += 1
                return
            new_size = os.path.getsize(tmp)
            attempts.append([cq_try, new_size, None])
            if forced or new_size <= orig_size * floor:
                break
            nxt = cq_try + args.cq_step
            if nxt > args.max_cq:
                trail = ", ".join(f"cq{c}={human(z)}" for c, z, _ in attempts)
                print(f"  -> [QUEUE] cannot reach -{args.min_saving:.0f}% by cq{args.max_cq}"
                      f" ({trail}, original {human(orig_size)}) -- parked for review")
                # Deliberately NOT written to processed_videos.log: that is what
                # used to make this verdict permanent and unreviewable.
                queue_file(args, rel, "saving", {
                    "orig_size": orig_size, "best_size": min(z for _, z, _ in attempts),
                    "best_cq": args.max_cq, "best_vmaf": None,
                    "saving_pct": round((1 - min(z for _, z, _ in attempts) / orig_size) * 100, 1),
                    "attempts": attempts})
                stats["queued"] += 1
                return
            print(f"  -> cq{cq_try} gave {human(new_size)} vs {human(orig_size)}"
                  f" -- retrying at cq{nxt}")
            cq_try = nxt
        if len(attempts) > 1:
            print(f"  -> settled at cq{cq_try} after {len(attempts)} attempts")

        # Size drove the search; VMAF now gets a veto. On a lightly-compressed
        # phone source a ~50% saving is normal and costs almost nothing -- but a
        # large saving is also exactly what an over-eager escalation looks like,
        # so anything at or past --vmaf-check-saving is measured, not assumed.
        score, seen = None, {}
        gate_on = args.vmaf_on and not (override and override.get("action") == "accept")
        if gate_on and (1.0 - new_size / orig_size) * 100.0 >= args.vmaf_check_saving:
            score = seen[cq_try] = measure_vmaf(src, tmp, args)
            for a in attempts:
                if a[0] == cq_try:
                    a[2] = score
            if score is None:
                print("  -> [WARN] VMAF could not be measured; accepting on size alone")
            while score is not None and score < args.vmaf_target and cq_try > args.min_cq:
                back = max(cq_try - args.cq_step, args.min_cq)
                print(f"  -> VMAF {score:.2f} < {args.vmaf_target:g} at cq{cq_try}"
                      f" -- re-encoding at cq{back}")
                enc = build_encoder(enc_name, back, source_is_ten_bit(probe), args.svt_preset,
                                    gpu[0])
                ok, err = encode(src, tmp, enc, args.audio_bitrate, maps, timecode,
                                 suppress_location=bool(src_atoms & mp4meta.GPS_ATOMS))
                if enc.fell_back:
                    gpu[0] = None
                if not ok or not decodes_cleanly(tmp):
                    print(f"  -> [ERROR] re-encode at cq{back} failed")
                    stats["failed"] += 1
                    return
                cq_try, new_size = back, os.path.getsize(tmp)
                if cq_try not in seen:
                    seen[cq_try] = measure_vmaf(src, tmp, args)
                score = seen[cq_try]
                attempts.append([cq_try, new_size, score])
            if score is not None and score < args.vmaf_target - args.vmaf_slack:
                # Missed by more than the slack even at the --min-cq floor. Only
                # Romain can weigh "keep the original" against "accept this" for
                # his own footage, so park it and move on rather than committing
                # a file the gate just judged unacceptable.
                trail = ", ".join(f"cq{c}={human(z)}"
                                  + (f"/{v:.1f}" if v is not None else "")
                                  for c, z, v in attempts)
                print(f"  -> [QUEUE] VMAF {score:.2f} misses {args.vmaf_target:g} by more than"
                      f" {args.vmaf_slack:g} even at cq{args.min_cq} ({trail}) -- parked for review")
                queue_file(args, rel, "quality", {
                    "orig_size": orig_size, "best_size": new_size,
                    "best_cq": cq_try, "best_vmaf": round(score, 2),
                    "saving_pct": round((1 - new_size / orig_size) * 100, 1),
                    "attempts": attempts})
                stats["queued"] += 1
                return
            if score is not None and score < args.vmaf_target:
                print(f"  -> [NOTE] VMAF {score:.2f} is under {args.vmaf_target:g} but within"
                      f" --vmaf-slack {args.vmaf_slack:g} -- accepting")

        # Backing off for quality shrinks the saving, and can in principle undo it
        # entirely. Quality wins over --min-saving, but never over "smaller".
        if new_size >= orig_size:
            print(f"  -> [SKIP] after quality backoff {human(new_size)} is not smaller"
                  f" than {human(orig_size)}")
            log_fh.write(rel + "\n"); log_fh.flush()
            stats["nogain"] += 1
            return
        final_pct = (1.0 - new_size / orig_size) * 100.0
        if final_pct < args.min_saving:
            print(f"  -> [NOTE] saving fell to {final_pct:.0f}% (under --min-saving"
                  f" {args.min_saving:.0f}%) to hold VMAF >= {args.vmaf_target:g}")

        graft = mp4meta.graft(src, tmp)
        trailers = mp4meta.graft_trailers(src, tmp)
        times = mp4meta.restore_times(src, tmp)
        if graft["grafted"]:
            print(f"  -> grafted udta atoms: {', '.join(graft['grafted'])}"
                  f" (+{graft['bytes_added']}B, {graft['offsets_patched']} offsets patched)")
        if trailers["grafted"]:
            print(f"  -> grafted trailer boxes: {', '.join(trailers['grafted'])}"
                  f" (+{trailers['bytes_added']}B)")
        if times["patched"]:
            print(f"  -> restored {times['patched']} mvhd/tkhd/mdhd timestamps")
        if times["unmatched"]:
            # Tracks are paired by position, so a source whose track order differs
            # from the output's would silently take the wrong track's times.
            print(f"  -> [WARN] no source timestamps for {', '.join(times['unmatched'])}"
                  f" -- track order differs, times may be unreliable")
        if (graft["grafted"] or trailers["grafted"] or times["patched"]) \
                and not decodes_cleanly(tmp):
            print("  -> [ERROR] file broken by metadata re-apply -- discarding")
            stats["failed"] += 1
            return

        st = os.stat(src)
        os.utime(tmp, (st.st_atime, st.st_mtime))

        rep = metaverify.verify(src, tmp)
        print(f"  -> {rep.summary()}")
        if not rep.ok:
            print(rep.detail())
            if not args.allow_metadata_loss:
                print("  -> [ABORT] keeping original (use --allow-metadata-loss to override)")
                stats["meta_fail"] += 1
                return

        # Re-stat: the metadata graft appends bytes after the size test above.
        new_size = os.path.getsize(tmp)
        saved = orig_size - new_size
        secs = time.time() - t0
        qual = f", VMAF {score:.2f}" if score is not None else ""
        print(f"  -> [OK] {human(orig_size)} -> {human(new_size)} "
              f"(saved {human(saved)}, -{saved*100/orig_size:.0f}%, cq{cq_try}{qual}, {secs:.0f}s)")

        if args.push and not push_to_phone(tmp, rel, args):
            stats["failed"] += 1
            return

        commit(tmp, src, rel, args)
        if override:
            q = load_queue(args.review_queue)
            q.pop(rel, None)
            save_queue(args.review_queue, q)
        log_fh.write(rel + "\n"); log_fh.flush()
        stats["done"] += 1
        stats["saved"] += saved
    finally:
        shutil.rmtree(work, ignore_errors=True)


def commit(tmp, src, rel, args):
    """Replace the destination atomically. The original is never truncated."""
    dst = src if args.in_place else os.path.join(args.out_dir, rel)
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    try:
        os.replace(tmp, dst)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    # Explicit --work-dir on another filesystem: stage a full copy next to the
    # destination first, then rename. A crash leaves either the old file or the
    # new one, never a half-written one -- which shutil.move cannot promise.
    stage = dst + ".vcomp-staging"
    try:
        shutil.copy2(tmp, stage)
        os.replace(stage, dst)
    except BaseException:
        if os.path.exists(stage):
            os.unlink(stage)
        raise
    os.unlink(tmp)


def push_to_phone(tmp, rel, args):
    remote = f"{args.sd_base}/{rel}"
    rdir, base = os.path.dirname(remote), os.path.basename(remote)
    # Leading dot: MediaProvider does not index dotfiles, so a partially pushed
    # temp never shows up as a phantom entry in the gallery.
    remote_tmp = f"{rdir}/.{base}.vcomp.tmp"
    local_size = os.path.getsize(tmp)

    if adb("shell", f'[ -d "{rdir}" ] && echo EXISTS').stdout.strip() != "EXISTS":
        print(f"  -> [ABORT] remote directory missing: {rdir}")
        return False

    print("  -> pushing to SD card...")
    r = adb("push", tmp, remote_tmp)
    if r.returncode != 0:
        print(f"  -> [ERROR] adb push failed: {r.stderr.strip()[:200]}")
        adb("shell", f'rm -f "{remote_tmp}"')
        return False

    # `[ -s ]` only proves non-empty. A short write -- SD full, cable pulled --
    # passes it, and the swap below would then destroy a good file on the phone
    # and leave a truncated one. Compare the actual byte count.
    got = adb("shell", f'stat -c %s "{remote_tmp}"').stdout.strip()
    if got != str(local_size):
        print(f"  -> [ERROR] short push: {got or '0'} of {local_size} bytes; phone left untouched")
        adb("shell", f'rm -f "{remote_tmp}"')
        return False

    # `mv -f` is a single rename(2): atomic, and with no window where the path
    # does not exist. The previous `rm -f dest && mv tmp dest` could lose the
    # file outright if it died between the two.
    mv = adb("shell", f'mv -f "{remote_tmp}" "{remote}" && echo MOVED')
    if mv.stdout.strip() != "MOVED":
        print(f"  -> [ERROR] remote swap failed: {mv.stderr.strip()[:200]}")
        adb("shell", f'rm -f "{remote_tmp}"')
        return False

    # mtime rides along with rename, but MediaStore only re-reads on a scan.
    # Without this the phone keeps showing the old size/date until something
    # else triggers one.
    adb("shell", f'content call --uri content://media --method scan_file --arg "{remote}"')
    print("  -> [OK] phone updated")
    return True


# ---------------------------------------------------------------- cli

class _Fmt(argparse.ArgumentDefaultsHelpFormatter,
           argparse.RawDescriptionHelpFormatter):
    """Show defaults, keep the epilog verbatim, and stay quiet about None.

    Several options default to None only because their real default is derived
    from --out-dir/--root at parse time; printing "(default: None)" for those is
    worse than printing nothing.
    """

    def _get_help_string(self, action):
        if action.default is None:
            return action.help
        return super()._get_help_string(action)


EPILOG = """
examples
--------

1. LOCAL ONLY -- replace the files in the local library

     # a. see what it would touch; writes nothing at all
     ./recompress.py --dry-run

     # b. trial on 3 files before committing to the whole library
     ./recompress.py --in-place --limit 3

     # c. full run (long -- tee it so you can read it afterwards)
     ./recompress.py --in-place 2>&1 | tee ~/recompress.log

     # d. decide on anything it parked
     ./recompress.py --review

     # e. re-run to apply those decisions (also resumes an interrupted run)
     ./recompress.py --in-place

   --root defaults to the local library, so it is omitted above.

2. LOCAL + PHONE -- same, and push each result to the SD card

     adb devices                                   # confirm the phone is there

     ./recompress.py --in-place --push --limit 3   # trial
     ./recompress.py --in-place --push 2>&1 | tee ~/recompress.log
     ./recompress.py --review
     ./recompress.py --in-place --push

   Each file goes to a dot-prefixed remote temp, is byte-count verified against the
   local file, swapped with a single atomic `mv -f`, then scan_file'd so the Gallery
   updates. A short or failed push leaves the phone untouched.

3. SAFEST FIRST PASS -- touch nothing, write results elsewhere and inspect them

     ./recompress.py --out-dir ~/vc-out --limit 20

worth knowing
-------------

  * It resumes. Completed files are appended to <root>/processed_videos.log, which is
    also where the old shell script's entries live -- those are read and skipped.
    Ctrl-C and re-run picks up where it stopped.

  * Files that cannot meet either target are PARKED, not committed and not logged, so
    the batch never blocks on you. Clear them with --review.

  * With --in-place three files land inside the library: processed_videos.log,
    _metadata/ (sidecars) and review_queue.json. Relocate them with --log,
    --sidecar-dir and --review-queue to keep the tree clean.

  * Originals are never overwritten until verification passes, and the commit is an
    atomic rename on the same filesystem.
"""


def main():
    p = argparse.ArgumentParser(
        prog="recompress.py",
        description=(
            "Recompress phone video to HEVC or AV1 without losing container metadata.\n"
            "Size drives the search, measured VMAF vetoes it, and anything that cannot\n"
            "satisfy both is parked for you to decide on later."),
        epilog=EPILOG, formatter_class=_Fmt)

    g = p.add_argument_group("what to read, and where results go")
    g.add_argument("--root", default="/home/romain/Documents/Perso/phone/sd",
                   help="library to scan; read-only unless --in-place is given")
    g.add_argument("--out-dir", help="write compressed copies here, mirroring --root's "
                                     "layout, leaving the library untouched")
    g.add_argument("--in-place", action="store_true",
                   help="replace the originals, but only after verification passes")
    g.add_argument("--sidecar-dir", help="where the per-file metadata snapshots go "
                                         "(default <out-dir or root>/_metadata)")
    g.add_argument("--work-dir", default=None,
                   help="scratch for temp encodes (default: beside the destination, so "
                        "committing is an atomic same-filesystem rename)")
    g.add_argument("--log", help="processed-file log to append to; makes runs resumable "
                                 "(default <out-dir or root>/processed_videos.log)")
    g.add_argument("--skip-log", action="append", metavar="FILE",
                   help="extra already-processed log to READ but never write; repeatable. "
                        "<root>/processed_videos.log is always read")

    g = p.add_argument_group("which files count as candidates")
    g.add_argument("--min-size", type=parse_size, default="40M",
                   help="ignore files smaller than this; binary units, 40M = 40 MiB")
    g.add_argument("--min-bitrate", type=parse_rate, default="12M",
                   help="the bar AT 1080p30, scaled by frame size and frame rate: "
                        "~7M at 720p30, ~17M at 1080p60, ~30M at 4K30")
    g.add_argument("--no-bitrate-scaling", action="store_true",
                   help="treat --min-bitrate as one flat bar at every resolution")

    qd = QUALITY_DEFAULTS
    g = p.add_argument_group("quality search (lower cq = better quality; each codec has "
                             "its own scale, so defaults depend on --codec)")
    g.add_argument("--cq", type=int,
                   help=f"where the search STARTS (default hevc {qd['hevc']['cq']}, "
                        f"av1 {qd['av1']['cq']})")
    g.add_argument("--max-cq", type=int,
                   help="most compression allowed while chasing --min-saving; must be >= "
                        f"--cq (default hevc {qd['hevc']['max_cq']}, av1 {qd['av1']['max_cq']})")
    g.add_argument("--min-cq", type=int,
                   help="best quality the VMAF gate may back off to; must be <= --cq "
                        f"(default hevc {qd['hevc']['min_cq']}, av1 {qd['av1']['min_cq']})")
    g.add_argument("--cq-step", type=int,
                   help="step size when escalating or backing off "
                        f"(default hevc {qd['hevc']['cq_step']}, av1 {qd['av1']['cq_step']})")
    g.add_argument("--min-saving", type=float, default=25.0,
                   help="percent smaller the output must be to be worth keeping")

    g = p.add_argument_group("VMAF quality gate")
    g.add_argument("--vmaf-target", type=float, default=90.0,
                   help="minimum acceptable score; 0 disables the gate entirely. 90 not "
                        "94 because VMAF penalises the sensor noise in low-light phone "
                        "footage -- see the README")
    g.add_argument("--vmaf-slack", type=float, default=2.0,
                   help="commit a score this far under target with a note; missing by "
                        "more parks the file for review")
    g.add_argument("--vmaf-check-saving", type=float, default=0.0,
                   help="only measure once the saving reaches this percent; 0 scores "
                        "every file, which costs about 6s each")
    g.add_argument("--vmaf-sample", type=float, default=15.0,
                   help="seconds to score, taken from the MIDDLE of the file and "
                        "selected by frame index; 0 scores the whole file")
    g.add_argument("--vmaf-subsample", type=int, default=SUBSAMPLE_DEFAULT,
                   help="score every Nth frame; >1 is barely faster and biases scores "
                        "optimistically, so leave it at 1")
    g.add_argument("--vmaf-model", default="/usr/share/model/vmaf_v0.6.1.json",
                   help="libvmaf model file")

    g = p.add_argument_group("files parked for your decision")
    g.add_argument("--review", action="store_true",
                   help="work through the parked files interactively, then exit. "
                        "Records decisions only; the next normal run applies them, so "
                        "this is safe to do while a batch is running")
    g.add_argument("--review-queue",
                   help="where parked files are recorded "
                        "(default <out-dir or root>/review_queue.json)")

    g = p.add_argument_group("encoding")
    g.add_argument("--codec", default="hevc", choices=["hevc", "av1"],
                   help="hevc: hardware accelerated, plays everywhere. av1: SVT-AV1 in "
                        "software, smaller at the same quality, needs Android 10+ / a "
                        "recent player")
    g.add_argument("--encoder", default="auto",
                   choices=["auto", "nvenc", "qsv", "vaapi", "cpu"],
                   help="HEVC only: auto probes qsv -> nvenc -> vaapi -> cpu, proving each "
                        "by actually encoding a frame. nvenc is ~3x faster than qsv but "
                        "its files are 4-34%% bigger at equal VMAF")
    g.add_argument("--svt-preset", type=int, default=SVT_PRESET,
                   help="AV1 only: SVT-AV1 speed preset, 0 (slowest) to 13; lower is "
                        "slightly smaller and much slower")
    g.add_argument("--audio-bitrate", default="192k", help="AAC target bitrate")

    g = p.add_argument_group("pushing to the phone")
    g.add_argument("--push", action="store_true",
                   help="also adb push each result to the phone; independent of "
                        "--in-place, and verified by byte count before the swap")
    g.add_argument("--sd-base", default="/storage/7D57-5762",
                   help="SD card mount point on the phone, for --push")

    g = p.add_argument_group("run control")
    g.add_argument("--limit", type=int, help="process at most N files this run")
    g.add_argument("--dry-run", action="store_true",
                   help="report what would happen and write absolutely nothing")
    g.add_argument("--allow-metadata-loss", action="store_true",
                   help="commit even when verification reports lost tags")
    g.add_argument("--threads", type=int, default=0, metavar="N",
                   help="logical CPUs every ffmpeg may use in total, at low priority, so "
                        "the desktop stays responsive; 0 = all but two (%d of %d here)"
                        % (cpulimit.default(), cpulimit.total()))

    args = p.parse_args()
    # Every ffmpeg started from now on inherits this (affinity + nice are per thread).
    args.threads = cpulimit.resolve(args.threads)
    cpulimit.limit_current_thread(args.threads)
    defaults = dict(QUALITY_DEFAULTS[args.codec])
    if args.codec == "hevc" and args.encoder in ("auto", "nvenc") and not args.review \
            and detect_encoder(args.encoder, None, "hevc") == "nvenc":
        defaults.update(ENCODER_QUALITY["nvenc"])
    for k, v in defaults.items():
        if getattr(args, k) is None:
            setattr(args, k, v)

    # Progress must stay readable when redirected to a log file.
    sys.stdout.reconfigure(line_buffering=True)

    if not args.in_place and not args.out_dir and not args.dry_run and not args.review:
        p.error("give --out-dir, or --in-place to overwrite originals")
    # Silent-misconfiguration guards: an inverted bound does not error at runtime,
    # it just makes the corresponding search a no-op, which looks like the feature
    # working rather than the feature being off.
    if args.min_cq > args.cq:
        p.error(f"--min-cq {args.min_cq} must be <= --cq {args.cq}"
                " (it is the quality floor the VMAF gate backs off toward)")
    if args.max_cq < args.cq:
        p.error(f"--max-cq {args.max_cq} must be >= --cq {args.cq}"
                " (it is the size floor the search escalates toward)")
    # In --out-dir mode the library is strictly read-only: the log and the
    # sidecars both live under the output tree.
    base = args.out_dir if args.out_dir else args.root
    args.log = args.log or os.path.join(base, "processed_videos.log")
    args.sidecar_dir = args.sidecar_dir or os.path.join(base, "_metadata")
    args.review_queue = args.review_queue or os.path.join(base, "review_queue.json")

    if args.review:
        review(args)
        return

    if args.work_dir:
        os.makedirs(args.work_dir, exist_ok=True)

    for tool in ("ffmpeg", "ffprobe", "exiftool"):
        if not shutil.which(tool):
            raise SystemExit(f"missing required tool: {tool}")

    print("=" * 60)
    args.vmaf_on = vmaf_available(args)
    enc_name = detect_encoder(args.encoder, args.cq, args.codec)
    head = build_encoder(enc_name, args.cq, False, args.svt_preset, gpu="")
    print(f" Encoder: {head.label}")
    if head.fallback:
        print(f"          (rotated files, or if that fails: {head.fallback.label})")
    print(f" Library: {args.root}")
    mode = ("IN-PLACE (originals replaced)" if args.in_place
            else f"copy to {args.out_dir}" if args.out_dir
            else "dry run (nothing written)")
    print(f" Mode:    {mode}")
    print(f" Sidecars:{args.sidecar_dir}")
    print(f" Quality: start cq{args.cq}, size->cq{args.max_cq}, quality->cq{args.min_cq},"
          f" min saving {args.min_saving:.0f}%, "
          + (f"VMAF >= {args.vmaf_target:g} when saving >= {args.vmaf_check_saving:.0f}%"
             f" (subsample {args.vmaf_subsample})" if args.vmaf_on else "VMAF gate off"))
    print("=" * 60)

    # In --out-dir mode new entries go to the output tree, but the library's
    # own log still records what the old shell script already compressed --
    # read it too, or those files would be needlessly re-encoded.
    skip_sources = [args.log] + list(args.skip_log or [])
    legacy = os.path.join(args.root, "processed_videos.log")
    if os.path.exists(legacy) and os.path.abspath(legacy) != os.path.abspath(args.log):
        skip_sources.append(legacy)

    done, counts = load_skip_list(skip_sources, args.root)
    for path, n in counts:
        print(f" Skip list: {n} entries from {path}")
    if len(counts) > 1:
        print(f" Skip list: {len(done)} unique after merge")

    # If --out-dir or the sidecar dir sits inside --root, walking would rediscover
    # this run's own output on the next pass and re-encode it.
    prune = {os.path.abspath(d) for d in (args.out_dir, args.sidecar_dir) if d}
    files = []
    for dirpath, dirnames, names in os.walk(args.root):
        dirnames[:] = [d for d in dirnames
                       if os.path.abspath(os.path.join(dirpath, d)) not in prune]
        for n in sorted(names):
            if not n.lower().endswith((".mp4", ".mov")):
                continue
            full = os.path.join(dirpath, n)
            if os.path.getsize(full) < args.min_size:
                continue
            files.append(full)
    files.sort()

    stats = {"done": 0, "saved": 0, "failed": 0, "meta_fail": 0, "nogain": 0,
             "would": 0, "queued": 0, "kept": 0}
    # A dry run must leave no trace, least of all inside the library.
    if args.dry_run:
        log_fh = open(os.devnull, "a")
    else:
        log_fh = open_log_for_append(args.log)
    n = 0
    queue = load_queue(args.review_queue)
    waiting = sum(1 for v in queue.values() if v.get("status") == "pending")
    ready = sum(1 for v in queue.values() if v.get("status") == "decided")
    if waiting or ready:
        print(f" Review queue: {waiting} awaiting your decision, {ready} decided")

    for full in files:
        rel = os.path.relpath(full, args.root)
        if rel in done:
            continue
        entry = queue.get(rel)
        override = None
        if entry:
            if entry.get("status") != "decided":
                continue          # parked; the batch moves on without blocking
            override = entry.get("decision") or {}
            if override.get("cq") is not None and \
                    override.get("codec", entry.get("codec", "hevc")) != args.codec:
                # A cq chosen on the other codec's scale means nothing here: search afresh.
                print(f"\n[reviewed] {rel}\n  -> decision was for "
                      f"{override.get('codec', entry.get('codec', 'hevc'))}, not {args.codec};"
                      f" running the normal search instead")
                override = {"action": "rerun"}
            if override.get("action") == "keep":
                print(f"\n[reviewed] {rel}\n  -> keeping the original, never recompress")
                log_fh.write(rel + "\n"); log_fh.flush()
                queue.pop(rel, None)
                save_queue(args.review_queue, queue)
                stats["kept"] += 1
                continue
        n += 1
        if args.limit and n > args.limit:
            break
        tag = (f" [reviewed: {override.get('action')}"
               + (f" cq{override['cq']}" if override.get("cq") is not None else "") + "]"
               if override else "")
        print(f"\n[{n}] {rel}{tag}")
        try:
            process(full, rel, args, enc_name, stats, log_fh, override)
        except KeyboardInterrupt:
            print("\ninterrupted"); break
        except Exception as e:
            print(f"  -> [ERROR] {type(e).__name__}: {e}")
            stats["failed"] += 1
    log_fh.close()

    print("\n" + "=" * 60)
    print(f" Recompressed : {stats['done']}")
    print(f" Reclaimed    : {human(stats['saved'])}")
    print(f" Metadata fail: {stats['meta_fail']}   Errors: {stats['failed']}   No gain: {stats['nogain']}")
    if stats["kept"]:
        print(f" Kept original: {stats['kept']}")
    q = load_queue(args.review_queue)
    waiting = sum(1 for v in q.values() if v.get("status") == "pending")
    if stats["queued"] or waiting:
        print(f" Parked this run: {stats['queued']}   Awaiting your decision: {waiting}")
        print(f"   review them with:  {os.path.basename(__file__)} --review"
              + (f" --out-dir {args.out_dir}" if args.out_dir else "")
              + (f" --root {args.root}" if args.root else ""))
    if args.dry_run:
        print(f" Would process: {stats['would']}")
    print("=" * 60)


if __name__ == "__main__":
    main()
