"""
CPU budget for encodes: run ffmpeg on all but two logical CPUs, at low priority,
so the desktop stays responsive however big the batch.

    threads = cpulimit.resolve(0)          # 0 = automatic: all but two
    cpulimit.limit_current_thread(threads)
    subprocess.run(["ffmpeg", ...])        # inherits the limit

Linux: CPU affinity and the nice value are per-thread attributes, inherited by
every process the thread starts afterwards. Limiting the thread that launches
ffmpeg therefore covers the encoder, its decoder threads and VMAF alike, whatever
thread options each library picks for itself (SVT-AV1 and x265 size their pools
from the machine, not from a thread count), and leaves the rest of the program,
a GUI thread for one, untouched. Elsewhere (Windows) the same limit is applied
to each child process through psutil -- see limit_process().
"""

import os

IS_WINDOWS = os.name == "nt"
NICE = 10            # below normal: interactive programs win any contention


def total():
    return os.cpu_count() or 1


def default():
    """All but two logical CPUs (one whole core on a hyper-threaded CPU)."""
    n = total()
    return n - 2 if n > 4 else max(1, n - 1)


def resolve(threads):
    """threads <= 0 means automatic."""
    threads = int(threads or 0)
    return max(1, min(threads, total())) if threads > 0 else default()


def usable():
    """CPUs the calling thread may run on (after limit_current_thread)."""
    if hasattr(os, "sched_getaffinity"):
        return len(os.sched_getaffinity(0))
    return total()


def _parse_list(text):
    out = set()
    for part in text.strip().split(","):
        if "-" in part:
            a, b = part.split("-")
            out.update(range(int(a), int(b) + 1))
        elif part:
            out.add(int(part))
    return out


def cpus_to_keep(threads, cpus=None):
    """Which logical CPUs to keep. Whole physical cores are dropped from the end
    first, so the CPUs left free are both hyper-threads of one core -- really
    free for the desktop -- not siblings of cores the encoder keeps saturated."""
    cpus = sorted(cpus if cpus is not None else os.sched_getaffinity(0))
    if threads >= len(cpus):
        return set(cpus)
    cores, seen = [], set()
    for c in cpus:
        if c in seen:
            continue
        try:
            with open(f"/sys/devices/system/cpu/cpu{c}/topology/thread_siblings_list") as f:
                group = sorted(_parse_list(f.read()) & set(cpus)) or [c]
        except (OSError, ValueError):
            group = [c]
        seen.update(group)
        cores.append(group)
    keep = list(cpus)
    for group in reversed(cores):
        for c in reversed(group):
            if len(keep) > threads:
                keep.remove(c)
    return set(keep)


def limit_current_thread(threads):
    """Confine the calling thread -- and every process it starts from now on -- to
    `threads` logical CPUs at low priority. True if applied (Linux)."""
    if not hasattr(os, "sched_setaffinity"):
        return False
    try:
        os.sched_setaffinity(0, cpus_to_keep(threads))
    except OSError:
        return False
    try:
        # Linux: PRIO_PROCESS with who=0 is the calling thread, not the process.
        if os.getpriority(os.PRIO_PROCESS, 0) < NICE:
            os.setpriority(os.PRIO_PROCESS, 0, NICE)
    except OSError:
        pass
    return True


def limit_process(pid, threads):
    """The same limit for one child process, where per-thread inheritance is not
    available (Windows). Needs psutil; silently does nothing without it."""
    try:
        import psutil
    except ImportError:
        return False
    try:
        p = psutil.Process(pid)
        p.cpu_affinity(sorted(cpus_to_keep(threads, p.cpu_affinity())))
        p.nice(getattr(psutil, "BELOW_NORMAL_PRIORITY_CLASS", NICE) if IS_WINDOWS else NICE)
    except (psutil.Error, OSError, AttributeError):
        return False
    return True
