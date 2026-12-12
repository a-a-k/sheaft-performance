"""First series. Each Actions runner executes a paired, randomized block on one CPU."""
import argparse
import json
import math
import os
import platform
import random
import statistics
import subprocess
import time
from pathlib import Path

METHOD_NAMES = {"tsfg": "local cohorts with graph routing", "direct": "local cohorts with direct routing",
                "des": "per-request DES", "m0": "local cohort counters"}


def synthetic(scale, factor):
    # This anchor is an archived prediction. C for the new stand is measured separately.
    return dict(arrival="regular", rate=279 * scale * factor / .95, warm_us=15_000_000,
                duration_us=600_000_000, branches=2, slots_per_branch=scale, db_slots=scale,
                outstanding_limit_per_branch=1024*scale, deadline_us=10_000_000,
                app=dict(kind="gamma", mean_us=5000, sd_us=4000, resolution_us=100),
                db=dict(kind="exp", mean_us=1000, sd_us=0, resolution_us=100))


def variants(wide):
    cells = [(5, 10)]
    if wide:
        cells += [(1, 1), (1, 10), (1, 50), (10, 10)]
    return ([("des", 1, 1)] +
            [(engine, delta, width) for delta, width in cells for engine in ("direct", "tsfg")] +
            [("m0", step, step) for step in ((1, 5, 10) if wide else (5,))])


def precise(rows):
    n = len(rows)
    if n < 3:
        return False
    # Two-sided t intervals computed on independent full simulation replications.
    critical = {3: 4.303, 4: 3.183, 5: 2.776, 6: 2.571, 7: 2.447, 8: 2.365, 9: 2.306}[n]
    series = [[r["window_completions"] for r in rows]]
    rel = [True]
    if rows[0]["client_outcomes"]:
        if any(r["p95_us"] is None or not r["offered"] for r in rows):
            return False
        series = [[r["p95_us"] for r in rows], [r["goodput"] for r in rows],
                  [r["ok"] / r["offered"] for r in rows]]
        rel = [True, True, False]
    return all(critical * statistics.stdev(v) / math.sqrt(n) <=
               (.05 * statistics.mean(v) if relative else .005)
               for v, relative in zip(series, rel))


def block(binary, out, params, factor, block_id, scale, wide, label, *, cells=None):
    if cells is None:
        cells = variants(wide)
    samples = {k: [] for k in cells}
    rows = []
    for rep in range(9):
        order = [k for k in cells if not precise(samples[k])]
        if not order:
            break
        random.Random(701 + block_id*101 + rep).shuffle(order)
        for mode, step, width in order:
            config = dict(params, seed=20261211 + block_id*100 + rep, mode=mode,
                          delta_us=step*1000, bin_us=width*1000)
            metricfile = out / "resources.tmp"
            start = time.perf_counter()
            proc = subprocess.run(["/usr/bin/time", "-f", "%U %S %M", "-o", str(metricfile), binary],
                                  input=json.dumps(config), text=True, capture_output=True,
                                  timeout=600)
            if proc.returncode:
                raise RuntimeError(f"{mode} failed with exit code {proc.returncode}: {proc.stderr}")
            seconds = time.perf_counter() - start
            user, system, rss = map(float, metricfile.read_text().split())
            result = json.loads(proc.stdout)
            row = dict(label=label, scale=scale, factor=factor, block=block_id, repetition=rep,
                       config=config, result=result, seconds=seconds, cpu=user+system, rss_kib=int(rss))
            samples[(mode, step, width)].append(result)
            rows.append(row)
            with (out / "raw.jsonl").open("a") as stream:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    for key, sample in samples.items():
        print(label, scale, factor, key, len(sample), "precision", precise(sample), flush=True)
    return rows


def setup(out, entrypoint="cmd/flow", *, binary="./flow", package="internal/flow", methods=METHOD_NAMES):
    import resource  # Only the Linux measurement process sets a memory limit.

    out.mkdir(parents=True, exist_ok=True)
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    resource.setrlimit(resource.RLIMIT_AS, (8*1024**3, 8*1024**3))
    os.environ["GOMAXPROCS"] = "1"
    manifest = dict(program=entrypoint, solver_package=package, solver_modes=methods,
        solver_commit=os.getenv("MEASURED_SHA") or os.getenv("GITHUB_SHA"),
        cpu=cpu, kernel=platform.release(), runner_go=subprocess.check_output(
        ["go", "version"], text=True).strip(), binary_build=subprocess.check_output(
        ["go", "version", "-m", binary], text=True).splitlines(), machine=platform.machine(),
        model=next(l.split(":",1)[1].strip() for l in Path("/proc/cpuinfo").read_text().splitlines()
                   if l.startswith("model name")), commit=os.getenv("GITHUB_SHA"),
        run=os.getenv("GITHUB_RUN_ID"), attempt=os.getenv("GITHUB_RUN_ATTEMPT"))
    (out / "environment.json").write_text(json.dumps(manifest, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("scale", type=int, choices=(1, 10, 100))
    p.add_argument("block", type=int)
    args = p.parse_args()
    output = Path("results")
    setup(output)
    for load in ((.50, .95, 1.10) if args.scale == 1 else (.95,)):
        block("./flow", output, synthetic(args.scale, load), load, args.block, args.scale,
              args.scale == 1, "synthetic")
    (output / "resources.tmp").unlink(missing_ok=True)
