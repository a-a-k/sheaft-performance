"""Fit only on the one-backend reconstruction. Compare the locked forecast to two."""
from collections import Counter
import gzip
import json
import math
from pathlib import Path
import os
import time

import numpy as np
import optuna

from nine_pair import compare, compress, execute, get_stats, inspect_start_order, outcomes, SEED, write_json

TARGET = Path("external")
CLOCK = "by_start_second"
KEYS = ("degradation_rps", "fail_rps")


def collect(n):
    import csv
    path = Path(f"recordings/{n}/clients.tsv.gz")
    site = json.loads((path.parent/"site.json").read_bytes())
    assert site["replicas"] == n and str(site["run"]) == os.environ["STAND_ID"]
    with gzip.open(path, "rt") as data:
        raw = [tuple(map(int, line.split())) for line in data]
    assert len(raw) == site["starts"] == 120300
    assert sum(x[3] for x in raw) == site["ok"]
    assert all(x[1]>=0 and x[2]>=0 and x[3] in (0,1) for x in raw)
    assert dict(Counter(str(x[4]) for x in raw)) == site["status"]
    def counts(filename):
        with (path.parent/filename).open() as f:
            return {row["svname"]:int(row["stot"]) for row in csv.DictReader(
                [line.lstrip("# ") for line in f]) if row["pxname"]=="web" and row["svname"] in ("a","b")}
    before, after = counts("before.csv"), counts("after.csv")
    assert after["a"]>before["a"] and (after["b"]>before["b"]) == (n==2)
    return site, sorted(raw,key=lambda x:x[1])


def inputs(n):
    # Only arrival timestamps are sent to the models.
    src = Path(f"recordings/{n}/clients.tsv.gz")
    with gzip.open(src,"rt") as raw:
        starts = np.sort(np.fromiter((int(s.split()[1])//1000 for s in raw),dtype="<u4"))
    assert len(starts) == 120300
    folder = TARGET / str(n)
    folder.mkdir(parents=True,exist_ok=True)
    starts.tofile(folder/"starts.bin")
    return folder/"starts.bin", int(starts[-1])+11000


def metrics(events):
    ok = sorted(end-s for s,end,status in events.values() if status=="OK")
    return dict(attempts=len(events),ok=len(ok),success=len(ok)/len(events),
                p95_ms=ok[math.ceil(.95*len(ok))-1] if ok else None)


def observed(n):
    site, rows = collect(n)
    log = TARGET/str(n)/"observed.log"
    events = {i+1:(start//1000,(start+latency)//1000,"OK" if ok else "KO")
              for i,(_,start,latency,ok,_) in enumerate(rows)}
    with log.open("w") as out:
        out.write("RUN\tstand\tfrontpage\t0\t\t3.1.2\n")
        for idx,(s,end,code) in sorted(events.items(),key=lambda v:v[1][1]):
            out.write(f"REQUEST\t{idx}\t\trequest\t{s}\t{end}\t{code}\t  \n")
    return dict(boot=site["boot"], wall_s=site["seconds"], legacy=get_stats(str(log),1000,10),
                **inspect_start_order(log), **metrics(events))


def initial_mean(reference):
    # A free PHP branch has service plus two ms of response transmission.
    return int(np.clip(round(1000/max(1,reference["fail_rps"]*.9)-2),1,100))


def calibrate(pilot, source, horizon, *, scoring="twice", early=False):
    reference = pilot[CLOCK]
    if any(reference[k]>=10**10 for k in KEYS):
        raise ValueError("pilot never crossed one of the thresholds")
    start = time.perf_counter()
    study = optuna.create_study(directions=["minimize","minimize"],
                               sampler=optuna.samplers.TPESampler(seed=SEED,n_startup_trials=5))
    guess = initial_mean(reference)
    for mean in [6,guess,max(1,guess-2),min(100,guess+2)]:
        study.enqueue_trial(dict(mean_time=mean,std_dev=5,dist_type="gamma"))
    trials = []

    def cost(trial):
        law = dict(mean_time=trial.suggest_int("mean_time",1,100),std_dev=trial.suggest_int("std_dev",1,30),
                   dist_type=trial.suggest_categorical("dist_type",["gamma","lognorm","weibull"]))
        result = execute(Path("search"),1,"fifo",SEED,law,source,horizon,scoring=scoring)
        if scoring == "summary":
            result["detail"].pop("seconds")
        losses = [(result[CLOCK][k]-reference[k])**2 for k in KEYS]
        trials.append(dict(number=trial.number, result=result, losses=losses))
        if early and all(abs(result[CLOCK][k]-reference[k]) <= .1*reference[k] for k in KEYS):
            study.stop()
        return losses

    study.optimize(cost,n_trials=4 if early else 16)
    best = min(study.best_trials,key=lambda t:(sum(t.values),max(t.values),t.number))
    chosen = dict(number=best.number,law=best.params,fit_s=time.perf_counter()-start,
                  pilot=pilot,trials=trials,front=[t.number for t in study.best_trials])
    write_json(TARGET/"locked.json",chosen)
    return chosen


def predict(n, law, name, source, horizon):
    folder = TARGET/str(n)/name
    results = {}
    for engine in ("sheaft","fifo","direct","simpy"):
        result = execute(folder/engine,n,engine,SEED,law,source,horizon)
        events, _, _ = outcomes(folder/engine/"simulation.log")
        results[engine] = dict(result,**metrics(events))
        print(n, name, engine, result[CLOCK], flush=True)
    agree = compare(folder,results,np.fromfile(source,dtype="<u4"),horizon,"simpy")
    assert all(r["pending"]==0 for r in agree.values())
    compress(folder)
    write_json(folder/"predictions.json",dict(records=results,agreement=agree))
    return results


def prepare():
    t = time.perf_counter()
    one, stop1 = inputs(1)
    pilot = observed(1)
    selection = calibrate(pilot,one,stop1)
    law = selection["law"]
    predict(1,law,"fit",one,stop1)
    two, stop2 = inputs(2)
    predict(2,None,"diploma",two,stop2)
    predict(2,law,"fit",two,stop2)
    write_json(TARGET/"cost.json",dict(seconds=time.perf_counter()-t,sha=os.environ["GITHUB_SHA"],
               stand=os.environ["STAND_ID"],run=os.environ["GITHUB_RUN_ID"]))
    print("Forecasts saved before evaluating the two-server responses")


def score():
    choice = json.loads((TARGET/"locked.json").read_bytes())
    truth = observed(2)
    pilot = choice["pilot"]
    assert pilot["boot"] == truth["boot"]
    doubled = {k:2*pilot[CLOCK][k] for k in KEYS}
    report = ["## One-to-two transfer on a reconstructed WordPress host","",
              "Timing starts with unpacked client files. Models use actual starts, including the realized jitter. "
              "The second response log enters only the scoring step.", "",
              f"16-trial fit on one server took {choice['fit_s']:.2f} s. Selected service {choice['law']}.",
              "", "| Two-server input | Mean > 1 s RPS | Errors > 10% RPS | Success % | p95 ms | Forecast s |",
              "|---|---:|---:|---:|---:|---:|"]
    rows = {"observed":truth,"double both thresholds":{CLOCK:doubled}}
    for name in ("diploma","fit"):
        values = json.loads((TARGET/f"2/{name}/predictions.json").read_bytes())
        for method, v in values["records"].items():
            rows[f"{name}/{method}"] = v
    for name, values in rows.items():
        lev = values[CLOCK]
        def fmt(v):
            return str(v) if v<10**10 else "not reached"
        report.append(f"|{name}|{fmt(lev[KEYS[0]])}|{fmt(lev[KEYS[1]])}|"
                      f"{format(100*values['success'],'.3f') if 'success' in values else '—'}|"
                      f"{values.get('p95_ms','—')}|{format(values['wall_s'],'.3f') if 'wall_s' in values else '—'}|")
        values["signed_rps_errors"] = {k:lev[k]-truth[CLOCK][k] if max(lev[k],truth[CLOCK][k])<10**10 else None for k in KEYS}
    write_json(TARGET/"validation.json",dict(pilot=pilot, rows=rows))
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
        print("\n".join(report),file=out)
    print("\n".join(report))


if __name__=="__main__":
    import sys
    if sys.argv[1]=="prepare":
        prepare()
    else:
        score()
