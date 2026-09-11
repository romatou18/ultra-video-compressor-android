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

`auto` tries `nvenc` → `qsv` → `vaapi` → `cpu`, and each candidate is proven by
actually encoding a frame — presence in `ffmpeg -encoders` proves nothing.

NVENC quality flags worth knowing:

- `-b:v 0` is **required** alongside `-rc vbr -cq N`. Without it a default
  bitrate cap applies and you do not get constant quality. The old shell script
  had this bug.
- `-preset p5` — NVENC presets are `p1`(fast)…`p7`(slow); the old script's
  `-preset slow` is a deprecated alias.
- Decode uses `-hwaccel cuda` *without* `-hwaccel_output_format cuda`, so frames
  return to system memory and ffmpeg's autorotate can bake in the display
  matrix. A full-GPU pipeline would need `transpose_npp`, absent from Fedora's
  ffmpeg build.

`+faststart` is deliberately not used: it moves `moov` ahead of `mdat`, and a
later remux would drop the grafted atoms again. For an on-disk archive it buys
nothing.

## Requirements

`ffmpeg`, `ffprobe`, `exiftool` (`sudo dnf install perl-Image-ExifTool`),
and `adb` only for `--push`.

## Enabling NVENC on this laptop

NVENC needs the proprietary driver; `nouveau` provides no CUDA. Two blockers:

1. The akmods build only covers kernel `7.1.13-200.fc44` — boot that kernel
   (already the default entry).
2. Secure Boot is on and the akmods signing key is not enrolled, so the module
   would be rejected. Enroll it — no BIOS change, no SELinux change:

```bash
sudo mokutil --import /etc/pki/akmods/certs/public_key.der   # set a one-time password
sudo reboot
# blue MOK Manager screen -> Enroll MOK -> Continue -> Yes -> password -> Reboot
```

Verify with `nvidia-smi`, then `--encoder nvenc` (or just `auto`).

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

## Files

- `recompress.py` — CLI and pipeline
- `mp4meta.py` — MP4 box parser, udta graft with chunk-offset fixup, timestamp restore
- `metaverify.py` — exiftool extraction, tag diff policy, structural invariants
- `restore_dates.py` — rebuild zeroed creation dates from filename/folder
- `test_graft.py` — frame-hash proof that atom surgery preserves the media
