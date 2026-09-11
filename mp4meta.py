"""
MP4/MOV atom-level metadata preservation.

ffmpeg's mov muxer only re-emits container tags it has an internal mapping for.
Vendor atoms in moov/udta (Samsung smta/cami/auth, GoPro LENS/CAME/HMMT,
Canon CNCV/CNTH, ...) are silently dropped -- they never even surface in
ffprobe output, so the loss is invisible unless you read the boxes directly.

This module grafts those atoms from a source file onto a transcoded output.
"""

import datetime
import os
import shutil
import struct
import tempfile

# Atoms ffmpeg regenerates itself, or that describe the (now different) media.
# Never graft these -- they would duplicate or contradict the new stream.
NEVER_GRAFT = frozenset({"meta", "free", "skip"})

# Atoms that carry GPS. ffmpeg re-encodes the decimal string in '\xa9xyz' as
# 16.16 fixed-point in 'loci', which loses precision (3.84" -> 3.80"). When the
# source has one of these we suppress ffmpeg's own location output and graft
# the original bytes back instead.
GPS_ATOMS = frozenset({"\u00a9xyz", "loci"})

_HDR = struct.Struct(">I4s")


class Box:
    __slots__ = ("start", "size", "type", "hdr_len")

    def __init__(self, start, size, type_, hdr_len):
        self.start, self.size, self.type, self.hdr_len = start, size, type_, hdr_len

    @property
    def end(self):
        return self.start + self.size

    @property
    def payload_start(self):
        return self.start + self.hdr_len

    def __repr__(self):
        return f"<Box {self.type!r} @{self.start} +{self.size}>"


def iter_boxes(buf, start, end):
    """Yield top-level Boxes within buf[start:end]. Tolerates trailing garbage."""
    pos = start
    while pos + 8 <= end:
        size, raw = _HDR.unpack_from(buf, pos)
        hdr = 8
        if size == 1:
            if pos + 16 > end:
                return
            size = struct.unpack_from(">Q", buf, pos + 8)[0]
            hdr = 16
        elif size == 0:
            size = end - pos
        if size < hdr or pos + size > end:
            return
        yield Box(pos, size, raw.decode("latin-1"), hdr)
        pos += size


def find_box(buf, start, end, type_):
    for b in iter_boxes(buf, start, end):
        if b.type == type_:
            return b
    return None


def descend(buf, box, *types):
    """Walk a chain of child box types, e.g. descend(buf, moov, 'trak', 'mdia')."""
    cur = box
    for t in types:
        if cur is None:
            return None
        cur = find_box(buf, cur.payload_start, cur.end, t)
    return cur


def read_moov(path):
    """Return (moov_bytes, moov_start, moov_size, file_size). Reads only moov."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(16)
            if len(hdr) < 8:
                break
            bsize, raw = _HDR.unpack_from(hdr, 0)
            hlen = 8
            if bsize == 1:
                if len(hdr) < 16:
                    break
                bsize = struct.unpack_from(">Q", hdr, 8)[0]
                hlen = 16
            elif bsize == 0:
                bsize = size - pos
            if bsize < hlen:
                break
            if raw == b"moov":
                f.seek(pos)
                return f.read(bsize), pos, bsize, size
            pos += bsize
    raise ValueError(f"no moov atom in {path}")


def udta_children(moov_buf):
    """Map of udta child atom type -> raw bytes (full box incl. header)."""
    moov = Box(0, len(moov_buf), "moov", 8)
    udta = find_box(moov_buf, moov.payload_start, moov.end, "udta")
    if udta is None:
        return {}
    out = {}
    for b in iter_boxes(moov_buf, udta.payload_start, udta.end):
        out.setdefault(b.type, moov_buf[b.start:b.end])
    return out


def top_level_types(path):
    size = os.path.getsize(path)
    types = []
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(16)
            if len(hdr) < 8:
                break
            bsize, raw = _HDR.unpack_from(hdr, 0)
            hlen = 8
            if bsize == 1:
                if len(hdr) < 16:
                    break
                bsize = struct.unpack_from(">Q", hdr, 8)[0]
                hlen = 16
            elif bsize == 0:
                bsize = size - pos
            if bsize < hlen:
                break
            types.append(raw.decode("latin-1"))
            pos += bsize
    return types


def _shift_chunk_offsets(moov, delta, threshold):
    """
    Add `delta` to every stco/co64 entry pointing at or past `threshold`.

    Chunk offsets are absolute file offsets, so growing moov invalidates them
    whenever mdat sits after moov. moov is mutated in place (entries are
    fixed-width, so its size does not change).
    """
    if delta == 0:
        return 0
    root = Box(0, len(moov), "moov", 8)
    patched = 0
    for trak in (b for b in iter_boxes(moov, root.payload_start, root.end) if b.type == "trak"):
        stbl = descend(moov, trak, "mdia", "minf", "stbl")
        if stbl is None:
            continue
        for tbl in iter_boxes(moov, stbl.payload_start, stbl.end):
            if tbl.type not in ("stco", "co64"):
                continue
            wide = tbl.type == "co64"
            base = tbl.payload_start + 4                      # version + flags
            count = struct.unpack_from(">I", moov, base)[0]
            base += 4
            step = 8 if wide else 4
            if base + count * step > tbl.end:
                raise ValueError(f"corrupt {tbl.type}: {count} entries overflow box")
            for i in range(count):
                off = base + i * step
                val = struct.unpack_from(">Q" if wide else ">I", moov, off)[0]
                if val >= threshold:
                    nv = val + delta
                    if not wide and nv > 0xFFFFFFFF:
                        raise ValueError("stco overflow; source needs co64")
                    struct.pack_into(">Q" if wide else ">I", moov, off, nv)
                    patched += 1
    return patched


def _set_box_size(buf, box, new_size):
    if box.hdr_len == 16:
        struct.pack_into(">Q", buf, box.start + 8, new_size)
    else:
        if new_size > 0xFFFFFFFF:
            raise ValueError("box exceeds 32-bit size; 64-bit rewrite not supported")
        struct.pack_into(">I", buf, box.start, new_size)


def graft(src_path, dst_path, dry_run=False):
    """
    Copy vendor udta atoms from src_path into dst_path (modified in place via
    a temp file + atomic rename). src_path is only ever read.

    Returns a dict describing what happened.
    """
    if os.path.realpath(src_path) == os.path.realpath(dst_path):
        raise ValueError("refusing to graft a file onto itself")

    src_moov, _, _, _ = read_moov(src_path)
    src_children = udta_children(src_moov)

    dst_moov, dst_start, dst_size, dst_fsize = read_moov(dst_path)
    dst_children = udta_children(dst_moov)

    donate = {
        t: raw for t, raw in src_children.items()
        if t not in NEVER_GRAFT and t not in dst_children
    }
    result = {
        "grafted": sorted(donate),
        "skipped_present": sorted(t for t in src_children if t in dst_children),
        "skipped_policy": sorted(t for t in src_children if t in NEVER_GRAFT),
        "bytes_added": 0,
        "offsets_patched": 0,
    }
    if not donate or dry_run:
        return result

    payload = b"".join(donate[t] for t in sorted(donate))
    moov = bytearray(dst_moov)
    root = Box(0, len(moov), "moov", 8)
    udta = find_box(moov, root.payload_start, root.end, "udta")

    if udta is None:
        # No udta at all: append a fresh one as the last child of moov.
        blob = struct.pack(">I4s", 8 + len(payload), b"udta") + payload
        moov.extend(blob)
        added = len(blob)
    else:
        # Splice into the existing udta, keeping every other box byte-identical.
        moov[udta.end:udta.end] = payload
        added = len(payload)
        _set_box_size(moov, udta, udta.size + added)

    _set_box_size(moov, root, len(moov))

    # Everything physically after moov shifts down by `added`.
    result["offsets_patched"] = _shift_chunk_offsets(moov, added, dst_start + dst_size)
    result["bytes_added"] = added

    tmp_dir = os.path.dirname(os.path.abspath(dst_path))
    fd, tmp = tempfile.mkstemp(dir=tmp_dir, prefix=".graft-", suffix=".mp4")
    try:
        with os.fdopen(fd, "wb") as out, open(dst_path, "rb") as cur:
            _copy_range(cur, out, 0, dst_start)
            out.write(moov)
            _copy_range(cur, out, dst_start + dst_size, dst_fsize)
        shutil.copystat(dst_path, tmp)
        os.replace(tmp, dst_path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    return result


def _copy_range(fsrc, fdst, start, end, chunk=1 << 20):
    fsrc.seek(start)
    remaining = end - start
    while remaining > 0:
        buf = fsrc.read(min(chunk, remaining))
        if not buf:
            break
        fdst.write(buf)
        remaining -= len(buf)


# ------------------------------------------------------------ track times
#
# mvhd/tkhd/mdhd each store creation+modification time right after the
# version/flags word: 32-bit for version 0, 64-bit for version 1. ffmpeg
# rewrites every track's dates from the global mvhd value, which discards the
# per-track times (Samsung writes wall-clock local time there, so the source
# value is not recoverable from mvhd). These are fixed-width fields, so they
# can be patched without moving a single byte.

_TIME_BOXES = ("mvhd", "tkhd", "mdhd")


def _time_slot(buf, box):
    """(offset_of_creation_time, field_width) for an mvhd/tkhd/mdhd box."""
    version = buf[box.payload_start]
    width = 8 if version == 1 else 4
    return box.payload_start + 4, width


def _get_times(buf, box):
    off, width = _time_slot(buf, box)
    fmt = ">Q" if width == 8 else ">I"
    return (struct.unpack_from(fmt, buf, off)[0],
            struct.unpack_from(fmt, buf, off + width)[0])


def _set_times(buf, box, times):
    off, width = _time_slot(buf, box)
    fmt = ">Q" if width == 8 else ">I"
    lim = (1 << (width * 8)) - 1
    struct.pack_into(fmt, buf, off, min(times[0], lim))
    struct.pack_into(fmt, buf, off + width, min(times[1], lim))


def _time_boxes(buf):
    """Yield ('mvhd'|'tkhd'|'mdhd', track_index, Box) in track order."""
    root = Box(0, len(buf), "moov", 8)
    mvhd = find_box(buf, root.payload_start, root.end, "mvhd")
    if mvhd is not None:
        yield "mvhd", -1, mvhd
    idx = 0
    for trak in (b for b in iter_boxes(buf, root.payload_start, root.end) if b.type == "trak"):
        tkhd = find_box(buf, trak.payload_start, trak.end, "tkhd")
        if tkhd is not None:
            yield "tkhd", idx, tkhd
        mdhd = descend(buf, trak, "mdia", "mdhd")
        if mdhd is not None:
            yield "mdhd", idx, mdhd
        idx += 1


def read_times(path):
    moov, _, _, _ = read_moov(path)
    return {(kind, i): _get_times(moov, b) for kind, i, b in _time_boxes(moov)}


def restore_times(src_path, dst_path):
    """
    Copy mvhd/tkhd/mdhd creation+modification times from src to dst.

    Tracks are matched by order. Nothing changes size, so dst's moov is
    overwritten in place.
    """
    src_times = read_times(src_path)
    dst_moov, dst_start, dst_size, _ = read_moov(dst_path)
    moov = bytearray(dst_moov)

    patched, missing = 0, []
    for kind, i, box in _time_boxes(moov):
        want = src_times.get((kind, i))
        if want is None:
            missing.append(f"{kind}[{i}]")
            continue
        if _get_times(moov, box) != want:
            _set_times(moov, box, want)
            patched += 1

    if patched:
        with open(dst_path, "r+b") as f:
            f.seek(dst_start)
            f.write(moov)
    return {"patched": patched, "unmatched": missing}


# --------------------------------------------------------- top-level trailers
#
# Some vendors hide metadata in self-contained top-level boxes rather than in
# moov/udta: Canon puts CNDB inside a 'skip' box at EOF, XMP lives in a 'uuid'
# box. ffmpeg drops both. They reference nothing by absolute offset, so
# appending them to the output is safe -- unlike moov surgery, nothing moves.
#
# Samsung's 'sefd' trailer is deliberately excluded: its internal structure is
# offset-based and a blind copy could produce a file that parses but lies.
# Losing it is reported by verification instead of being silently mishandled.

TRAILER_GRAFT = frozenset({"skip", "uuid"})


def _top_level(path):
    """[(start, size, type)] for every top-level box."""
    size = os.path.getsize(path)
    out = []
    with open(path, "rb") as f:
        pos = 0
        while pos + 8 <= size:
            f.seek(pos)
            hdr = f.read(16)
            if len(hdr) < 8:
                break
            bsize, raw = _HDR.unpack_from(hdr, 0)
            hlen = 8
            if bsize == 1:
                if len(hdr) < 16:
                    break
                bsize = struct.unpack_from(">Q", hdr, 8)[0]
                hlen = 16
            elif bsize == 0:
                bsize = size - pos
            if bsize < hlen:
                break
            out.append((pos, bsize, raw.decode("latin-1")))
            pos += bsize
    return out


def _holds_boxes(blob):
    """True if blob looks like nested boxes rather than plain zero padding."""
    if len(blob) < 8:
        return False
    sz, raw = _HDR.unpack_from(blob, 0)
    return 8 <= sz <= len(blob) and all(32 <= c < 127 for c in raw)


def trailer_boxes(path):
    """Self-contained top-level boxes worth carrying across a transcode."""
    found = {}
    with open(path, "rb") as f:
        for start, size, typ in _top_level(path):
            if typ not in TRAILER_GRAFT or typ in found:
                continue
            f.seek(start)
            blob = f.read(size)
            if typ == "skip" and not _holds_boxes(blob[8:]):
                continue          # genuine padding, nothing to preserve
            found[typ] = blob
    return found


def graft_trailers(src_path, dst_path):
    """Append src's trailer boxes to dst if dst does not already have them."""
    src_boxes = trailer_boxes(src_path)
    present = {t for _, _, t in _top_level(dst_path)}
    donate = {t: b for t, b in src_boxes.items() if t not in present}
    if donate:
        with open(dst_path, "ab") as f:
            for t in sorted(donate):
                f.write(donate[t])
    return {"grafted": sorted(donate),
            "bytes_added": sum(len(b) for b in donate.values())}


# ------------------------------------------------------------ stamping dates
#
# MP4 stores times as seconds since 1904-01-01. The spec says UTC, but phones
# routinely write local wall-clock time, and exiftool displays the stored value
# without conversion. A filename like 20240121_093426 is local wall clock, so
# it is stamped verbatim -- what you see in the name is what tools will show.

MP4_EPOCH = datetime.datetime(1904, 1, 1, tzinfo=datetime.timezone.utc)


def to_mp4_time(dt):
    """Seconds since the MP4 epoch for a naive wall-clock datetime."""
    return int((dt.replace(tzinfo=datetime.timezone.utc) - MP4_EPOCH).total_seconds())


def from_mp4_time(secs):
    return MP4_EPOCH + datetime.timedelta(seconds=secs)


def dates_missing(path):
    """
    True when the container has no usable creation date.

    A re-encode that dropped metadata leaves these at 0 (rendered by exiftool
    as 0000:00:00 00:00:00).
    """
    times = read_times(path)
    created = [c for (kind, _), (c, _) in times.items() if kind == "mvhd"]
    if not created:
        return True
    return all(c == 0 for c in created)


def stamp_times(path, secs, only_missing=True):
    """
    Write creation+modification = secs into every mvhd/tkhd/mdhd.

    Fixed-width fields, so nothing moves and no offset needs fixing. With
    only_missing set, a box that already holds a nonzero time is left alone --
    which makes the operation idempotent and safe to re-run.
    """
    moov_bytes, start, size, _ = read_moov(path)
    moov = bytearray(moov_bytes)
    patched = 0
    for _, _, box in _time_boxes(moov):
        cur = _get_times(moov, box)
        if only_missing and cur[0] != 0:
            continue
        _set_times(moov, box, (secs, secs))
        patched += 1
    if patched:
        with open(path, "r+b") as f:
            f.seek(start)
            f.write(moov)
    return patched
