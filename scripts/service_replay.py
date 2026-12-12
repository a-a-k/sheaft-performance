"""Retrospective replay. This stage can read pilot archives only."""
import argparse
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import random
from statistics import mean
import subprocess
import time
import zipfile

from load_profile import MODEL, calibrated
from load_report import estimate
from score_load import interpolate
from series import precise, setup, synthetic
from stand import sla, write_json

# Digests of the published manifests, fixed before reprocessing the data.
SOURCES = {
    "48957237964": ("432f3e64a53aafa58bd0fde5f3401da1fd93b40eba8045a5a240c496abf15f83", ("0.50", "0.95", "1.10")),
    "48959883491": ("47c64ec41c5677877f6ccfd5c0b73888e85cfec0c2391f5f0e215fbf7554756e", ("0.95",)),
}
ENGINES = ("sheaft", "grouped", "des")
LAWS = ("legacy", "separate", "varying")
METHODS = [f"{law}/{mode}" for law in LAWS for mode in ENGINES] + ["interpolate", "hybrid", "capacity"]
OUT = Path("replay")
BINARY = "./sheaft-load"
NS = 1_000_000_000


def digest(data):
    return hashlib.sha256(data).hexdigest()


def archive(run, block, kind):
    folder = Path("archives") / run
    checksum = (folder / "SHA256SUMS").read_bytes()
    if digest(checksum) != SOURCES[run][0]:
        raise ValueError("source manifest changed")
    hashes = {name: h for h, name in (line.split() for line in checksum.decode().splitlines())}
    name = f"{kind}-block-{block}.zip"
    path = folder / name
    if digest(path.read_bytes()) != hashes[name]:
        raise ValueError(f"unexpected archive {name} from {run}")
    return zipfile.ZipFile(path)


def materialize(run, block):
    dest = Path("pilot") / run / str(block)
    dest.mkdir(parents=True, exist_ok=True)
    with archive(run, block, "pilot") as source:
        for key in ("calibration.json", "stair-1.json", "stair-2.json", "stair-1.tsv.gz", "stair-2.tsv.gz"):
            (dest / key).write_bytes(source.read(key))
    return dest


def stairs(folder, cal):
    legs = [json.loads((folder / f"stair-{i}.json").read_bytes()) for i in (1, 2)]
    if any([r["rate"] for r in leg] != cal["pilot_rates"] for leg in legs):
        raise ValueError("pilot levels changed")
    return legs


def capacity_series(folder, legs, c):
    # The old pilots used 30 s steps separated by 40 s of drain time.
    samples, phases = [], []
    for i, leg in enumerate(legs, 1):
        windows = {}
        for k, r in enumerate(leg):
            if (r["warm_s"], r["duration_s"]) != (5, 25):
                raise ValueError("unexpected pilot schedule")
            busy = ((r["max_haproxy_backend_queue"] or 0) > 0 or
                    min(r["cpu_cores"][s] for s in ("wp1", "wp2")) >= .675)
            if busy and r["rate"] > c and r["goodput"] < .95 * r["rate"]:
                windows[k] = [0] * 5
        if not windows:
            continue
        with gzip.open(folder / f"stair-{i}.tsv.gz", "rb") as stream:
            for line in stream:
                phase, t, latency, ok, _ = map(int, line.split())
                if not ok or phase not in windows:
                    continue
                age = t + latency - (70 * phase + 5) * 1_000_000
                if 0 < age <= 25_000_000:
                    windows[phase][(age - 1) // 5_000_000] += 1
        for phase, counts in windows.items():
            if sum(counts) != leg[phase]["completions"]:
                raise ValueError("calibration completions disagree with pilot journal")
            phases.append([i, phase])
            samples.extend(count / 5 for count in counts)
    if not samples or not sum(samples):
        return dict(rates=[c], fallback=True, phases=phases)
    scale = c / mean(samples)
    return dict(rates=[s * scale for s in samples], raw=samples, fallback=False, phases=phases)


def cheap(method, rate, c, legs):
    pairs = list(zip(*legs))
    if method == "interpolate":
        return interpolate(pairs, rate)
    last = None
    for pair in pairs:
        if not all(sla(r) for r in pair):
            break
        last = pair
    if last and pairs[0][0]["rate"] <= rate <= last[0]["rate"]:
        return interpolate(pairs, rate)
    if method == "hybrid":
        return None  # route this one case to the direct queue
    if method != "capacity" or not last:
        raise ValueError("missing low-load reference")
    p95 = mean(r["p95_us"] for r in last) if rate <= c else 5_000_000 + 64e6 / c
    return dict(goodput=min(rate, c), success=min(1., c / rate), p95_us=p95)


def select_engine(engine, profile):
    if engine not in ("direct_auto", "sheaft_auto"):
        return engine
    if profile["arrival"] != "regular":
        raise ValueError("the load-based selector requires a periodic input")
    grouped = (profile["slots_per_branch"] > 1 and
               math.ceil(profile["rate"] * .005) > profile["branches"])
    if engine == "direct_auto":
        return "grouped" if grouped else "des"
    return "sheaft" if grouped else "sheaft_des"


def settings(base, engine):
    selected = select_engine(engine, base)
    des = selected in ("des", "sheaft_des")
    return dict(base, mode=selected, delta_us=1000 if des else 5000, bin_us=1000 if des else 10000)


def parameters(cal, rate, law, engine):
    base = (calibrated(cal) if law == "legacy" else
            dict(synthetic(1, .95), app=cal["app"], db=cal["db"], phase=0))
    return settings(dict(base, model=str(MODEL), endpoint="haproxy:GET /", rate=rate,
                         connections_per_branch=32, queue_wait_us=5_000_000), engine)


def measure(folder, block, scenario, method, output, *, compact=False, reduction=None):
    # The same persistent Python driver starts with unpacked pilot files.
    start = time.perf_counter_ns()
    self_cpu = time.process_time()
    cal = json.loads((folder / "calibration.json").read_bytes())
    rate = cal["C"] * float(scenario)
    law = "interpolate"
    shortcut, sequence, args = None, None, None
    if "/" not in method:
        shortcut = cheap(method, rate, cal["C"], stairs(folder, cal))
        if shortcut is None and method != "hybrid":
            raise ValueError("pilot cannot bracket requested load")
    if shortcut is None:
        law, engine = ("separate", "grouped") if method == "hybrid" else method.split("/")
        args = parameters(cal, rate, law, engine)
        if reduction:
            args["reduction"] = reduction
        if compact:
            args["compact_routes"] = True
        if law == "varying":
            sequence = capacity_series(folder, stairs(folder, cal), cal["C"])
        elif law == "separate":
            sequence = dict(rates=[cal["C"]], fallback=False)
    return finish(block, method, output, rate, start, self_cpu, args, sequence, shortcut, law)


def finish(block, method, output, rate, start, self_cpu, args, sequence, shortcut, law):
    prepared = time.perf_counter_ns()
    rows, samples = [], []
    if shortcut is not None:
        result = dict(shortcut, repetitions=0, precise=True, kernel_seconds=0, prepare_seconds=0)
        path = "interpolate" if method == "hybrid" else method
    else:
        engine = args["mode"]
        path = law + "/" + engine
        for rep in range(9):
            seed = 20261211 + 100 * block + rep
            config = dict(args, seed=seed)
            offset = 0
            if sequence is not None:
                rates = sequence["rates"]
                if len(rates) > 1:
                    offset = random.Random(seed).randrange(len(rates))
                config["start_limit"] = dict(window_us=5_000_000, rates=rates[offset:] + rates[:offset])
            t = time.perf_counter()
            proc = subprocess.run(["/usr/bin/time", "-f", "%U %S %M", "-o", "usage.tmp", BINARY],
                                  input=json.dumps(config), capture_output=True, text=True, timeout=180)
            if proc.returncode:
                raise RuntimeError(proc.stderr)
            elapsed = time.perf_counter() - t
            sample = json.loads(proc.stdout)
            user, system, rss = map(float, Path("usage.tmp").read_text().split())
            resolved = sample.get("routes_resolved", len(sample.get("sheaft_paths", [])))
            expected = config["branches"] if engine in ("sheaft", "sheaft_des") else 0
            if sample["method"] != engine or resolved != expected:
                raise ValueError("wrong engine or topology")
            samples.append(sample)
            rows.append(dict(seed=seed, shift=offset, result=sample, seconds=elapsed,
                             cpu=user+system, rss_kib=int(rss)))
            if precise(samples):
                break
        result = estimate(rows)
    write_json(output, result)
    wall = (time.perf_counter_ns() - start) / NS
    return dict(method=method, path=path, rate=rate, result=result, seconds=wall,
                driver_cpu_seconds=time.process_time()-self_cpu,
                input_seconds=(prepared-start)/NS, common_config=args, profile=sequence, draws=rows)


def check_equivalence(records):
    # A single PHP slot and periodic low-rate arrivals imply singleton service
    # in these experiments. Any difference would invalidate the comparison.
    def trace(row):
        return [(s["shift"], s["seed"], {k: v for k, v in s["result"].items()
                 if k not in {"method", "sheaft_paths", "prepare_seconds", "kernel_seconds"}})
                for s in row["draws"]]
    for law in LAWS:
        paths = [trace(records[law + "/" + m]) for m in ENGINES]
        if not (paths[0] == paths[1] == paths[2]):
            raise ValueError("mismatched service trajectories " + law)
    hybrid = records["hybrid"]
    if hybrid["draws"] and trace(hybrid) != trace(records[hybrid["path"]]):
        raise ValueError("hybrid changed queue result")


def predict():
    setup(OUT, "sheaft-load", binary=BINARY, package="Sheaft/internal/simulation + internal/flow",
          methods=METHODS)
    cases = [(run, block, scenario) for run, (_, scenarios) in SOURCES.items()
             for block in range(1, 8) for scenario in scenarios]
    rng = random.Random(642108)
    rng.shuffle(cases)
    for run, block, scenario in cases:
        folder = materialize(run, block)
        prefix = f"{run}-{block}-{scenario}"
        keys = METHODS.copy()
        rng.shuffle(keys)
        records = {key: measure(folder, block, scenario, key, OUT/f"{prefix}-{key.replace('/', '-')}.json")
                   for key in keys}
        check_equivalence(records)
        raw = (folder / "calibration.json").read_bytes()
        cal = json.loads(raw)
        if cal["run"] != run or not cal["saturated"]:
            raise ValueError("wrong or unsaturated pilot")
        meta = dict(run=run, block=block, scenario=scenario, pilot_sha256=digest(raw),
                    calibration=cal, records=records, order=keys, solver_sha=os.getenv("GITHUB_SHA"))
        write_json(OUT / f"case-{prefix}.json", meta)
        print("Saved", prefix, "C", cal["C"], flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=["predict", "score"])
    if parser.parse_args().stage == "predict":
        predict()
    else:
        from service_score import score
        score()
