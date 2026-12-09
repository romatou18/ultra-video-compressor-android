# vidshrink: what was measured

Evidence behind `vidshrink_core.py`'s defaults. Measured 2026-12-08 on this
laptop (ffmpeg 8.1.1, x265, SVT-AV1 3.1.2, libvpx, Intel QuickSync).

## Test material

Two real clips from this library, plus a synthetic set for edge cases:

| clip | what | stream |
|---|---|---|
| `canon6d` | Canon 6D `MVI_9660.MOV`, 10 s | H.264 1280×720 50p, 27.6 Mb/s, PCM audio, full-range `yuvj420p`, timecode track |
| `mts` | Camcorder `00011.MTS` (AVCHD), 15.7 s slice | H.264 1440×1080 **interlaced** 25i, 10.7 Mb/s, AC-3, PGS subtitles |

The Canon 6D records `.MOV`, not `.AVI`. The `.AVI` clips in the library come
from the older PowerShots (Motion-JPEG + 8-bit PCM). Those are the truly
oversized files: about 25 Mb/s for 640×480, and they shrink more than 10×.

Synthetic: Xvid AVI, H.263 3GP + AMR, interlaced MPEG-2 MPG, WMV2, an already
HEVC MP4, a 321×241 FFV1 MKV, plus decoys (`go.mod`, `types.d.mts`, a
garbage `.avi`, a dot-directory).

## Calibration: four encoders, equal VMAF

Each clip was encoded at four quality values per encoder, video only, and
scored with VMAF (v0.6.1, whole clip, by frame index) against the same
filtered source.

Video size as a percentage of the source file:

| encoder | q | canon6d | VMAF | mts | VMAF | time canon / mts |
|---|---|---|---|---|---|---|
| x265 medium | 20 | 55% | 88.8 | 176% | 92.4 | 38 s / 58 s |
| | 23 | 37% | 86.1 | 117% | 92.0 | |
| | 26 | 24% | 81.6 | 75% | 91.1 | |
| | 29 | 15% | 75.5 | 47% | 89.3 | 26 s / 38 s |
| SVT-AV1 p6 | 24 | 88% | 90.6 | 191% | 92.5 | 16 s / 34 s |
| | 30 | 56% | 89.6 | 119% | 92.2 | |
| | 36 | 34% | 87.3 | 69% | 91.6 | |
| | 42 | 20% | 83.6 | 39% | 90.4 | 19 s / 27 s |
| libvpx-vp9 good/2 | 26 | 94% | 89.3 | 174% | 89.0 | 72 s / 82 s |
| | 32 | 63% | 88.1 | 111% | 88.7 | |
| | 38 | 41% | 85.2 | 67% | 87.6 | |
| | 44 | 25% | 79.8 | 38% | 85.2 | 57 s / 57 s |
| hevc_qsv medium | 20 | 62% | 88.8 | 129% | 92.2 | 7 s / 7 s |
| | 24 | 35% | 85.0 | 68% | 91.2 | |
| | 28 | 19% | 78.4 | 34% | 87.7 | |
| | 32 | 11% | 69.9 | 18% | 80.2 | 5 s / 5 s |

Size at the VMAF that x265 reaches at **q25** (the "Balanced" preset),
interpolated in log-size:

| | canon6d (VMAF 83.1) | mts (VMAF 91.4) |
|---|---|---|
| x265 q25 | 9.4 MB (1.00) | 18.3 MB (1.00) |
| SVT-AV1 | 6.4 MB (**0.68**) at q43 | 13.1 MB (**0.72**) at q37 |
| hevc_qsv | 10.1 MB (1.07) at q25 | 16.7 MB (0.91) at q23 |
| VP9 | 11.5 MB (1.22) at q40 | can't get there: tops out at 89.0 |

So:

- **AV1 is about 30% smaller than HEVC at the same quality**, and SVT-AV1 at
  preset 6 is *faster* than x265 medium. The catch is playback: Android 10+,
  recent TVs and browsers, VLC. HEVC plays on far more hardware, and on
  Windows it needs the HEVC extension.
- **VP9 is last**: bigger than HEVC, the slowest by far, and on the noisy MTS
  it never reaches the HEVC encodes' quality. It is there for WebM workflows,
  not for efficiency. That matches the GIF bake-off.
- **QuickSync HEVC is 5–10× faster and only 0–10% bigger** than x265 medium.
  For a big batch that's a reasonable trade.

### Presets

x265 22/25/28 is the anchor. The others were matched to it at equal VMAF,
averaging the two clips:

| quality | x265 | SVT-AV1 | VP9 | hevc_qsv |
|---|---|---|---|---|
| High | 22 | 31 | 34 | 21 |
| Balanced | 25 | 37 | 40 | 24 |
| Small | 28 | 43 | 46 | 27 |

NVENC and VA-API values, and AV1/VP9 on QuickSync, are educated guesses: no
NVIDIA driver is loaded, and those encoders weren't calibrated.

The SVT-AV1 column was first 34/40/46, matched with preset 6 and SVT's default
tune (PSNR). It was redone for preset 8 + tune VQ, below.

## SVT-AV1: tune and preset (second calibration)

Prompted by the Android app (`androidVideo/gifshrink`), where SVT-AV1 with
tune VQ beat libaom on both size and texture. Three more clips joined the two
above: a Samsung phone clip (2400×1080 H.264 with a −90° rotation, 37 MB), a
GoPro clip (720p60, full range) and a Canon 1080p24 MOV (full range, very
static). Each encode was scored with VMAF and with **detail**: mean
|Laplacian| of full-range luma on every 10th frame, output ÷ source. Detail
is the local-contrast yardstick from the Android work. It catches the
smoothing that VMAF forgives, but ringing and blocking raise it too, so it is
read beside VMAF, never alone. Rotated sources have to be measured with width
and height swapped: ffmpeg autorotates on decode. Missing that gave a
nonsense 13% on the first try.

Same preset, same CRF, tune VQ (`tune=0`) against the default PSNR tune
(`tune=1`):

| clip, CRF | VQ size / VMAF / detail | PSNR size / VMAF / detail |
|---|---|---|
| phone 36 | 20.9 MB / 90.7 / **84.7%** | 20.1 MB / 90.7 / 75.3% |
| phone 42 | 12.9 MB / 84.1 / **78.3%** | 12.4 MB / 84.2 / 68.3% |
| GoPro 36 | 9.4 MB / 93.6 / **77.6%** | 9.0 MB / 93.7 / 66.3% |
| GoPro 42 | 6.2 MB / 88.1 / **71.7%** | 5.9 MB / 88.5 / 61.5% |

VQ costs about 4% in size, VMAF can't tell the two apart, and VQ keeps about
10 points more texture. vidshrink and recompress.py pass
`-svtav1-params tune=0`.

Presets, tune VQ, same CRF:

| clip, CRF | preset 6 | preset 8 | preset 10 |
|---|---|---|---|
| phone 36 | 19.7 MB / 91.0 / 29 s | 20.9 MB / 90.7 / 17-26 s | 21.9 MB / 89.0 / 9 s |
| phone 42 | 12.0 MB / 84.5 / 30 s | 12.9 MB / 84.1 / 19 s | 13.4 MB / 81.3 / 8 s |
| GoPro 36 | 9.1 MB / 94.4 / 36 s | 9.4 MB / 93.6 / 13 s | 9.0 MB / 90.4 / 6 s |
| GoPro 42 | 5.7 MB / 88.8 / 25 s | 6.2 MB / 88.1 / 15 s | 5.8 MB / 84.0 / 6 s |

At equal VMAF, preset 6 is 4-6% smaller than 8 and 1.6-2.7x slower. Preset 10
is about 2x faster than 8 but 13-22% bigger at equal VMAF, which is roughly
hevc_qsv's size. So the speeds are now Fast = 10, Balanced = 8 and
Thorough = 6. They used to be 8/6/4. The Android app defaults to preset 6,
but its clips are small and short. On 1080p and larger files here, 6 costs
up to 2.7x the time for 4-6%.

Against x265 `medium` q25 (the Balanced anchor), SVT-AV1 preset 8 at equal VMAF:

| clip | x265 q25 | SVT-AV1 p8 | CRF |
|---|---|---|---|
| phone | 20.1 MB, 48 s | 19.8 MB (−2%), ~20 s | 37 |
| GoPro | 8.3 MB, 45 s | 7.1 MB (−14%), ~14 s | 40 |
| Canon 1080p | 1.11 MB, 15 s | 0.85 MB (−24%), 5 s | 36 |
| Canon 6D | 7.7 MB, 31 s | 6.2 MB (−20%), 8 s | 41 |
| camcorder | 17.5 MB, 33 s | 15.3 MB (−13%), 10 s | 36 |

The median CRF is 37, hence Balanced = 37. x265 22 and 28 sit about 5-6 CRF
either side on the Canon 6D and camcorder ladders, so High = 31 and Small = 43.
The phone clip is the one where AV1 barely wins on size. It still wins 2.5x
on time.

## The same q is not the same saving

At x265 q25 the Canon clip loses **~70%** of its size, while the AVCHD clip
*grows* at q23 and only drops 25% at q26. AVCHD is already a well-tuned H.264
at a modest bitrate, and it is noisy. Camera MOV/AVI files are all-intra or
near-intra at huge bitrates.

So a fixed CRF can't promise a saving, and size can't be chased without
wrecking quality. vidshrink does neither blindly:

- **`min_saving` (default 20%) with up to 2 retries.** If the output isn't at
  least 20% smaller, the file is re-encoded with q + 3 (HEVC) or + 6
  (AV1/VP9), never past the encoder's maximum. The steps are about one
  "preset" apart in the table above. The retries are listed in the review
  notes.
- **A retry stands only at VMAF ≥ 90 (`retry_vmaf_floor`, since 2026-12-09).**
  Each stronger encode is measured as soon as it is done. At or above the floor
  it is kept (and its VMAF reused, not measured twice); below it, or if VMAF
  cannot be measured, the encode before it is put back, and the note says
  what the stronger one would have saved and scored. A blurry file that saves
  25% is worse than a sharp one that saves 15%. 90 is recompress.py's floor.
  With VMAF off there are no retries at all: nothing could check them. The
  previous encode waits as `*.part.keep.*` beside the new one, so a crash or
  Stop mid-retry leaves nothing behind (`recover()` clears `.part.` files).
  Why: the phone app's AV1 encoder showed what an unchecked squeeze does (a
  bitrate cap left one clip at VMAF 63.6), and a retry is the same squeeze,
  chosen on size alone.
- **The floor is absolute, so noisy footage loses its retries.** VMAF
  ceilings on this library's camcorder clips are 89–92 even at q20 (next
  section). A clip that scores under 90 at every setting has every retry
  turned down, even when the stronger encode looks the same to the eye. The
  AVCHD clip below passed at 90.1, so only just. For such a folder, lower the
  floor: the Format page's **kept only at VMAF ≥** box beside "Retry if saving
  under" (50–100), or `new --retry-vmaf 85`. Like Resolution, the box goes back
  to 90 for every new batch, so a lowered quality guard never carries over
  unseen.
- **Nothing is replaced automatically.** A file that still came out big
  shows up in Review with its saving in red, and "Keep smaller" keeps the
  original.

Retry tests, 2026-12-09, on synthetic 1280×720 8 s clips (testsrc2), HEVC,
min_saving set high to force a retry. "Measured" counts VMAF runs per file:

| case | attempts (size, VMAF) | kept | measured |
|---|---|---|---|
| smooth clip, floor 50 | q25 2.8 MB, q28 2.0 MB (94.5) | q28 | 1 (reused) |
| same, floor 99.9 | q25 2.8 MB, q28 2.0 MB (94.5) | q25, VMAF 96.28 | 2 |
| noisy clip, real floor 90 | q25 7.9 MB, q28 1.9 MB (92.15) | q28 | 1 |
| VMAF off | q25 2.8 MB | q25, not retried, noted | 0 |
| stronger encode fails | q25 2.8 MB, q28 failed | q25, noted | 1 |
| Stop during the retry | q25 2.8 MB | back to pending, no files left | 0 |
| QSV / NVENC, floor 50 | q24→q27 (97.55) / q27→q30 (95.08) | the retry | 1 |

## VMAF on this footage

Ceilings are low: about 89–92 even at q20. Both clips are noisy, and VMAF
scores noise that an encoder smooths away as damage. The same effect is
documented in VMAF_NOTES.md for low-light phone footage. So in the Review
table VMAF is a **relative** signal (which files suffered more than the
others), not a pass/fail. The colour coding is green ≥ 90, amber ≥ 80, red
below. VMAF is measured on a 15 s window in the middle of each file, and the
side-by-side frames are there for judging by eye. The zoom (100–400%,
centre) is the useful part.

## ffmpeg 8 behaviours that would have bitten

- **`format=yuv420p` doesn't convert full range to limited.** Canon and
  PowerShot clips are `yuvj420p` (full range). Without an explicit
  `scale=in_range=full:out_range=limited`, the output is flagged limited but
  carries full-range values: crushed blacks, clipped whites, washed-out
  colour on every player. The filter is added whenever the source is full
  range. The VMAF reference gets the same conversion, otherwise the score
  compares different levels.
- **Interlaced sources** (AVCHD, DV, MPEG-2) go through
  `bwdif=mode=send_frame`: one frame per frame, so 25i stays 25p and the
  frame count is unchanged, which keeps VMAF's frame-index alignment honest.
  The review deinterlaces the original's preview the same way players do.
- **Odd dimensions** (321×241) are cropped by one pixel, not scaled. The VMAF
  reference keeps the same crop. An earlier version scaled the reference
  instead and scored a good encode as 61.8; it now scores 96.
- **Subtitle/data streams are dropped.** The AVCHD PGS track can't be muxed
  into MP4 and made the whole encode fail.

## Audio

- Already AAC (or Opus for WebM) at a sane rate: copied.
- PCM (Canon, PowerShot) and AC-3/MP2/WMA: AAC at up to 160 kb/s stereo
  (96 kb/s mono, 48 kb/s per channel for surround), or Opus for WebM.
- Small lossy tracks are never inflated: a lossy source gets at most 1.25× its
  own bitrate (floor 32 kb/s mono / 48 stereo). AMR-NB at 12 kb/s from an old
  phone becomes ≤ 32 kb/s AAC, not 160.

## Metadata carried over

- `creation_time` from the source, else exiftool's `DateTimeOriginal` (AVCHD
  and Canon AVI keep one), else the file mtime. The Camcorder clip got
  2016-04-08T22:03:22Z this way.
- Canon MOV → MP4: the timecode track is rebuilt (`-timecode`), and the
  vendor atoms (`CNCV`, `CNDM`, `CNTH`, …) are grafted with `mp4meta` like
  `recompress.py` does, so exiftool still sees the camera model and settings.
- The file mtime is copied, so date-sorted folders stay in order.

## CPU threads and GPU pipelines

Measured on the i7-11850H (8 cores / 16 threads, turbo off, so 2.5 GHz) with
its UHD graphics.

**SVT-AV1 threads.** The automatic level of parallelism (`lp` 5) was the fastest
setting every time. `lp=6` was 5-9% slower and `-threads 16` slower still. How
much of the CPU one encode can use depends on the frame size:

| source | CPU busy, one encode | per file, 2 at once | 3 at once |
|---|---|---|---|
| 1080x2400 phone | ~1070% | 0.88x the time (1.14x throughput) | |
| 1280x720 50p Canon 6D | ~680% | 0.70x (1.43x) | |
| 640x480 noisy MJPEG | ~570% | 0.66x (1.5x) | 0.58x (1.7x) |

**Two files at once.** So vidshrink now encodes up to two files at the same
time: the `parallel` setting, set with "Files at once" on the Format page or
`--parallel 1|2` on `new` / `run`. Automatic means 2 for the CPU encoders, QSV
and VA-API, and 1 for NVENC, which is untested. Pause, Stop and closing the app
act on every running ffmpeg, the VMAF passes included. After a stop, both files
in progress go back to pending and their partial outputs are deleted.

Measured as N identical encodes started together:

| | 1 at once | 2 at once, per file |
|---|---|---|
| CPU (SVT-AV1 / x265) | | 1.22-1.59x throughput, larger for smaller frames |
| QSV, phone clip | 15.1 s | 13.1 s (1.15x) |
| QSV, Canon 6D 720p | 5.8 s | 5.1 s (1.13x) |
| QSV, 640x480 MJPEG (CPU decode) | 3.9 s | 3.3 s (1.18x) |
| VA-API, phone clip | 12.9 s | 11.1 s (1.16x) |
| VA-API, Canon 6D 720p | 5.5 s | 4.9 s (1.12x) |
| VA-API, 640x480 MJPEG (CPU decode) | 4.6 s | 3.0 s (1.5x) |

The GPU's encoder is the limit, so a second GPU stream adds little on its own.
A whole batch still gains, because the decode check and VMAF of one file run
while the next one encodes. A 10-file test library, end to end:

| encoder | 1 at once | 2 at once |
|---|---|---|
| SVT-AV1 | 72.5 s | 47.0 s (1.54x) |
| hevc_qsv | 65.6 s | 43.7 s (1.50x) |
| hevc_vaapi | 63.8 s | 46.2 s (1.38x) |

Outputs and VMAF scores were identical with 1 or 2 at once.

**Hardware decode for SVT-AV1** (`-hwaccel vaapi`, frames copied back to RAM):
5-7% faster on Canon 6D H.264, 4% on the phone clip, nothing on the AVCHD clip
behind `bwdif`. So it is used for H.264, HEVC, MPEG-2, VP8, VP9 and AV1 sources
that are not being deinterlaced. ffmpeg decodes in software anyway when the GPU
lacks the codec.

**QSV / VA-API: frames stay in video memory.** For a source the GPU decodes
that needs no CPU-only filter, decode, rotation (`vpp_qsv` / `transpose_vaapi`),
downscale, full->limited range (`out_range=limited`) and encode all run on the
GPU. On the phone clip hevc_qsv went from 212% CPU to 16% at the same speed.
The GPU's range conversion matched `scale=in_range=full:out_range=limited` on
the GoPro clip: identical levels (YLOW 65.3-65.4, YHIGH 184.3) and the same
PSNR against the CPU reference.

Files that keep the CPU path:
- interlaced sources (the encode and the VMAF reference both use `bwdif`; the
  GPU deinterlacers differ from it);
- odd sizes (the CPU path crops one row or column);
- mirrored or odd-angle rotation;
- codecs the GPU does not decode (MPEG-4 Part 2, H.263, WMV...);
- MJPEG. The GPU decodes it, but camera MJPEG's full-range levels come out
  wrong on the GPU path: 1% luma 29 instead of 42, and 27 dB PSNR against the
  CPU reference. VP8, by contrast, was added to the GPU path after checking it:
  51 dB on both QSV and VA-API;
- batches analysed before this change (no orientation recorded).

A GPU encode that fails (H.264 4:2:2, for one) is retried on the CPU path, and
the file gets the note "the GPU could not decode this file; decoded on the
CPU". With frames on the GPU, ffmpeg skips autorotate without a word, which is
why the rotation is applied explicitly.

## End-to-end results on the test set (HEVC, Balanced)

Sizes as the tool shows them (MB = 2^20 bytes):

| file | before | after | VMAF |
|---|---|---|---|
| Canon 6D MOV (720p50, PCM) | 32.7 MB | 8.0 MB | 81.8 |
| AVCHD MTS (1080i, AC-3) | 20.1 MB | 11.3 MB (q25 → retried at q28) | 90.1 |
| PowerShot MJPEG AVI | 17.9 MB | 1.5 MB | 93.3 |
| Xvid AVI | 7.9 MB | 689 KB | 95.7 |
| MPEG-2 MPG (interlaced) | 5.9 MB | 999 KB | 88.6 |
| WMV2 | 923 KB | 222 KB | 99.3 |
| FFV1 321×241 | 604 KB | 23 KB (320×240) | 96.2 |

The MTS shows why the retry exists. At q25 it came out 17.8 MB, only 11%
smaller. One automatic retry at q28 took it to 11.3 MB (−44%) at VMAF 90.1,
still at the clip's VMAF ceiling (and above the retry floor of 90, so it would
still stand today). 3 min 12 s for 15.7 s of 1080i with x265
medium, both passes included.

## Phones: adb, not MTP

Tested 2026-12-08 on a Galaxy A34 (Android 16, USB 2), with synthetic clips in
`Download/` only.

**MTP mounts.**

- **KDE's kio-fuse** won't mount it at all:
  `SchemeNotSupported: KIOFuse does not support mounting of URLs with a scheme of mtp`.
  This is deliberate on KDE's part.
- **jmtpfs** first needs KDE's MTP daemon (`kmtpd`, inside `kiod6`) to let go
  of the USB interface (`libusb_claim_interface() reports device is busy`).
  Once mounted, vidshrink runs on it: the folder check passes, and encoding
  with staging on the phone works, though 30–45% slower per file even on 3 MB
  clips, since every open goes over MTP. Then it breaks down:
  - **Dates.** Every file written through the mount is dated "now". `utime()`
    returns success and changes nothing, because MTP can't set a modification
    date. Staged outputs and replaced videos lose their date.
  - **No recycle bin.** The default apply fails ("the recycle bin is not
    available on this drive"), as designed.
  - **Stale directory cache.** In apply, vidshrink moved `.vidshrink/<id>/X.mp4`
    to `X.mp4`. The move happened on the phone, but jmtpfs still listed `X.mp4`
    in neither folder. When the recycle bin then failed, vidshrink's undo got
    `ENOENT`, and the phone ended up holding both `X.MOV` and `X.mp4`.

  A mount that lies about renames and dates isn't something to let vidshrink
  replace originals on.

**adb** reads and writes the phone's files directly:

- **Speed.** `adb pull -a` runs at about 33 MB/s on USB 2, so the 9.3 GB Camera
  folder takes about 5 minutes. It keeps the date.
- **Dates on upload.** `touch -d @epoch` sets them. Never use `touch -t`,
  because toybox applies the current UTC offset, which puts dates from the
  other DST half an hour out.
- **Indexing.** `content call --uri content://media --method scan_file --arg <path>`
  makes MediaProvider re-read a replaced file (new `_size`; `date_modified`
  and `duration` correct) and drop the row of a deleted one, including
  directory rows. Without the scan, a file pushed by adb only gets a
  placeholder row with no size or date.
- **`/sdcard` is a symlink.** `find /sdcard -mindepth 1 -maxdepth 1` lists
  nothing; `find -H` is needed.
- **Hidden files.** Android keeps `.trashed-*` and `.pending-*` files in
  DCIM/Camera (2 of 311 here). Both phonesync and vidshrink skip dot-names.

So the wizard's phone mode copies with adb, runs vidshrink on the local copy
unchanged, and pushes back only what changed. The local copy carries a
manifest (`.phonesync.json`: phone serial, folder, and each file's size and
date as pulled). The manifest is what makes the push safe:

- **Tracking changes.** Comparing the copy against the manifest tells
  replaced, renamed (`X.MOV` → `X.mp4`), added ("keep both") and deleted files
  apart, without consulting the batch.
- **Leaving phone-side edits alone.** A phone file whose size or date moved
  since the pull is not touched.
- **Resuming.** A push that stopped part-way (cable, full phone) simply
  resumes on the next run.

The interrupted push was tested by simulating a disconnect during Apply: the
local apply stands, the Review page reports "3 results have not reached the
phone yet", and **Send to phone** completed it.

**Local copies after a crash.** A mirror can outlive its use: the app closed
between Analyse and creating the batch, or crashed between the local apply and
the push, or between the push and deleting the local copies. Three pieces
cover that:

- **A registry.** `~/.local/share/vidshrink/phone_copies.json` records each
  mirror when `pull` starts filling it, before any file lands. `list_copies`
  merges it with a search of the copy folders, recording mirrors it finds and
  dropping records of mirrors deleted by hand. The search is needed for copies
  made before the registry existed; the registry is needed for copies under a
  copy folder the settings no longer point to.
- **A "landed" check in push.** A crash after an upload's `mv` but before the
  manifest update used to leave a phone file that looks "changed since the
  copy", which push refuses to touch. That file left the result queued forever
  with an error. Push now first checks whether the destination already has
  exactly this size and the date it would get. If so, the upload counts as
  done; for a rename, the original is deleted only if it still matches the
  manifest. Stale `.*.phonesync.tmp` files are deleted at the start of each push.
- **Idempotent cleanup.** `drop_synced` deletes only local files whose size
  equals the manifest's, which means identical to the phone's file. Reopening a
  phone batch simply runs it again for the batch's applied files.

Tested on the A34 with synthetic clips, one scenario per crash point:
- Crash before any batch existed: after a restart the copy is listed as left
  over, and deleting it works.
- Crash after the local apply: the panel shows "3 results never reached the
  phone", and Send to phone from the panel completes it.
- Crash after the push: reopening the batch deleted the five synced copies.
- Crash mid-push, with two uploads landed and MOVTEST.MOV not yet deleted:
  the next push finished 3/3 with no errors.

**Codec for a phone that keeps its videos.** The A34 lists
`c2.mtk.hevc.decoder` (hardware) but only `c2.android.av1*` (software) for
AV1. H.265 is the battery-friendly choice there; AV1 plays, decoded on the CPU.

## Phone playback: declared decoder limits (playback.py)

**The symptom.** 2400×1080 AV1 files (Galaxy S22+ camera size) showed a black
screen on the A34 in Samsung Gallery and in Android's own player (VideoView).
The same files play in Google Photos and in Samsung's video player, and they
decode cleanly on the PC. The files are fine; the black screen depends on the
app, but the Gallery is the app that matters.

**The cause.** What the decoders declare, read with
`adb shell dumpsys media.player` (the figures apps get from MediaCodecList):

| decoder | hw | size | blocks (16×16) | blocks/s | in practice |
|---|---|---|---|---|---|
| c2.android.av1-dav1d.decoder | no | 2048×2048 | 8192 | 245,760 | 2048×1024 @ 30 |
| c2.android.av1.decoder (libgav1) | no | 1280×1280 | 3600 | 108,000 | 1280×720 @ 30 |
| c2.mtk.hevc.decoder | yes | 4096×4096 | 34,816 | — | up to 4096×2176 |
| c2.mtk.avc.decoder | yes | 4096×4096 | 34,816 | — | |

2400×1080 is 150×68 = 10,200 blocks, above 8192 at any frame rate. 1920×1080
is 8160 blocks, which is 244,800 blocks/s at 30 fps: just in. At 60 fps it is
twice the limit.

dav1d's measured speed on this phone, from the same listing, is 119–263 fps at
720p, roughly 40–90 fps at 2400×1080. So players that ignore the declared
limit do keep up at 30 fps.

Two traps in the listing:
- **A misspelled key.** MediaTek's XML spells it `block-per-second-range`.
  Android reads only `blocks-per-second-range`, so for the hardware decoders
  it falls back to limits derived from the codec level. playback.py does the
  same and ignores the misspelled key. Reading it would put warnings on 4K
  H.265 that no app gives.
- **A second set of limits.** The vendor `/vendor/etc/media_codecs_c2.xml`
  re-declares `c2.android.av1.decoder` with lower limits. The swcodec APEX file
  alone would give the wrong answer, so ask Android (dumpsys), not the XML files.

**The check** is VideoCapabilities.areSizeAndRateSupported:
- width and height within the size range;
- block count, and block count × frame rate, within their limits;
- the bitrate within its range.

The frame rate is rounded down, as ExoPlayer does, so a phone's
variable-rate 30.03 fps clip counts as 30. A video passes if any one
decoder accepts it.

**Policy: hold the file and ask, file by file.** The first version only warned.
But the Gallery is the everyday app, and it shows these files black. So now
such a file is not encoded in that format (status `needs_choice`) until the
user picks one of:
- **keep the original:** status `skipped`, nothing encoded;
- **downscale to fit:** per-file `max_side`, 2048 first, then lower until the
  declared blocks per second fit the frame rate;
- **H.265:** a per-file override of the format and the encoder, on the GPU
  if possible.

`hold_unplayable()` runs when a batch is created, when it is resumed, and at
the start of every Runner run. `_encode()` also checks again before
encoding, so no route encodes a held file. A held file whose problem went away
(the format was changed to H.265) goes back to the queue. Answers survive a
settings change as long as the format stays the same.

A batch's profile:
- **Phone batch:** that phone's own decoder list, read over adb when the batch
  is created and stored in the job, so later checks need no phone.
- **Other batches:** AOSP's dav1d limits (`playback.GENERIC`), the same on
  every phone without AV1 hardware. Only AV1 is checked, since H.264 and H.265
  hardware limits vary too much to guess.

Synthetic tests, encoded AV1 with SVT-AV1:

| clip | held? | downscale offered | result of the choice |
|---|---|---|---|
| 2400×1080 at 30 fps | yes | 2048×922 | H.265 chosen: 2400×1080 HEVC |
| 2400×1080 at 30 fps, rotated to portrait | yes | 922×2048 | downscale chosen: 922×2048 AV1 |
| 1920×1080 at 60 fps | yes | 1280×720 | keep the original: skipped |
| 1920×1080 at 30 fps | no | | AV1 1920×1080 |
| 1280×720 at 60 fps | no | | AV1 1280×720 |

The same five as H.265, or at 720p: none held.

## Resolution limit: the short side (portrait bug, fixed 2026-12-09)

`max_height` used to be applied as `scale=-2:<max_h>` after autorotate, on
the condition "coded height > max_h". On portrait phone video that shrank the
picture to a sliver.

Measured on synthetic clips, on every encoder path (CPU, QSV GPU, VA-API GPU,
NVENC, SVT-AV1):

| source | setting | before | after |
|---|---|---|---|
| 2400×1080 stored with a 90° tag (phone camera) | 720p | 324×720 | 720×1600 |
| 1080×2400 stored upright (screen recording) | 720p | 324×720 | 720×1600 |
| 1080×2400 stored upright | 1080p | 486×1080 | unchanged |
| 3840×2160 | 720p / 1080p | 1280×720 / 1920×1080 | same |

The fix:
- **The cap is on the short side,** the usual meaning of "720p". The short
  side is min(width, height), which no rotation tag changes, so whether to
  scale is decided correctly whatever the tag says.
- **The CPU filter computes the size from the frame after autorotate:**
  `scale=w='trunc(iw*F/2+0.5)*2'…`, with F = max_h/min(iw,ih), or the
  long-side cap max_side/max(iw,ih), whichever is smaller.
- **The GPU paths get the same size** from `scaled_size()`. A rotated source
  that needs scaling still takes the CPU path.

**Never without asking.** Every planned downscale is listed with its old and
new size and needs an explicit yes:
- GUI: at Create, Save (changed format) and Resume, with No as the default.
- CLI: `new` and `run` ask, or take `--yes`, and refuse without a terminal.

`downscale_ok` records the agreement in the job; a settings change clears it.
Results that came out smaller carry a "DOWNSCALED from … to …" note. Review
marks them ↓, and Apply names every original that would be replaced by a
smaller version.

## NVENC (RTX A3000 Laptop, driver 620.73.04)

Measured 2026-12-08, the day the driver went in.

**Speed and CPU** on a 10 s 1080p H.264 clip → `hevc_nvenc` p5:

| path | wall | CPU (user+sys) |
|---|---|---|
| CPU decode → NVENC | 1.98 s | 5.5 s |
| NVDEC, frames back to system memory → NVENC | 1.84 s | 2.4 s |
| NVDEC → NVENC in video memory | 1.72 s | 0.9 s |
| hevc_qsv in video memory, for reference | 5.54 s | 1.1 s |

On 4K 10-bit HEVC: 3.5 s wall with 1.5 s of CPU, against 8.7 s for QSV.

**This ffmpeg build has no CUDA filters** (only `hwupload_cuda`), so the all-GPU
path takes only files that need no filter: upright, limited range (vidshrink
converts full range to limited; recompress keeps full range, and NVENC carries
the pc flag through with the same levels as QSV), and no downscale. With CUDA
frames, autorotate is skipped silently and the rotation tag is dropped. A
90°-rotated clip came out 1920×1080 with no rotation, with or without
`-noautorotate`. Rotated files therefore decode on NVDEC and come back to
system memory.

**Quality scale.** NVENC was matched to `hevc_qsv` at equal VMAF on the three
calibration clips (the same cuts as the second calibration; the QSV q28
re-runs reproduced the earlier sizes and VMAF exactly on phone and Canon):

| clip | NVENC cq for QSV q24 VMAF | NVENC size vs QSV at equal VMAF |
|---|---|---|
| phone | ≈ 27 | +4–5% |
| GoPro (q28 point) | ≈ 31.6 | +12% |
| Canon 1080p, near-static | ≈ 31.9 | +34% |

The offset is steady at +3.5 to 4. The size penalty grows as motion falls,
because NVENC spends bits on calm scenes that QSV doesn't. Preset p7 against
p5 at cq26: same size, +0.1 VMAF, 1.5× the time. vidshrink's NVENC presets are
QSV's plus 3.5 (24/27/30). recompress defaults to QSV, with NVENC on request
at cq 31 (27–35).

**Two files at once:** 4 files took 96 s one at a time and 65 s two at once
(1.48×), so Automatic is now 2 for NVENC as for the others. A single NVENC
engine is shared, but one file's VMAF overlaps the next file's encode.

**AV1:** Ampere has no AV1 encoder (`av1_nvenc`: "No capable devices found").
NVDEC does decode AV1.
