#!/usr/bin/env python3
"""
phonesync -- recompress the videos on an Android phone with vidshrink, over adb.

vidshrink_gui.py does all of this itself (Source page -> "Phone over USB").
From a terminal:

    1. pull    copy the videos of a phone folder into a local folder, dates kept
    2. vidshrink on that local folder: encode, review, apply
    3. push    send back only what vidshrink changed, delete the originals those
               replaced, and refresh the phone's media index

    phonesync.py pull DCIM/Camera ~/phone/Camera        # -r for sub-folders
    vidshrink.py new ~/phone/Camera --run ...           # then review + apply
    phonesync.py status ~/phone/Camera                  # what push would do
    phonesync.py push ~/phone/Camera
    phonesync.py copies                                 # local copies left over

Why not mount the phone? KDE's kio-fuse refuses mtp: URLs outright; jmtpfs
mounts it, but every file written through it is dated "now" (MTP cannot set a
date), there is no recycle bin, and its directory cache goes stale after a move
-- vidshrink's apply then believes a file vanished. adb reads and writes files
directly, keeps dates, and can ask Android to re-index a file.

The local folder remembers where each file came from (.phonesync.json). push
changes a phone file only while it is still exactly as pulled (same size and
date), and a new file only lands under a name that is free. Each upload goes to a
hidden temp name first and is moved into place once its byte count matches, so a
pulled cable leaves the phone as it was.
"""

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from vidshrink_core import VIDEO_EXTS, NO_WINDOW, IS_WINDOWS  # noqa: E402

MANIFEST = ".phonesync.json"
# Never fill the phone: MediaProvider and the camera misbehave near 0 bytes free.
PHONE_MARGIN = 300 * 1024 * 1024
# Folders worth offering first, relative to internal storage (shown if present).
COMMON_FOLDERS = ("DCIM/Camera", "DCIM", "Movies", "DCIM/Screen recordings", "Download",
                  "Pictures", "Android/media/com.whatsapp/WhatsApp/Media/WhatsApp Video",
                  "Android/media/org.telegram.messenger/Telegram/Telegram Video",
                  "Telegram/Telegram Video")


class PhoneError(Exception):
    pass


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


def sh(*words):
    """Quote for the device shell: adb joins its arguments with spaces and hands
    them to sh, so a path with a space, quote or $ must be quoted here."""
    return " ".join(shlex.quote(w) for w in words)


def is_video(name):
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


# ---------------------------------------------------------------- adb

_ADB = []


def adb_path():
    """The adb on PATH (the one your shell uses, so its server version matches),
    else the Android SDK's. None if neither exists."""
    if not _ADB:
        cands = [shutil.which("adb")]
        sdk = os.path.join(os.environ.get("LOCALAPPDATA", ""), "Android", "Sdk") if IS_WINDOWS \
            else os.path.expanduser("~/Android/Sdk")
        cands.append(os.path.join(sdk, "platform-tools", "adb.exe" if IS_WINDOWS else "adb"))
        _ADB.append(next((c for c in cands if c and os.path.isfile(c)), None))
    return _ADB[0]


def _run(args, timeout=None):
    exe = adb_path()
    if not exe:
        raise PhoneError("adb not found -- install Android platform-tools "
                         "(Fedora: sudo dnf install android-tools)")
    return subprocess.run([exe] + list(args), capture_output=True, text=True, timeout=timeout,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)


def devices():
    """[(serial, state, model)] -- state 'device' is usable; 'unauthorized' means
    the phone is waiting for you to accept the USB-debugging prompt."""
    r = _run(["devices", "-l"], timeout=30)
    out = []
    for ln in r.stdout.splitlines()[1:]:
        parts = ln.split()
        if len(parts) < 2:
            continue
        model = next((p.split(":", 1)[1].replace("_", " ") for p in parts[2:]
                      if p.startswith("model:")), "")
        out.append((parts[0], parts[1], model))
    return out


class Phone:
    def __init__(self, serial, model=""):
        self.serial, self.model = serial, model

    def adb(self, *args, timeout=None):
        return _run(["-s", self.serial] + list(args), timeout=timeout)

    def shell(self, cmd, timeout=120):
        r = self.adb("shell", cmd, timeout=timeout)
        if r.returncode != 0 and "not found" in r.stderr and "device" in r.stderr:
            raise PhoneError(f"phone {self.serial} disconnected")
        return r.stdout

    def connected(self):
        try:
            return self.adb("get-state", timeout=10).stdout.strip() == "device"
        except (subprocess.TimeoutExpired, PhoneError):
            return False

    def is_dir(self, path):
        return self.shell(f"[ -d {sh(path)} ] && echo Y; true").strip() == "Y"

    def exists(self, path):
        return self.shell(f"[ -e {sh(path)} ] && echo Y; true").strip() == "Y"

    def stat(self, path):
        """(size, mtime) or None if the path is not a regular file."""
        out = self.shell(f"[ -f {sh(path)} ] && stat -c '%s %Y' {sh(path)}; true").split()
        return (int(out[0]), int(out[1])) if len(out) == 2 and out[0].isdigit() else None

    def free(self, path):
        out = self.shell(f"df -k {sh(path)} | tail -1").split()
        try:
            return int(out[3]) * 1024
        except (IndexError, ValueError):
            return None

    def media_scan(self, path):
        # Re-reads a replaced file (new size, codec, duration) and drops the row
        # of a deleted one -- otherwise the Gallery shows stale info or a dead
        # thumbnail until something else triggers a scan.
        self.shell("content call --uri content://media --method scan_file --arg "
                   + shlex.quote(path))

    def playback_profile(self):
        """What this phone's decoders declare they play (playback.py), or None."""
        import playback
        try:
            text = self.shell("dumpsys media.player", timeout=60)
        except (PhoneError, subprocess.TimeoutExpired):
            return None
        return playback.profile_from_dumpsys(self.model or self.serial, text)

    def storages(self):
        """[(label, path)]: internal storage, then any SD card."""
        out = [("Internal storage", "/sdcard")]
        for name in self.shell("ls /storage 2>/dev/null").split():
            if name not in ("emulated", "self") and "-" in name:
                out.append((f"SD card ({name})", f"/storage/{name}"))
        return out

    def list_dirs(self, path):
        out = self.shell(f"find -H {sh(path)} -mindepth 1 -maxdepth 1 -type d 2>/dev/null; true")
        return sorted((os.path.basename(p) for p in out.splitlines()
                       if p and not os.path.basename(p).startswith(".")), key=str.lower)

    def common_folders(self):
        """COMMON_FOLDERS that exist here (absolute paths), plus each SD card's DCIM."""
        cands = [f"/sdcard/{d}" for d in COMMON_FOLDERS]
        cands += [p + sub for _, p in self.storages()[1:] for sub in ("/DCIM/Camera", "/DCIM")]
        script = "; ".join(f"[ -d {sh(c)} ] && echo {sh(c)}" for c in cands) + "; true"
        return [ln for ln in self.shell(script).splitlines() if ln]

    def list_videos(self, root, recursive):
        """{rel: (size, mtime)} for the videos under root (rel uses '/'), hidden
        folders skipped (.thumbnails, .trashed-*, .pending-*: Android's own)."""
        depth = "" if recursive else "-maxdepth 1"
        out = self.shell(f"find -H {sh(root)} {depth} -type f -exec stat -c '%s %Y %n' {{}} + "
                         "2>/dev/null; true", timeout=600)
        found = {}
        prefix = root.rstrip("/") + "/"
        for line in out.splitlines():
            parts = line.split(" ", 2)
            if len(parts) != 3 or not parts[0].isdigit() or not parts[2].startswith(prefix):
                continue
            rel = parts[2][len(prefix):]
            if any(c.startswith(".") for c in rel.split("/")) or not is_video(rel):
                continue
            found[rel] = (int(parts[0]), int(parts[1]))
        return found


def normalize_remote(path):
    path = "/" + path.strip().strip("/") if path.strip().strip("/") else "/sdcard"
    for alias in ("/storage/emulated/0", "/storage/self/primary", "/mnt/sdcard"):
        if path == alias or path.startswith(alias + "/"):
            path = "/sdcard" + path[len(alias):]
    if not path.startswith(("/sdcard", "/storage/")):
        path = "/sdcard" + path            # "DCIM/Camera" means internal storage
    return path


def mirror_path(base, phone, remote_root):
    """<base>/<model>-<serial>/<folder>, the folder as it reads on the phone."""
    root = normalize_remote(remote_root)
    if root == "/sdcard" or root.startswith("/sdcard/"):
        sub = "Internal storage" + root[len("/sdcard"):]
    else:                                  # /storage/XXXX-XXXX/...
        sub = "SD card " + root[len("/storage/"):]
    dev = "-".join(x for x in (phone.model.replace(" ", "_"), phone.serial) if x)
    return os.path.join(base, dev, *sub.split("/"))


# ---------------------------------------------------------------- manifest

def load_manifest(local):
    p = os.path.join(local, MANIFEST)
    if not os.path.exists(p):
        return None
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def save_manifest(local, man):
    p = os.path.join(local, MANIFEST)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(man, f, indent=1, sort_keys=True)
    os.replace(tmp, p)


def _local(local, rel):
    return os.path.join(local, *rel.split("/"))


# ---------------------------------------------------------------- registry
# Every local copy is recorded the moment pull starts filling it, so one left
# behind -- the app closed or crashed before its batch was applied or deleted, or
# the copy base was changed since -- can still be listed and deleted later. The
# copy base folders are searched too (list_copies), for copies made before this
# registry existed or whose record was lost.

_BUSY = set()          # copies a pull or push of this process is working on


class _busy:
    def __init__(self, local):
        self.key = os.path.abspath(local)

    def __enter__(self):
        _BUSY.add(self.key)

    def __exit__(self, *exc):
        _BUSY.discard(self.key)


def is_busy(local):
    return os.path.abspath(local) in _BUSY


def registry_path():
    from vidshrink_core import data_dir
    return os.path.join(os.path.dirname(data_dir()), "phone_copies.json")


def _load_registry():
    try:
        with open(registry_path(), encoding="utf-8") as f:
            return json.load(f).get("copies", {})
    except (OSError, ValueError, AttributeError):
        return {}


def _save_registry(copies):
    from vidshrink_core import atomic_write_json
    atomic_write_json(registry_path(), {"version": 1, "copies": copies})


def register_copy(local, man, base=None):
    copies = _load_registry()
    key = os.path.abspath(local)
    e = copies.get(key, {})
    e.update(serial=man["serial"], model=man.get("model", ""), remote_root=man["remote_root"])
    if base:
        e["base"] = os.path.abspath(base)
    e.setdefault("created", time.strftime("%Y-%m-%d %H:%M"))
    copies[key] = e
    _save_registry(copies)


def unregister_copy(local):
    copies = _load_registry()
    if copies.pop(os.path.abspath(local), None) is not None:
        _save_registry(copies)


def _find_mirrors(base, depth=12):
    """Folders under base holding a manifest (not looking inside one)."""
    base = os.path.abspath(base)
    for d, dirs, names in os.walk(base):
        if MANIFEST in names:
            dirs[:] = []
            yield d
            continue
        if d[len(base):].count(os.sep) >= depth:
            dirs[:] = []
        dirs[:] = [x for x in dirs if not x.startswith(".")]


def _tree_bytes(path):
    """Everything under path: videos, half-pulled .part files, the batches'
    .vidshrink staging (encoded results not applied yet)."""
    total = 0
    for d, _, names in os.walk(path):
        for n in names:
            try:
                total += os.path.getsize(os.path.join(d, n))
            except OSError:
                pass
    return total


def copy_info(local, man=None):
    """What a local copy holds: {"videos", "video_bytes", "bytes", "pending",
    "pending_gain", "sent", "files"}."""
    man = man or load_manifest(local) or {"files": {}}
    n_vid, b_vid = local_bytes(local)
    n_pend, gain = pending(local) if man.get("remote_root") else (0, 0)
    return {"videos": n_vid, "video_bytes": b_vid, "bytes": _tree_bytes(local),
            "pending": n_pend, "pending_gain": gain, "files": len(man["files"]),
            "sent": sum(1 for m in man["files"].values() if m.get("local") is False)}


def list_copies(bases=()):
    """Every local copy known to the registry or found under bases (and under
    the bases of registered copies). Records of copies deleted by hand are
    dropped; copies found but not recorded are recorded. Returns dicts sorted by
    path: {"path", "serial", "model", "remote_root", "base", "created", "damaged",
    + copy_info()}."""
    copies = _load_registry()
    changed = False
    scan = {os.path.abspath(b) for b in bases if b}
    scan |= {e["base"] for e in copies.values() if e.get("base")}
    for b in sorted(scan):
        if not os.path.isdir(b):
            continue
        for p in _find_mirrors(b):
            if p not in copies:
                copies[p] = {"base": b}
                changed = True
    out = []
    for p, e in sorted(copies.items()):
        if not os.path.isfile(os.path.join(p, MANIFEST)):
            del copies[p]
            changed = True
            continue
        try:
            man = load_manifest(p)
            damaged = False
        except (OSError, ValueError):
            man, damaged = None, True
        if man and not all(e.get(k) for k in ("serial", "remote_root")):
            e.update(serial=man["serial"], model=man.get("model", ""),
                     remote_root=man["remote_root"])
            e.setdefault("created", time.strftime(
                "%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(os.path.join(p, MANIFEST)))))
            changed = True
        row = {"path": p, "serial": e.get("serial", ""), "model": e.get("model", ""),
               "remote_root": e.get("remote_root", ""), "base": e.get("base"),
               "created": e.get("created", ""), "damaged": damaged, "busy": p in _BUSY}
        if damaged:
            row.update(videos=len(local_videos(p)), video_bytes=0, bytes=_tree_bytes(p),
                       pending=0, pending_gain=0, files=0, sent=0)
        else:
            row.update(copy_info(p, man))
        out.append(row)
    if changed:
        _save_registry(copies)
    return out


# ---------------------------------------------------------------- pull

def pull(phone, remote_root, local, exts=None, min_size=0, recursive=True,
         on_event=None, cancel=None, base=None):
    """Copy the phone folder's videos into local (dates kept). Resumable: what is
    already here, unchanged on the phone, is not copied again. Local copies whose
    original was deleted on the phone are removed, unless vidshrink changed them.
    local is recorded in the registry (with base, the folder that holds copies)
    before anything is copied.

    Returns {"found", "pulled", "bytes", "skipped", "removed", "conflicts",
             "errors", "cancelled"}.
    """
    with _busy(local):
        return _pull(phone, remote_root, local, exts, min_size, recursive, on_event, cancel, base)


def _pull(phone, remote_root, local, exts, min_size, recursive, on_event, cancel, base):
    on_event = on_event or (lambda e: None)
    root = normalize_remote(remote_root)
    if not phone.is_dir(root):
        raise PhoneError(f"no such folder on the phone: {root}")
    os.makedirs(local, exist_ok=True)
    man = load_manifest(local)
    if man and (man["remote_root"] != root or man["serial"] != phone.serial):
        raise PhoneError(f"{local} already mirrors {man['remote_root']} on {man['serial']}")
    man = man or {"version": 1, "serial": phone.serial, "model": phone.model,
                  "remote_root": root, "files": {}}
    save_manifest(local, man)
    register_copy(local, man, base)
    want = {e.lower() for e in exts} if exts else None

    on_event({"type": "list", "root": root})
    found = phone.list_videos(root, recursive)
    res = {"found": len(found), "pulled": 0, "bytes": 0, "skipped": 0, "done_before": 0,
           "removed": 0, "conflicts": [], "errors": [], "cancelled": False}

    # Deleted on the phone since an earlier pull: drop the copy unless it changed here.
    for rel, m in list(man["files"].items()):
        in_scope = recursive or "/" not in rel
        if not in_scope or rel in found:
            continue
        lp = _local(local, rel)
        if m.get("local") is False:             # already sent back, nothing local left
            del man["files"][rel]
        elif os.path.exists(lp) and os.path.getsize(lp) == m["size"]:
            os.unlink(lp)
            del man["files"][rel]
            res["removed"] += 1
    save_manifest(local, man)

    todo = []
    for rel, (size, mtime) in sorted(found.items()):
        if (want and os.path.splitext(rel)[1].lower() not in want) or size < min_size:
            continue
        known = man["files"].get(rel)
        lp = _local(local, rel)
        if known and (known["size"], known["mtime"]) == (size, mtime):
            # Here already -- or sent back by an earlier batch and its local copy
            # dropped (local: False): either way, not copied again.
            res["done_before" if known.get("local") is False else "skipped"] += 1
            continue
        if known and known.get("local") is False:
            todo.append((rel, size, mtime))     # changed on the phone since: fetch again
            continue
        if known and (not os.path.exists(lp) or os.path.getsize(lp) != known["size"]):
            res["conflicts"].append(rel)        # changed on the phone AND here
            continue
        todo.append((rel, size, mtime))

    need = sum(s for _, s, _ in todo)
    free = shutil.disk_usage(local).free
    if need > free - 1024 ** 3:
        raise PhoneError(f"not enough disk space for the local copy: {human(need)} to copy, "
                         f"{human(free)} free in {local} (keeping 1 GB spare)")

    t0, done = time.time(), 0
    for n, (rel, size, mtime) in enumerate(todo, 1):
        if cancel and cancel.is_set():
            res["cancelled"] = True
            break
        dst = _local(local, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        # Dot-named while in flight: vidshrink never lists a half-copied file.
        part = os.path.join(os.path.dirname(dst), "." + os.path.basename(dst) + ".part")
        proc = subprocess.Popen([adb_path(), "-s", phone.serial, "pull", "-a", f"{root}/{rel}", part],
                                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                                stdin=subprocess.DEVNULL, creationflags=NO_WINDOW)
        while proc.poll() is None:
            if cancel and cancel.is_set():
                proc.terminate()
                proc.wait()
                break
            cur = os.path.getsize(part) if os.path.exists(part) else 0
            rate = (done + cur) / max(time.time() - t0, 0.001)
            on_event({"type": "pull", "n": n, "of": len(todo), "rel": rel, "done": done + cur,
                      "total": need, "rate": rate, "eta": (need - done - cur) / max(rate, 1)})
            time.sleep(0.25)
        err = proc.stderr.read() if proc.stderr else ""
        got = os.path.getsize(part) if os.path.exists(part) else -1
        if cancel and cancel.is_set():
            if os.path.exists(part):
                os.unlink(part)
            res["cancelled"] = True
            break
        if proc.returncode != 0 or got != size:
            if os.path.exists(part):
                os.unlink(part)
            res["errors"].append((rel, err.strip()[:200] or f"got {got} of {size} bytes"))
            if not phone.connected():
                raise PhoneError("the phone was disconnected; plug it back in and try again "
                                 "(files copied so far are kept)")
            continue
        os.utime(part, (mtime, mtime))
        os.replace(part, dst)
        man["files"][rel] = {"size": size, "mtime": mtime}
        save_manifest(local, man)
        done += size
        res["pulled"] += 1
        res["bytes"] = done
    return res


# ---------------------------------------------------------------- push

def local_videos(local):
    out = set()
    for d, dirs, names in os.walk(local):
        dirs[:] = [x for x in dirs if not x.startswith(".")]   # .vidshrink staging
        for n in names:
            if not n.startswith(".") and is_video(n):
                out.add(os.path.relpath(os.path.join(d, n), local).replace(os.sep, "/"))
    return out


def plan(local, man=None):
    """[(action, original_rel, local_rel)]:
       replace  same name, new content        -> overwrite the phone file
       rename   original gone, one new file with its stem (X.MOV -> X.mp4)
                                              -> upload, then delete the original
       new      a video that was never on the phone (vidshrink "keep both")
       missing  deleted here, nothing replaced it -> left alone on the phone
    """
    man = man or load_manifest(local)
    if not man:
        return []
    files = man["files"]
    fresh = sorted(local_videos(local) - set(files))
    by_stem = {}
    for r in fresh:
        by_stem.setdefault((os.path.dirname(r), os.path.splitext(os.path.basename(r))[0].lower()),
                           []).append(r)
    acts, claimed = [], set()
    for rel, m in sorted(files.items()):
        p = _local(local, rel)
        if m.get("local") is False and not os.path.exists(p):
            continue                            # on the phone, local copy dropped
        if os.path.exists(p):
            if os.path.getsize(p) != m["size"]:
                acts.append(("replace", rel, rel))
            continue
        key = (os.path.dirname(rel), os.path.splitext(os.path.basename(rel))[0].lower())
        cands = [c for c in by_stem.get(key, []) if c not in claimed]
        if len(cands) == 1:
            acts.append(("rename", rel, cands[0]))
            claimed.add(cands[0])
        else:
            acts.append(("missing", rel, None))
    acts += [("new", None, r) for r in fresh if r not in claimed]
    return acts


def drop_synced(local, rels=None):
    """Delete local copies that are identical to the phone's file (same size as
    the manifest records), keeping the manifest entry marked local: False so a
    later pull does not copy them again. rels limits it to those files; None
    means every file in sync. A file still waiting to be pushed differs in size
    and is kept. Returns (files, bytes) freed."""
    man = load_manifest(local)
    if not man:
        return 0, 0
    n, freed = 0, 0
    for rel in (sorted(man["files"]) if rels is None else rels):
        m = man["files"].get(rel)
        lp = _local(local, rel)
        if not m or m.get("local") is False or not os.path.isfile(lp) \
                or os.path.getsize(lp) != m["size"]:
            continue
        os.unlink(lp)
        m["local"] = False
        n, freed = n + 1, freed + m["size"]
    save_manifest(local, man)
    for d, dirs, files in sorted(os.walk(local), key=lambda x: -len(x[0])):
        if d != local and not dirs and not files:   # sub-folders emptied by the drop
            try:
                os.rmdir(d)
            except OSError:
                pass
    return n, freed


def remove_mirror(local, base=None):
    """Delete a whole local copy -- only a folder this module filled (it holds the
    manifest) -- then the <phone>/<storage>/... folders it leaves empty, never
    base itself. Nothing on the phone changes. Returns bytes freed."""
    if not os.path.isfile(os.path.join(local, MANIFEST)):
        return 0
    size = _tree_bytes(local)
    shutil.rmtree(local, ignore_errors=True)
    if not os.path.exists(local):
        unregister_copy(local)
    base = os.path.abspath(base or local)
    parent = os.path.dirname(os.path.abspath(local))
    while parent.startswith(base + os.sep):
        try:
            os.rmdir(parent)
        except OSError:
            break
        parent = os.path.dirname(parent)
    return size


def local_bytes(local):
    """(files, bytes) of the videos still held locally."""
    vids = local_videos(local)
    return len(vids), sum(os.path.getsize(_local(local, r)) for r in vids)


def pending(local):
    """(count, bytes_saved) of the changes push would send."""
    man = load_manifest(local)
    if not man:
        return 0, 0
    n, gain = 0, 0
    for act, orig, new in plan(local, man):
        if act != "missing":
            n += 1
            gain += (man["files"][orig]["size"] if orig else 0) - os.path.getsize(_local(local, new))
    return n, gain


def check_playable(path):
    """vidshrink verified it already; this only refuses to upload something that
    no longer opens (truncated by a crash, a stray non-video)."""
    from vidshrink_core import tool
    r = subprocess.run([tool("ffprobe"), "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=codec_name:format=duration", "-of", "json", path],
                       capture_output=True, text=True, creationflags=NO_WINDOW)
    try:
        j = json.loads(r.stdout)
        return bool(j["streams"]) and float(j["format"]["duration"]) > 0
    except (ValueError, KeyError, TypeError):
        return False


def upload(phone, local_file, dest, mtime, overwrite):
    """Put local_file on the phone at dest, carrying mtime. Returns an error or None."""
    rdir, base = dest.rsplit("/", 1)
    # Leading dot: MediaProvider does not index dotfiles, so a half-pushed temp
    # never shows up in the Gallery.
    tmp = f"{rdir}/.{base}.phonesync.tmp"
    size = os.path.getsize(local_file)
    r = phone.adb("push", local_file, tmp)
    st = phone.stat(tmp)
    if r.returncode != 0 or not st or st[0] != size:
        phone.shell(f"rm -f {sh(tmp)}")
        return f"upload failed: {r.stderr.strip()[:200] or f'{st and st[0]} of {size} bytes'}"
    # `touch -d @epoch`, never `touch -t`: toybox applies the CURRENT UTC offset to
    # -t, so dates from the other DST phase would land an hour out.
    phone.shell(f"touch -d @{int(mtime)} {sh(tmp)}")
    flag = "-f" if overwrite else "-n"
    mv = phone.shell(f"mv {flag} {sh(tmp)} {sh(dest)}; [ -e {sh(tmp)} ] || echo MOVED")
    st = phone.stat(dest)
    if mv.strip() != "MOVED" or not st or st[0] != size:
        phone.shell(f"rm -f {sh(tmp)}")
        return "could not move into place (name taken?)"
    return None


def clean_temps(phone, root):
    """Delete upload temps (.<name>.phonesync.tmp) a pulled cable or a crash left
    under root. Hidden, so the Gallery never showed them; they only took space."""
    phone.shell(f"find -H {sh(root)} -type f -name '.*.phonesync.tmp' -exec rm -f {{}} + "
                "2>/dev/null; true", timeout=600)


def push(local, on_event=None, cancel=None, serial=None):
    """Send what vidshrink changed in local back to the phone it came from.
    Returns {"done", "of", "freed", "errors": [(rel, why)], "missing": [rel],
             "stopped": reason or None, "sent": [local rel now on the phone]}."""
    with _busy(local):
        return _push(local, on_event, cancel, serial)


def _push(local, on_event, cancel, serial):
    on_event = on_event or (lambda e: None)
    man = load_manifest(local)
    if not man:
        raise PhoneError(f"{local} is not a phone copy (no {MANIFEST})")
    root = man["remote_root"]
    acts = plan(local, man)
    work = [x for x in acts if x[0] != "missing"]
    res = {"done": 0, "of": len(work), "freed": 0, "errors": [], "sent": [],
           "missing": [o for a, o, _ in acts if a == "missing"], "stopped": None}
    if not work:
        return res
    phone = Phone(serial or man["serial"], man.get("model", ""))
    if not phone.connected():
        raise PhoneError(f"phone {man.get('model') or ''} ({man['serial']}) is not connected "
                         "over adb -- plug it in, unlock it, and try again")
    clean_temps(phone, root)

    for n, (act, orig, new) in enumerate(work, 1):
        if cancel and cancel.is_set():
            res["stopped"] = "cancelled"
            break
        lp = _local(local, new)
        size = os.path.getsize(lp)
        dest = f"{root}/{new}"
        on_event({"type": "push", "n": n, "of": len(work), "rel": orig or new, "action": act})
        before = man["files"][orig]["size"] if orig else 0
        m = man["files"][orig] if orig else None
        mtime = m["mtime"] if m else int(os.path.getmtime(lp))
        # Already there -- sent before a crash or a pulled cable, but not recorded:
        # the file at dest has exactly this size and the date push gives it.
        landed = phone.stat(dest) == (size, mtime)
        if m and not landed and phone.stat(f"{root}/{orig}") != (m["size"], m["mtime"]):
            res["errors"].append((orig, "changed or gone on the phone since it was copied; "
                                        "left as it is"))
            continue
        if not landed:
            if act != "replace" and phone.exists(dest):
                res["errors"].append((new, f"{dest} already exists on the phone"))
                continue
            if not check_playable(lp):
                res["errors"].append((new, "does not open as a video here; not sent"))
                continue
            free = phone.free(root)
            # A replacement needs room for the new copy before the old one goes.
            if free is not None and size > free - PHONE_MARGIN:
                res["stopped"] = (f"the phone is too full ({human(free)} free) for {new} "
                                  f"({human(size)})")
                break
            err = upload(phone, lp, dest, mtime, overwrite=(act == "replace"))
            if err:
                res["errors"].append((new, err))
                if not phone.connected():
                    res["stopped"] = "the phone was disconnected"
                    break
                continue
        if act == "rename":
            o = root + "/" + orig
            # After a crash the original may be gone already -- or changed since,
            # then it is not ours to delete.
            if m and phone.stat(o) == (m["size"], m["mtime"]):
                gone = phone.shell(f"rm -f {sh(o)}; [ -e {sh(o)} ] || echo GONE").strip() == "GONE"
                if not gone:
                    res["errors"].append((orig, f"{new} is on the phone but {orig} could not "
                                                "be deleted"))
            phone.media_scan(o)
            del man["files"][orig]
        phone.media_scan(dest)
        man["files"][new] = {"size": size, "mtime": int(mtime)}
        save_manifest(local, man)
        res["sent"].append(new)
        res["freed"] += before - size
        res["done"] += 1
    return res


# ---------------------------------------------------------------- CLI

def _pick(serial):
    devs = devices()
    ready = [(s, m) for s, st, m in devs if st == "device"]
    if serial:
        hit = [d for d in ready if d[0] == serial]
        if not hit:
            sys.exit(f"phone {serial} is not connected (or not authorised for adb)")
        return Phone(*hit[0])
    if len(ready) == 1:
        return Phone(*ready[0])
    if not ready:
        hint = (" -- unlock the phone and accept the USB debugging prompt"
                if any(st == "unauthorized" for _, st, _ in devs) else "")
        sys.exit("no phone found over adb" + hint)
    sys.exit("several phones connected; pick one with --serial " + " / ".join(s for s, _ in ready))


def _cli_pull(a):
    phone = _pick(a.serial)
    local = os.path.abspath(os.path.expanduser(a.local))
    if a.dry_run:
        root = normalize_remote(a.remote)
        found = phone.list_videos(root, a.recursive)
        man = load_manifest(local) or {"files": {}}
        todo = [(r, s) for r, (s, t) in sorted(found.items())
                if s >= a.min_mb * 1048576
                and (man["files"].get(r, {}).get("size"), man["files"].get(r, {}).get("mtime")) != (s, t)]
        for r, s in todo:
            print(f"  would pull {r}  {human(s)}")
        print(f"{root}: {len(found)} videos, {len(todo)} to pull ({human(sum(s for _, s in todo))})")
        return

    def ev(e):
        if e["type"] == "pull":
            print(f"\r  [{e['n']}/{e['of']}] {human(e['done'])} of {human(e['total'])} "
                  f"({human(e['rate'])}/s, {int(e['eta'] // 60)}:{int(e['eta'] % 60):02d} left)  ",
                  end="", flush=True)
    try:
        r = pull(phone, a.remote, local, min_size=int(a.min_mb * 1048576),
                 recursive=a.recursive, on_event=ev)
    except PhoneError as e:
        sys.exit(str(e))
    print(f"\n{r['found']} videos on the phone: pulled {r['pulled']} ({human(r['bytes'])}), "
          f"{r['skipped']} already here"
          + (f", {r['done_before']} already sent back" if r["done_before"] else "")
          + (f", {r['removed']} removed (gone from the phone)"
                                            if r["removed"] else ""))
    for rel in r["conflicts"]:
        print(f"  [SKIP] {rel}: changed on the phone since it was pulled, and changed here too")
    for rel, why in r["errors"]:
        print(f"  [ERROR] {rel}: {why}")
    print(f"next: vidshrink on {local}, apply, then: phonesync.py push {shlex.quote(local)}")


def _cli_push(a, dry_run):
    local = os.path.abspath(os.path.expanduser(a.local))
    man = load_manifest(local)
    if not man:
        sys.exit(f"{local} was not filled by `phonesync.py pull` (no {MANIFEST})")
    acts = plan(local, man)
    print(f"{local} -> {man['remote_root']}")
    for act, orig, new in acts:
        if act == "missing":
            print(f"  [LEFT ALONE] {orig}: deleted here without a replacement")
            continue
        size = human(os.path.getsize(_local(local, new)))
        if act == "replace":
            print(f"  replace {orig}  {human(man['files'][orig]['size'])} -> {size}")
        elif act == "rename":
            print(f"  replace {orig}  {human(man['files'][orig]['size'])} -> {new} {size}")
        else:
            print(f"  add     {new}  {size}")
    n, gain = pending(local)
    print(f"{n} change(s), phone space {'freed' if gain >= 0 else 'used'}: {human(abs(gain))}")
    if dry_run:
        return
    if n:
        try:
            r = push(local, serial=a.serial,
                     on_event=lambda e: print(f"  [{e['n']}/{e['of']}] {e['rel']}", flush=True))
        except PhoneError as e:
            sys.exit(str(e))
        for rel, why in r["errors"]:
            print(f"  [NOT DONE] {rel}: {why}")
        if r["stopped"]:
            print(f"  [STOPPED] {r['stopped']}")
        print(f"pushed {r['done']}/{r['of']}, phone space freed: {human(r['freed'])}")
    if getattr(a, "drop_local", False):
        n_drop, b_drop = drop_synced(local)
        print(f"local copies deleted: {n_drop} ({human(b_drop)})")


def batches_using(local):
    """vidshrink batches whose source folder is this local copy."""
    from vidshrink_core import Job
    local = os.path.abspath(local)
    return [j for j in Job.list_all() if os.path.abspath(j.data["source_root"]) == local]


def _cli_copies(a):
    bases = [os.path.expanduser(b) for b in a.base]
    if a.delete:
        local = os.path.abspath(os.path.expanduser(a.delete))
        if not os.path.isfile(os.path.join(local, MANIFEST)):
            sys.exit(f"{local} is not a phone copy (no {MANIFEST})")
        users = batches_using(local)
        if users:
            sys.exit(f"batch \"{users[0].data['name']}\" uses {local}: delete the batch "
                     "(vidshrink.py forget, or the GUI's Batches page) first")
        n_pend, _ = pending(local)
        if n_pend and not a.yes:
            sys.exit(f"{n_pend} result(s) in {local} never reached the phone; send them with "
                     "`phonesync.py push`, or add --yes to delete them anyway")
        print(f"deleted {local} ({human(remove_mirror(local))})")
        return
    rows = list_copies(bases)
    if not rows:
        print("no local copies of phone folders")
        return
    for r in rows:
        users = batches_using(r["path"])
        print(f"{r['model'] or r['serial']}: {r['remote_root']}\n  {r['path']}\n"
              f"  {human(r['bytes'])} -- {r['videos']} video(s) here, {r['sent']} sent back"
              + (f", {r['pending']} NOT SENT yet" if r["pending"] else "")
              + (", manifest unreadable" if r["damaged"] else "")
              + ("\n  used by: " + ", ".join(j.data["name"] for j in users) if users
                 else "\n  no batch uses it"))
    print(f"\ntotal {human(sum(r['bytes'] for r in rows))}; "
          "delete one with: phonesync.py copies --delete <folder>")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("Why not mount")[0].strip(),
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--serial", help="adb serial when several phones are connected")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("pull", help="copy a phone folder's videos here, dates kept")
    p.add_argument("remote", help="phone folder, e.g. DCIM/Camera (relative = internal storage)")
    p.add_argument("local", help="local folder to fill (created if needed)")
    p.add_argument("-r", "--recursive", action="store_true", help="include sub-folders")
    p.add_argument("--min-mb", type=float, default=0, help="skip videos smaller than this")
    p.add_argument("--dry-run", action="store_true", help="list what would be pulled")
    for name, hlp in (("status", "show what push would change (changes nothing)"),
                      ("push", "send vidshrink's results back to the phone")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("local", help="a folder filled by `pull`")
        if name == "push":
            p.add_argument("--dry-run", action="store_true", help="same as status")
            p.add_argument("--drop-local", action="store_true",
                           help="afterwards, delete every local copy identical to the "
                                "phone's file (kept: anything not sent)")
    p = sub.add_parser("copies", help="list the local copies of phone folders (also ones a "
                                      "crash left behind), or delete one")
    p.add_argument("--base", action="append", default=[],
                   help="also search this folder for copies (repeatable)")
    p.add_argument("--delete", metavar="FOLDER", help="delete this local copy (the phone is "
                   "not touched)")
    p.add_argument("--yes", action="store_true", help="delete even if results were never sent")
    a = ap.parse_args()
    if a.cmd == "copies":
        _cli_copies(a)
        return
    if not adb_path():
        sys.exit("adb not found (Fedora: sudo dnf install android-tools)")
    if a.cmd == "pull":
        _cli_pull(a)
    else:
        _cli_push(a, dry_run=(a.cmd == "status" or getattr(a, "dry_run", False)))


if __name__ == "__main__":
    main()
