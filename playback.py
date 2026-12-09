"""
Will a phone play this video? The answer its decoders declare.

Android lists every decoder with the largest picture and picture rate it claims
to handle (`adb shell dumpsys media.player`, the same figures apps get from
MediaCodecList). A phone without AV1 hardware -- the Galaxy A34, for one -- has
only Android's own software AV1 decoders, which declare up to 2048x1024 at
30 fps (8192 blocks of 16x16, 245,760 blocks a second). A 2400x1080 camera video
is above that at any frame rate, and 1080p at 60 fps is too.

Above the declared limit the file is correct, and players that try anyway play
it: on the A34, Google Photos and Samsung's video player play a 2400x1080 AV1
file, dav1d decoding it at full size. But Samsung Gallery and Android's own
player keep to the limit and show a black screen. vidshrink therefore does not
encode such a file in that format until the user chooses, file by file: keep
the original, downscale to fit, or H.265 (vidshrink_core.choose).

    prof = profile_from_dumpsys("SM A346E", text)    # or GENERIC
    warning(prof, "av1", 2400, 1080, 29.97)
    -> "AV1 at 2400x1080, 30 fps is above what SM A346E declares for AV1
        (up to 1080p at 30 fps)"
"""

import math
import re

MIME = {"video/av01": "av1", "video/hevc": "hevc", "video/avc": "h264",
        "video/x-vnd.on2.vp9": "vp9", "video/x-vnd.on2.vp8": "vp8", "video/mp4v-es": "mpeg4",
        "video/3gpp": "h263", "video/mpeg2": "mpeg2video"}
NAMES = {"av1": "AV1", "hevc": "H.265", "h264": "H.264", "vp9": "VP9", "vp8": "VP8",
         "mpeg4": "MPEG-4", "h263": "H.263", "mpeg2video": "MPEG-2"}

# Android's own software AV1 decoders (AOSP media_codecs_sw.xml, dav1d and
# libgav1): what every phone without AV1 hardware has. Used when the phone
# itself cannot be asked. Only AV1 is checked then: H.264 and H.265 are decoded
# in hardware on every phone of the last decade, and the limits of that
# hardware vary too much to guess.
GENERIC = {
    "device": "phones without AV1 hardware", "plural": True,
    "source": "Android's software AV1 decoder",
    "decoders": {"av1": [{"name": "c2.android.av1-dav1d.decoder", "hw": False,
                          "size": [2, 2, 2048, 2048], "block": [16, 16], "blocks": 8192,
                          "bps": 245760, "fps": None, "bitrate": 40000000}]},
}

# Common sizes, to say what does play ("up to 1080p at 30 fps").
COMMON = ((3840, 2160), (2560, 1440), (1920, 1080), (1280, 720), (854, 480))


def _range_max(v):
    """'1-8192' -> 8192, '64000' -> 64000."""
    try:
        return int(float(v.split("-")[-1]))
    except ValueError:
        return None


def parse_dumpsys(text):
    """{codec: [decoder caps]} from `dumpsys media.player`. Encoders and DRM-only
    (.secure) decoders are left out."""
    out, mime, cur = {}, None, None
    for line in text.splitlines():
        m = re.match(r"Media type '([^']+)':", line)
        if m:
            mime, cur = m.group(1), None
            continue
        m = re.match(r"\s+(Decoder|Encoder) \"([^\"]+)\" supports", line)
        if m:
            cur = None
            codec = MIME.get(mime or "")
            if m.group(1) == "Decoder" and codec and not m.group(2).endswith(".secure"):
                cur = {"name": m.group(2), "hw": False, "size": None, "block": [16, 16],
                       "blocks": None, "bps": None, "fps": None, "bitrate": None}
                out.setdefault(codec, []).append(cur)
            continue
        if cur is None:
            continue
        s = line.strip()
        if s.startswith("hw-accelerated:"):
            cur["hw"] = s.split(":")[1].strip().startswith("1")
            continue
        m = re.match(r'string ([a-z-]+) = "([^"]*)"', s)
        if not m:
            continue
        key, val = m.groups()
        if key == "size-range":
            nums = [int(x) for x in re.findall(r"\d+", val)]
            if len(nums) == 4:
                cur["size"] = nums
        elif key == "block-size":
            nums = [int(x) for x in re.findall(r"\d+", val)]
            if len(nums) == 2:
                cur["block"] = nums
        elif key == "block-count-range":
            cur["blocks"] = _range_max(val)
        # Only the spelling Android reads. MediaTek's XML says "block-per-second",
        # which Android ignores -- and so must we, or HEVC gets warnings no app gives.
        elif key == "blocks-per-second-range":
            cur["bps"] = _range_max(val)
        elif key == "frame-rate-range":
            cur["fps"] = _range_max(val)
        elif key == "bitrate-range":
            cur["bitrate"] = _range_max(val)
    return out


def profile_from_dumpsys(device, text):
    """A profile for this phone, or None if the codec list could not be read."""
    decs = parse_dumpsys(text)
    if not decs:
        return None
    return {"device": device, "source": "its decoder list (adb)", "decoders": decs}


def decoder_for(decoders, width, height, fps=0.0, bitrate=0):
    """The first decoder declaring it handles this picture, or None. The checks
    of Android's VideoCapabilities.areSizeAndRateSupported. The frame rate is
    rounded down, as ExoPlayer does, so a 30.03 fps phone clip counts as 30."""
    rate = math.floor(fps) if fps else 0
    for d in decoders:
        if d["size"]:
            w0, h0, w1, h1 = d["size"]
            if not (w0 <= width <= w1 and h0 <= height <= h1):
                continue
        bw, bh = d.get("block") or (16, 16)
        blocks = -(-width // bw) * -(-height // bh)
        if d.get("blocks") and blocks > d["blocks"]:
            continue
        if rate and d.get("bps") and blocks * rate > d["bps"]:
            continue
        if rate and d.get("fps") and rate > d["fps"]:
            continue
        if bitrate and d.get("bitrate") and bitrate > d["bitrate"]:
            continue
        return d["name"]
    return None


def largest_common(decoders, landscape):
    """The biggest common size (and orientation) declared at 30 fps, as '1080p'."""
    for w, h in COMMON:
        if decoder_for(decoders, *((w, h) if landscape else (h, w)), 30):
            return f"{h}p"
    return None


def warning(profile, codec, width, height, fps=0.0, bitrate=0):
    """None if a decoder of the phone declares this video; else why not, in a
    sentence. Codecs the profile knows nothing about are not checked."""
    if not profile or not width or not height:
        return None
    decs = profile["decoders"].get(codec)
    if decs is None:
        return None
    name = NAMES.get(codec, codec)
    if not decs:
        return f"{profile['device']} has no {name} decoder at all"
    if decoder_for(decs, width, height, fps, bitrate):
        return None
    most = largest_common(decs, width >= height)
    return (f"{name} at {width}×{height}, {round(fps) if fps else '?'} fps is above what "
            f"{profile['device']} declare{'' if profile.get('plural') else 's'} for {name}"
            + (f" (up to {most} at 30 fps)" if most else ""))


# What the warning means, for the review.
CONSEQUENCE = ("The file is correct and nothing was lost, but Samsung Gallery and Android's "
               "own player, which keep to that limit, show a black screen; Google Photos and "
               "Samsung's video player play it. H.265 plays in every app, decoded in hardware.")
