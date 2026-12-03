#!/usr/bin/env python3
"""
Task 2 - Memory bandwidth & cache contention under weak scaling.

Kernel : every worker owns a private array('Q') of M1 64-bit integers (working set
         far larger than the M2 per-cluster L2) and performs 40 passes of
         pseudo-random-stride read-modify-write (64-bit hash mix) over it.
Scaling: total footprint p * M1, p in {1, 2, 4, 8}, 2 trials each.
         There is no algorithmic serial work (alpha_p ~ 0), so any growth of
         Tp(p*M1) comes from shared SLC/DRAM bandwidth and scheduler contention.
Output : logs/task2.jsonl  (+ git commit)

Usage  : python3 task2_membw.py           # full run (~22 min)
         python3 task2_membw.py --quick
"""
import argparse
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import random
import resource
import subprocess
import sys
import time
from array import array
from concurrent.futures import ProcessPoolExecutor

TASK = "task2"
P_LIST = [1, 2, 4, 8]
TRIALS = 2
PASSES = 40
T1_TARGET_S = 150.0
MEM_FRACTION_AT_PMAX = 0.40      # p=8 footprint may use at most 40% of physical RAM
MASK64 = (1 << 64) - 1
GOLD = 0x9E3779B97F4A7C15


# =========================================================================
# Telemetry helpers (identical block in every task script)
# =========================================================================
def login_name():
    try:
        return os.getlogin()
    except OSError:
        return os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"


def machine_seed_hex(worker_id):
    ident = f"{os.uname().nodename}:{login_name()}:{worker_id}"
    return hashlib.sha256(ident.encode()).hexdigest()


def _maxrss_bytes(ru):
    # macOS reports ru_maxrss in bytes, Linux in kilobytes
    return int(ru.ru_maxrss) if sys.platform == "darwin" else int(ru.ru_maxrss) * 1024


def rusage_snapshot(who=resource.RUSAGE_SELF):
    ru = resource.getrusage(who)
    return {"utime_s": ru.ru_utime, "stime_s": ru.ru_stime,
            "maxrss_bytes": _maxrss_bytes(ru),
            "nvcsw": ru.ru_nvcsw, "nivcsw": ru.ru_nivcsw}


def rusage_delta(a, b):
    return {"utime_s": b["utime_s"] - a["utime_s"],
            "stime_s": b["stime_s"] - a["stime_s"],
            "nvcsw": b["nvcsw"] - a["nvcsw"],
            "nivcsw": b["nivcsw"] - a["nivcsw"],
            "peak_maxrss_bytes": b["maxrss_bytes"]}


def host_info():
    return {"nodename": os.uname().nodename, "login": login_name(),
            "platform": platform.platform(), "machine": platform.machine(),
            "python": sys.version.split()[0], "cpu_count": os.cpu_count(),
            "start_method": "spawn"}


def gustafson(p, t1_ref, tp, serial_s):
    alpha = serial_s / tp if tp > 0 else 0.0
    return {"alpha_p": alpha,
            "E_weak": (t1_ref / tp) if (t1_ref and tp > 0) else None,
            "S_scaled": p - alpha * (p - 1)}


class JsonlLog:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        open(path, "w").close()          # fresh log for this run

    def write(self, rec):
        with open(self.path, "a") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())


def git_commit(paths, message):
    if subprocess.run(["git", "rev-parse", "--is-inside-work-tree"],
                      capture_output=True).returncode != 0:
        print("[git] not a git repository - skipping commit")
        return
    subprocess.run(["git", "add"] + list(paths), check=False)
    r = subprocess.run(["git", "commit", "-m", message], capture_output=True, text=True)
    print("[git]", (r.stdout or r.stderr).strip().splitlines()[0] if (r.stdout or r.stderr) else "done")


def ns_to_s(ns):
    return ns / 1e9


def run_pool_trial(fn, args_list, reduce_fn):
    """Generic ProcessPoolExecutor trial with explicit setup/parallel/reduce phases.

    Phases (perf_counter_ns is a system-wide monotonic clock on macOS/Linux,
    so worker and parent timestamps are directly comparable):
      T_setup    = t0 -> first worker starts its kernel (spawn + import + dispatch)
      T_parallel = first worker start -> last worker end
      T_reduce   = last worker end -> parent reduction finished (result IPC + merge)
      Tp         = T_setup + T_parallel + T_reduce
    """
    p = len(args_list)
    ctx = mp.get_context("spawn")
    ru_self0 = rusage_snapshot()
    ru_ch0 = rusage_snapshot(resource.RUSAGE_CHILDREN)
    unix0 = time.time()
    t0 = time.perf_counter_ns()
    ex = ProcessPoolExecutor(max_workers=p, mp_context=ctx)
    futs = [ex.submit(fn, a) for a in args_list]
    results = [f.result() for f in futs]
    t_collected = time.perf_counter_ns()
    reduced = reduce_fn(results)
    t_reduced = time.perf_counter_ns()
    ex.shutdown(wait=True)
    t_down = time.perf_counter_ns()
    ru_self1 = rusage_snapshot()
    ru_ch1 = rusage_snapshot(resource.RUSAGE_CHILDREN)

    tel = [r["telemetry"] for r in results]
    t_first = max(t0, min(w["t_start_ns"] for w in tel))
    t_last = min(t_collected, max(w["t_end_ns"] for w in tel))
    timing = {
        "unix_time_start": unix0,
        "wall_t0_ns": t0, "wall_end_ns": t_reduced,
        "T_setup_s": ns_to_s(t_first - t0),
        "T_parallel_s": ns_to_s(t_last - t_first),
        "T_reduce_s": ns_to_s(t_reduced - t_last),
        "T_collect_s": ns_to_s(t_collected - t_last),
        "T_teardown_s": ns_to_s(t_down - t_reduced),
        "Tp_s": ns_to_s(t_reduced - t0),
        "parent_pid": os.getpid(),
        "worker_pids": [w["pid"] for w in tel],
        "parent_rusage": rusage_delta(ru_self0, ru_self1),
        "children_rusage": rusage_delta(ru_ch0, ru_ch1),
        "workers": tel,
    }
    return timing, results, reduced


# =========================================================================
# Kernel
# =========================================================================
def physical_ram_bytes():
    try:
        return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")
    except (ValueError, OSError, AttributeError):
        pass
    try:
        return int(subprocess.run(["sysctl", "-n", "hw.memsize"],
                                  capture_output=True, text=True).stdout.strip())
    except Exception:
        return 8 * 1024 ** 3


def coprime_stride(rng, m):
    s = rng.randrange(max(1, m // 3), max(2, (2 * m) // 3)) | 1
    while math.gcd(s, m) != 1:
        s += 2
    return s % m or 1


def sweep(a, m, passes, mix_rounds, seed_int):
    """`passes` full permutations of the array, visiting i -> (i + stride) mod m."""
    rng = random.Random(seed_int)
    mask, gold = MASK64, GOLD
    for _ in range(passes):
        stride = coprime_stride(rng, m)
        salt = rng.getrandbits(64)
        i = rng.randrange(m)
        if mix_rounds == 1:
            for _k in range(m):
                v = ((a[i] ^ salt ^ i) * gold) & mask
                a[i] = v ^ (v >> 31)
                i += stride
                if i >= m:
                    i -= m
        else:
            extra = range(mix_rounds - 1)
            for _k in range(m):
                v = ((a[i] ^ salt ^ i) * gold) & mask
                v ^= v >> 31
                for _r in extra:
                    v = ((v ^ salt) * gold) & mask
                    v ^= v >> 29
                a[i] = v
                i += stride
                if i >= m:
                    i -= m


def membw_worker(args):
    worker_id, m, passes, mix_rounds = args
    seed_hex = machine_seed_hex(worker_id)
    ru0 = rusage_snapshot()
    t_start = time.perf_counter_ns()
    a = array("Q", [0]) * m                         # private buffer, touched on allocation
    t_alloc = time.perf_counter_ns()
    sweep(a, m, passes, mix_rounds, int(seed_hex, 16))
    t_sweep = time.perf_counter_ns()
    digest = hashlib.sha256(memoryview(a).cast("B")).hexdigest()
    step = max(1, m // 4096)
    sparse = 0
    for k in range(0, m, step):                     # sparse vector-hash fingerprint
        sparse = ((sparse ^ a[k]) * GOLD) & MASK64
    t_end = time.perf_counter_ns()
    ru1 = rusage_snapshot()
    del a
    return {
        "telemetry": {"worker_id": worker_id, "pid": os.getpid(), "ppid": os.getppid(),
                      "seed_sha256_prefix": seed_hex[:16],
                      "t_start_ns": t_start, "t_end_ns": t_end,
                      "compute_s": ns_to_s(t_end - t_start),
                      "alloc_s": ns_to_s(t_alloc - t_start),
                      "sweep_s": ns_to_s(t_sweep - t_alloc),
                      "hash_s": ns_to_s(t_end - t_sweep),
                      "buffer_bytes": 8 * m,
                      "ns_per_access": (t_sweep - t_alloc) / max(1, passes * m),
                      "rusage": rusage_delta(ru0, ru1)},
        "payload": {"worker_id": worker_id, "digest": digest, "sparse": sparse},
    }


def membw_reduce(results):
    parts = sorted((r["payload"] for r in results), key=lambda d: d["worker_id"])
    state = "|".join(f'{d["worker_id"]}:{d["digest"]}:{d["sparse"]:016x}' for d in parts)
    return {"digest": hashlib.sha256(state.encode()).hexdigest()}


def probe(m, passes, mix_rounds):
    timing, res, _ = run_pool_trial(membw_worker, [(0, m, passes, mix_rounds)], membw_reduce)
    return res[0]["telemetry"]["sweep_s"], timing


def calibrate(target_s, quick):
    probes = []
    ram = physical_ram_bytes()
    cap = int(ram * MEM_FRACTION_AT_PMAX / max(P_LIST) / 8)
    m = 200_000 if quick else 4_000_000
    t, timing = probe(m, 2, 1)
    probes.append({"m": m, "passes": 2, "mix_rounds": 1, "sweep_s": t})
    print(f"  probe m={m:>12,d} passes=2  sweep={t:.2f}s")
    overhead = timing["T_setup_s"] + timing["T_reduce_s"] + 1.0
    budget = target_s - (0.2 if quick else overhead)
    m1 = int(budget / (PASSES * t / (2 * m)))
    mix = 1
    if not quick:                                   # refine at full size (cache/TLB effects)
        m_try = min(m1, cap)
        t, timing = probe(m_try, 1, 1)
        probes.append({"m": m_try, "passes": 1, "mix_rounds": 1, "sweep_s": t})
        print(f"  probe m={m_try:>12,d} passes=1  sweep={t:.2f}s")
        m1 = int(m_try * budget / (PASSES * t))
        while m1 > cap:                             # memory-capped: make each visit heavier
            mix += 1
            t, _ = probe(cap, 1, mix)
            probes.append({"m": cap, "passes": 1, "mix_rounds": mix, "sweep_s": t})
            print(f"  probe m={cap:>12,d} passes=1 mix={mix} sweep={t:.2f}s (RAM cap)")
            m1 = int(cap * budget / (PASSES * t))
        m1 = min(m1, cap)
    return m1, mix, probes, ram, cap


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--no-commit", action="store_true")
    args = ap.parse_args()

    target = 3.0 if args.quick else T1_TARGET_S
    log_dir = "logs_quick" if args.quick else "logs"
    log = JsonlLog(os.path.join(log_dir, f"{TASK}.jsonl"))

    print(f"[{TASK}] calibrating M1 so that T1 ~ {target:.0f}s ...")
    t_cal0 = time.perf_counter_ns()
    m1, mix, probes, ram, cap = calibrate(target, args.quick)
    log.write({"task": TASK, "record": "calibration", "host": host_info(),
               "parent_pid": os.getpid(), "unix_time": time.time(),
               "target_T1_s": target, "M1": m1, "passes": PASSES, "mix_rounds": mix,
               "buffer_bytes_per_worker": 8 * m1, "physical_ram_bytes": ram,
               "cap_elements_per_worker": cap, "probes": probes,
               "calibration_wall_s": ns_to_s(time.perf_counter_ns() - t_cal0)})
    print(f"[{TASK}] M1 = {m1:,d} uint64 ({8 * m1 / 2**20:.0f} MiB/worker, "
          f"{8 * m1 * max(P_LIST) / 2**30:.2f} GiB at p=8), mix_rounds={mix}")

    t1_trials = []
    for p in P_LIST:
        for trial in range(1, TRIALS + 1):
            work = [(w, m1, PASSES, mix) for w in range(p)]
            timing, _, red = run_pool_trial(membw_worker, work, membw_reduce)
            if p == 1:
                t1_trials.append(timing["Tp_s"])
            t1_ref = sum(t1_trials) / len(t1_trials)
            serial = timing["T_setup_s"] + timing["T_reduce_s"]
            g = gustafson(p, t1_ref, timing["Tp_s"], serial)
            ws = timing["workers"]
            rec = {"task": TASK, "record": "trial", "p": p, "trial": trial, "W_ratio": p,
                   "params": {"M1": m1, "M_total": p * m1, "passes": PASSES, "mix_rounds": mix,
                              "footprint_bytes": 8 * m1 * p},
                   "T1_ref_s": t1_ref, "serial_s": serial,
                   "alpha_definition": "(T_setup + T_reduce) / Tp",
                   "mean_ns_per_access": sum(w["ns_per_access"] for w in ws) / len(ws),
                   "peak_rss_bytes_max_worker": max(w["rusage"]["peak_maxrss_bytes"] for w in ws),
                   "digest": red["digest"], **timing, **g}
            log.write(rec)
            print(f"  p={p} trial={trial}  Tp={timing['Tp_s']:8.2f}s  "
                  f"ns/access={rec['mean_ns_per_access']:6.1f}  "
                  f"peakRSS={rec['peak_rss_bytes_max_worker'] / 2**20:7.0f}MiB  "
                  f"alpha={g['alpha_p']:.5f}  E={g['E_weak']:.4f}  S={g['S_scaled']:.3f}")

    if not args.quick and not args.no_commit:
        git_commit([log.path], f"{TASK}: memory-bandwidth weak-scaling telemetry (M1={m1})")


if __name__ == "__main__":
    main()
