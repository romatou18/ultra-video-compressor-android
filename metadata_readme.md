## The container model

An MP4/MOV file isn't a stream with a header — it's a tree of **boxes** (Apple calls them "atoms"). Every box is: a 4-byte big-endian size, a 4-byte ASCII type, then payload, which may itself be more boxes. That's the whole format. It's why the parser in `mp4meta.py` is only ~40 lines.

At the top level your files look like:

```
ftyp   24 bytes        "what kind of MP4 am I" (brands: mp42, isom, qt)
moov   98 KB           ALL the metadata and the index
mdat   163 MB          the actual compressed video/audio bytes
skip   4 KB            ← Canon hides CNDB in here
```

**`mdat`** is a dumb blob — raw encoded frames with no structure you can navigate. **`moov`** ("movie") is the entire map: what tracks exist, their timing, and — critically — the byte offset of every chunk inside `mdat`. Without `moov` the file is unplayable garbage. This is also why its position matters so much: those chunk offsets are *absolute file offsets*, so if `moov` sits before `mdat` and you grow `moov` by even one byte, every offset is wrong and playback corrupts silently. That's the fixup your graft does.

## Inside `moov`

```
moov
├── mvhd                    movie header — global
├── trak (video)
│   ├── tkhd                track header
│   └── mdia
│       ├── mdhd            media header
│       └── minf/stbl       sample tables: sizes, chunk offsets (stco/co64)
├── trak (audio)   … same shape
├── trak (tmcd)    … same shape
└── udta                    user data — the junk drawer
```

**`mvhd`** — movie header. One per file. Holds the global creation/modification time, the timescale, and total duration. This is what exiftool reports as `QuickTime:CreateDate`.

**`tkhd`** — track header. One per track. Creation/modification time *for that track*, plus the track ID, dimensions, and the **display matrix** (the 3×3 that encodes your `-90°` rotation).

**`mdhd`** — media header. Also per track, one level deeper. Its own creation/modification times, plus the media timescale and duration.

So a single file carries the capture time in **five or more places** (`mvhd`, then `tkhd`+`mdhd` per track). Normally they agree. On your Samsung `20260711` file they didn't: `mvhd` said `22:46:46` (UTC, spec-correct) while `tkhd`/`mdhd` said `10:02:47` (local wall-clock, which violates the spec but is what Samsung writes). ffmpeg copies the global value into every track and flattens that distinction — which is why the timestamp restore patches all three box types separately. They're fixed-width integer fields at a known offset, so patching them moves nothing.

## `tmcd` — the timecode track

A real track, alongside video and audio, whose "media" is a single 32-bit frame counter representing the SMPTE start timecode (`12:53:40:27` on your GoPro). Broadcast and camera gear uses it to sync multiple cameras.

ffmpeg exposes its value as a `timecode` tag on *every* stream, but it cannot stream-copy the track: internally it types the codec as `none`, and the mp4 muxer has no fourcc to write for that — hence `Could not find tag for codec none in stream #2`. The fix is to let ffmpeg build a fresh one from `-timecode HH:MM:SS:FF`. Its sample description also carries text-rendering fields (font, size, colors) for burning the timecode on screen — pure cosmetics, which is why those are allowlisted while the value itself is a hard invariant.

## `udta` — user data, and the vendor atoms

`udta` is the container's junk drawer: any box type a vendor wants to stash. The spec defines a handful (`©xyz`, `loci`, `auth`), and manufacturers invent the rest. Nothing generic can interpret them, which is exactly why ffmpeg drops them — and why `ffprobe` doesn't even *mention* them, making the loss invisible.

From your library:

| atom | vendor | content seen |
|---|---|---|
| `©xyz` | standard | GPS as a decimal ISO-6709 string, `-43.5871+172.8071/` |
| `loci` | standard | GPS again, but 16.16 fixed-point — the lossy form ffmpeg rewrites into |
| `auth` | standard | "author" — Samsung abuses it for the device name, `Galaxy A34 5G` |
| `smta` | Samsung | Samsung meta; nested sub-atoms incl. `mdln` = `SM-A346E` |
| `cami` | Samsung | camera info, `3, 0, 2571, -614, 1.0` — undocumented tuning values |
| `SDLN` | Samsung | `SEQ_PLAY` — playback mode hint |
| `smrd` | Samsung | `TRUEBLUE` — an internal build/codename string |
| `soct` | Samsung | undocumented; appears on newer captures |
| `FIRM`/`LENS`/`CAME`/`SETT`/`HMMT`/`MUID`/`AMBA` | GoPro | firmware, lens profile, camera model, settings, highlight tags, media UID, Ambarella chipset data |
| `CNCV`/`CNDM`/`CNTH` | Canon | codec version, metadata, and a JPEG thumbnail (`CNTH` was 65 KB of your 65.6 KB graft) |

Most are undocumented — reverse-engineered at best. Their *meaning* doesn't matter for preservation; copying the bytes verbatim is both sufficient and safer than trying to interpret them.

## `CNDB`

Canon's outlier. It isn't in `moov` at all — it's nested inside that top-level **`skip`** box sitting at the very end of the file:

```
skip at 163356912, size 4212
  └── CNDB  size 4204
```

`skip` (like `free`) officially means "padding, ignore me," so Canon is smuggling ~4 KB of proprietary data past every generic tool. The payload looked like a long run of repeating 4-byte records (`\x0b\xdaQ\x03` …) — plausibly per-frame or per-GOP recording data, though it's undocumented.

The saving grace: because it's a self-contained box positioned *after* `mdat`, nothing references it by offset and nothing it contains points elsewhere. Appending it to the end of the transcoded file preserves it with zero risk — no offset arithmetic, unlike the `moov` surgery.

That property is precisely why Samsung's `sefd` trailer is excluded: it's *also* a trailing box, but its internals are offset-based, so a blind copy could produce a file that parses fine while pointing at the wrong bytes.
