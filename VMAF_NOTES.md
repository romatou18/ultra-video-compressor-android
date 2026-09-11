# Measuring VMAF on phone video: two traps that return wrong numbers silently

Measured on Romain's library, 2026-09-11, while building the quality gate in
`recompress.py`. Both of these produce *plausible* wrong scores rather than errors, which
is what makes them dangerous: a gate built on them rejects good encodes and you never
find out.

---

## 1. VFR sources need regenerated timestamps

libvmaf pairs the two input streams through ffmpeg's **framesync**, which matches frames
on **timestamp**. Phone video is variable-frame-rate, and a re-encode does not reproduce
the source's exact PTS — so framesync silently pairs the wrong frames.

**Correct:**

```
[0:v]setpts=N/FRAME_RATE/TB[d];[1:v]setpts=N/FRAME_RATE/TB[r];[d][r]libvmaf=model=path=...
```

**Wrong** — `setpts=PTS-STARTPTS`, which preserves the mismatched VFR timestamps.

### Evidence

One paragliding clip, 1280x720, declared 60 fps but actually ~29 fps (heavily VFR).
Its cq24 encode is **provably identical** to the source frame-for-frame — RMSE 0.013–0.032
at every sampled index, where <0.05 means indistinguishable:

| frame | 50 | 100 | 200 | 300 | 400 | 500 | 600 | 700 |
|---|---|---|---|---|---|---|---|---|
| RMSE | .032 | .022 | .017 | .021 | .017 | .016 | .018 | .013 |

Yet:

| setpts | VMAF |
|---|---|
| `PTS-STARTPTS` | **40.17** (median 15.84) |
| `N/FRAME_RATE/TB` | **97.48** |

The file was parked as unacceptable when it was in fact near-perfect.

### How to recognise it

Dump per-frame scores (`log_path=...:log_fmt=json`) and look at the distribution. The
signature is a **bimodal** spread with short alternating runs, not a uniform sag:

```
median 15.84,  min/max 0.00/100.00,  60% of frames < 60,  15% >= 90
bad runs: (2,5) (7,8) (11,16) (19,20) (23,24) (27,28)
```

Frames drift in and out of alignment. A genuinely bad encode degrades smoothly instead.

### Windowing has the same trap

Scoring a segment must select by **frame index**, never by time. On a clip whose true
score is 95.34:

| method | score |
|---|---|
| whole file, uniform PTS | 95.34 |
| `select='between(n,A,B)'` (frame index) | 94.59 |
| `-ss` seek | **21.19** |
| `trim=start=...` filter | **21.19** |

`-ss` lands on different keyframes in each file; `trim` selects by timestamp. Both
mispair. Frame counts matching between source and output is **not** sufficient evidence
of alignment — counts can match while pairing drifts.

---

## 2. `-loglevel error` swallows the score

libvmaf logs the result at **INFO**. With `-loglevel error` the score line never appears
*and ffmpeg still exits 0*, so it reads as "no score available" rather than as a failure.
Use `-loglevel info` and parse `VMAF score: ([0-9.]+)` from stderr.

---

## 3. VMAF under-rates low-light phone footage

VMAF is trained on professionally-shot content. Phone video shot in low light carries
heavy sensor noise; HEVC smooths some of it, and VMAF scores that as damage when
perceptually it is neutral at worst.

| clip | VMAF | adm2 (structure) | vif3 (fine detail) | motion |
|---|---|---|---|---|
| concert, low light | 89.75 | **0.9695** | **0.9751** | 2.29 |
| daylight, clean | 92.03 | 0.9434 | 0.9349 | 15.76 |

The low-light encode preserves **more** structure *and* **more** fine detail, yet scores
lower. The discriminator is `motion`: VMAF applies a stricter standard to low-motion
scenes because there is no motion masking to hide behind.

Confirmed by eye: the 89.75 encode (15.6MB from 140MB) is not visibly worse than its
source. Hence `--vmaf-target 90` rather than 94 for this library. Raise it for clean,
well-lit footage where the metric behaves as designed.

---

## Practical checklist

- [x] `setpts=N/FRAME_RATE/TB` on **both** inputs
- [x] window by `select='between(n,A,B)'`, never `-ss` or `trim`
- [x] `-loglevel info`
- [x] sample from the **middle** — openings are often static and encode easily, biasing
      the score optimistically
- [x] `n_subsample=1`; N=10 was only 1.4x faster (decoding dominates, not scoring) and
      biased **optimistic** by up to +1.4 VMAF, the one direction a gate must not err in
- [x] sanity-check any surprisingly low score against per-frame RMSE before believing it
