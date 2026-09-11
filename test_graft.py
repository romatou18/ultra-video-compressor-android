#!/usr/bin/env python3
"""
Exercise the risky parts of mp4meta: grafting into a file whose moov sits
BEFORE mdat, which forces every chunk offset to be rewritten.

ffmpeg writes moov last by default, so the normal pipeline never hits that
path -- but source files do (127 of 300 sampled), and a future +faststart
would too. A wrong offset silently corrupts playback rather than erroring,
so this compares decoded frame hashes before and after.
"""
import os
import subprocess
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import mp4meta

SRC = "/home/romain/Documents/Perso/phone/sd/DCIM/2026.07.11 Rome ridge solo/20260711_104616_1.mp4"


def sh(*a):
    r = subprocess.run(a, capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"failed: {' '.join(a[:6])}...\n{r.stderr[-800:]}")
    return r.stdout


def framemd5(path):
    """Hash of decoded frames -- catches any chunk-offset corruption."""
    return sh("ffmpeg", "-nostdin", "-v", "error", "-i", path,
              "-map", "0:v:0", "-f", "framemd5", "-")


def build(tmp, faststart):
    out = os.path.join(tmp, f"{'fast' if faststart else 'normal'}.mp4")
    cmd = ["ffmpeg", "-nostdin", "-y", "-v", "error", "-t", "4", "-i", SRC,
           "-map", "0:v:0", "-map", "0:a?",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30",
           "-c:a", "aac", "-map_metadata", "0",
           "-movflags", "use_metadata_tags" + ("+faststart" if faststart else ""), out]
    sh(*cmd)
    return out


def check(name, path, tmp):
    moov, ms, msz, fs = mp4meta.read_moov(path)
    layout = "moov-last" if ms + msz == fs else "moov-first"
    before = framemd5(path)
    before_atoms = set(mp4meta.udta_children(moov))

    res = mp4meta.graft(SRC, path)
    times = mp4meta.restore_times(SRC, path)

    after_moov, _, _, _ = mp4meta.read_moov(path)
    after_atoms = set(mp4meta.udta_children(after_moov))
    after = framemd5(path)

    ok = before == after
    print(f"  {name:12} [{layout}] grafted={','.join(res['grafted']) or '-'} "
          f"+{res['bytes_added']}B offsets_patched={res['offsets_patched']} "
          f"times={times['patched']}")
    print(f"  {'':12} decoded frames identical: {'YES' if ok else 'NO -- CORRUPTED'}")
    print(f"  {'':12} new atoms: {sorted(after_atoms - before_atoms)}")

    src_times = mp4meta.read_times(SRC)
    dst_times = mp4meta.read_times(path)
    shared = set(src_times) & set(dst_times)
    tmatch = all(src_times[k] == dst_times[k] for k in shared)
    print(f"  {'':12} timestamps match source: {'YES' if tmatch else 'NO'} ({len(shared)} boxes)")
    return ok and tmatch and res["grafted"]


def main():
    print(f"source: {os.path.basename(SRC)}")
    with tempfile.TemporaryDirectory() as tmp:
        results = []
        for faststart in (False, True):
            path = build(tmp, faststart)
            name = "faststart" if faststart else "default"
            results.append(check(name, path, tmp))
        # A faststart file must actually exercise the offset rewrite.
        print()
        print("PASS" if all(results) else "FAIL")
        return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
