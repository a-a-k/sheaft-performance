"""Measure four reporting paths on the same complete two-branch simulation."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
from statistics import median
import time

from nine_block import REFERENCE
from nine_pair import OUT, SEED, execute, write_json

ENGINES = ("sheaft", "direct", "fifo")
MODES = ("twice", "once", "memory", "summary")
KEYS = ("legacy", "by_start_second", "requests", "starts_before_running_max_second")


def digest(path):
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def reference(path, expected_sha=REFERENCE):
    """Independently reconstruct both second series from an exact SimPy trace."""
    events = []
    sha = hashlib.sha256()
    with path.open("rb") as f:
        for line in f:
            if line.startswith(b"REQUEST\t"):
                sha.update(line)
                cols = line.split(b"\t")
                start = int(cols[4])
                events.append((start//1000, int(cols[5])-start, cols[6]==b"OK"))
    assert sha.hexdigest() == expected_sha
    size = max(t for t, _, _ in events)+1
    legacy = [[0, 0, 0] for _ in range(size)]
    by_start = [[0, 0, 0] for _ in range(size)]
    latest = late = 0
    for t, duration, ok in events:
        late += t < latest
        latest = max(latest, t)
        for group in (legacy[latest], by_start[t]):
            group[0] += 1
            if ok:
                group[1] += 1
                group[2] += duration
    return dict(Legacy=legacy, ByStart=by_start, Late=late)


def run():
    assert os.environ["NINE_TRACE"] == "0"
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    records = []
    for repeat in range(3):
        order = [(m, mode) for m in ENGINES for mode in MODES]
        random.Random(SEED+repeat).shuffle(order)
        for m, mode in order:
            folder = OUT/f"{repeat}-{m}-{mode}"
            begin = time.process_time()
            row = execute(folder, 2, m, SEED, scoring=mode)
            parent = time.process_time()-begin
            row.update(mode=mode, repeat=repeat, folder=folder.name, parent_cpu_s=parent)
            records.append(row)
            print(repeat, m, mode, round(row["wall_s"], 5), flush=True)

    # All measurements are complete before verification or compression starts.
    source = OUT/"0-sheaft-twice"/"simulation.log"
    bins = reference(source)
    write_json(OUT/"seconds.json", bins)
    full_hash = digest(source)
    tapes = {name: digest(source.parent/name) for name in ("starts.bin", "service.bin")}
    ref = next(r for r in records if r["method"]=="sheaft" and r["mode"]=="twice")
    expected = {k:ref[k] for k in KEYS}
    assert expected["legacy"] == dict(degradation_rps=272, fail_rps=307)
    assert expected["by_start_second"] == dict(degradation_rps=262, fail_rps=288)
    for row in records:
        folder = OUT/row["folder"]
        assert all(digest(folder/name) == value for name, value in tapes.items())
        assert {k:row[k] for k in KEYS} == expected, row["folder"]
        assert json.loads((folder/"thresholds.json").read_bytes()) == expected
        counts = row["detail"]["counts"]
        assert [counts[k] for k in ("Started","Answered","OK","Pending")] == [240600,236962,206740,3638]
        if row["mode"] != "twice":
            assert row["detail"].pop("seconds") == bins, row["folder"]
        log = folder/"simulation.log"
        if row["mode"] == "summary":
            assert not log.exists()
        else:
            row["log_sha256"] = digest(log)
            assert row["log_sha256"] == full_hash, row["folder"]

    # Save one copy of the identical logs and input arrays.
    with source.open("rb") as f, gzip.open(source.with_suffix(".log.gz"), "wb", compresslevel=1) as out:
        shutil.copyfileobj(f, out)
    (OUT/"direct").mkdir()
    for name in tapes:
        shutil.copyfile(source.parent/name, OUT/"direct"/name)
    lines = ["## Two branches, one CPU, three timings per cell", "",
             "All saved logs are byte-identical. REQUEST rows match original SimPy. "
             "Both second series and thresholds match (272/307 and 262/288). "
             "Summary omits the log. All times include input generation, process and output.", "",
             "| Method | Mode | Median s | Min s | Max s | Input s | Call s | Final scoring s |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    medians = {}
    for m in ENGINES:
        medians[m] = {}
        for mode in MODES:
            group = [r for r in records if r["method"]==m and r["mode"]==mode]
            times = [r["wall_s"] for r in group]
            medians[m][mode] = median(times)
            phases = [median(r[key] for r in group) for key in ("input_s","call_s","score_s")]
            values = [median(times), min(times), max(times), *phases]
            lines.append(f"|{m}|{mode}|" + "|".join(f"{x:.5f}" for x in values) + "|")
    write_json(OUT/"scoring.json", dict(run=os.environ["GITHUB_RUN_ID"], sha=os.environ["GITHUB_SHA"],
               cpu=cpu, trace=False, request_sha256=REFERENCE, log_sha256=full_hash, tapes=tapes,
               thresholds=expected, seconds=len(bins["ByStart"]), medians=medians, records=records))
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print("\n".join(lines), file=out)


if __name__ == "__main__":
    run()
