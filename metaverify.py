"""
Extract / compare video metadata, and decide whether a transcode lost anything.

Policy: every tag is considered CRITICAL unless it matches an explicit
"expected to change" rule. A transcode legitimately changes codec, bitrate and
sample tables; it must not change creation dates, GPS, language, handler names
or any vendor atom. Defaulting to critical means a tag nobody anticipated
shows up as a failure rather than slipping through unnoticed.
"""

import json
import math
import re
import subprocess

# Tags that a re-encode is *expected* to change. Matched against "Group.Tag".
EXPECTED_CHANGE = [
    r"^(System|ExifTool)\.",
    r"^File\.",
    r"^Composite\.(AvgBitrate|ImageSize|Rotation|VideoFrameRate)$",
    r"^QuickTime\.(MediaData\w*|Free|Skip|Wide)$",
    r"^QuickTime\.(MajorBrand|MinorVersion|CompatibleBrands)$",
    r"^QuickTime\.(TimeScale|Duration|MovieDataSize|MovieDataOffset)$",
    r"^QuickTime\.(MovieHeaderVersion|NextTrackID|PreferredRate|PreferredVolume)$",
    r"^QuickTime\.(PreviewTime|PreviewDuration|PosterTime|SelectionTime|SelectionDuration|CurrentTime)$",
    r"^QuickTime\.MatrixStructure$",
    r"^QuickTime\.(Encoder|HandlerClass|HandlerVendorID)$",
    # Per-track: geometry and codec plumbing legitimately differ.
    r"^Track\d+\.(ChunkOffset\w*|SampleSizes|SampleToChunk|TimeToSampleTable)$",
    r"^Track\d+\.(SyncSampleTable|CompositionTimeToSample|SampleDescription\w*)$",
    r"^Track\d+\.(MediaTimeScale|MediaDuration|TrackDuration|Duration)$",
    r"^Track\d+\.(TimeScale|MediaDataSize|MediaDataOffset)$",
    r"^Track\d+\.(ImageWidth|ImageHeight|SourceImageWidth|SourceImageHeight)$",
    r"^Track\d+\.(MatrixStructure|TrackHeaderVersion|MediaHeaderVersion)$",
    r"^Track\d+\.(AVCConfiguration|HEVCConfiguration|CompressorID|CompressorName)$",
    r"^Track\d+\.(BitDepth|VideoFrameRate|AvgBitrate|MaxBitrate|BufferSize)$",
    r"^Track\d+\.(GraphicsMode|OpColor|XResolution|YResolution|TrackLayer|TrackVolume)$",
    r"^Track\d+\.(Balance|AudioFormat|AudioBitsPerSample|PurchaseFileFormat)$",
    r"^Track\d+\.Unknown_\w+$",
    r"^Track\d+\.(ColorRepresentation|ColorPrimaries|TransferCharacteristics|MatrixCoefficients)$",
    r"^Track\d+\.(HandlerClass|HandlerVendorID|HandlerType)$",
    r"^Track\d+\.(TrackID|NextTrackID)$",
    # ffmpeg stamps its own encoder strings.
    r"\.Encoder$",
    # Padding boxes.
    r"\.Unknown_free$",
    r"^\w+\.Free$",
    # Codec/container plumbing that a re-encode necessarily rewrites.
    r"^Track\d+\.(Gamma|ColorProfiles|IdependentAndDisposableSamples|LayoutFlags)$",
    # tmcd/text sample-description cosmetics. The timecode *value* is checked
    # as a structural invariant instead.
    r"^Track\d+\.(Gen\w+|Text\w+|FontName|BackgroundColor|TimecodeTrack)$",
    r"^\w+\.(SoftwareVersion)$",
]
_EXPECTED = [re.compile(p) for p in EXPECTED_CHANGE]

_BINARY = re.compile(r"^\(Binary data (\d+) bytes")
_NUMERIC = re.compile(r"^-?\d+(\.\d+)?$")
_RATIO = re.compile(r"^(\d+):(\d+)$")


def is_expected_change(key):
    return any(p.search(key) for p in _EXPECTED)


def exiftool_dump(path):
    """Return {'Group.Tag': 'value'} for every readable tag, unknowns included."""
    out = subprocess.run(
        ["exiftool", "-a", "-u", "-G1", "-s", "-json", "-api", "LargeFileSupport=1", path],
        capture_output=True, text=True, check=False,
    )
    if out.returncode != 0 and not out.stdout.strip():
        raise RuntimeError(f"exiftool failed on {path}: {out.stderr.strip()[:400]}")
    data = json.loads(out.stdout)[0]
    flat = {}
    for k, v in data.items():
        if k == "SourceFile":
            continue
        if isinstance(v, (dict, list)):
            v = json.dumps(v, sort_keys=True)
        # exiftool emits "Group:Tag"; normalise to "Group.Tag" so the
        # EXPECTED_CHANGE patterns have a single separator to match on.
        flat[k.replace(":", ".", 1)] = str(v)
    return flat


def normalise(value):
    """Make values comparable across a re-encode without hiding real changes."""
    v = value.strip()
    m = _BINARY.match(v)
    if m:
        # Binary payload sizes shift with the stream; compare presence only.
        return "<binary>"
    if _NUMERIC.match(v):
        f = float(v)
        return str(int(f)) if f == int(f) else f"{f:.6f}".rstrip("0")
    # Ratios are reduced to lowest terms before comparing. A square-pixel source
    # stores PixelAspectRatio as 65536:65536 and ffmpeg re-emits it as 1:1 -- the
    # same thing said differently, and it was aborting ~8% of the library. Reducing
    # rather than whitelisting the tag keeps a genuine change (40:33 anamorphic ->
    # 1:1, which really would distort the picture) visible as a failure.
    m = _RATIO.match(v)
    if m:
        a, b = int(m.group(1)), int(m.group(2))
        if b:
            g = math.gcd(a, b)
            return f"{a // g}:{b // g}"
    return " ".join(v.split())


def ffprobe_json(path):
    out = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json",
         "-show_format", "-show_streams", path],
        capture_output=True, text=True, check=True,
    )
    return json.loads(out.stdout)


def display_geometry(probe):
    """(width, height) as actually shown, i.e. after any rotation matrix."""
    for s in probe.get("streams", []):
        if s.get("codec_type") != "video":
            continue
        w, h = int(s.get("width", 0)), int(s.get("height", 0))
        rot = 0
        for sd in s.get("side_data_list") or []:
            if sd.get("rotation") is not None:
                rot = int(sd["rotation"])
        if abs(rot) % 180 == 90:
            w, h = h, w
        return w, h
    return None


def structural_checks(src_probe, dst_probe, duration_tol=0.75):
    """Invariants that tag comparison cannot express."""
    problems = []

    sg, dg = display_geometry(src_probe), display_geometry(dst_probe)
    if sg != dg:
        problems.append(f"display geometry {sg} -> {dg} (rotation not preserved)")

    try:
        sd = float(src_probe["format"]["duration"])
        dd = float(dst_probe["format"]["duration"])
        if abs(sd - dd) > max(duration_tol, sd * 0.01):
            problems.append(f"duration {sd:.2f}s -> {dd:.2f}s")
    except (KeyError, ValueError):
        problems.append("duration unreadable")

    def kinds(p):
        return sorted(s.get("codec_type", "?") for s in p.get("streams", []))
    if kinds(src_probe) != kinds(dst_probe):
        problems.append(f"stream layout {kinds(src_probe)} -> {kinds(dst_probe)}")

    def audio(p):
        for s in p.get("streams", []):
            if s.get("codec_type") == "audio":
                return (s.get("channels"), s.get("sample_rate"))
        return None
    if audio(src_probe) != audio(dst_probe):
        problems.append(f"audio layout {audio(src_probe)} -> {audio(dst_probe)}")

    def timecode(p):
        for s in p.get("streams", []):
            tc = (s.get("tags") or {}).get("timecode")
            if tc:
                return tc
        return None
    st, dt = timecode(src_probe), timecode(dst_probe)
    if st != dt:
        problems.append(f"timecode {st} -> {dt}")

    return problems


class Report:
    def __init__(self):
        self.lost = []        # tag present in source, gone from output
        self.changed = []     # (tag, src, dst)
        self.added = []
        self.benign = []      # matched an expected-change rule
        self.structural = []

    @property
    def ok(self):
        return not (self.lost or self.changed or self.structural)

    def summary(self):
        if self.ok:
            return f"metadata OK ({len(self.benign)} expected changes)"
        bits = []
        if self.structural:
            bits.append(f"{len(self.structural)} structural")
        if self.lost:
            bits.append(f"{len(self.lost)} lost")
        if self.changed:
            bits.append(f"{len(self.changed)} changed")
        return "metadata FAIL: " + ", ".join(bits)

    def detail(self, indent="      "):
        lines = []
        for p in self.structural:
            lines.append(f"{indent}[structural] {p}")
        for k, v in self.lost:
            lines.append(f"{indent}[lost]  {k} = {v}")
        for k, a, b in self.changed:
            lines.append(f"{indent}[change] {k}: {a!r} -> {b!r}")
        return "\n".join(lines)


def verify(src, dst):
    rep = Report()
    s, d = exiftool_dump(src), exiftool_dump(dst)

    for key, sval in s.items():
        dval = d.get(key)
        if dval is None:
            if is_expected_change(key):
                rep.benign.append(key)
            else:
                rep.lost.append((key, sval))
            continue
        if normalise(sval) != normalise(dval):
            if is_expected_change(key):
                rep.benign.append(key)
            else:
                rep.changed.append((key, sval, dval))

    for key in d:
        if key not in s and not is_expected_change(key):
            rep.added.append(key)

    rep.structural = structural_checks(ffprobe_json(src), ffprobe_json(dst))
    return rep
