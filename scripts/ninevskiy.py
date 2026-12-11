"""Run the author's SimPy code in its pinned source tree and retain the raw log."""
import gzip
import collections
import json
import os
import platform
import random
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import numpy as np


def inspect_start_order(path):
    from load_testing_sim.optimization.stats import get_degradation_level, get_fail_level

    groups = collections.defaultdict(lambda: [0, 0, 0])
    earlier = 0
    maximum = 0
    with path.open(encoding="utf-8") as log:
        for line in log:
            fields = line.split("\t")
            if fields[0] != "REQUEST":
                continue
            start, stop = int(fields[4]), int(fields[5])
            second = start // 1000
            earlier += second < maximum
            maximum = max(second, maximum)
            group = groups[second]
            group[0] += 1
            if fields[-2] == "OK":
                group[1] += 1
                group[2] += stop-start
    counts, means, failures = [], [], []
    for second in range(maximum+1):
        total, ok, elapsed = groups[second]
        counts.append(total)
        means.append(elapsed//ok if ok else (10**10 if total else 0))
        failures.append((total-ok)/total if total else 0)
    return dict(requests=sum(counts), starts_before_running_max_second=earlier,
                by_start_second=dict(degradation_rps=get_degradation_level(counts, means, 1000),
                                     fail_rps=get_fail_level(counts, failures, .10)))


def main():
    count = int(sys.argv[1])
    upstream = Path("upstream").resolve()
    cases = upstream / "exps" / "predict_ability"
    replay = cases / f"{count}_server_sim"
    real = cases / ("1_server" if count == 1 else "2_servers")
    out = Path("results").resolve()
    out.mkdir(exist_ok=True)
    sys.path.insert(0, str(upstream / "simulations"))
    from load_testing_sim.optimization.stats import get_stats

    seed = 20261211
    random.seed(seed)
    np.random.seed(seed)
    sys.argv = ["run_sim.py", str(replay / "settings.json"), str(out)]
    start = time.perf_counter()
    runpy.run_path(str(replay / "run_sim.py"), run_name="__main__")
    elapsed = time.perf_counter() - start
    log = out / "simulation.log"
    thresholds = get_stats(str(log), 1000, 10)
    summary = dict(replicas=count, seed=seed, upstream_commit=subprocess.check_output(
        ["git", "-C", str(upstream), "rev-parse", "HEAD"], text=True).strip(),
        run=os.getenv("GITHUB_RUN_ID"), python=platform.python_version(),
        wall_seconds=elapsed, replay_thresholds_rps=thresholds,
        order_diagnostic=inspect_start_order(log), archive={})
    for key, folder in [("stand", real), ("simpy", replay)]:
        stats = json.loads((folder / "js/global_stats.json").read_text())
        duration = re.search(r"duration\s*:\s*(\d+) seconds", (folder / "index.html").read_text())
        summary["archive"][key] = dict(seconds=int(duration[1]), requests=stats["numberOfRequests"])
    if count == 2:
        summary["published_thresholds_rps"] = {"stand": [261, 289], "simpy": [245, 279]}
    summary["archived_optuna_studies"] = {}
    for db in sorted((upstream / "exps").rglob("*.db")):
        with sqlite3.connect(f"file:{db}?mode=ro", uri=True) as connection:
            summary["archived_optuna_studies"][str(db.relative_to(upstream))] = dict(
                connection.execute("select state,count(*) from trials group by state"))
    with log.open("rb") as src, gzip.open(out / "simulation.log.gz", "wb") as dst:
        shutil.copyfileobj(src, dst)
    log.unlink()
    (out / "summary.json").write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            print(f"## {count} replica(s)\n\n```json\n{json.dumps(summary, indent=2)}\n```", file=stream)


if __name__ == "__main__":
    main()
