"""Matched, independent choices of routing and service in the Sheaft extension."""
import argparse
import json
import os
from pathlib import Path
import random
import shutil
import subprocess
import time
import zipfile

from load_profile import MODEL
from series import setup, synthetic as synthetic_params
from service_replay import BINARY, SOURCES, digest, finish, materialize, measure, settings
from stand import write_json

SCALE = (2, 20, 200)
MODES = ("des", "sheaft_des", "grouped", "sheaft", "direct_auto", "sheaft_auto")
CHEAP = ("interpolate", "hybrid", "capacity")
OUT = Path("paired")
SYNTHETIC_HASH = "1007371d69cdc92ab0ad3f076b061dfb8ebe0549f2b3e90cec451ed82fb15588"


def topology(n):
    """Replicate the two-service branch; preserve one ingress and one DB."""
    dest = OUT / f"model-{n}.json"
    if n == 2:
        shutil.copyfile(MODEL, dest)
        return dest
    graph = json.loads(MODEL.read_bytes())
    services = {item["id"]: item for item in graph["services"]}
    graph["services"] = [services["haproxy"]]
    graph["edges"] = []
    options = []
    for idx in range(1, n+1):
        proxy, app = f"nginx{idx}", f"wp{idx}"
        graph["services"].extend([dict(services["nginx1"], id=proxy, name=f"Nginx {idx}"),
                                  dict(services["wp1"], id=app, name=f"WordPress {idx}")])
        for src, dst in (("haproxy", proxy), (proxy, app), (app, "db")):
            graph["edges"].append({"id": src+"-"+dst, "from": src, "to": dst, "kind": "sync", "blocking": True})
        options.append({"type": "all_of", "services": [proxy, app]})
    graph["services"].append(services["db"])
    graph["predicates"]["front-page.available"]["children"][0]["children"] = options
    graph["metadata"]["source_ref"] = f"https://github.com/a-a-k/sheaft-performance/blob/{os.environ['GITHUB_SHA']}/scripts/branch_cost.py"
    write_json(dest, graph)
    return dest


def payload(sample):
    return {k: v for k, v in sample.items() if k not in {
        "method", "routes_resolved", "sheaft_paths", "kernel_seconds", "prepare_seconds"}}


def trajectory(record):
    return [(r["seed"], payload(r["result"])) for r in record["draws"]]


def verify(records, external=False):
    for graph, direct in [("sheaft_des", "des"), ("sheaft", "grouped")]:
        if trajectory(records[graph]) != trajectory(records[direct]):
            raise ValueError(f"routing changed results or event counts for {direct}")
    for auto in ("direct_auto", "sheaft_auto"):
        selected = records[auto]["common_config"]["mode"]
        if selected not in MODES[:4] or trajectory(records[auto]) != trajectory(records[selected]):
            raise ValueError("selector failed to reproduce chosen method")
    if external and trajectory(records["sheaft"]) != trajectory(records["des"]):
        raise ValueError("single-slot, sparse arrivals should agree in every repeat")


def reference(block):
    folder = Path("archives/48959222443")
    checks = (folder/"SHA256SUMS").read_bytes()
    if digest(checks) != SYNTHETIC_HASH:
        raise ValueError("unrecognized synthetic archive")
    hashes = {key: value for value, key in (line.split() for line in checks.decode().splitlines())}
    path = folder / f"load-predictions-{block}.zip"
    if digest(path.read_bytes()) != hashes[path.name]:
        raise ValueError("invalid synthetic samples")
    with zipfile.ZipFile(path) as src:
        rows = [json.loads(line) for line in src.read("raw.jsonl").splitlines()]
    ref = {m: [] for m in ("des", "sheaft", "grouped")}
    for row in rows:
        if row["label"] != "synthetic" or row["scale"] != 100:
            continue
        c = row["config"]
        if c["mode"] != "des" and c["delta_us"] != 5000:
            continue
        if row["block"] != block or row["repetition"] != len(ref[c["mode"]]):
            raise ValueError("bad block or repeat order")
        ref[c["mode"]].append((c["seed"], payload(row["result"])))
    sample = next(r["config"] for r in rows if r["label"] == "synthetic" and r["scale"] == 100)
    assert sample["branches"] == 2 and sample["rate"] == 27900 and sample["arrival"] == "regular"
    assert sample["db_slots"] == sample["slots_per_branch"] == 100
    assert sample["connections_per_branch"] == 3200 and sample["outstanding_limit_per_branch"] == 102400
    return sample, ref


def synthetic(block):
    original, previous = reference(block)
    rng = random.Random(91527 + block)
    sizes = list(SCALE)
    rng.shuffle(sizes)
    for n in sizes:
        model = topology(n)
        common = dict(original, branches=n, slots_per_branch=200//n, connections_per_branch=6400//n,
                      outstanding_limit_per_branch=204800//n, model=str(model), compact_routes=True)
        for field in ("mode", "delta_us", "bin_us", "seed"):
            common.pop(field)
        path = OUT / f"input-{n}.json"
        write_json(path, common)
        records = {}
        order = list(MODES)
        rng.shuffle(order)
        for key in order:
            start = time.perf_counter_ns()
            cpu = time.process_time()
            args = settings(json.loads(path.read_bytes()), key)
            row = finish(block, key, OUT/f"aggregate-{n}-{key}.json", args["rate"], start,
                         cpu, args, None, None, "synthetic")
            records[key] = row
            print(n, key, row["path"], round(row["seconds"], 3), row["result"]["p95_us"], flush=True)
        verify(records)
        if n == 2:
            for method, old in previous.items():
                if trajectory(records[method]) != old:
                    raise ValueError(f"the original {method} results changed on replay")
        write_json(OUT / f"synthetic-{block}-{n}.json",
                   dict(block=block, branches=n, order=order, records=records, model_sha=digest(model.read_bytes()),
                        source_run="48959222443", sha=os.environ["GITHUB_SHA"]))


def external(block):
    rng = random.Random(86100 + block)
    for run, (_, scenarios) in SOURCES.items():
        folder = materialize(run, block)
        pilot = (folder / "calibration.json").read_bytes()
        cal = json.loads(pilot)
        if not cal["saturated"] or cal["run"] != run:
            raise ValueError("missing local pilot")
        for scenario in scenarios:
            prefix = f"{run}-{block}-{scenario}"
            order = list(MODES + CHEAP)
            rng.shuffle(order)
            records = {}
            for key in order:
                method = key if key in CHEAP else "separate/" + key
                records[key] = measure(folder, block, scenario, method, OUT/f"{prefix}-{key}.json", compact=True)
            verify(records, external=True)
            write_json(OUT/f"external-{prefix}.json", dict(block=block, run=run, scenario=scenario,
                calibration=cal, pilot_sha256=digest(pilot), solver_sha=os.environ["GITHUB_SHA"],
                order=order, records=records))
            print("Archived forecasts", prefix, flush=True)


def check():
    """Prove graph coverage outside the timed calls, including all 200 paths."""
    OUT.mkdir(exist_ok=True)
    proof = {}
    for n in SCALE:
        common = dict(synthetic_params(100, .95), model=str(topology(n)), endpoint="haproxy:GET /",
                      branches=n, slots_per_branch=200//n, connections_per_branch=6400//n,
                      outstanding_limit_per_branch=204800//n, queue_wait_us=5000000, seed=103,
                      warm_us=0, duration_us=500000)
        expected = {("haproxy", f"nginx{i}", f"wp{i}", "db") for i in range(1, n+1)}
        rows = {}
        for mode in MODES:
            args = settings(common, mode)
            result = json.loads(subprocess.check_output(["./build/sheaft-load"], input=json.dumps(args), text=True))
            if mode.startswith("sheaft"):
                assert set(map(tuple, result["sheaft_paths"])) == expected
            if mode.endswith("_auto"):
                assert args["mode"] == (("sheaft_des" if n == 200 else "sheaft") if mode.startswith("sheaft")
                                        else ("des" if n == 200 else "grouped"))
            rows[mode] = dict(common_config=args, draws=[dict(seed=103, result=result)])
        verify(rows)
        assert rows["des"]["draws"][0]["result"]["injection_updates"] == 13950
        proof[n] = rows["sheaft_des"]["draws"][0]["result"]["sheaft_paths"]
        print("Matched", n, "routes on both graph paths and both equivalent pairs", flush=True)
    write_json(Path("build/routes.json"), proof)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("block", choices=["check", *map(str,range(1,8))])
    action = parser.parse_args().block
    if action == "check":
        check()
        raise SystemExit(0)
    block = int(action)
    setup(OUT, "sheaft-load", binary=BINARY, package="Sheaft/internal/simulation + internal/flow",
          methods=MODES + CHEAP)
    external(block)
    synthetic(block)
