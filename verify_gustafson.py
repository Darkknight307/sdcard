#!/usr/bin/env python3
"""
verify_gustafson.py - hash auditor, 95-minute runtime gate and ASCII table printer.

Checks
  1. logs/task1..4.jsonl exist, parse, and every trial record carries the required
     kernel/memory telemetry (PIDs, perf_counter_ns walls, rusage, phase timings, SHA-256).
  2. Worker PID count == p, digests are valid SHA-256 hex.
  3. Repeated trials of the same (task, p) produce the same digest (determinism).
  4. Task 4: IPC and SharedMemory digests are identical for every p.
  5. Cumulative recorded trial execution time >= 5700 s (95 min).
  6. (informational) git commit count and time span.
Then prints p, W(p)/W1, Tp, alpha_p, E_weak(p), S_scaled(p) for every task.

Usage: python3 verify_gustafson.py | tee RESULTS.txt
       python3 verify_gustafson.py --logs logs_quick --min-seconds 0   # after --quick runs
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

TASKS = ["task1", "task2", "task3", "task4"]
TITLES = {"task1": "Task 1 - Monte Carlo (embarrassingly parallel baseline)",
          "task2": "Task 2 - Memory bandwidth / SLC-DRAM contention",
          "task3": "Task 3 - Parallel extraction + serial merge (expanding alpha)",
          "task4": "Task 4 - Iso-work N-body, N(p)=sqrt(p)*N1 (IPC vs SharedMemory)"}
REQUIRED = ["task", "record", "p", "trial", "W_ratio", "parent_pid", "worker_pids",
            "wall_t0_ns", "wall_end_ns", "unix_time_start",
            "T_setup_s", "T_parallel_s", "T_reduce_s", "Tp_s",
            "alpha_p", "E_weak", "S_scaled", "digest",
            "parent_rusage", "children_rusage", "workers"]
RUSAGE_KEYS = ["utime_s", "stime_s", "nvcsw", "nivcsw", "peak_maxrss_bytes"]
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class Audit:
    def __init__(self):
        self.fail, self.warn, self.ok = [], [], []

    def check(self, cond, msg, warn_only=False):
        if cond:
            self.ok.append(msg)
        elif warn_only:
            self.warn.append(msg)
        else:
            self.fail.append(msg)
        return cond


def load(path, audit):
    recs = []
    if not audit.check(os.path.isfile(path), f"{path} exists"):
        return recs
    with open(path) as f:
        for ln, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                recs.append(json.loads(line))
            except json.JSONDecodeError as e:
                audit.check(False, f"{path}:{ln} invalid JSON ({e})")
    return recs


def validate_trial(task, r, audit):
    tag = f"{task} p={r.get('p')} trial={r.get('trial')}{' ' + r['mode'] if 'mode' in r else ''}"
    missing = [k for k in REQUIRED if k not in r]
    if not audit.check(not missing, f"{tag}: required fields present (missing {missing})"):
        return False
    good = True
    good &= audit.check(isinstance(r["parent_pid"], int) and r["parent_pid"] > 0, f"{tag}: parent pid")
    good &= audit.check(len(set(r["worker_pids"])) == r["p"],
                        f"{tag}: {len(set(r['worker_pids']))} distinct worker PIDs for p={r['p']}",
                        warn_only=True)
    good &= audit.check(bool(SHA_RE.match(str(r["digest"]))), f"{tag}: SHA-256 digest format")
    for key in ("parent_rusage", "children_rusage"):
        good &= audit.check(all(k in r[key] for k in RUSAGE_KEYS), f"{tag}: {key} complete")
    good &= audit.check(r["wall_end_ns"] > r["wall_t0_ns"], f"{tag}: monotonic perf_counter_ns wall")
    s = r["T_setup_s"] + r["T_parallel_s"] + r["T_reduce_s"]
    good &= audit.check(abs(s - r["Tp_s"]) <= max(0.05, 0.01 * r["Tp_s"]),
                        f"{tag}: T_setup+T_parallel+T_reduce == Tp ({s:.3f} vs {r['Tp_s']:.3f})")
    good &= audit.check(min(r["T_setup_s"], r["T_parallel_s"], r["T_reduce_s"]) >= -1e-3,
                        f"{tag}: non-negative phases")
    return good


def mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


def summarize(task, trials):
    """One row per (mode, p): mean Tp, mean alpha, E = T1/Tp, S = p - alpha(p-1)."""
    rows = []
    modes = sorted({r.get("mode", "-") for r in trials})
    for mode in modes:
        sub = [r for r in trials if r.get("mode", "-") == mode]
        t1 = mean([r["Tp_s"] for r in sub if r["p"] == 1])
        for p in sorted({r["p"] for r in sub}):
            g = [r for r in sub if r["p"] == p]
            tp = mean([r["Tp_s"] for r in g])
            alpha = mean([r["alpha_p"] for r in g])
            rows.append({"task": task, "mode": mode, "p": p, "n": len(g),
                         "W": mean([r["W_ratio"] for r in g]), "Tp": tp,
                         "Tsetup": mean([r["T_setup_s"] for r in g]),
                         "Tpar": mean([r["T_parallel_s"] for r in g]),
                         "Tred": mean([r["T_reduce_s"] for r in g]),
                         "alpha": alpha, "E": t1 / tp if tp else float("nan"),
                         "S": p - alpha * (p - 1)})
    return rows


def table(rows):
    hdr = ["mode", "p", "W(p)/W1", "trials", "Tp [s]", "Tsetup", "Tparallel", "Treduce",
           "alpha_p", "E_weak(p)", "S_scaled(p)", "ideal S"]
    body = [[r["mode"], str(r["p"]), f'{r["W"]:.3f}', str(r["n"]), f'{r["Tp"]:.2f}',
             f'{r["Tsetup"]:.3f}', f'{r["Tpar"]:.2f}', f'{r["Tred"]:.3f}',
             f'{r["alpha"]:.5f}', f'{r["E"]:.4f}', f'{r["S"]:.3f}', str(r["p"])] for r in rows]
    w = [max(len(h), *(len(b[i]) for b in body)) for i, h in enumerate(hdr)]
    sep = "+" + "+".join("-" * (x + 2) for x in w) + "+"
    out = [sep, "| " + " | ".join(h.rjust(w[i]) for i, h in enumerate(hdr)) + " |", sep]
    out += ["| " + " | ".join(c.rjust(w[i]) for i, c in enumerate(b)) + " |" for b in body]
    out.append(sep)
    return "\n".join(out)


def git_info():
    try:
        r = subprocess.run(["git", "log", "--reverse", "--format=%ct|%h|%s"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return None
        lines = [l.split("|", 2) for l in r.stdout.strip().splitlines() if l]
        return [(int(t), h, s) for t, h, s in lines]
    except FileNotFoundError:
        return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--logs", default="logs")
    ap.add_argument("--min-seconds", type=float, default=5700.0)
    args = ap.parse_args()
    audit = Audit()

    print("=" * 100)
    print("GUSTAFSON WEAK-SCALING LAB - VERIFICATION REPORT")
    print(f"generated : {time.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    print(f"logs dir  : {os.path.abspath(args.logs)}")
    print("=" * 100)

    all_rows, total_trial_s, total_cal_s, host = [], 0.0, 0.0, None
    for task in TASKS:
        recs = load(os.path.join(args.logs, f"{task}.jsonl"), audit)
        cal = [r for r in recs if r.get("record") == "calibration"]
        trials = [r for r in recs if r.get("record") == "trial"]
        audit.check(len(cal) == 1, f"{task}: exactly one calibration record")
        audit.check(len(trials) > 0, f"{task}: has trial records")
        if cal:
            host = host or cal[0].get("host")
            total_cal_s += cal[0].get("calibration_wall_s", 0.0)
        valid = [r for r in trials if validate_trial(task, r, audit)]
        audit.check(len(valid) == len(trials), f"{task}: all {len(trials)} trial records valid")
        audit.check({r["p"] for r in valid} >= {1, 2, 4, 8}, f"{task}: p in {{1,2,4,8}} covered")
        total_trial_s += sum(r["Tp_s"] for r in valid)

        groups = {}
        for r in valid:
            groups.setdefault((r["p"], r.get("mode")), set()).add(r["digest"])
        if task != "task4":
            for (p, _), ds in sorted(groups.items()):
                audit.check(len(ds) == 1, f"{task} p={p}: digest identical across trials")
        else:
            for p in sorted({r["p"] for r in valid}):
                ipc, shm = groups.get((p, "ipc"), set()), groups.get((p, "shm"), set())
                same = bool(ipc) and ipc == shm
                audit.check(same, f"task4 p={p}: IPC digest == SharedMemory digest")
                print(f"[hash] task4 p={p}: ipc={next(iter(ipc), 'n/a')[:16]}  "
                      f"shm={next(iter(shm), 'n/a')[:16]}  -> {'MATCH' if same else 'MISMATCH'}")
        if task == "task1" and valid:
            t1 = mean([r["Tp_s"] for r in valid if r["p"] == 1])
            audit.check(180.0 <= t1 <= 210.0 or args.min_seconds == 0,
                        f"task1: mean T1 = {t1:.1f}s inside [180, 210] s", warn_only=True)
        all_rows.append((task, summarize(task, valid) if valid else []))

    print()
    if host:
        print(f"host: {host.get('nodename')}  user: {host.get('login')}  {host.get('platform')}  "
              f"python {host.get('python')}  cpus={host.get('cpu_count')}")
    for task, rows in all_rows:
        print()
        print(TITLES[task])
        print(table(rows) if rows else "  (no valid trials)")

    print()
    print(f"cumulative recorded trial execution : {total_trial_s:9.1f} s  ({total_trial_s / 60:.1f} min)")
    print(f"calibration wall time (extra)       : {total_cal_s:9.1f} s  ({total_cal_s / 60:.1f} min)")
    audit.check(total_trial_s >= args.min_seconds,
                f"runtime gate: {total_trial_s:.0f} s >= {args.min_seconds:.0f} s")

    commits = git_info()
    if commits:
        span = commits[-1][0] - commits[0][0]
        print(f"git commits so far                  : {len(commits)} spanning {span / 60:.1f} min")
        for t, h, s in commits:
            print(f"   {time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))}  {h}  {s}")
        audit.check(span >= 95 * 60 or args.min_seconds == 0,
                    f"git span {span / 60:.1f} min >= 95 min", warn_only=True)
    else:
        print("git commits so far                  : (not a git repository)")

    print()
    print(f"checks passed: {len(audit.ok)}   warnings: {len(audit.warn)}   failures: {len(audit.fail)}")
    for m in audit.warn:
        print(f"  WARN  {m}")
    for m in audit.fail:
        print(f"  FAIL  {m}")
    print("VERDICT:", "PASS" if not audit.fail else "FAIL")
    sys.exit(0 if not audit.fail else 1)


if __name__ == "__main__":
    main()
