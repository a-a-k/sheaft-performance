"""Replay the common archived seeds with separate clocks for the process and flow.Run."""
import json
import os
import random
import statistics
import subprocess
import sys
import time
from pathlib import Path

from series import setup


def archived_rows(path, block, scale):
    env = json.loads((path / "environment.json").read_text())
    if (env["commit"], env["run"]) != (os.environ["MEASURED_SHA"], os.environ["MEASURED_RUN"]):
        raise ValueError("archived inputs from unexpected commit or workflow run")
    by_seed = {}
    for line in (path / "raw.jsonl").read_text().splitlines():
        row = json.loads(line)
        c = row["config"]
        mode = c["mode"]
        if (row["block"], row["scale"], row["factor"]) != (block, scale, .95):
            continue
        if mode != "des" and (mode not in ("tsfg", "direct") or (c["delta_us"], c["bin_us"]) != (5000, 10000)):
            continue
        modes = by_seed.setdefault(c["seed"], {})
        if mode in modes:
            raise ValueError("duplicate archived input")
        modes[mode] = row
    complete = [m for _, m in sorted(by_seed.items()) if len(m) == 3]
    if len(complete) < 3:
        raise ValueError("expected at least three common archived seeds")
    ordered = [r for m in complete for r in m.values()]
    random.Random(4099 * block + scale).shuffle(ordered)
    return ordered, [complete[0][mode] for mode in ("des", "direct", "tsfg")]


def replay(rows):
    start = time.perf_counter_ns()
    payload = "".join(json.dumps(r["config"]) + "\n" for r in rows)
    proc = subprocess.run(["/usr/bin/time", "-f", "%U %S %M", "-o", "results/resources.tmp", "./flow"],
                          input=payload, capture_output=True, text=True, timeout=900, check=True)
    wall = time.perf_counter_ns()-start
    output = list(map(json.loads, proc.stdout.splitlines()))
    if len(output) != len(rows):
        raise ValueError("incomplete solver output")
    for recorded, observed in zip(rows, output):
        if observed["result"] != recorded["result"]:
            raise ValueError(f"changed solver output for {recorded['config']}")
    return [v["kernel_ns"] for v in output], wall


def measure(block):
    out = Path("results")
    setup(out, entrypoint="cmd/kernel-audit")
    data, batch_times = [], []
    for scale in (1, 10, 100):
        ordered, prime = archived_rows(Path(f"inputs/block-{scale}-{block}"), block, scale)
        cold, cold_wall = [], []
        for phase in (("warm", "cold") if (block+scale) % 2 else ("cold", "warm")):
            if phase == "warm":
                clocks, batch_wall = replay(prime + ordered)
                warm = clocks[len(prime):]
                batch_times.append(dict(scale=scale, prime_modes=[r["config"]["mode"] for r in prime],
                    prime_kernel_ns=clocks[:len(prime)], batch_wall_including_prime_ns=batch_wall))
            else:
                for row in ordered:
                    clock, wall = replay([row])
                    cold.append(clock[0])
                    cold_wall.append(wall)
        for row, ck, wall, wk in zip(ordered, cold, cold_wall, warm, strict=True):
            c = row["config"]
            data.append(dict(block=block, scale=scale, mode=c["mode"], seed=c["seed"],
                full_cold_ns=wall, kernel_cold_ns=ck, kernel_warm_ns=wk, result=row["result"]))
    (out / "audit.json").write_text(json.dumps(dict(block=block, measured_sha=os.environ["MEASURED_SHA"],
        measured_run=os.environ["MEASURED_RUN"], cells=data, warm_batches=batch_times), indent=2))
    (out / "resources.tmp").unlink(missing_ok=True)


def summarize():
    files = list(Path("inputs").glob("kernel-block-*/audit.json"))
    blocks = {a["block"]: a for a in (json.loads(f.read_text()) for f in files)}
    if set(blocks) != set(range(1, 8)):
        raise ValueError("expected all seven independent runner blocks")
    lines = ["# Timing audit of cmd/flow", "", "The original local cohort/event solver is replayed on "
        "the same archived seeds for each method. Each result, including work counters, must match the archive.",
        "", "Median paired DES / local cohort time for equal repetitions. Seven independent runners.",
        "", "| Scale | Fresh process | flow.Run, fresh process | flow.Run, reused process |",
        "|---:|---:|---:|---:|"]
    for scale in (1, 10, 100):
        ratios = []
        for clock in ("full_cold_ns", "kernel_cold_ns", "kernel_warm_ns"):
            paired = []
            for a in blocks.values():
                times = {m: sum(r[clock] for r in a["cells"] if r["scale"] == scale and r["mode"] == m)
                         for m in ("des", "tsfg")}
                paired.append(times["des"] / times["tsfg"])
            ratios.append(f"{statistics.median(paired):.3f} ({min(paired):.3f}–{max(paired):.3f})")
        lines.append(f"|{scale}|"+"|".join(ratios)+"|")
    lines += ["", "The kernel clock covers initialization, simulated warmup, measurement, draining and aggregation. "
              "Warm cells also have three priming calls per scale, recorded separately. "
              "Monte Carlo stopping costs and external accuracy remain part of the original experiment."]
    report = "\n".join(lines)+"\n"
    out = Path("results")
    out.mkdir(exist_ok=True)
    (out/"audit.md").write_text(report)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        f.write(report)


if __name__ == "__main__":
    if sys.argv[1] == "summary":
        summarize()
    else:
        measure(int(sys.argv[1]))
