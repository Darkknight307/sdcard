#!/usr/bin/env python3
"""
Task 4 - Iso-work N-body weak scaling, N(p) = round(sqrt(p) * N1).

Direct all-pairs softened gravity is O(N^2) per step, so N(p) = sqrt(p)*N1 keeps the
pairwise work per worker constant (N(p)^2 / p = N1^2). 25 leapfrog-style steps.

Two state-exchange mechanisms are compared for every p in {1, 2, 4, 8}:
  (a) ipc : multiprocessing.Pool.map - the FULL coordinate arrays are pickled and
            sent to every worker at every step; the parent integrates serially.
  (b) shm : multiprocessing.shared_memory.SharedMemory (zero-copy) + Barrier(p);
            each worker computes and integrates its own slice, no parent in the loop.
Both use the identical floating-point operation order, so the final-state
SHA-256 digests must match bit-for-bit.

Output : logs/task4.jsonl  (+ git commit)
Usage  : python3 task4_nbody_weak.py          # full run (~25 min)
         python3 task4_nbody_weak.py --quick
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
from multiprocessing import shared_memory

TASK = "task4"
P_LIST = [1, 2, 4, 8]
MODES = ["ipc", "shm"]
STEPS = 25
DT = 1e-3
EPS2 = 0.05 ** 2
T1_TARGET_S = 160.0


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
# Physics (shared by both modes - identical operation order => identical bits)
# =========================================================================
def initial_state(n):
    rng = random.Random(int(machine_seed_hex(f"nbody:{n}"), 16))
    xs = [rng.random() for _ in range(n)]
    ys = [rng.random() for _ in range(n)]
    zs = [rng.random() for _ in range(n)]
    vx = [(rng.random() - 0.5) * 0.01 for _ in range(n)]
    vy = [(rng.random() - 0.5) * 0.01 for _ in range(n)]
    vz = [(rng.random() - 0.5) * 0.01 for _ in range(n)]
    ms = [1.0 / n] * n
    return xs, ys, zs, vx, vy, vz, ms


def accel_chunk(xs, ys, zs, ms, i0, i1):
    """Softened all-pairs acceleration for particles i0..i1-1 against all N.
    The self term contributes exactly 0.0 (dx = dy = dz = 0), so no branch is needed."""
    sqrt = math.sqrt
    eps2 = EPS2
    pts = list(zip(xs, ys, zs, ms))
    ax, ay, az = [], [], []
    for i in range(i0, i1):
        xi = xs[i]; yi = ys[i]; zi = zs[i]
        sx = sy = sz = 0.0
        for xj, yj, zj, mj in pts:
            dx = xj - xi; dy = yj - yi; dz = zj - zi
            r2 = dx * dx + dy * dy + dz * dz + eps2
            f = mj / (r2 * sqrt(r2))
            sx += f * dx; sy += f * dy; sz += f * dz
        ax.append(sx); ay.append(sy); az.append(sz)
    return ax, ay, az


def chunks(n, p):
    return [(n * w // p, n * (w + 1) // p) for w in range(p)]


def state_digest(flat_bytes):
    return hashlib.sha256(flat_bytes).hexdigest()


# =========================================================================
# (a) Pool.map IPC mode
# =========================================================================
_G = {}


def _ipc_init(barrier, ms):
    _G["ms"] = ms
    barrier.wait()                      # every worker spawned & imported before setup ends


def _ipc_ping(_):
    return os.getpid()


def _ipc_step(args):
    xs, ys, zs, i0, i1 = args
    t0 = time.perf_counter_ns()
    ax, ay, az = accel_chunk(xs, ys, zs, _G["ms"], i0, i1)
    t1 = time.perf_counter_ns()
    return i0, ax, ay, az, ns_to_s(t1 - t0), os.getpid(), rusage_snapshot()


def run_ipc(n, p):
    ctx = mp.get_context("spawn")
    ru_self0 = rusage_snapshot(); ru_ch0 = rusage_snapshot(resource.RUSAGE_CHILDREN)
    unix0 = time.time()
    t0 = time.perf_counter_ns()
    xs, ys, zs, vx, vy, vz, ms = initial_state(n)
    pool = ctx.Pool(p, initializer=_ipc_init, initargs=(ctx.Barrier(p), ms))
    pool.map(_ipc_ping, range(p), chunksize=1)
    t_ready = time.perf_counter_ns()

    parts = chunks(n, p)
    t_par = 0.0
    worker_last = {}
    step_log = []
    for _ in range(STEPS):
        ts = time.perf_counter_ns()
        outs = pool.map(_ipc_step, [(xs, ys, zs, i0, i1) for i0, i1 in parts], chunksize=1)
        tm = time.perf_counter_ns()
        comp = max(o[4] for o in outs)
        t_par += comp
        for i0, ax, ay, az, c, pid, ru in outs:
            worker_last[pid] = {"pid": pid, "last_rusage": ru,
                                "compute_s": worker_last.get(pid, {}).get("compute_s", 0.0) + c}
            for k in range(len(ax)):                       # serial integration in parent
                i = i0 + k
                v = vx[i] + ax[k] * DT; vx[i] = v; xs[i] = xs[i] + v * DT
                v = vy[i] + ay[k] * DT; vy[i] = v; ys[i] = ys[i] + v * DT
                v = vz[i] + az[k] * DT; vz[i] = v; zs[i] = zs[i] + v * DT
        te = time.perf_counter_ns()
        step_log.append({"wall_s": ns_to_s(te - ts), "max_compute_s": comp,
                         "map_s": ns_to_s(tm - ts), "integrate_s": ns_to_s(te - tm)})
    digest = state_digest(array("d", xs + ys + zs + vx + vy + vz).tobytes())
    t_end = time.perf_counter_ns()
    pool.close(); pool.join()
    t_down = time.perf_counter_ns()
    ru_self1 = rusage_snapshot(); ru_ch1 = rusage_snapshot(resource.RUSAGE_CHILDREN)
    workers = [{"pid": w["pid"], "compute_s": w["compute_s"],
                "rusage_cumulative": w["last_rusage"]} for w in worker_last.values()]
    return {"unix_time_start": unix0, "wall_t0_ns": t0, "wall_end_ns": t_end,
            "T_setup_s": ns_to_s(t_ready - t0), "T_parallel_s": t_par,
            "Tp_s": ns_to_s(t_end - t0), "T_teardown_s": ns_to_s(t_down - t_end),
            "parent_pid": os.getpid(), "worker_pids": sorted(worker_last),
            "parent_rusage": rusage_delta(ru_self0, ru_self1),
            "children_rusage": rusage_delta(ru_ch0, ru_ch1),
            "workers": workers, "steps": step_log,
            "ipc_bytes_per_step_est": p * 3 * n * 9}, digest


# =========================================================================
# (b) SharedMemory + Barrier(p) mode
# =========================================================================
def _attach(name):
    try:
        return shared_memory.SharedMemory(name=name, track=False)   # Python 3.13+
    except TypeError:
        return shared_memory.SharedMemory(name=name)


def _shm_worker(name, n, wid, i0, i1, ms, barrier, q):
    shm = _attach(name)
    buf = shm.buf.cast("d")
    ru0 = rusage_snapshot()
    barrier.wait()                                     # all workers attached
    t_loop0 = time.perf_counter_ns()
    comp = []
    n2, n3, n4, n5 = 2 * n, 3 * n, 4 * n, 5 * n
    for _ in range(STEPS):
        tc = time.perf_counter_ns()
        xs = buf[0:n].tolist(); ys = buf[n:n2].tolist(); zs = buf[n2:n3].tolist()
        ax, ay, az = accel_chunk(xs, ys, zs, ms, i0, i1)
        comp.append(ns_to_s(time.perf_counter_ns() - tc))
        barrier.wait()                                 # all reads of positions done
        for k in range(i1 - i0):
            i = i0 + k
            v = buf[n3 + i] + ax[k] * DT; buf[n3 + i] = v; buf[i] = buf[i] + v * DT
            v = buf[n4 + i] + ay[k] * DT; buf[n4 + i] = v; buf[n + i] = buf[n + i] + v * DT
            v = buf[n5 + i] + az[k] * DT; buf[n5 + i] = v; buf[n2 + i] = buf[n2 + i] + v * DT
        barrier.wait()                                 # all writes visible before next read
    t_loop1 = time.perf_counter_ns()
    ru1 = rusage_snapshot()
    buf.release(); shm.close()
    q.put({"worker_id": wid, "pid": os.getpid(), "ppid": os.getppid(),
           "t_start_ns": t_loop0, "t_end_ns": t_loop1, "step_compute_s": comp,
           "compute_s": sum(comp), "rusage": rusage_delta(ru0, ru1)})


def run_shm(n, p):
    ctx = mp.get_context("spawn")
    ru_self0 = rusage_snapshot(); ru_ch0 = rusage_snapshot(resource.RUSAGE_CHILDREN)
    unix0 = time.time()
    t0 = time.perf_counter_ns()
    xs, ys, zs, vx, vy, vz, ms = initial_state(n)
    shm = shared_memory.SharedMemory(create=True, size=6 * n * 8)
    view = shm.buf.cast("d")
    view[:] = array("d", xs + ys + zs + vx + vy + vz)
    barrier = ctx.Barrier(p)
    q = ctx.Queue()
    procs = [ctx.Process(target=_shm_worker, args=(shm.name, n, w, i0, i1, ms, barrier, q))
             for w, (i0, i1) in enumerate(chunks(n, p))]
    for pr in procs:
        pr.start()
    tel = sorted((q.get() for _ in procs), key=lambda d: d["worker_id"])
    for pr in procs:
        pr.join()
    digest = state_digest(bytes(view))
    t_end = time.perf_counter_ns()
    view.release(); shm.close(); shm.unlink()
    t_down = time.perf_counter_ns()
    ru_self1 = rusage_snapshot(); ru_ch1 = rusage_snapshot(resource.RUSAGE_CHILDREN)
    t_first = min(w["t_start_ns"] for w in tel)
    t_par = sum(max(w["step_compute_s"][s] for w in tel) for s in range(STEPS))
    return {"unix_time_start": unix0, "wall_t0_ns": t0, "wall_end_ns": t_end,
            "T_setup_s": ns_to_s(t_first - t0), "T_parallel_s": t_par,
            "Tp_s": ns_to_s(t_end - t0), "T_teardown_s": ns_to_s(t_down - t_end),
            "parent_pid": os.getpid(), "worker_pids": [w["pid"] for w in tel],
            "parent_rusage": rusage_delta(ru_self0, ru_self1),
            "children_rusage": rusage_delta(ru_ch0, ru_ch1),
            "workers": [{k: v for k, v in w.items() if k != "step_compute_s"} for w in tel],
            "steps": [{"max_compute_s": max(w["step_compute_s"][s] for w in tel)}
                      for s in range(STEPS)],
            "ipc_bytes_per_step_est": 0}, digest


# =========================================================================
# Calibration & driver
# =========================================================================
def _probe(n):
    xs, ys, zs, _, _, _, ms = initial_state(n)
    t0 = time.perf_counter_ns()
    accel_chunk(xs, ys, zs, ms, 0, n)
    return ns_to_s(time.perf_counter_ns() - t0), os.getpid()


def calibrate(target_s, min_probe_s):
    n, probes = 300, []
    ctx = mp.get_context("spawn")
    with ProcessPoolExecutor(max_workers=1, mp_context=ctx) as ex:
        while True:
            t, pid = ex.submit(_probe, n).result()
            probes.append({"n": n, "step_compute_s": t, "pid": pid})
            print(f"  probe N={n:>7,d}  one step={t:7.3f}s")
            if t >= min_probe_s:
                break
            n = int(n * min(3.0, max(1.4, math.sqrt(1.3 * min_probe_s / max(t, 1e-3)))))
    per_step = (target_s * 0.97) / STEPS
    return max(8, int(round(n * math.sqrt(per_step / t)))), probes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true")
    ap.add_argument("--no-commit", action="store_true")
    args = ap.parse_args()

    target = 3.0 if args.quick else T1_TARGET_S
    log_dir = "logs_quick" if args.quick else "logs"
    log = JsonlLog(os.path.join(log_dir, f"{TASK}.jsonl"))

    print(f"[{TASK}] calibrating N1 so that T1 ~ {target:.0f}s over {STEPS} steps ...")
    t_cal0 = time.perf_counter_ns()
    n1, probes = calibrate(target, 0.1 if args.quick else 2.0)
    log.write({"task": TASK, "record": "calibration", "host": host_info(),
               "parent_pid": os.getpid(), "unix_time": time.time(),
               "target_T1_s": target, "N1": n1, "steps": STEPS, "dt": DT, "eps2": EPS2,
               "probes": probes, "calibration_wall_s": ns_to_s(time.perf_counter_ns() - t_cal0)})
    print(f"[{TASK}] N1 = {n1:,d} particles")

    t1_ref = {}
    hashes = {}
    for p in P_LIST:
        n = int(round(math.sqrt(p) * n1))
        for mode in MODES:
            timing, digest = (run_ipc if mode == "ipc" else run_shm)(n, p)
            timing["T_reduce_s"] = timing["Tp_s"] - timing["T_setup_s"] - timing["T_parallel_s"]
            if p == 1:
                t1_ref[mode] = timing["Tp_s"]
            serial = timing["T_setup_s"] + timing["T_reduce_s"]
            g = gustafson(p, t1_ref[mode], timing["Tp_s"], serial)
            hashes.setdefault(p, {})[mode] = digest
            rec = {"task": TASK, "record": "trial", "p": p, "trial": 1, "mode": mode,
                   "W_ratio": (n / n1) ** 2,
                   "params": {"N1": n1, "N": n, "steps": STEPS, "pairs_per_step": n * n},
                   "T1_ref_s": t1_ref[mode], "serial_s": serial,
                   "alpha_definition": "(T_setup + T_reduce) / Tp ; T_reduce = Tp - T_setup - sum_steps(max worker compute)",
                   "digest": digest, **timing, **g}
            log.write(rec)
            print(f"  p={p} N={n:>6d} mode={mode}  Tp={timing['Tp_s']:8.2f}s  "
                  f"par={timing['T_parallel_s']:7.2f}s  reduce/sync={timing['T_reduce_s']:6.2f}s  "
                  f"alpha={g['alpha_p']:.4f}  E={g['E_weak']:.4f}  S={g['S_scaled']:.3f}  "
                  f"sha={digest[:12]}")
        same = hashes[p]["ipc"] == hashes[p]["shm"]
        print(f"  p={p}: IPC vs SHM digest {'MATCH' if same else 'MISMATCH'}")

    if not args.quick and not args.no_commit:
        git_commit([log.path], f"{TASK}: N-body iso-work weak-scaling telemetry (N1={n1})")


if __name__ == "__main__":
    main()
