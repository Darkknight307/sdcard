#!/usr/bin/env python3
"""
Task 1 - Calibration & embarrassingly parallel weak scaling (Gustafson baseline).

Kernel : randomized Kronecker (Richtmyer) quasi-Monte Carlo estimate of the
         Feynman-Kac path integral  E[exp(-1/2 * int_0^1 x(t)^2 dt)]  over
         64-step random-walk trajectories (exact Brownian limit: 1/sqrt(cosh 1)).
Scaling: W(p) = p * N1 trajectories, p in {1, 2, 4, 8}, 3 trials each.
Output : logs/task1.jsonl  (+ git commit when the task finishes)

Usage  : python3 task1_mc.py            # full run (~40 min)
         python3 task1_mc.py --quick    # 1-2 min smoke test -> logs_quick/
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
from concurrent.futures import ProcessPoolExecutor

TASK = "task1"
P_LIST = [1, 2, 4, 8]
TRIALS = 3
STEPS = 64                       # time steps per trajectory
T1_TARGET_S = 195.0              # calibration target (window 180-210 s)
T1_WINDOW = (180.0, 210.0)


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
def _first_primes(k):
    out, n = [], 2
    while len(out) < k:
        if all(n % q for q in out if q * q <= n):
            out.append(n)
        n += 1
    return out


def mc_kernel(n_samples, steps, seed_hex):
    """Randomized Richtmyer lattice: point_n = frac(shift + n*alpha), alpha_k = frac(sqrt(prime_k)).
    Each coordinate is a centred uniform increment scaled to variance dt."""
    shift_rng = random.Random(int(seed_hex, 16))       # Cranley-Patterson shift
    alpha = [math.sqrt(q) % 1.0 for q in _first_primes(steps)]
    u = [shift_rng.random() for _ in range(steps)]
    c = math.sqrt(12.0 / steps)                        # sqrt(12)*sqrt(dt)
    half_dt = 0.5 / steps
    exp = math.exp
    rk = range(steps)
    s = comp = 0.0
    s2 = comp2 = 0.0
    for _ in range(n_samples):
        x = 0.0
        act = 0.0
        for k in rk:
            v = u[k] + alpha[k]
            if v >= 1.0:
                v -= 1.0
            u[k] = v
            x += c * (v - 0.5)
            act += x * x
        w = exp(-half_dt * act)
        y = w - comp;          t = s + y;   comp = (t - s) - y;    s = t     # Kahan
        y = w * w - comp2;     t = s2 + y;  comp2 = (t - s2) - y;  s2 = t
    return s, s2


def mc_worker(args):
    worker_id, n_samples, steps = args
    seed_hex = machine_seed_hex(worker_id)
    ru0 = rusage_snapshot()
    t_start = time.perf_counter_ns()
    s, s2 = mc_kernel(n_samples, steps, seed_hex)
    t_end = time.perf_counter_ns()
    ru1 = rusage_snapshot()
    return {
        "telemetry": {"worker_id": worker_id, "pid": os.getpid(), "ppid": os.getppid(),
                      "seed_sha256_prefix": seed_hex[:16],
                      "t_start_ns": t_start, "t_end_ns": t_end,
                      "compute_s": ns_to_s(t_end - t_start),
                      "rusage": rusage_delta(ru0, ru1)},
        "payload": {"worker_id": worker_id, "n": n_samples, "sum": s, "sumsq": s2},
    }


def mc_reduce(results):
    parts = sorted((r["payload"] for r in results), key=lambda d: d["worker_id"])
    n = sum(d["n"] for d in parts)
    total = math.fsum(d["sum"] for d in parts)
    total2 = math.fsum(d["sumsq"] for d in parts)
    mean = total / n
    var = max(total2 / n - mean * mean, 0.0)
    state = "|".join(f'{d["worker_id"]}:{d["n"]}:{float.hex(d["sum"])}:{float.hex(d["sumsq"])}'
                     for d in parts)
    return {"n_total": n, "estimate": mean, "stderr_iid": math.sqrt(var / n),
            "reference_brownian": 1.0 / math.sqrt(math.cosh(1.0)),
            "digest": hashlib.sha256(state.encode()).hexdigest()}


# =========================================================================
# Driver
# =========================================================================
def calibrate(target_s, min_probe_s):
    n, probes = 2000, []
    while True:
        timing, _, _ = run_pool_trial(mc_worker, [(0, n, STEPS)], mc_reduce)
        t = timing["T_parallel_s"]
        probes.append({"n": n, "T_parallel_s": t, "T_setup_s": timing["T_setup_s"],
                       "Tp_s": timing["Tp_s"], "pid": timing["worker_pids"][0]})
        print(f"  probe n={n:>10,d}  compute={t:7.3f}s")
        if t >= min_probe_s:
            break
        n = int(n * min(10.0, max(2.0, 1.3 * min_probe_s / max(t, 1e-3))))
    overhead = timing["T_setup_s"] + timing["T_reduce_s"]
    n1 = max(1, int(n * (target_s - overhead) / t))
    return n1, probes, t / n


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="tiny smoke test -> logs_quick/, no commit")
    ap.add_argument("--no-commit", action="store_true")
    args = ap.parse_args()

    target = 4.0 if args.quick else T1_TARGET_S
    min_probe = 0.3 if args.quick else 6.0
    log_dir = "logs_quick" if args.quick else "logs"
    log = JsonlLog(os.path.join(log_dir, f"{TASK}.jsonl"))

    print(f"[{TASK}] calibrating N1 so that T1 ~ {target:.0f}s ...")
    t_cal0 = time.perf_counter_ns()
    n1, probes, sec_per_sample = calibrate(target, min_probe)
    t_cal = ns_to_s(time.perf_counter_ns() - t_cal0)
    log.write({"task": TASK, "record": "calibration", "host": host_info(),
               "parent_pid": os.getpid(), "unix_time": time.time(),
               "target_T1_s": target, "window_s": list(T1_WINDOW),
               "N1": n1, "steps": STEPS, "sec_per_sample": sec_per_sample,
               "probes": probes, "calibration_wall_s": t_cal})
    est = target * len(P_LIST) * TRIALS / 60
    print(f"[{TASK}] N1 = {n1:,d} trajectories/worker  (expected total ~{est:.0f} min)")

    t1_trials = []
    for p in P_LIST:
        for trial in range(1, TRIALS + 1):
            work = [(w, n1, STEPS) for w in range(p)]
            timing, _, red = run_pool_trial(mc_worker, work, mc_reduce)
            if p == 1:
                t1_trials.append(timing["Tp_s"])
            t1_ref = sum(t1_trials) / len(t1_trials)
            serial = timing["T_setup_s"] + timing["T_reduce_s"]
            g = gustafson(p, t1_ref, timing["Tp_s"], serial)
            rec = {"task": TASK, "record": "trial", "p": p, "trial": trial,
                   "W_ratio": p, "params": {"N1": n1, "N_total": p * n1, "steps": STEPS},
                   "T1_ref_s": t1_ref, "serial_s": serial,
                   "alpha_definition": "(T_setup + T_reduce) / Tp",
                   "result": {k: v for k, v in red.items() if k != "digest"},
                   "digest": red["digest"], **timing, **g}
            log.write(rec)
            print(f"  p={p} trial={trial}  Tp={timing['Tp_s']:8.2f}s  setup={timing['T_setup_s']:.3f}s  "
                  f"reduce={timing['T_reduce_s']:.4f}s  alpha={g['alpha_p']:.5f}  "
                  f"E={g['E_weak']:.4f}  S={g['S_scaled']:.3f}  est={red['estimate']:.6f}")

    t1 = sum(t1_trials) / len(t1_trials)
    ok = T1_WINDOW[0] <= t1 <= T1_WINDOW[1]
    print(f"[{TASK}] mean T1 = {t1:.1f}s  ({'inside' if ok else 'OUTSIDE'} {T1_WINDOW} window)")
    if not args.quick and not args.no_commit:
        git_commit([log.path], f"{TASK}: Monte Carlo weak-scaling telemetry (N1={n1}, T1={t1:.1f}s)")


if __name__ == "__main__":
    main()
