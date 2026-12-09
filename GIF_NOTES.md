# GIF → video: what was measured

Evidence behind `gif2video.py`'s defaults. Measured 2026-12-07 on this laptop
(ffmpeg 8.1.1, SVT-AV1 3.1.2).

## Test material

The SD mirror holds almost no GIFs any more: `convert_gif_webm.sh` already
turned them into 467 WebMs. Those WebMs *were* this library's GIFs, so 8 of
them, spread across the size range, were turned back into GIFs
(`palettegen` + `paletteuse`, default error-diffusion dither) to get
realistic sizes, resolutions and frame rates: 1.4–181 MB, 404×720 to 716×1080,
10–30 fps, odd dimensions included.

The one `.gif` still in the mirror is an animated **WebP** with a `.gif` name,
which this ffmpeg cannot decode. That's why the tool checks magic bytes, not
extensions.

## Codec bake-off: size at equal VMAF

Each GIF was encoded at 5 CRFs per codec at 20 fps, with no bitrate cap, and
scored with VMAF by frame index against the same 20 fps frames before
encoding. Size at a given VMAF is interpolated in log-size.

Geometric-mean output size relative to H.264, over the 7 typical GIFs:

| codec | container | at VMAF 90 | at VMAF 93 | encode time (all ladders) |
|---|---|---|---|---|
| H.264 (libx264 slow) | mp4 | 1.00 | 1.00 | 55 s |
| HEVC (libx265 slow) | mp4 | 0.73 | 0.74 | 181 s |
| AV1 (libsvtav1 p6) | mp4 | **0.60** | **0.65** | 105 s |
| VP9 (libvpx good/2) | webm | 1.19 | 1.07 (often can't reach 93) | 211 s |

**WebM/VP9 came last**, behind even H.264. The old `convert_gif_webm.sh` choice
was the least efficient of the four.

### Why HEVC is still the default

Leaving GIF is where nearly all the saving is. Over those 7 GIFs (78.5 MB) at
VMAF 93:

| | output | saved |
|---|---|---|
| HEVC | 2.26 MB | 97.1% |
| AV1 | 1.97 MB | 97.5% |

That's 0.3 MB of difference on 78.5 MB. Against it:

- **HEVC is proven to play on this phone**: it's what `recompress.py --push`
  puts there, and it is decoded in hardware. AV1 is decoded in software on the
  A34 (it has no AV1 hardware). Android's software AV1 decoder declares up to
  2048×1024 at 30 fps, and above that Samsung Gallery shows a black screen
  (see VIDSHRINK_NOTES.md, "Phone playback"). GIFs fit well inside it: the
  largest test GIF, 716×1080 at 20 fps, uses 37% of the decoder's per-frame
  limit and 25% of its per-second one.
- **On the big noisy GIF, HEVC wins outright.** See below.

`--codec av1` is there for the extra few percent. Convert a few with
`--backup-dir`, open them in the Gallery, then run the rest.

### CRF defaults

The median CRF that lands on VMAF 93 across the test set: **hevc 25, av1 32,
h264 23, vp9 31**. VMAF 93 rather than 90 because output is already 2–3% of
the GIF, so extra quality margin costs almost nothing in absolute bytes.

## Quality target, no bitrate cap

Both tools at their defaults, on the same 8 GIFs. Each output is scored
against its own tool's pre-encode frames:

| GIF | size | gif2video (HEVC/AV1 CRF, then capped at 1500k) | | Gemini gif2vid (auto → hevc_qsv, VBR 1500k) | |
|---|---|---|---|---|---|
| t1 | 1.4 MB | 93 KB | 94.1 | 364 KB | 96.5 |
| t2 | 5.7 MB | 85 KB | 93.3 | 410 KB | 97.7 |
| t5 | 22.9 MB | 373 KB | 94.1 | 1860 KB | 98.4 |
| t7 | 20.4 MB | 430 KB | 91.1 | 1357 KB | 95.1 |
| all 8 | 263 MB | **4.2 MB** | | **8.5 MB** | |

(gif2video run with the AV1 default it had at the time. HEVC lands about 14%
above those sizes.)

A bitrate *target* spends `duration × 1500 kbps` whatever the content: 2.5–5×
bigger files for a few VMAF points nobody asked for. On a 69 KB transparent
sticker it produced 276 KB, **four times the GIF**, and only the size check
stopped it replacing. CRF lets easy clips come out tiny.

**No cap by default (since 2026-12-09).** gif2video used to cap CRF at
`--max-bitrate 1500k`. A cap never touches the easy clips above; it only bites
on the big, busy GIFs, and there it costs sharpness (next section). The phone
app's AV1 encoder hit the same thing: a 2500 kbps cap on SVT-AV1 left one clip
at VMAF 63.6. So the default is now CRF alone, and `--max-bitrate` is opt-in.
On a synthetic noisy 480×640 GIF (12.5 MB), the 1500k cap cost 2–4 points:

| codec | no cap | VMAF | cap 1500k | VMAF |
|---|---|---|---|---|
| HEVC x265 crf 25 | 1.6 MB | 96.0 | 809 KB | 94.0 |
| AV1 p6 crf 32 | 931 KB | 95.8 | 511 KB | 93.9 |
| H.264 crf 23 | 2.9 MB | 95.7 | 809 KB | 91.3 |
| VP9 crf 31 | 1.9 MB | 96.0 | 941 KB | 94.3 |

All still 85–93% smaller than the GIF. VP9 with no cap runs `-b:v 0` (pure
constant quality) instead of constrained quality.

## Big noisy HD GIFs: where a cap bites

t8 (716×1080, 10 s, 181 MB) carries a different full-frame dither pattern on
every frame, which is effectively noise. H.264 needed 11.7 MB (9 Mbps) just to
reach VMAF 90, against 181 MB for the GIF. With the old 1500k cap every codec
was held down, so this was the quality at ~1500 kbps:

| encode | kbps | VMAF |
|---|---|---|
| AV1 p6, default cap behaviour | 1789 (cap overshot 19%) | 73.8 |
| AV1 p6, `mbr-overshoot-pct=10` | 1348 | 71.2 |
| AV1 p4, `mbr-overshoot-pct=10` | 1173 | 73.1 |
| **HEVC x265 slow, VBV 1500k** | 1577 | **78.1** |
| HEVC QSV, VBR 1500k | 1550 | 78.8 |

HEVC is 5–7 VMAF ahead at the same rate. That is the case that made the cap
opt-in: uncapped, CRF spends what such a GIF needs (several Mbps) and the
video is still a small fraction of the GIF. When `--max-bitrate` is given, the
tool uses `mbr-overshoot-pct=10` for AV1 so the cap is honoured.

Caveat, the same one as VMAF_NOTES' low-light footage: VMAF scores
reproducing the dither as fidelity. An encode that smooths it away scores low
but may well look *cleaner* than the GIF. VMAF 74–79 here doesn't mean it
looks bad.

## Conversion details that matter

- **`fps=20` keeps the final hold.** A GIF of 0.1 s + 0.1 s + 2.0 s frames
  came out at exactly 4.2 s (84 frames). GIFs often pause on the last frame.
- **Odd dimensions are cropped by 1 px, not padded or scaled.** Padding adds a
  black line; scaling softens every pixel to fix one row.
- **BT.709 and tagged.** swscale's default RGB→YUV is BT.601, untagged, and
  players assume BT.709 at HD sizes, so colours shift. In ffmpeg 8 the frame's
  own properties override `-color_primaries`/`-color_trc` on the command line,
  so those flags are silently dropped; the tags are set with `setparams` in the
  filter chain instead (verified with ffprobe on all four codecs).
- **Transparency is detected, not assumed.** ffmpeg decodes GIF to `bgra`
  with the frames already composited, so `alphaextract,signalstats` (one
  decode pass, which also counts frames) shows true see-through pixels, not
  frame-diff optimisation. Video has no alpha, so such GIFs are skipped unless
  `--transparency black|white`.
- **SVT-AV1's `-maxrate` does work** in this build as capped CRF
  (1403 → 321 kbps with a 300k cap). Without `mbr-overshoot-pct` it overshoots.
