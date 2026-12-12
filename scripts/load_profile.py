"""Measure the research extension and two controls, without access to control journals."""
import hashlib
import json
import os
from pathlib import Path
import sys
import time

from series import block, setup, synthetic
from stand import runner_boot, schedule, write_json

METHODS = {"sheaft": "Sheaft research extension, grouped service",
           "grouped": "direct queue, same grouped service", "des": "individual-event DES"}
MODEL = Path("stand/sheaft/model.json")
BINARY = "./sheaft-load"


def methods(grids):
    return [("des", 1, 1)] + [(mode, step, width) for step, width in grids for mode in ("sheaft", "grouped")]


def measure(directory, params, factor, bid, scale, label, grids):
    profile = dict(params, model=str(MODEL), endpoint="haproxy:GET /",
                   connections_per_branch=32*scale, queue_wait_us=5_000_000)
    rows = block(BINARY, directory, profile, factor, bid, scale, False, label, cells=methods(grids))
    # Under identical seeds, both grouped paths must agree on all outputs and work counts.
    comparable = {}
    for row in rows:
        c, result = row["config"], row["result"]
        if c["mode"] != result["method"] or (c["mode"] == "sheaft" and len(result["sheaft_paths"]) != 2):
            raise ValueError("missing or mislabeled computation path")
        if c["mode"] == "des":
            continue
        key = (c["delta_us"], c["bin_us"], row["repetition"])
        comparable.setdefault(key, []).append({k:v for k,v in result.items()
            if k not in {"method","kernel_seconds","prepare_seconds","sheaft_paths"}})
    for key, pair in comparable.items():
        if len(pair) != 2 or pair[0] != pair[1]:
            raise ValueError(f"direct and graph trajectories diverged at {key}")


def calibrated(cal):
    # Total cycle time per occupied branch includes the synchronous DB visit.
    # The same service law and hardware assumption are supplied to all methods.
    app = cal["app"].copy()
    duration = max(app["mean_us"], 2e6/cal["C"] - cal["db"]["mean_us"])
    app["sd_us"] *= duration/app["mean_us"]
    app["mean_us"] = duration
    return dict(synthetic(1,.95), phase=0, app=app, db=cal["db"])


def run(bid, source_run, prospective=False):
    out = Path("results")
    setup(out, "cmd/sheaft-load", binary=BINARY, package="Sheaft/internal/simulation + internal/flow", methods=METHODS)
    start = time.perf_counter()
    raw = Path("pilot/calibration.json").read_bytes()
    cal = json.loads(raw)
    if not cal["saturated"] or cal["run"] != source_run or not cal["runner_boot_id"]:
        raise ValueError("missing local pilot for this control run")
    if prospective and (cal["runner_boot_id"] != runner_boot() or source_run != os.environ["GITHUB_RUN_ID"]):
        raise ValueError("prospective forecast must run on the pilot VM in the current workflow")
    params = calibrated(cal)
    write_json(out/"input.json", dict(block=bid, calibration=cal, common_parameters=params,
        pilot_sha256=hashlib.sha256(raw).hexdigest(), model_sha256=hashlib.sha256(MODEL.read_bytes()).hexdigest(),
        upstream=os.environ["SHEAFT_REVISION"], prospective=prospective, preparation_seconds=time.perf_counter()-start))
    primary = [(5,10)]
    sensitivity = [(1,1),(1,10),(1,50),(5,10),(10,10)]
    scenarios = ("0.95",) if prospective else ("0.95", "0.50", "1.10", "boundary")
    for scenario in scenarios:
        for rate, seconds, warm in schedule(cal, scenario):
            config = dict(params, rate=rate, warm_us=warm*1_000_000, duration_us=(seconds-warm)*1_000_000)
            measure(out,config,rate/cal["C"],bid,1,scenario,primary if scenario=="boundary" else sensitivity)
    if not prospective:
        for scale in (1,10,100):
            grids = [(1,10),(5,10),(10,10)] if scale == 100 else primary
            measure(out,synthetic(scale,.95),.95,bid,scale,"synthetic",grids)
    (out/"resources.tmp").unlink(missing_ok=True)


if __name__ == "__main__":
    run(int(sys.argv[1]), sys.argv[2], prospective="--prospective" in sys.argv[3:])
