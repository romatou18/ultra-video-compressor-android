# videocompressor

Recompress phone videos to HEVC with hardware acceleration, **without silently
losing container metadata**. Replaces `recompress_mp4.sh`.

## Why the metadata layer exists

The encoder is irrelevant to metadata — NVENC and x265 produce identical tags.
What loses metadata is ffmpeg's **mov/mp4 muxer**, which only re-emits container
tags it has an internal mapping for. Measured on this library:

| What | Naive `ffmpeg -i in.mp4 -c:v hevc_nvenc out.mp4` | This tool |
|---|---|---|
| `creation_time` (global + per-stream) | **lost** | preserved |
| `com.android.*`, `com.samsung.*` | **lost** | preserved |
| GPS | kept, but rounded (`3.84"` → `3.80"`) | byte-exact |
| Vendor `udta` atoms (`smta`, `cami`, `auth`, `LENS`, `CNTH`, …) | **lost, invisibly** | grafted back |
| Canon `CNDB` in a trailing `skip` box, XMP `uuid` | **lost** | appended back |
| Timecode track (`tmcd`) | **lost** — `-c:d copy` cannot write it | rebuilt via `-timecode` |
| Per-track `tkhd`/`mdhd` dates | overwritten from `mvhd` | restored exactly |
| GoPro/Canon telemetry data stream | dropped | copied |
| File mtime | lost | restored |
| Rotation | baked in by autorotate (correct) | verified equivalent |

The vendor atoms are the dangerous ones: they never appear in `ffprobe` output,
so the loss is invisible unless you read the MP4 boxes directly.

## Pipeline

Per file:

```
extract  -> sidecar JSON (exiftool + ffprobe + raw udta atoms + trailers, hex)
encode   -> ffmpeg, nvenc / qsv / vaapi / libx265
reapply  -> graft udta atoms + trailer boxes
            restore mvhd/tkhd/mdhd times + file mtime
verify   -> exiftool tag diff + structural invariants
commit   -> only if verification passes
```

Nothing is overwritten until verification passes. `--in-place` still writes the
sidecar and still verifies against the original *before* replacing it.

## Verification policy

Every tag is **critical unless explicitly allowlisted** as an expected change
(`EXPECTED_CHANGE` in `metaverify.py`). A tag nobody anticipated shows up as a
failure rather than slipping through. On top of the tag diff, structural
invariants are checked:

- display geometry **after** applying the rotation matrix (catches a lost
  `-90°` that a naive width/height check would miss)
- duration within 1% or 0.75 s
- stream layout, audio channels and sample rate
- timecode value (the `tmcd` sample description's fonts/colours are cosmetic
  and allowlisted; the timecode itself is not)

A file that fails verification is discarded and the original left alone, unless
you pass `--allow-metadata-loss`.

## How the atom graft is safe

Chunk offsets (`stco`/`co64`) are **absolute file offsets**, so growing `moov`
invalidates them whenever `mdat` sits after `moov` — the case in 127 of 300
sampled library files. `mp4meta.graft()` therefore patches every chunk offset
at or past the insertion point by the number of bytes added. Timestamp
restoration touches only fixed-width fields, so it never moves a byte.

Output is written to a temp file and atomically renamed; the source is only
ever read.

`test_graft.py` covers this: it builds both a normal and a `+faststart` file,
grafts into each, and asserts the **decoded frame hashes are unchanged**. A
wrong offset corrupts playback silently rather than erroring, so comparing
frames is the only test that actually proves it. The faststart case exercises
the rewrite path with 242 offsets patched.

Samsung's `sefd` trailer is deliberately *not* grafted — its internal structure
is offset-based and a blind copy could yield a file that parses but lies. Files
carrying one fail verification and are left alone, which is the honest outcome.

## Usage

```bash
# See what would happen
./recompress.py --dry-run

# Non-destructive: originals untouched, results mirrored into a new tree
./recompress.py --out-dir ~/Documents/Perso/phone/compressed

# Original behaviour: replace originals and push back to the phone
./recompress.py --in-place --push

# Force a specific encoder
./recompress.py --out-dir /tmp/out --encoder cpu --cq 26

# AV1 with SVT-AV1 instead of HEVC: smaller files, cq on SVT's scale (see below)
./recompress.py --out-dir /tmp/out --codec av1
```

### Reusing the old script's log

`processed_videos.log` is shared with `recompress_mp4.sh` and reused as-is —
one `--root`-relative path per line, which is exactly what this tool writes.

`<root>/processed_videos.log` is **always read**, in both modes. In `--out-dir`
mode new entries go to the output tree instead, so the library stays read-only,
but the library's own history is still honoured — otherwise everything the old
script already compressed would be needlessly re-encoded. Add more read-only
sources with `--skip-log FILE` (repeatable).

The reader tolerates blank lines, `#` comments, CRLF, `./` prefixes, redundant
slashes and absolute paths (converted to relative; anything outside `--root` is
ignored). Appending first checks for a trailing newline, so a hand-edited log
missing one does not get its last entry glued to the next.

Defaults match the old script: `--root ~/Documents/Perso/phone/sd`,
`--min-size 40M`, `--min-bitrate 10M`, `--cq 24`, `--audio-bitrate 192k`,
`--sd-base /storage/7D57-5762`, and the same `processed_videos.log` skip list.

## Picking candidates: bitrate relative to frame size

A flat "10 Mbps" bar treats a 720p clip and a 4K clip the same, which is wrong in both directions:
it churns through 720p files that are already lean, and spares 4K files that are badly bloated.

`--min-bitrate` is therefore the bar **at 1080p30**, scaled by frame size and frame rate:

    threshold = min_bitrate * (pixels / 1920x1080) ** 0.66 * sqrt(fps / 30)

The 0.66 exponent is not a guess -- it is what maps the two anchor points onto one curve
(12 Mbps at 1080p, 30 Mbps at 4K), reflecting that larger frames compress better per pixel:

| resolution | fps | threshold |
|---|---|---|
| 720p | 30 | 7.0 Mbps |
| 1080p | 30 | **12.0 Mbps** |
| 1080p | 60 | 17.0 Mbps |
| 1440p | 30 | 17.5 Mbps |
| 4K | 30 | **30.0 Mbps** |

`--no-bitrate-scaling` restores a flat bar at every resolution.

## Choosing quality: size searches, VMAF vetoes

> Measurement pitfalls and the evidence behind the tuning are written up in
> **[VMAF_NOTES.md](VMAF_NOTES.md)**.


`--cq` is the encoder's own quality number (lower = better) and is used verbatim on every
backend. It is a *starting point*, not a setting: a single number cannot serve this library.

These sources are already lossy h264, so a high-quality target spends its bits faithfully
reproducing the source's own compression artifacts. Measured on one 1080p30 file at 14.1 Mbps:

| cq | size | vs source | bitrate | VMAF |
|---|---|---|---|---|
| 24 | 57.2MB | **+41%** | 19.9 Mbps | 99.16 |
| 28 | 34.7MB | -14% | 12.1 Mbps | 97.65 |
| 30 | 28.9MB | -29% | 10.1 Mbps | 96.90 |
| 32 | 21.9MB | -46% | 7.6 Mbps | 95.34 |
| 34 | 15.8MB | -61% | 5.5 Mbps | 93.47 |

cq24 comes out **larger than the source** at VMAF 99. Meanwhile another file in the same batch
deflated 43% at that same cq24. Content, not bitrate, decides.

So the tool searches instead of assuming:

1. **Escalate on size.** Encode at `--cq`; if the result is not `--min-saving` percent smaller,
   step by `--cq-step` and retry, up to `--max-cq`. Give up and log as no-gain beyond that.
2. **Veto on quality.** Once the saving reaches `--vmaf-check-saving`, measure VMAF against the
   source. While it is under `--vmaf-target`, step *back* toward quality and re-encode. A big
   saving is normal on lightly-compressed phone video, but it is also what over-eager escalation
   looks like -- so it gets measured rather than trusted.

Quality wins over `--min-saving`: backing off necessarily shrinks the saving, and a 30% saving at
VMAF 94 beats a 55% saving at VMAF 91. The run prints a `[NOTE]` when that happens. The one thing
quality cannot override is "must be smaller than the original".

### Why the target is 90, not 94

VMAF is trained on professionally-shot content. Phone footage shot in low light carries heavy sensor
noise, HEVC smooths some of it, and VMAF scores that smoothing as damage -- when perceptually it is
neutral at worst. Measured on two files from this library:

| clip | VMAF | adm2 (structure) | vif3 (fine detail) | motion |
|---|---|---|---|---|
| concert, low-light | 89.75 | **0.9695** | **0.9751** | 2.29 |
| daylight, clean | 92.03 | 0.9434 | 0.9349 | 15.76 |

The low-light encode preserves **more** structure and **more** fine detail, yet scores lower. The
difference is `motion`: VMAF is stricter on low-motion scenes because there is no motion masking to
hide behind. Hand-checked, the 89.75 encode is not visibly worse than its source -- at 15.6MB from
140MB.

So the bar is 90 (effective floor 88 with the default slack), not 94. Raise it with
`--vmaf-target 94` if you are processing clean, well-lit footage.

Defaults: `--cq 28 --min-cq 24 --max-cq 32 --min-saving 25 --vmaf-target 90
--vmaf-check-saving 50 --vmaf-sample 15`. `--vmaf-target 0` turns the gate off entirely.

cq28-32 is the hand-verified band on this library (cq32 was visually indistinguishable at 22MB from
41MB). Note `--cq` and `--min-cq` are different knobs on purpose: `--cq` is where the search
*starts*, `--min-cq` is the best quality the VMAF gate may back off to. If the gate could only back
off to `--cq`, raising the start to 32 would pin it shut -- and a file measured at VMAF 85.33 at
cq28 would have been committed as-is.

### Scoring a 15s window, by frame index

`--vmaf-sample 15` scores 15 seconds from the **middle** of the file rather than all of it, which is
what makes the gate cheap enough to run on every large saving.

**Timestamps are regenerated, never preserved** (`setpts=N/FRAME_RATE/TB`, not
`setpts=PTS-STARTPTS`). libvmaf pairs frames through ffmpeg's framesync, which matches on
*timestamp*; a VFR source and its re-encode carry different PTS, so framesync silently pairs the
wrong frames. Measured on a paragliding clip whose frames are provably identical (RMSE ~0.02 at
every sampled index): `PTS-STARTPTS` scored **40.17** with a median of 15.84, uniform PTS scored
**97.48**. It does not fail loudly -- it reports a plausible wrong number and parks a good file.

The window is selected by **frame index, never by timestamp**. These phone sources are VFR and a
re-encode does not reproduce their exact PTS, so both `-ss` and the `trim` filter pick *different*
frames from each input and the comparison collapses -- a clip that truly scores 95.34 measured
**21.19** that way. Frame counts do match exactly, so index selection stays aligned. Measured on a
24s clip: full file 95.34, middle 15s window 94.59, and 6.7s instead of 9.5s.

The middle is used rather than the opening because phone clips often start on a static or settling
shot that encodes easily, which would bias the gate *optimistically* -- the one direction a quality
gate must not err in. When the container reports no frame count, it falls back to the opening N
seconds, the only other window guaranteed to align on frame 0.

`--vmaf-sample 0` scores the whole file.

### Why `--vmaf-subsample` defaults to 1

libvmaf can score every Nth frame. Measured against known exact scores on a 24s 1080p clip:

| N | error vs exact | time |
|---|---|---|
| 1 | 0.000 | 9.1-9.7s |
| 5 | -0.029 .. +0.021 | 7.1-7.3s |
| 10 | +0.567 .. +1.402 | 6.7-6.9s |

Subsampling barely helps, because the cost is *decoding both streams*, not scoring them -- N=10
buys 1.4x. Worse, its error is biased **optimistic**: at cq34 it reported 94.87 against a true
93.47, i.e. it would pass a file the 94 gate should reject. A gate that errs permissively is worse
than no gate, so exact scoring is the default.

## When a file cannot meet either target: the review queue

Some files cannot hit both bars at any setting. Measured example: two whitewater-rafting clips --
chaotic water and foam is close to incompressible, and their VMAF ceilings near 88 even when given
63% *more* bits than the source. Whether to keep such an original untouched or accept a lower score
is a judgement about your own footage, not something the tool should decide.

It must also never *block* on that judgement: an unattended 1,800-file run cannot sit waiting at a
prompt. So a file that misses by more than `--vmaf-slack` (or cannot reach `--min-saving` by
`--max-cq`) is **parked**, not committed, and the batch moves straight on.

    Parked this run: 2   Awaiting your decision: 2
      review them with:  recompress.py --review --out-dir /tmp/out

Parked files are **not** written to `processed_videos.log`, so nothing about the verdict is
permanent. Decide later, in one sitting:

    ./recompress.py --review --out-dir /tmp/out

    ======================================================================
     sample/20260117_162121.mp4
       reason      : quality (cannot hit the quality target)
       original    : 46.0MB
       best attempt: cq24  28.2MB  -39%  VMAF 82.77
          cq28    34.7MB  VMAF 74.90
          cq24    28.2MB  VMAF 82.77
       [k]eep original / [a]ccept best / [r]etry cqNN / [d]efer >

| answer | effect on the next normal run |
|---|---|
| `k` | keep the original; logged as processed, never recompressed |
| `a` | commit the best attempt as-is, both gates bypassed |
| `r26` | re-encode at cq26 with the gates still applied; parks again if it still fails |
| `d` | leave it pending |

Review **records** decisions and encodes nothing, so it can be run while a batch is still going --
the next normal run picks them up. The queue lives in `review_queue.json` beside the log and is
written atomically (temp + rename), so an interrupted review never corrupts it.

## Encoder selection

`auto` tries `qsv` → `nvenc` → `vaapi` → `cpu`, and each candidate is proven by
actually encoding a 256×256 frame. Being listed in `ffmpeg -encoders` proves
nothing, and `hevc_nvenc` refuses frames below its minimum size, so a 128×128
probe would report it missing.

**QSV or NVENC?** Both were measured on the same 15 s phone, GoPro and Canon
1080p clips, scored with VMAF against the source, on an RTX A3000 Laptop and the
i7-11850H's UHD graphics:

| clip | NVENC cq matching QSV q24 | NVENC file vs QSV at equal VMAF |
|---|---|---|
| phone 2400×1080 H.264, lots of motion | ≈ 27 | +4–5% |
| GoPro 720p (matched at q28) | ≈ 31.6 | +12% |
| Canon 1080p, near-static | ≈ 31.9 | +34% |

- NVENC's `-cq` runs 3.5–4 above QSV's `global_quality` on every clip, but it
  spends noticeably more bits on calm footage. In return it encodes about **3×
  faster** (a 10 s 1080p clip: 1.7 s against 5.5 s).
- `auto` picks QSV because this tool exists to reclaim space. Ask for NVENC
  with `--encoder nvenc`. Its defaults are cq 31, searching 27–35, which is
  QSV's 28 / 24–32 shifted by the measured offset and rounded toward quality.
- Preset `p7` gave the same size and +0.1 VMAF for 1.5× the time of `p5`.

NVENC quality flags worth knowing:

- `-b:v 0` is **required** alongside `-rc vbr -cq N`. Without it a default
  bitrate cap applies and you do not get constant quality. The old shell script
  had this bug.
- `-preset p5` — NVENC presets are `p1`(fast)…`p7`(slow); the old script's
  `-preset slow` is a deprecated alias.
- **Upright files stay on the GPU** (`-hwaccel cuda -hwaccel_output_format cuda`):
  NVDEC decodes and NVENC encodes, and frames never leave video memory. Wall
  time is the same, with 2.6× less CPU (10 s 1080p: 0.9 s of CPU instead of
  2.4 s; 4K 10-bit: 1.5 s instead of 4.1 s). Full range is kept, with the same
  levels as the QSV path, and 10-bit stays P010.
- **Rotated files** decode with `-hwaccel cuda` and come back to system memory,
  where autorotate bakes in the rotation. On CUDA frames ffmpeg skips
  autorotate silently and drops the rotation tag (measured). This ffmpeg build
  has no CUDA filters (`scale_cuda`, `transpose_npp`) to rotate on the GPU.
  If the all-GPU path ever fails, the file is retried this way.

`+faststart` is deliberately not used: it moves `moov` ahead of `mdat`, and a
later remux would drop the grafted atoms again. For an on-disk archive it buys
nothing.

### Where the frames travel: GPU pipeline, hardware decode, CPU threads

**QSV and VA-API keep the video on the GPU.** The source is decoded by the
GPU, rotated there (`vpp_qsv=transpose` / `transpose_vaapi`), and handed to the
encoder without ever being copied to system memory. Before, the CPU decoded and
rotated every frame and then uploaded it. On a 20 s 1080x2400 Samsung clip
(i7-11850H, UHD graphics):

| | time | CPU |
|---|---|---|
| `hevc_qsv`, CPU decode + upload | 14.8 s | 212% |
| `hevc_qsv`, all on the GPU | 14.6 s | **16%** |
| `hevc_vaapi`, CPU decode + `hwupload` | 11.8 s | 236% |
| `hevc_vaapi`, all on the GPU | 11.7 s | **17%** |

The hardware encoder sets the pace, so a file takes as long as before, but two
CPU cores are no longer spent decoding and copying.

- Rotation must be done explicitly. With frames in video memory ffmpeg skips
  autorotate **silently**: the test clip came out sideways with its rotation tag
  gone. The tool reads the display matrix and applies the matching transpose,
  checked against autorotate for 90, -90 and 180 on 8- and 10-bit sources.
  Mirrored matrices (and anything not a multiple of 90) take the CPU path.
- Full range stays full range, and 10-bit stays 10-bit: P010 end to end, encoded
  Main 10. On VA-API that is new: the old `format=nv12,hwupload` path truncated
  10-bit sources to 8-bit.
- If the GPU cannot take a file (a codec it does not decode, H.264 4:2:2...),
  the encode is retried with CPU decode and the run prints a `[NOTE]`. Later
  attempts for that file stay on the CPU path.
- NVENC is unchanged (decode with `-hwaccel cuda`, rotate on the CPU): with no
  NVIDIA driver loaded it could not be tested.

**SVT-AV1 runs on the CPU, so its frames have to be in system memory.** It now
decodes with VA-API (`-hwaccel vaapi`): one copy per frame back to RAM, cheaper
than decoding on cores the encoder wants. 4% faster on the phone clip, 5-7% on
Canon 6D H.264. ffmpeg decodes in software by itself when the GPU lacks the
codec, and autorotate still applies.

**SVT-AV1 already uses the whole CPU at phone resolutions.** Its automatic
level of parallelism (5 on this 16-thread CPU) kept ~1070% CPU busy on the
1080x2400 clip, i.e. all 8 physical cores plus some hyperthreading. Forcing
`lp=6` was 5-9% *slower* at every resolution tried, and so was `-threads 16`.
Two encodes side by side gave only 14% more throughput, which is the most the
idle hyperthreads can add. Lower resolutions keep fewer threads busy (720p: ~680%,
640x480: ~570%), and there two files at once do help, 1.4-1.5x (see
VIDSHRINK_NOTES.md).

**Turbo boost is off on this laptop** (`/sys/devices/system/cpu/intel_pstate/no_turbo`
is 1), so the i7-11850H runs at its 2.5 GHz base clock instead of up to 4.8 GHz.
SVT-AV1 and VMAF are both CPU-bound, so that setting matters more than anything
above.

### Keeping the machine usable: `--threads`

Every tool (`recompress.py`, `gif2video.py`, `vidshrink`) runs its ffmpeg
processes on **all logical CPUs but two**, at nice 10, unless told otherwise.

- **What gets freed.** Both hyper-threads of one physical core are left free
  (CPUs 7 and 15 here), not two siblings of cores the encoder keeps saturated.
- **How.** The thread that starts ffmpeg is limited, and Linux passes CPU
  affinity and nice down to every child process it starts. That covers
  encoder, decoder and VMAF threads alike, whatever thread counts SVT-AV1 or
  x265 choose for themselves. VMAF's `n_threads` follows the limit. On
  Windows each child process is limited through psutil.
- **Choosing.** `--threads N` sets the total; in the vidshrink wizard it's
  **CPU threads** on the Format page.

The 2026-12-08 freeze was memory, not CPU. At the moment of the freeze, two
ffmpeg (5.9 GB together), Firefox (6.2 GB) and a JVM (4 GB) filled the 31 GB,
with no swap, until the kernel's OOM killer stopped one ffmpeg. Fewer threads
also means less memory, because encoders allocate buffers per thread, but
swap is what turns a freeze into a slowdown.

## AV1 with SVT-AV1

```bash
./recompress.py --out-dir ~/Documents/Perso/phone/compressed --codec av1
```

`--codec av1` encodes with SVT-AV1 (`libsvtav1`) in software: preset 8, tune VQ.
`--encoder` does not apply. At the same VMAF the files are usually 12-25% smaller
than `hevc_qsv`, and preset 8 runs 2-3x faster than x265 `medium`. They play on
Android 10+ and on any recent desktop player or browser.

**`--cq` uses SVT-AV1's CRF scale (0-63), not the HEVC numbers.** The AV1 defaults
(`--cq 46 --min-cq 36 --max-cq 54 --cq-step 4`) were placed by encoding five clips
from this library and matching VMAF to `hevc_qsv` 24/28/32. The clips were
Samsung phone 2400x1080, GoPro 720p60, Canon 1080p, Canon 6D 720p50 and an AVCHD
camcorder.

| SVT-AV1 CRF at equal VMAF to | phone | GoPro | Canon 1080p | Canon 6D | camcorder |
|---|---|---|---|---|---|
| qsv 24 (`--min-cq`) | 39 (-8%) | 37 (-17%) | 36 (-32%) | 37 (-23%) | 38 (-2%) |
| qsv 28 (`--cq`) | 47 (-12%) | 46 (-14%) | ~51 (-43%) | 45 (-26%) | 48 (-8%) |
| qsv 32 (`--max-cq`) | ~56 (-24%) | ~58 (-24%) | -- | ~55 (-36%) | ~63 (-46%) |

The percentages are the AV1 size against the QSV file. The AV1 ladder stopped at
CRF 48, so values marked ~ are extrapolated. Each bound was then
rounded toward quality. An AV1 step of 4 is worth about half a QSV step of 4 in
VMAF, so the gate lands closer to `--vmaf-target`. The phone clip scored 87.4 at
qsv 24, the HEVC floor, and would be parked. AV1 at CRF 36 gives it 90.7.

Choices worth knowing:

- **Tune VQ (`-svtav1-params tune=0`), not the PSNR default.** At the same CRF
  both give about the same size (VQ +4%) and the same VMAF, but PSNR tuning
  smooths texture away. Detail is the mean |Laplacian| of luma, output / source,
  the yardstick from the Android app: tune VQ kept 85% on the phone clip against
  75% for PSNR, and 78% against 66% on the GoPro clip. VMAF does not see the
  difference. Ringing and blocking also raise the Laplacian, so detail is only
  read next to VMAF.
- **Preset 8** (`--svt-preset`). Preset 6 is 4-6% smaller at the same CRF and
  1.6-2.7x slower. Preset 10 is about 2x faster than 8 but 13-22% larger at the
  same VMAF, which is about where `hevc_qsv` sits.
- **No `-g`.** SVT-AV1 picks its own keyframe interval, which ffmpeg's default
  of `-1` lets it do.
- **No forced `hvc1`-style tag.** The MP4 sample entry is `av01`. The metadata
  graft and verification are the same as for HEVC.
- **A reviewed decision is per codec.** A cq chosen in `--review` for an HEVC
  attempt is meaningless on the AV1 scale. If the next run uses the other codec,
  that file is re-run with the gates instead of being forced to that number.

## Requirements

`ffmpeg`, `ffprobe`, `exiftool` (`sudo dnf install perl-Image-ExifTool`),
and `adb` only for `--push`.

## Enabling NVENC on this laptop

Done on 2026-12-08: driver 620.73.04 (akmod, built for kernel 7.3.7), Secure
Boot left on with the akmods key enrolled through MOK, and nouveau blacklisted.
`nvidia-smi` shows the RTX A3000. For a future machine:

```bash
sudo mokutil --import /etc/pki/akmods/certs/public_key.der   # set a one-time password
sudo reboot
# blue MOK Manager screen -> Enroll MOK -> Continue -> Yes -> password -> Reboot
```

- **Check:** `nvidia-smi`, then `lsmod | grep nvidia`, then
  `sudo mokutil --test-key /etc/pki/akmods/certs/public_key.der`.
- **AV1:** the A3000 (Ampere) has no AV1 encoder. `av1_nvenc` is listed but
  fails with "No capable devices found", so AV1 stays on SVT-AV1.
- **Two GPUs, two render nodes.** With both drivers loaded there are
  `renderD128` and `renderD129`, numbered in probe order. The tools find the
  Intel one by its driver (i915/xe) instead of assuming `renderD128`.

## restore_dates.py — repairing what the old script destroyed

`recompress_mp4.sh` left its output with `CreateDate = 0000:00:00 00:00:00`.
Android names the capture time into the file (`20240121_093426.mp4`) and albums
are foldered by date, so the information is usually recoverable.

```bash
./restore_dates.py --dry-run          # report against processed_videos.log
./restore_dates.py                    # apply
./restore_dates.py --scan --dry-run   # sweep the whole library, not just the log
```

Evidence precedence — filename always beats folder, because an album folder
spans several days (`2023.08.11 .../20230809_115059.mp4` resolves to the 9th):

| source | example | precision |
|---|---|---|
| filename | `20240121_093426`, `VID_…`, `Screen_Recording_…`, `YouCut_…`, `WP_…` | second |
| folder, 4-digit year | `2025.02.13 EVA Joinery` | day |
| folder, all 2-digit | `28.12.22 Mitre peak` → `dd-mm-yy` | day |
| folder, month only | `October 2023`, `2022.06 France` | month |

Date-order convention: **the month is always the middle component**; the day is
either first (`dd-mm-yy`) or last (`yyyy-mm-dd`). A middle value above 12 fails
date construction and the match is rejected. `--min-precision` (default `day`)
drops guesses coarser than you want.

Only files whose dates are actually zero are touched, and only the fixed-width
time fields inside `moov` are written — nothing is remuxed, no byte moves, and
frame hashes are unchanged. Re-running is a no-op.

## gif2video.py — GIFs to video, straight on the phone

Same find → convert → replace shape as `recompress.py` (and it imports its
helpers), aimed at animated GIFs: 256-colour, frame-by-frame lossless, routinely
5–25 MB for a few seconds. As video they come out **10–50× smaller**. The
codec choice and quality defaults were measured, not guessed; see
**[GIF_NOTES.md](GIF_NOTES.md)**.

```bash
adb devices                                              # phone there?
./gif2video.py --adb --dry-run --limit 10                # convert 10 into temp, report, touch nothing
./gif2video.py --adb --limit 3 --backup-dir ~/gif-originals          # trial, keep the GIFs
./gif2video.py --adb --backup-dir ~/gif-originals 2>&1 | tee ~/gif2video.log

./gif2video.py --root ~/Documents/Perso/phone/sd --push  # local mirror + phone, recompress.py style
```

`--adb` needs no local mirror: it scans internal storage **and** every SD card
(`/storage/XXXX-XXXX`), or just the `--remote-root` dirs you name. There is no
ffmpeg on the phone, so "direct" means each GIF is pulled to a temp file,
encoded on the laptop, and pushed back. That per-file staging is the safety
mechanism, not overhead:

```
pull -a  -> byte count checked against the phone's stat
inspect  -> magic bytes (an animated WebP named .gif is in the SD mirror),
            frame count (stills skipped), any alpha < 255 (transparency)
encode   -> --fps (default 20), CRF; no bitrate cap unless --max-bitrate
verify   -> decodes cleanly, geometry and duration match, >= --min-saving smaller
push     -> to a dot-prefixed temp beside the target (MediaProvider ignores dotfiles)
         -> byte count checked, `touch -d @epoch`, rename to final name, size re-checked
delete   -> the GIF, only now; then scan_file both paths so the Gallery updates
```

Any failure before the delete leaves the phone exactly as it was.

**Quality decides the size, not a bitrate.** Most GIFs are short, small and
flat; an encoder told to spend 1500 kbps on them will do it, producing files
5–10× bigger than needed (measured: see GIF_NOTES.md). CRF lets easy clips come
out tiny and gives big, busy ones what they need to look the same. There is no
bitrate cap by default: a cap only ever bites on those big, busy GIFs, and
there it costs sharpness (a 716×1080 noisy GIF held to 1500 kbps scored VMAF
71–79). `--max-bitrate 3M` sets one if you want it; the run then says
`held down by --max-bitrate` when it bites.

**Dates.** GIFs have no capture date, so MediaStore files them by mtime. The
video gets the GIF's mtime both as its file mtime and as MP4 `creation_time`
(what MediaStore reads for video), so it stays at the same spot in the Gallery.

**Left alone, and reported:**

| case | why | logged? |
|---|---|---|
| transparent pixels | video has no alpha; `--transparency black\|white` flattens | no: the choice can change |
| same-name `.mp4/.webm/.mkv/.mov` beside it | almost certainly converted already (`convert_gif_webm.sh` kept GIFs) | no: settle by hand |
| still image (1 frame) | not an animation | yes |
| not really a GIF | e.g. animated WebP, which this ffmpeg cannot decode | yes |
| under `--min-saving` | not worth it | yes |

`Android/` (app-private data, WhatsApp/Telegram media, Samsung's trash) and
dot-directories are never scanned: apps reference those files by path.

Behaviour change to know: a video does not auto-loop in the Gallery the way a
GIF does.

The log is `processed_gifs_<serial>.log` in `~/Documents/Perso/phone` for
`--adb`, `<root>/processed_gifs.log` otherwise. `--serial` picks a phone when
several are attached.

**Two GIFs at once** (`--parallel 2`, the default). One GIF cannot keep the CPU
busy: decoding a GIF is single-threaded, and small frames give the encoder few
rows to spread across threads. On 8 test GIFs, two at once took the run from
63.4 s to 34.5 s with HEVC and from 30.5 s to 16.7 s with AV1 (1.8x), with
identical outputs. Each GIF's report prints as one block when that GIF is
done. Replacing is still done one GIF at a time, so `a.gif` and `a.GIF` cannot
both claim `a.mp4`. After Ctrl-C, nothing more is replaced: the GIFs in
progress are left alone, are not logged, and are redone next run.
`--parallel 1` gives the old one-at-a-time run, with output as it happens.

## vidshrink — recompress old videos on the PC, with a wizard

For folders of old camera and phone footage on the PC: Canon MOV, PowerShot
Motion-JPEG AVI, camcorder MTS/MPG, Xvid/DivX AVI, H.263 3GP, WMV, old H.264.
Converts to **H.265**, **AV1** (MP4 or WebM) or **VP9 WebM**. Every file is
staged and reviewed before anything is replaced. The defaults were measured
on this library; see **[VIDSHRINK_NOTES.md](VIDSHRINK_NOTES.md)**.

```bash
./vidshrink_gui.py                         # the wizard
```

1. **Source**: pick a folder and decide **which files to examine**:
   subfolders or not, which file types (all 28 video extensions by default,
   or "camera & phone only"), and a size below which files are skipped
   (default 1 MB). Hidden files and folders, including vidshrink's own
   `.vidshrink` staging, are always skipped.
2. **Analyse**: every examined file is opened with ffprobe and counts only if
   it holds a real video stream, whatever its extension. The page states the
   criteria and accounts for **every** file:
   - how many videos were found;
   - how many were rejected, and why: not media, no video stream, too short,
     or could not be read;
   - how many were not examined: too small, other type, hidden.

   Files that fail to read (a busy USB disk or phone mount) are retried once,
   slowly, and are listed with the error if they still fail, never dropped
   silently. That was why results used to vary from run to run.
3. **Select**: filters on the left decide which videos are **listed**:
   minimum size, video codecs (HEVC/AV1/VP9 start unticked), file types, and
   text in the name. A sentence above the table says exactly what is shown,
   e.g. "Listing 57 of 398 analysed videos: at least 20 MB · codec h264,
   mjpeg · any file type", and how much is ticked. Every listed video is in
   the batch unless you untick it; manual unticks survive filter changes.
4. **Format**: H.265 / AV1 (SVT-AV1) / AV1 WebM / VP9 WebM; software or
   hardware encoder (only those that actually work on this machine are
   listed); quality High/Balanced/Small or a custom number; speed; optional
   downscale (**Resolution**, see below); **Retry if saving under … kept
   only at VMAF ≥** (see step 5); **files at once** (Automatic = 2); **CPU
   threads**: how many logical CPUs the whole batch may use (Automatic = all
   but two, 14 of 16 here), at low priority, so the computer stays usable
   during a long batch.
   - Every new batch starts at **Keep original size** and **VMAF ≥ 90**:
     neither a downscale nor a lowered quality floor picked for the previous
     batch carries over. Going back and forth while setting up the same batch
     keeps what you picked.
   - **Resolution** limits the **short side**: 1080p means 1920×1080
     landscape and 1080×1920 portrait. Nothing is ever downscaled without
     asking. A red line names the files that would be, and creating the
     batch asks for confirmation with every file's old and new size. Saving
     a changed format, or resuming a batch nobody agreed for (an older or CLI
     one), asks the same way, and No is the default. Review marks downscaled
     results ↓, and Apply names the originals that would be replaced by a
     smaller version.
   - Videos the phone's Gallery could not play in the chosen format are held
     back, not encoded, until you choose for each one; see
     [Will the phone play it?](#will-the-phone-play-it). An orange line says
     how many, with an example. **Hold back videos the phone's Gallery could
     not play** turns this off.
5. **Encode**: progress per file and per batch, with ETA. Two files encode
   at once by default: about 1.4-1.5x faster on a whole batch, on the CPU,
   the Intel GPU and NVENC (numbers in VIDSHRINK_NOTES.md).
   - **Measure quality (VMAF)** can be switched on or off while the batch
     runs. It applies from the next file to finish encoding. Off is faster
     and lighter on memory, but those files show no score in Review.
   - **Pause** freezes every running ffmpeg instantly.
   - **Stop**, or closing the app, keeps every finished file; only the files
     in progress start over.
   - A batch can be continued days later from the **Batches** page.
   - If a file shrinks less than **Retry if saving under** (20% by default),
     it is retried automatically with stronger compression (twice at most).
     The stronger encode is measured at once, and kept only if its quality
     stays at the floor beside it, **VMAF ≥ 90** by default; otherwise the
     first, sharper encode stays, even though it saves less. The log says so
     as it happens, and the file's review notes list every attempt with its
     size and score, e.g. "q28 would have saved 58% but VMAF 84.2, under 90:
     kept the sharper q25".
   - With **Measure quality** off, nothing could check the picture, so files
     are never retried: the **Retry if saving under** row greys out, and a
     file that saved little says why in its notes.
   - Noisy footage (camcorder AVCHD, low light) can score under 90 at any
     setting, because VMAF counts the noise an encoder smooths away as
     damage. Its retries are then always turned down. For such a batch,
     lower the floor (**VMAF ≥ 85**, say; CLI `--retry-vmaf 85`). **Change
     format…** can lower it for a batch already created; it applies to the
     files not encoded yet.
   - **Change format…** (or **Stop and change format…** while encoding) goes
     back to step 4 with the batch's settings filled in. Remaining files get
     the new settings. Files already encoded either keep their output (each
     remembers its own format, so a batch can end up part `.mp4`, part
     `.webm`) or are encoded again; you choose when saving.
6. **Review**: original vs new, side by side.
   - Table: size, saving, VMAF, codec. In the Codec column, ↓ marks a
     downscaled result. ⚠ marks one some phone apps may not play, which
     happens only with that check turned off or for results made before it.
     The notes under the previews say why, and the summary and Apply's
     confirmation repeat it. The notes also list any stronger-compression
     retries, with what each saved and scored.
   - Frame previews at any position, zoomable to 100–400% on the centre to
     compare detail. **Play** opens either file in your player.
   - Decide per file, or for a selection (keys `O`/`S`/`B`/`U`):
     **keep original**, **keep smaller**, **keep both**.
   - **Apply** shows a summary, then does it. Replaced originals go to the
     **Recycle Bin** (or are deleted permanently if you choose so).

What "apply" does on disk:

| decision | result |
|---|---|
| keep original | the new file is discarded |
| keep smaller | whichever is smaller, decided at apply time |
| keep new (via keep smaller) | `clip.mp4` replaces `clip.AVI` in the same folder; the AVI goes to the recycle bin |
| keep both | new file saved beside it as `clip.hevc.mp4` |

Until then, encoded files wait in a hidden `.vidshrink/<batch>/` folder inside
the source folder: same drive, so the final move is instant. If the recycle
bin can't be used (network share), the original and the new file are left
exactly as they were and the error says so.

Kept along the way: capture date (`creation_time`, from the source or exiftool,
else mtime), file mtime, Canon vendor metadata and timecode, every audio track
(PCM → AAC; small lossy tracks are never inflated). Interlaced footage is
deinterlaced; full-range camera video is converted to TV range properly
(ffmpeg 8 does not do it by itself).

The same batches are scriptable, and are shared with the GUI:

```bash
./vidshrink.py scan ~/Videos/Canon                      # what is there
./vidshrink.py encoders                                 # which encoders work here
./vidshrink.py new ~/Videos/Canon --min-size 50M --target av1 --run
./vidshrink.py new ~/Videos/4K --max-height 1080 --yes   # short side to 1080; lists the files, asks unless --yes
./vidshrink.py new ~/Videos/AVCHD --retry-vmaf 85       # accept retries down to VMAF 85 (default 90)
./vidshrink.py new ~/Videos/Old --retries 0             # never retry (--no-vmaf: no retries either)
./vidshrink.py new ~/Videos/S22 --target av1 --no-playback-check   # encode 2400×1080 as AV1 anyway
./vidshrink.py list
./vidshrink.py run <batch>                              # resume; Ctrl-C stops cleanly
./vidshrink.py run <batch> --parallel 1                 # one file at a time this run
./vidshrink.py run <batch> --threads 8                  # cap CPU use this run (default: all but 2)
./vidshrink.py status <batch>                           # counts, held files, warnings
./vidshrink.py choose <batch>                           # settle files held for the phone
./vidshrink.py review <batch>                           # o/s/b per file, p plays
./vidshrink.py review <batch> --all keep-smaller
./vidshrink.py apply <batch>                            # --delete to skip the recycle bin
```

A downscale is listed file by file and needs a "y", or `--yes`, both in `new`
and in `run` for a batch nobody agreed for. Without a terminal it refuses.
`status`, `review` and `apply` name downscaled results. Files held for the
phone are listed by `status` and settled with `choose`
([Will the phone play it?](#will-the-phone-play-it)).

A batch can only be encoded by one process at a time (a lock file holds the
PID). The GUI and CLI refuse to touch a batch another process is encoding.

**Which format?** At equal quality on this footage, AV1 came out ~30% smaller
than H.265 and encoded faster, but needs a recent player (Android 10+, VLC,
browsers), and at 2400×1080 or 1080p60 some phone apps (Samsung Gallery)
show AV1 as a black screen. H.265 plays nearly everywhere. Windows' own player needs the
"HEVC Video Extensions" from the Store, and VLC doesn't. QuickSync H.265 is
5–10× faster than software for 0–10% more size. VP9 came last on every count.

### Videos on an Android phone (adb)

On the **Source** page, pick **Phone over USB (adb)** instead of a folder.
Then choose the phone, a folder on it (common ones like Camera, Movies,
Download and WhatsApp Video are offered, or use **Browse…**), and where the
local copy goes (default `~/Videos/vidshrink-phone/<model>-<serial>/…`).
After that the wizard runs as usual:

- **Analyse** first copies the folder's videos to the PC (`adb pull`, dates
  kept), then analyses the copy. The copy is resumable. Running it again only
  fetches videos that are new or changed on the phone, and drops local copies
  of videos you deleted on the phone. About 33 MB/s over USB 2, so roughly 5
  minutes for 9 GB.
- **Apply** applies the decisions to the copy, then sends the results back:
  - a replaced video is overwritten on the phone, and `X.MOV` becomes `X.mp4`
    with the `.MOV` deleted;
  - "keep both" adds the new file beside the original;
  - the file date is carried over, and Android re-indexes each file so the
    Gallery shows the new size.

  Originals deleted on the phone are gone from it, because Android has no
  recycle bin over USB. Their local copies go where the Review page says,
  the Recycle Bin by default, so they remain your safety net.

How the phone side stays safe:
- Each upload goes to a hidden temp name, is checked byte for byte, and only
  then replaces the original.
- A phone file that changed after the copy is left alone.
- Push stops before the phone gets within 300 MB of full.
- If the phone was unplugged, the results stay queued. The Review page says
  so, and **Send to phone…** retries.
- An upload interrupted by a crash is finished cleanly by the next send: a file
  that had already landed is recognised (same size and date) and not sent
  twice, and leftover temp files are deleted.

Local copies are cleaned up as you go:
- Once a file is safely on the phone, its working copy on the PC is deleted,
  and so is the untouched copy of an original you kept. What did not reach the
  phone stays until it is sent.
- Deleting a batch deletes its local copy too, unless another batch uses it.
  It warns first if results applied here never reached the phone.
- Every local copy is recorded when copying starts, in
  `~/.local/share/vidshrink/phone_copies.json`, and the copy folder is searched
  as well. So a copy left behind by a crash, by closing the app early, or under
  an old copy folder is never lost track of. The **Batches** page lists them
  all under **Local copies of phone folders**, with size, the batch using each,
  and its state. Copies no batch uses, or holding results that never reached
  the phone, are highlighted. From there you can **Send to phone…** or
  **Delete local copy…**. Deleting a copy a batch still uses deletes that
  batch with it, after asking; nothing on the phone changes.
- Reopening a phone batch after a crash finishes any cleanup it was in the
  middle of.

To prepare the phone:
1. Turn on USB debugging: Settings → About phone → Software information →
   tap Build number 7 times, then Developer options → USB debugging.
2. Accept the prompt on the phone.

For a phone that keeps its videos, prefer **H.265**: phones decode it in
hardware. A Galaxy A34, for example, decodes HEVC in hardware but plays AV1
only in software (dav1d).

#### Will the phone play it?

Every Android decoder declares the largest picture and rate it handles. A
phone without AV1 hardware has only Android's software AV1 decoders, and
they declare up to 2048×1024 at 30 fps, which in practice means 1080p at
30 fps. A 2400×1080 camera video is above that at any frame rate, and so is
1080p at 60 fps.

Above that limit, the file is still correct and nothing is lost. Google Photos
and Samsung's video player play it. But **Samsung Gallery and Android's own
player show a black screen**, tested on the A34.

So such a video is **held back: it is not encoded in that format**. It waits
with the status "needs your choice", and the rest of the batch encodes
meanwhile. For each held file you pick one of:
- **Keep the original:** it is not encoded, and nothing changes.
- **Downscale to …:** the label shows the exact size. The long side goes to
  2048 (2400×1080 → 2048×922), or lower if the frame rate needs it (1080p60
  → 1280×720). Like every downscale, it is confirmed once more with the
  sizes.
- **Encode as H.265 instead:** for that file only, on the GPU when possible.
  H.265 is decoded in hardware, so every app plays it.

The choice dialog opens right after you create the batch. "Decide later"
leaves a file waiting, and **Choose for held files…** on the Encode page
reopens the dialog; it can also change an answer before the file is
encoded. Resuming an older batch holds and asks the same way. The encoder
itself refuses to encode a held file, so no route produces one.

A phone batch is checked against that phone's own list of decoders, read
over adb when the batch is created (`dumpsys media.player`). Any other batch
is checked against Android's software AV1 decoder, which covers every phone
without AV1 hardware; H.264 and H.265 are not checked then.

From the CLI, `run` prints HELD for those files, and `choose` asks per file
([o]riginal / [d]ownscale / [h].265 / [p]lay / [l]ater):

```bash
./vidshrink.py choose <batch>                 # file by file
./vidshrink.py choose <batch> --all hevc      # the same answer for all
./vidshrink.py run <batch>                    # then encodes what you chose
```

From a terminal, `phonesync.py` does the copy and send-back around the CLI:

```bash
./phonesync.py pull DCIM/Camera ~/phone/Camera       # -r for sub-folders, --min-mb N
./vidshrink.py new ~/phone/Camera --run              # then review + apply as usual
./phonesync.py status ~/phone/Camera                 # what push would change
./phonesync.py push ~/phone/Camera                   # --drop-local: then delete synced copies
./phonesync.py copies                                # every local copy, incl. leftovers
./phonesync.py copies --delete ~/phone/Camera        # refused while a batch uses it
```

Mounting the phone over MTP doesn't work well for this; see
[VIDSHRINK_NOTES.md](VIDSHRINK_NOTES.md#phones-adb-not-mtp).

### Requirements

- **Linux (Fedora)**:

  ```bash
  sudo dnf install ffmpeg python3-pyqt6 python3-psutil python3-send2trash perl-Image-ExifTool
  ```

  The ffmpeg build needs libx265 and libsvtav1 (RPM Fusion's `ffmpeg`).
  PySide6 works instead of PyQt6.
- **Windows**:

  ```powershell
  winget install Gyan.FFmpeg
  py -m pip install PyQt6 psutil send2trash
  py vidshrink_gui.py
  ```

  If ffmpeg isn't on `PATH`, the wizard asks for its folder and remembers it,
  or set `VIDSHRINK_FFMPEG_DIR`.
- exiftool is optional: it only improves capture dates for AVCHD and AVI.
  psutil and send2trash are optional too. Without psutil, pause falls back to
  OS signals. Without send2trash, the GUI uses Qt's recycle bin, while the CLI
  says up front that it will delete permanently.
- Batches are stored in `%APPDATA%\vidshrink\jobs` or
  `~/.local/share/vidshrink/jobs`.
- Phone mode needs `adb`: Fedora `sudo dnf install android-tools`, Windows
  Android SDK platform-tools. The adb on `PATH` is used, else
  `~/Android/Sdk/platform-tools`.

## Files

- `vidshrink_gui.py` — PyQt6/PySide6 wizard: select → encode (pause/resume) → review → apply
- `vidshrink.py` — the same batches from the command line
- `vidshrink_core.py` — probing, encoder detection, batch jobs, runner, apply logic (no GUI code)
- `playback.py` — will a phone play it: parses the decoder list Android declares (`dumpsys media.player`) and checks a size and frame rate against it, the way apps do
- `cpulimit.py` — the CPU budget shared by all the tools: all-but-two logical CPUs at low priority for every ffmpeg
- `phonesync.py` — phone folder ⇄ local copy over adb (pull, push back, re-index, track local copies); used by the wizard's phone mode, or standalone
- `gif2video.py` — GIF → video converter, local or directly on the phone over adb
- `recompress.py` — CLI and pipeline
- `mp4meta.py` — MP4 box parser, udta graft with chunk-offset fixup, timestamp restore
- `metaverify.py` — exiftool extraction, tag diff policy, structural invariants
- `restore_dates.py` — rebuild zeroed creation dates from filename/folder
- `test_graft.py` — frame-hash proof that atom surgery preserves the media
