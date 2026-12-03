#!/usr/bin/env python3
"""
Task 3 - Non-negligible serial aggregation & expanding alpha_p.

Parallel phase : each of the p workers hashes K1 candidates
                 sha256(machine_seed || counter) and keeps only those whose 64-bit
                 prefix has `filter_bits` leading zero bits (local filter).
Serial phase   : the parent gathers all p * K1 filtered tuples and, single-threaded,
                 (1) re-verifies every hash, (2) deduplicates, (3) merge-sorts
                 (Timsort), (4) cross-correlates sorted neighbours (near-collisions on
                 the top bits + Hamming-distance histogram) and (5) digests the result.
Scaling        : p in {1, 2, 4, 8}, 2 trials each. T_reduce grows ~ p log p while the
                 parallel part stays flat, so alpha_p = (T_setup + T_reduce) / Tp grows.
Output         : logs/task3.jsonl  (+ git commit)

Usage          : python3 task3_serial_dom.py          # full run (~23 min)
                 python3 task3_serial_dom.py --quick
"""
import argparse
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import resource
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor

TASK = "task3"
P_LIST = [1, 2, 4, 8]
TRIALS = 2
T1_TARGET_S = 150.0
CANDIDATE_BUDGET_AT_PMAX = 3_000_000   # filtered tuples reaching the parent at p=8 (RAM-safe)
CORR_WINDOW = 8                        # neighbours compared per candidate in the serial pass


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
def popcount(x):
    return bin(x).count("1")           # int.bit_count() needs Python 3.10+


def collision_worker(args):
    worker_id, k, filter_bits = args
    seed_hex = machine_seed_hex(worker_id)
    base = hashlib.sha256(bytes.fromhex(seed_hex))
    thresh = 1 << (64 - filter_bits)
    out = []
    app = out.append
    cp = base.copy
    frm = int.from_bytes
    ru0 = rusage_snapshot()
    t_start = time.perf_counter_ns()
    for c in range(k):
        h = cp()
        h.update(c.to_bytes(8, "little"))
        pref = frm(h.digest()[:8], "big")
        if pref < thresh:
            app((pref, worker_id, c))
    t_end = time.perf_counter_ns()
    ru1 = rusage_snapshot()
    return {
        "telemetry": {"worker_id": worker_id, "pid": os.getpid(), "ppid": os.getppid(),
                      "seed_sha256_prefix": seed_hex[:16],
                      "t_start_ns": t_start, "t_end_ns": t_end,
                      "compute_s": ns_to_s(t_end - t_start),
                      "candidates_scanned": k, "candidates_kept": len(out),
                      "rusage": rusage_delta(ru0, ru1)},
        "payload": {"worker_id": worker_id, "candidates": out},
    }


def make_reducer(near_bits):
    def collision_reduce(results):
        ph = {}
        t = time.perf_counter_ns()
        parts = sorted(results, key=lambda r: r["payload"]["worker_id"])
        bases = {r["payload"]["worker_id"]:
                 hashlib.sha256(bytes.fromhex(machine_seed_hex(r["payload"]["worker_id"])))
                 for r in parts}
        cands = []
        for r in parts:
            cands.extend(r["payload"]["candidates"])
        t1 = time.perf_counter_ns(); ph["gather_s"] = ns_to_s(t1 - t); t = t1

        bad = 0                                             # (1) verification
        frm = int.from_bytes
        for pref, wid, c in cands:
            h = bases[wid].copy()
            h.update(c.to_bytes(8, "little"))
            if frm(h.digest()[:8], "big") != pref:
                bad += 1
        t1 = time.perf_counter_ns(); ph["verify_s"] = ns_to_s(t1 - t); t = t1

        seen, uniq = set(), []                              # (2) deduplication
        for item in cands:
            if item[0] not in seen:
                seen.add(item[0])
                uniq.append(item)
        dups = len(cands) - len(uniq)
        del seen
        t1 = time.perf_counter_ns(); ph["dedup_s"] = ns_to_s(t1 - t); t = t1

        uniq.sort()                                         # (3) deterministic merge sort
        t1 = time.perf_counter_ns(); ph["sort_s"] = ns_to_s(t1 - t); t = t1

        shift = 64 - near_bits                              # (4) cross-correlation
        ham = [0] * 65                                      #     sliding window of CORR_WINDOW
        pairs = []                                          #     sorted neighbours
        prefs = [t[0] for t in uniq]
        n = len(prefs)
        for a in range(n):
            pa = prefs[a]
            for b in range(a + 1, min(n, a + 1 + CORR_WINDOW)):
                x = pa ^ prefs[b]
                ham[popcount(x)] += 1
                if (x >> shift) == 0:
                    pairs.append((uniq[a][1], uniq[a][2], uniq[b][1], uniq[b][2]))
        del prefs
        t1 = time.perf_counter_ns(); ph["correlate_s"] = ns_to_s(t1 - t); t = t1

        h = hashlib.sha256()                                # (5) digest of final state
        for pref, wid, c in uniq:
            h.update(pref.to_bytes(8, "big"))
            h.update(wid.to_bytes(2, "big"))
            h.update(c.to_bytes(8, "big"))
        for q in pairs:
            h.update(repr(q).encode())
        t1 = time.perf_counter_ns(); ph["digest_s"] = ns_to_s(t1 - t)
        return {"digest": h.hexdigest(), "n_candidates": len(cands), "n_unique": len(uniq),
                "duplicates": dups, "verify_failures": bad,
                "near_collision_pairs": len(pairs), "near_bits": near_bits,
                "hamming_hist_nonzero": {str(i): v for i, v in enumerate(ham) if v},
                "reduce_phases_s": ph}
    return collision_reduce


def calibrate(target_s, min_probe_s, budget):
    k, probes = 20_000, []
    red = make_reducer(48)
    while True:
        timing, _, _ = run_pool_trial(collision_worker, [(0, k, 20)], red)
        t = timing["T_parallel_s"]
        probes.append({"k": k, "T_parallel_s": t, "Tp_s": timing["Tp_s"]})
        print(f"  probe K={k:>12,d}  compute={t:7.3f}s")
        if t >= min_probe_s:
            break
        k = int(k * min(10.0, max(2.0, 1.3 * min_probe_s / max(t, 1e-3))))
    k1 = max(1, int(k * (target_s - timing["T_setup_s"] - 2.0 * (target_s > 10)) / t))
    filter_bits = max(2, math.ceil(math.log2(max(1.0, max(P_LIST) * k1 / budget))))
    near_bits = min(62, filter_bits + 32)
    return k1, filter_bits, near_bits, probes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--no-commit", action="store_true")
    args = ap.parse_args()

    target = 3.0 if args.quick else T1_TARGET_S
    budget = 200_000 if args.quick else CANDIDATE_BUDGET_AT_PMAX
    log_dir = "logs_quick" if args.quick else "logs"
    log = JsonlLog(os.path.join(log_dir, f"{TASK}.jsonl"))

    print(f"[{TASK}] calibrating K1 so that T1(parallel) ~ {target:.0f}s ...")
    t_cal0 = time.perf_counter_ns()
    k1, fbits, nbits, probes = calibrate(target, 0.3 if args.quick else 5.0, budget)
    log.write({"task": TASK, "record": "calibration", "host": host_info(),
               "parent_pid": os.getpid(), "unix_time": time.time(),
               "target_T1_s": target, "K1": k1, "filter_bits": fbits, "near_bits": nbits,
               "expected_kept_per_worker": k1 / 2 ** fbits, "probes": probes,
               "calibration_wall_s": ns_to_s(time.perf_counter_ns() - t_cal0)})
    print(f"[{TASK}] K1 = {k1:,d} candidates/worker, filter_bits={fbits} "
          f"(~{k1 / 2 ** fbits:,.0f} kept/worker), near_bits={nbits}")

    reducer = make_reducer(nbits)
    t1_trials = []
    for p in P_LIST:
        for trial in range(1, TRIALS + 1):
            work = [(w, k1, fbits) for w in range(p)]
            timing, _, red = run_pool_trial(collision_worker, work, reducer)
            if p == 1:
                t1_trials.append(timing["Tp_s"])
            t1_ref = sum(t1_trials) / len(t1_trials)
            serial = timing["T_setup_s"] + timing["T_reduce_s"]
            g = gustafson(p, t1_ref, timing["Tp_s"], serial)
            rec = {"task": TASK, "record": "trial", "p": p, "trial": trial, "W_ratio": p,
                   "params": {"K1": k1, "K_total": p * k1, "filter_bits": fbits,
                              "near_bits": nbits},
                   "T1_ref_s": t1_ref, "serial_s": serial,
                   "alpha_definition": "(T_setup + T_reduce) / Tp",
                   "alpha_reduce_only": timing["T_reduce_s"] / timing["Tp_s"],
                   "result": {k: v for k, v in red.items() if k != "digest"},
                   "digest": red["digest"], **timing, **g}
            log.write(rec)
            print(f"  p={p} trial={trial}  Tp={timing['Tp_s']:8.2f}s  par={timing['T_parallel_s']:7.2f}s  "
                  f"reduce={timing['T_reduce_s']:6.2f}s  tuples={red['n_candidates']:>9,d}  "
                  f"alpha={g['alpha_p']:.4f}  E={g['E_weak']:.4f}  S={g['S_scaled']:.3f}")

    if not args.quick and not args.no_commit:
        git_commit([log.path], f"{TASK}: serial-aggregation weak-scaling telemetry (K1={k1})")


if __name__ == "__main__":
    main()
