"""Measure independent Optuna searches with the same clock and one fixed budget."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import time

import optuna

from nine_pair import InputCache, SEED, execute, outcomes, write_json
from nine_fit import OPT, PARAMS, PREFIX, selection
from load_testing_sim.optimization.optimize import extract_optimizable_params, suggest_param

OUT = Path("study")
ENGINES = ["original", "sheaft", "direct", "fifo"]
KEYS = ("degradation_rps", "fail_rps")


def search(m, *, root=None, scoring="twice", reuse=False, seconds=None):
    start = time.perf_counter()
    root = OUT/m if root is None else root
    root.mkdir(parents=True)
    cache = InputCache() if reuse else None

    def predict(tag, n, law):
        result = execute(root/tag, n, m, SEED, law, scoring=scoring, cache=cache)
        # Keep verification data out of the fitted model and its JSON payload.
        if seconds is not None and scoring != "twice":
            seconds[tag] = result["detail"].pop("seconds")
        return result

    cfg = json.loads((OPT/"settings.json").read_bytes())
    limits = cfg["limits"]
    assert [limits[k] for k in KEYS]==[136,166]
    params = extract_optimizable_params(cfg)
    study = optuna.create_study(directions=["minimize","minimize"],
                                sampler=optuna.samplers.TPESampler(seed=SEED,n_startup_trials=3))
    study.enqueue_trial({PREFIX+k:v for k,v in zip(PARAMS,(6,5,"gamma"))})
    rows = []

    def run(t):
        args = {name:suggest_param(t,name,spec) for name,spec in params}
        law = {k:args[PREFIX+k] for k in PARAMS}
        r = predict(str(t.number), 1, law)
        losses = [(r["legacy"][k]-limits[k])**2 for k in KEYS]
        rows.append(dict(result=r,losses=losses))
        print(m,t.number,law,r["legacy"],losses,flush=True)
        return losses

    study.optimize(run,n_trials=8)
    locked = dict(selection(study), front=[t.number for t in study.best_trials],trials=rows)
    write_json(root/"locked.json",locked)
    fit = time.perf_counter()-start
    two = predict("transfer", 2, locked["law"])
    write_json(root/"transfer.json",two)
    cost = time.perf_counter()-start
    # A cached transfer cannot price starting from the known law with cold inputs.
    if reuse or scoring != "twice":
        return dict(locked=locked, transfer=two, fit_s=fit, total_s=cost)
    # Preserve the original uncached comparison for the historical workflow.
    fixed = two if two["law"]==rows[0]["result"]["law"] else execute(root/"known",2,m,SEED)
    return dict(locked=locked, transfer=two, fit_s=fit, total_s=cost, fixed=fixed)


def trace(m, tag):
    log = OUT/m/tag/"simulation.log"
    events, starts, order = outcomes(log)
    h = hashlib.sha256()
    with log.open("rb") as src, gzip.open(log.with_suffix(".log.gz"),"wb",compresslevel=1) as dst:
        for line in src:
            if line.startswith(b"REQUEST\t"):
                h.update(line)
            dst.write(line)
    return events,starts,order,h.hexdigest()


def inspect(campaign):
    comparisons = {}
    for tag in [*map(str,range(8)),"transfer"]:
        def details(m):
            return campaign[m]["transfer"] if tag=="transfer" else campaign[m]["locked"]["trials"][int(tag)]["result"]
        ref, starts, order, digest = trace("original",tag)
        comparisons[tag] = {}
        for m in ENGINES[1:]:
            events, arrivals, ids, hashed = trace(m,tag)
            same_law = details(m)["law"]==details("original")["law"]
            diff = sum(events.get(i)!=ref.get(i) for i in events.keys()|ref.keys()) if same_law else None
            comparisons[tag][m] = dict(same_law=same_law,starts_equal=arrivals==starts,
                order_equal=order==ids,identical_requests=hashed==digest, differences=diff,
                legacy_equal=details(m)["legacy"]==details("original")["legacy"],
                by_start_equal=details(m)["by_start_second"]==details("original")["by_start_second"],
                requests_sha=hashed,reference_sha=digest,examples=[
                    [i,ref.get(i),events.get(i)] for i in sorted(events.keys()|ref.keys())
                    if events.get(i)!=ref.get(i)][:4] if diff else [])
    return comparisons


if __name__=="__main__":
    os.sched_setaffinity(0,{min(os.sched_getaffinity(0))})
    order = ENGINES.copy()
    random.Random(SEED).shuffle(order)
    results = {m:search(m) for m in order}
    verified = inspect(results)
    write_json(OUT/"validation.json",dict(run=os.environ["GITHUB_RUN_ID"],sha=os.environ["GITHUB_SHA"],
               order=order,results=results,comparisons=verified))
    lines = ["## Full one-server search and two-server transfer","",
        "Eight trials including the published Gamma. Cost covers preparation, fresh calls, USER and REQUEST files, "
        "two parsing passes, selection and transfer. Excludes compression and verification. Direct doubling of the "
        "one-server targets predicts 272 / 332. The historical two-server stand reported 261 / 289 on another ramp.",
        "", "| Engine | Trial | Search s | Total s | Known Gamma only s | Transfer RPS | By start RPS | Identical streams |",
        "|---|---:|---:|---:|---:|---|---|---:|"]
    for m in ENGINES:
        row=results[m]
        matched="reference" if m=="original" else f"{sum(v[m]['identical_requests'] for v in verified.values())}/9"
        def fmt(key):
            return " / ".join(str(row["transfer"][key][k]) for k in KEYS)
        lines.append(f"|{m}|{row['locked']['trial']}|{row['fit_s']:.3f}|{row['total_s']:.3f}|"
                     f"{row['fixed']['wall_s']:.3f}|{fmt('legacy')}|{fmt('by_start_second')}|{matched}|")
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
        print("\n".join(lines),file=out)
