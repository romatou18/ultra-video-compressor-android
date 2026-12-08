#!/usr/bin/env python3
"""
vidshrink -- recompress old videos (Canon MOV/AVI, camcorder MTS/MPG, old-phone
3GP, DivX/Xvid AVI, WMV...) to HEVC, AV1 or WebM in resumable batches, then
review each result before anything is replaced.

    vidshrink.py scan DIR                       what is there, by codec
    vidshrink.py new DIR --min-size 20M         create a batch (prints its id)
    vidshrink.py run JOB                        encode; Ctrl-C stops, re-run resumes
    vidshrink.py review JOB                     decide per file
    vidshrink.py apply JOB                      carry out the decisions
    vidshrink.py list | status JOB | forget JOB | encoders

The GUI wizard (vidshrink_gui.py) drives the same engine and the same job files,
so a batch started in one can be finished in the other.
"""

import argparse
import os
import signal
import sys
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import vidshrink_core as core


def need_ffmpeg():
    problem = core.ffmpeg_problem()
    if problem:
        raise SystemExit(problem + "\n(set VIDSHRINK_FFMPEG_DIR to the folder holding "
                                   "ffmpeg and ffprobe)")


def select(infos, min_size, codecs, include_efficient):
    out = []
    for i in infos:
        if i["size"] < min_size:
            continue
        if codecs and i["vcodec"] not in codecs:
            continue
        if not codecs and not include_efficient and i["vcodec"] in core.EFFICIENT_CODECS:
            continue
        out.append(i)
    return out


def do_scan(root, recursive=True, verbose=False):
    def prog(done, total, rel):
        print(f"\r  analysing {done}/{total} ", end="", flush=True)
    rep = {}
    infos = core.scan(root, recursive=recursive, progress=prog, report=rep)
    print("\r" + " " * 40 + "\r", end="")
    for line in core.scan_summary(rep, len(infos)):
        print(line)
    if verbose and rep["rejected"]:
        print("\nNot listed:")
        for rel, reason, detail in rep["rejected"]:
            print(f"  {core.REJECT_REASONS[reason]:<45} {rel}  ({detail})")
    print()
    return infos


def print_table(infos):
    for i in infos:
        flags = " interlaced" if i["interlaced"] else ""
        print(f"  {core.human(i['size']):>10}  {core.hms(i['duration']):>8}  "
              f"{i['vcodec']:<10} {i['width']}x{i['height']}@{i['fps']:g}"
              f"  {i['bitrate'] / 1e6:5.1f} Mbps{flags}  {i['rel']}")


def cmd_scan(a):
    need_ffmpeg()
    infos = do_scan(a.dir, not a.no_recursive, verbose=a.list)
    print(f"{len(infos)} video file(s), {core.human(sum(i['size'] for i in infos))}\n")
    for codec, (n, b) in core.summarize(infos).items():
        mark = "  (already efficient)" if codec in core.EFFICIENT_CODECS else ""
        print(f"  {codec:<12} {n:5} files  {core.human(b):>10}  "
              f"{core.CODEC_LABELS.get(codec, '')}{mark}")
    if a.list:
        print()
        print_table(infos)


def cmd_encoders(a):
    need_ffmpeg()
    for codec in ("hevc", "av1", "vp9"):
        avail = core.available_backends(codec)
        print(f"  {codec:<5} " + (", ".join(f"{b} ({core.ENCODERS[(codec, b)]})" for b in avail)
                                  or "none"))
    print(f"  VMAF  {'available' if core.vmaf_available() else 'not in this ffmpeg'}")
    print(f"  discarded originals go to: "
          f"{'the recycle bin' if core.discard_mode() == 'trash' else 'permanent deletion'}")


def cmd_new(a):
    need_ffmpeg()
    target = core.TARGETS[a.target]
    backends = core.available_backends(target["codec"])
    backend = a.encoder
    if backend == "auto":
        backend = backends[0] if backends else "cpu"
    elif backend not in backends:
        raise SystemExit(f"encoder {backend!r} is not usable for {a.target} here "
                         f"(available: {', '.join(backends) or 'none'})")
    infos = select(do_scan(a.dir, not a.no_recursive), core.parse_size(a.min_size),
                   set(a.codecs.split(",")) if a.codecs else None, a.include_efficient)
    if not infos:
        raise SystemExit("nothing matches -- try a lower --min-size or check `scan`")
    settings = {"target": a.target, "backend": backend, "quality": a.quality,
                "quality_value": a.crf, "speed": a.speed, "max_height": a.max_height,
                "deinterlace": not a.no_deinterlace, "audio_kbps": a.audio_kbps,
                "measure_vmaf": not a.no_vmaf, "min_saving": a.min_saving, "retries": a.retries,
                "parallel": a.parallel, "cpu_threads": a.threads}
    if a.crf is not None:
        settings["quality"] = "custom"
    job = core.Job.create(a.dir, infos, settings, name=a.name, staging_root=a.staging)
    print(f"batch {job.id}: {len(infos)} file(s), {core.human(sum(i['size'] for i in infos))}"
          f" -> {target['label']} with {core.ENCODERS[(target['codec'], backend)]}"
          f" at {core.quality_value(settings)}")
    print(f"staged outputs: {job.data['staging_root']}")
    if a.run:
        run_job(job, a.parallel or None)
    else:
        print(f"start it with:  {os.path.basename(sys.argv[0])} run {job.id}")


def run_job(job, workers=None, threads=None):
    """Encode with a live status line. With two files in flight the line shows
    both (A and B); per-file results print as they finish, named."""
    last = {"len": 0}
    out_lock = threading.Lock()        # events come from up to two worker threads
    flight = {}                        # slot -> [rel, status text]
    batch = {"overall": 0.0, "eta": None, "workers": 1}

    def say(text, newline=False):
        pad = max(0, last["len"] - len(text))
        print("\r" + text + " " * pad, end="\n" if newline else "", flush=True)
        last["len"] = 0 if newline else len(text)

    def status_line():
        eta = f"  ETA {core.hms(batch['eta'])}" if batch["eta"] else ""
        if batch["workers"] == 1:
            st = next(iter(flight.values()), ["", ""])[1]
            return f"   {st}   batch {batch['overall'] * 100:4.1f}%{eta}"
        parts = [f"{'AB'[k]}: {flight[k][1]}" for k in sorted(flight)]
        return "   " + " | ".join(parts) + f" | batch {batch['overall'] * 100:4.1f}%{eta}"

    def name(e):
        return f"{e['rel']}: " if batch["workers"] > 1 else ""

    def on_event(e):
        with out_lock:
            handle(e)

    def handle(e):
        t = e["type"]
        slot = e.get("slot") or 0
        if t == "start":
            batch["workers"] = e.get("workers") or 1
            say(f"{e['todo']} file(s) to encode"
                + (f", {batch['workers']} at a time" if batch["workers"] > 1 else "")
                + (f" on {e['threads']} of {core.cpulimit.total()} CPU threads"
                   if e.get("threads") else "")
                + ". Ctrl-C stops (resume with `run` again)"
                + ("; Ctrl-Z pauses." if os.name != "nt" else "."), True)
        elif t == "item_start":
            flight[slot] = [e["rel"], "starting"]
            tag = f" ({'AB'[slot]})" if batch["workers"] > 1 else ""
            say(f"[{e['n']}/{e['of']}]{tag} {e['rel']}", True)
            say(status_line())
        elif t == "progress":
            if batch["workers"] == 1:
                txt = f"{e['fraction'] * 100:5.1f}%  {e.get('fps') or '?'} fps  {e['speed']:.2f}x"
            else:
                txt = f"{e['fraction'] * 100:3.0f}% {e['speed']:.1f}x"
            flight[slot] = [e["rel"], txt]
            batch["overall"], batch["eta"] = e["overall"], e.get("eta")
            say(status_line())
        elif t == "measuring":
            flight[slot] = [e["rel"], "measuring quality (VMAF)..." if batch["workers"] == 1
                            else "VMAF"]
            say(status_line())
        elif t == "retry":
            say(f"   {name(e)}q{e['q']} gave {core.human(e['out_size'])} of "
                f"{core.human(e['size'])} -- under the minimum saving, retrying at "
                f"q{e['next_q']}", True)
        elif t == "item_done":
            flight.pop(slot, None)
            pct = (1 - e["out_size"] / e["size"]) * 100
            q = f", VMAF {e['vmaf']}" if e.get("vmaf") is not None else ""
            say(f"   {name(e)}done: {core.human(e['size'])} -> {core.human(e['out_size'])} "
                f"({pct:+.0f}% saved{q}, {core.hms(e['secs'])})", True)
        elif t == "item_failed":
            flight.pop(slot, None)
            say(f"   {name(e)}FAILED: {e['error']}", True)
        elif t in ("stopped", "finished"):
            c = e["counts"]
            say(f"{t}: {c['done']} done, {c['failed']} failed, {c['pending']} pending,"
                f" {c['undecided']} awaiting review", True)

    if job.busy_elsewhere():
        raise SystemExit(f"this batch is already running (process {job.lock_holder()})")
    runner = core.Runner(job, on_event, workers=workers, threads=threads)
    failure = []

    def work():
        try:
            runner.run()
        except core.JobBusy as e:
            failure.append(str(e))

    def on_signal(signum, frame):
        raise KeyboardInterrupt

    # A closed terminal (SIGHUP) or `kill` (SIGTERM) stops as cleanly as Ctrl-C.
    for sig in ("SIGTERM", "SIGHUP"):
        if hasattr(signal, sig):
            signal.signal(getattr(signal, sig), on_signal)
    th = threading.Thread(target=work)
    th.start()
    try:
        while th.is_alive():
            th.join(0.3)
    except KeyboardInterrupt:
        with out_lock:
            say("stopping -- files in progress will restart next time", True)
        runner.stop()
        th.join()
    if failure:
        raise SystemExit(failure[0])
    if job.counts()["undecided"]:
        print(f"review with:  {os.path.basename(sys.argv[0])} review {job.id}")


def cmd_run(a):
    need_ffmpeg()
    run_job(core.Job.find(a.job), a.parallel or None, a.threads)


def cmd_list(a):
    jobs = core.Job.list_all()
    if not jobs:
        print("no batches yet")
    for j in jobs:
        c = j.counts()
        print(f"  {j.id}  {j.state():<16} {c['done'] + c['applied']}/{c['total']} encoded"
              f"  {j.data['name']}")


def cmd_status(a):
    j = core.Job.find(a.job)
    c = j.counts()
    src, out = j.totals()
    s = j.settings
    running = j.lock_holder()
    print(f"{j.data['name']}  ({j.id}, {j.state()}"
          + (f", encoding now in process {running}" if running else "") + ")")
    print(f"  source : {j.data['source_root']}")
    print(f"  target : {core.TARGETS[s['target']]['label']} via "
          f"{core.ENCODERS[(core.TARGETS[s['target']]['codec'], s['backend'])]}"
          f" q{core.quality_value(s)} ({s['quality']}), speed {s['speed']},"
          f" {core.parallel_for(s)} file(s) at once")
    print(f"  files  : {c['total']} total, {c['done']} encoded, {c['pending']} pending, "
          f"{c['failed']} failed, {c['applied']} applied, {c['undecided']} undecided")
    if src:
        print(f"  so far : {core.human(src)} -> {core.human(out)} ({(1 - out / src) * 100:.0f}% smaller)")
    for it in j.items:
        if it["status"] == "failed":
            print(f"  failed : {it['rel']}: {it['error']}")


def describe(it):
    i, o = it["info"], it.get("out_info") or {}
    pct = (1 - it["out_size"] / it["size"]) * 100
    q = f"  VMAF {it['vmaf']}" if it.get("vmaf") is not None else ""
    return (f"{it['rel']}\n   {i['vcodec']} {i['width']}x{i['height']} "
            f"{core.human(it['size'])}  ->  {o.get('vcodec', '?')} {o.get('width')}x"
            f"{o.get('height')} {core.human(it['out_size'])}  ({pct:+.0f}% saved){q}")


def not_busy(j):
    if j.busy_elsewhere():
        raise SystemExit(f"this batch is encoding in another process ({j.lock_holder()}); "
                         "stop it first")
    return j


def cmd_review(a):
    j = not_busy(core.Job.find(a.job))
    todo = [it for it in j.items if it["status"] == "done" and not it["applied"]
            and (a.redo or not it["decision"])]
    if not todo:
        print("nothing to review")
        return
    if a.all:
        for it in todo:
            it["decision"] = a.all.replace("-", "_")
        j.save()
        print(f"{len(todo)} file(s) set to {a.all}")
        return
    keys = {"o": "keep_original", "s": "keep_smaller", "b": "keep_both"}
    for it in todo:
        print(describe(it))
        for note in it.get("notes") or []:
            print(f"   note: {note}")
        while True:
            try:
                ans = input("   [o]riginal / [s]maller / [b]oth / [p]lay both / [u]ndecided > ").strip().lower()
            except EOFError:
                ans = "u"
            if ans == "p":
                core.open_in_player(j.src_path(it))
                core.open_in_player(j.staged_path(it))
                continue
            if ans in keys or ans == "u":
                it["decision"] = keys.get(ans)
                j.save()
                break
    print(f"apply with:  {os.path.basename(sys.argv[0])} apply {j.id}")


def cmd_apply(a):
    j = not_busy(core.Job.find(a.job))
    actions, freed = core.plan(j)
    if not actions:
        print("no decisions to apply")
        return
    mode = "delete" if a.delete else core.discard_mode()
    tally = {}
    for _, act in actions:
        tally[act] = tally.get(act, 0) + 1
    print(f"{tally.get('keep_new', 0)} replaced, {tally.get('keep_original', 0)} kept as-is, "
          f"{tally.get('keep_both', 0)} kept both -> frees {core.human(freed)}")
    print("replaced originals go to " + ("the recycle bin" if mode == "trash"
                                          else "PERMANENT DELETION"))
    if not a.yes and input("proceed? [y/N] ").strip().lower() != "y":
        return
    done, errors, freed = core.apply_decisions(j, mode)
    print(f"applied {done}, freed {core.human(freed)}")
    for rel, err in errors:
        print(f"  error: {rel}: {err}")


def cmd_forget(a):
    j = not_busy(core.Job.find(a.job))
    c = j.counts()
    if c["done"] and not a.yes:
        if input(f"{c['done']} encoded file(s) not applied yet will be deleted. "
                 "proceed? [y/N] ").strip().lower() != "y":
            return
    j.delete()
    print(f"forgot {j.id}")
    src = os.path.abspath(j.data["source_root"])
    if os.path.isfile(os.path.join(src, ".phonesync.json")) and not any(
            os.path.abspath(o.data["source_root"]) == src for o in core.Job.list_all()):
        print(f"its local copy of a phone folder is kept: {src}\n"
              f"  delete it with: phonesync.py copies --delete \"{src}\"")


def main():
    p = argparse.ArgumentParser(prog="vidshrink.py", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="analyse a folder")
    s.add_argument("dir")
    s.add_argument("--list", action="store_true", help="also list every file")
    s.add_argument("--no-recursive", action="store_true")
    s.set_defaults(fn=cmd_scan)

    s = sub.add_parser("encoders", help="show usable encoders")
    s.set_defaults(fn=cmd_encoders)

    s = sub.add_parser("new", help="create a batch from a folder")
    s.add_argument("dir")
    s.add_argument("--min-size", default="20M", help="only files at least this big (20M, 500K, 1G)")
    s.add_argument("--codecs", help="only these source codecs, comma-separated (see `scan`)")
    s.add_argument("--include-efficient", action="store_true",
                   help="also take HEVC/AV1/VP9 sources (skipped by default)")
    s.add_argument("--target", choices=list(core.TARGETS), default="hevc")
    s.add_argument("--encoder", choices=["auto", "cpu", "qsv", "nvenc", "vaapi"], default="auto",
                   help="auto = software (smallest files); hardware is faster, files larger")
    s.add_argument("--quality", choices=["high", "balanced", "small"], default="balanced")
    s.add_argument("--crf", type=int, help="explicit quality number on the encoder's own scale")
    s.add_argument("--speed", choices=["fast", "balanced", "thorough"], default="balanced")
    s.add_argument("--max-height", type=int, default=0, help="downscale taller video (0 = keep)")
    s.add_argument("--no-deinterlace", action="store_true")
    s.add_argument("--audio-kbps", type=int, default=160)
    s.add_argument("--min-saving", type=float, default=20,
                   help="re-encode with stronger compression when a file shrinks less than this %%")
    s.add_argument("--retries", type=int, default=2, help="at most this many re-encodes per file")
    s.add_argument("--no-vmaf", action="store_true", help="skip the quality measurement")
    s.add_argument("--name")
    s.add_argument("--staging", help="where encoded files wait for review "
                                     "(default <dir>/.vidshrink/<id>)")
    s.add_argument("--no-recursive", action="store_true")
    s.add_argument("--run", action="store_true", help="start encoding straight away")
    s.add_argument("--parallel", type=int, choices=range(0, core.MAX_PARALLEL + 1), default=0,
                   metavar="N", help="files encoded at once, 1-%d; 0 = automatic "
                   "(%s)" % (core.MAX_PARALLEL, ", ".join(f"{b} {n}" for b, n in core.AUTO_PARALLEL.items())))
    s.add_argument("--threads", type=int, default=0, metavar="N",
                   help="logical CPUs the encoding may use in total, at low priority; "
                        "0 = all but two (%d of %d here)" % (core.cpulimit.default(),
                                                             core.cpulimit.total()))
    s.set_defaults(fn=cmd_new)

    for name, fn, hlp in (("run", cmd_run, "encode (resumes where it stopped)"),
                          ("status", cmd_status, "show a batch"),
                          ("forget", cmd_forget, "delete a batch and its unapplied outputs")):
        s = sub.add_parser(name, help=hlp)
        s.add_argument("job", help="batch id, id prefix or name")
        if name == "forget":
            s.add_argument("--yes", action="store_true")
        if name == "run":
            s.add_argument("--parallel", type=int, choices=range(0, core.MAX_PARALLEL + 1),
                           default=0, metavar="N",
                           help="files at once for this run (default: the batch's setting)")
            s.add_argument("--threads", type=int, default=None, metavar="N",
                           help="CPU threads for this run (default: the batch's setting)")
        s.set_defaults(fn=fn)

    s = sub.add_parser("list", help="list batches")
    s.set_defaults(fn=cmd_list)

    s = sub.add_parser("review", help="decide per encoded file")
    s.add_argument("job")
    s.add_argument("--all", choices=["keep-original", "keep-smaller", "keep-both"],
                   help="set every undecided file at once")
    s.add_argument("--redo", action="store_true", help="also revisit files already decided")
    s.set_defaults(fn=cmd_review)

    s = sub.add_parser("apply", help="carry out the decisions")
    s.add_argument("job")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--delete", action="store_true",
                   help="delete replaced originals instead of using the recycle bin")
    s.set_defaults(fn=cmd_apply)

    a = p.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    if os.name != "nt":
        signal.signal(signal.SIGPIPE, signal.SIG_DFL)
    try:
        a.fn(a)
    except (LookupError, core.JobBusy) as e:
        raise SystemExit(str(e))


if __name__ == "__main__":
    main()
