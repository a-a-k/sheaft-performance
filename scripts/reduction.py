"""Matched full and reduced forecasts on published inputs. No client logs here."""
import argparse
import json
import os
from pathlib import Path
import random
import time
import zipfile

from branch_cost import CHEAP, OUT, SCALE, trajectory
from series import setup
from service_replay import BINARY, SOURCES, digest, finish, materialize, measure, settings
from stand import write_json

SOURCE = "48970219421"
MANIFEST = "654c6694fb136ee7b33e8b784f456e7a6a2c79571384b2b840f0bacf28473d7e"
CASES = [(n, 100) for n in SCALE] + [(200, 28), (200, 20)]
METHODS = {"des": ("des", None), "direct_auto": ("direct_auto", None),
           "sheaft_auto": ("sheaft_auto", None), "one": ("des", "one"),
           "graph_one": ("sheaft_des", "one"), "guard": ("des", "guard"),
           "graph_guard": ("sheaft_des", "guard")}


def verify(records):
    for key in ("one", "guard"):
        if trajectory(records[key]) != trajectory(records["graph_" + key]):
            raise ValueError("different graph and direct trajectories for " + key)
    if trajectory(records["direct_auto"]) != trajectory(records["sheaft_auto"]):
        raise ValueError("different full trajectories")
    # Fallback is the full DES. Otherwise guard must have all the exact
    # client outcomes of the isolated DES, even when it skips the calendar.
    paths = {d["result"]["reduction"]["path"] for d in records["guard"]["draws"]}
    if len(paths) != 1:
        raise ValueError("selector changed between seeds")
    ref = "des" if paths == {"full"} else "one"

    def outcomes(row):
        return [(seed, {k: v for k, v in data.items() if k not in ("reduction", "peak_calendar")})
                for seed, data in trajectory(row)]

    if outcomes(records["guard"]) != outcomes(records[ref]):
        raise ValueError("guard changed outcomes of " + ref)


def inputs(block):
    folder = Path("archives") / SOURCE
    sums = (folder / "SHA256SUMS").read_bytes()
    if digest(sums) != MANIFEST:
        raise ValueError("different source manifest")
    hashes = {name: h for h, name in (line.split() for line in sums.decode().splitlines())}
    path = folder / f"branch-block-{block}.zip"
    if digest(path.read_bytes()) != hashes[path.name]:
        raise ValueError("different source block")
    previous = {}
    with zipfile.ZipFile(path) as src:
        for n in SCALE:
            for key in ("input", "model"):
                name = f"{key}-{n}.json"
                (OUT / name).write_bytes(src.read(name))
            old = json.loads(src.read(f"synthetic-{block}-{n}.json"))
            previous[n] = trajectory(old["records"]["des"])
    return previous


def synthetic(block):
    previous = inputs(block)
    rng = random.Random(7497 + block)
    cases = CASES.copy()
    rng.shuffle(cases)
    for n, db in cases:
        path = OUT / f"input-{n}.json"
        common = json.loads(path.read_bytes())
        assert (common["branches"], common["rate"], common["db_slots"]) == (n, 27900, 100)
        assert common["model"] == str(OUT / f"model-{n}.json")
        order = list(METHODS)
        rng.shuffle(order)
        records = {}
        for key in order:
            start = time.perf_counter_ns()
            cpu = time.process_time()
            engine, rule = METHODS[key]
            args = settings(dict(json.loads(path.read_bytes()), db_slots=db), engine)
            if rule:
                args["reduction"] = rule
            row = finish(block, key, OUT/f"estimate-{n}-{db}-{key}.json", args["rate"], start,
                         cpu, args, None, None, "synthetic")
            records[key] = row
            print(n, db, key, round(row["seconds"], 4), row["result"]["p95_us"], flush=True)
        verify(records)
        if db == 100 and trajectory(records["des"]) != previous[n]:
            raise ValueError("DES changed on replay")
        write_json(OUT / f"synthetic-{block}-{n}-{db}.json",
                   dict(block=block, branches=n, db_slots=db, order=order, records=records,
                        model_sha=digest(Path(common["model"]).read_bytes()),
                        input_sha=digest(path.read_bytes()), source_run=SOURCE, sha=os.environ["GITHUB_SHA"]))


def external(block):
    rng = random.Random(10942 + block)
    for run, (_, scenarios) in SOURCES.items():
        folder = materialize(run, block)
        pilot = (folder / "calibration.json").read_bytes()
        cal = json.loads(pilot)
        if not cal["saturated"] or cal["run"] != run:
            raise ValueError("missing matched pilot")
        for sc in scenarios:
            prefix = f"{run}-{block}-{sc}"
            order = list(METHODS) + list(CHEAP)
            rng.shuffle(order)
            records = {}
            for key in order:
                engine, rule = METHODS.get(key, (key, None))
                method = key if key in CHEAP else "separate/" + engine
                records[key] = measure(folder, block, sc, method, OUT/f"{prefix}-{key}.json",
                                       compact=True, reduction=rule)
            verify(records)
            write_json(OUT/f"external-{prefix}.json", dict(block=block, run=run, scenario=sc,
                       calibration=cal, pilot_sha256=digest(pilot), solver_sha=os.environ["GITHUB_SHA"],
                       order=order, records=records))
            print("Archived forecasts", prefix, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("block", type=int, choices=range(1, 8))
    block = parser.parse_args().block
    setup(OUT, "sheaft-load", binary=BINARY, package="Sheaft/internal/simulation + internal/flow",
          methods=list(METHODS) + list(CHEAP))
    external(block)
    synthetic(block)
