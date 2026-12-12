"""Author's archived Optuna runs, plus a separately identified short fresh study."""
import argparse
from collections import Counter
import gzip
import hashlib
import json
from pathlib import Path
import os
import random
import shutil
import subprocess
import sys
import time

import numpy as np
import optuna

from stand import write_json
from ninevskiy import inspect_start_order

ROOT = Path("diploma").resolve()
EXPS = ROOT / "exps"
OUT = Path("fit")
OPT = EXPS / "request_time_optimization/optimization"
PARAMS = ("mean_time", "std_dev", "dist_type")
PREFIX = "stand_settings__wp_settings__0__process_time__"
SEED = 20261211
sys.path.insert(0, str(ROOT / "simulations"))


def rank(v):
    return sum(v.values), max(v.values), v.number


def selection(study):
    best = min(study.best_trials, key=rank)
    values = {key:best.params[PREFIX + key] for key in PARAMS}
    return dict(trial=best.number, losses=best.values, law=values)


def inspect_archive():
    study_info = {}
    for db in sorted(EXPS.rglob("params-optimization.db")):
        relative = str(db.relative_to(EXPS))
        storage = "sqlite:///" + str(db)
        alias = relative.split("/")[0]
        digest = hashlib.sha256(db.read_bytes()).hexdigest()
        name, = optuna.study.get_all_study_names(storage)
        study = optuna.load_study(study_name=name, storage=storage)
        trials = study.get_trials(deepcopy=False)
        complete = [trial for trial in trials if trial.state == optuna.trial.TrialState.COMPLETE]
        entries = [dict(number=t.number, params=t.params, values=t.values,
                        elapsed=t.duration.total_seconds() if t.duration else None) for t in complete]
        write_json(OUT/f"{alias}.json", entries)
        info = dict(path=relative, original_sha=digest, states=dict(Counter(t.state.name for t in trials)),
                    directions=[d.name for d in study.directions], front=[v.number for v in study.best_trials])
        if alias == "request_time_optimization":
            info["selected"] = selection(study)
        elif alias == "request_time_dist_rank":
            info["importance"] = [optuna.importance.get_param_importances(
                study, evaluator=optuna.importance.FanovaImportanceEvaluator(seed=SEED),
                target=lambda t, i=i: t.values[i]) for i in (0, 1)]
        study_info[alias] = info
        print(json.dumps(info), flush=True)
    write_json(OUT/"studies.json", study_info)
    return study_info["request_time_optimization"]["selected"]


def trial_process(number):
    from load_testing_sim.optimization.optimize import extract_optimizable_params, objective
    cfg = json.loads((OPT/"settings.json").read_bytes())
    params = json.loads((OUT/f"params-{number}.json").read_bytes())
    limits = cfg["limits"]
    random.seed(SEED)
    np.random.seed(SEED)
    dest = OUT/f"work-{number}"
    dest.mkdir()
    stats = objective(optuna.trial.FixedTrial(params), str(dest), cfg, extract_optimizable_params(cfg),
                      limits["degradation_limit"], limits["fail_limit"])
    log, = dest.glob("*/simulation.log")
    result = dict(params=params, thresholds=stats, diagnostic=inspect_start_order(log),
                  losses=[(v-limits[k])**2 for v,k in zip(stats, ("degradation_rps", "fail_rps"))])
    write_json(OUT/f"trial-{number}.json", result)
    with log.open("rb") as src, gzip.open(OUT/f"trial-{number}.log.gz", "wb", compresslevel=1) as dst:
        shutil.copyfileobj(src, dst)


def fresh():
    from load_testing_sim.optimization.optimize import extract_optimizable_params, suggest_param
    cfg = json.loads((OPT/"settings.json").read_bytes())
    limits = cfg["limits"]
    assert (limits["degradation_rps"],limits["fail_rps"]) == (136,166)
    params = extract_optimizable_params(cfg)
    study = optuna.create_study(directions=["minimize", "minimize"],
                                sampler=optuna.samplers.TPESampler(seed=SEED, n_startup_trials=3))
    study.enqueue_trial({PREFIX+k:v for k,v in zip(PARAMS,(6,5,"gamma"))})

    def run(t):
        values = {name:suggest_param(t, name, spec) for name, spec in params}
        write_json(OUT/f"params-{t.number}.json", values)
        start = time.perf_counter()
        subprocess.run([sys.executable, __file__, "trial", str(t.number)], check=True, timeout=350)
        result = json.loads((OUT/f"trial-{t.number}.json").read_bytes())
        result["wall_s"] = time.perf_counter()-start
        write_json(OUT/f"trial-{t.number}.json", result)
        print("Trial", t.number, result, flush=True)
        return result["losses"]

    study.optimize(run, n_trials=8)
    return dict(selection(study), front=[t.number for t in study.best_trials])


def transfer(n):
    from load_testing_sim.optimization.stats import get_stats
    from load_testing_sim.stand import main
    from load_testing_sim.settings import RequestSettings, StandSettings
    selection_file = OUT/"locked.json"
    law = json.loads(selection_file.read_bytes())["law"]
    cfg = json.loads((EXPS/f"predict_ability/{n}_server_sim/settings.json").read_bytes())
    for wp in cfg["stand_settings"]["wp_settings"]:
        wp["process_time"] = law.copy()
    random.seed(SEED)
    np.random.seed(SEED)
    dest = OUT/f"transfer-{n}"
    start = time.perf_counter()
    main(StandSettings.from_dict(cfg["stand_settings"]), RequestSettings.from_dict(cfg["request_settings"]), str(dest))
    log = dest/"simulation.log"
    simulation = time.perf_counter() - start
    levels = get_stats(str(log), 1000, 10)
    total = time.perf_counter() - start
    report = dict(law=law, replicas=n, thresholds=levels, diagnostic=inspect_start_order(log),
                  simulation_s=simulation, seconds=total, locked_sha=hashlib.sha256(selection_file.read_bytes()).hexdigest())
    write_json(dest/"summary.json", report)
    print(report, flush=True)
    with log.open("rb") as src, gzip.open(dest/"simulation.log.gz", "wb", compresslevel=1) as dst:
        shutil.copyfileobj(src, dst)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["archive", "fresh", "trial", "transfer"])
    parser.add_argument("id", nargs="?", type=int)
    args = parser.parse_args()
    OUT.mkdir(exist_ok=True)
    if args.mode == "trial":
        trial_process(args.id)
    elif args.mode == "transfer":
        transfer(args.id)
    else:
        t = time.perf_counter()
        choice = fresh() if args.mode == "fresh" else inspect_archive()
        entry = dict(choice, mode=args.mode, seed=SEED, fit_seconds=time.perf_counter()-t,
                     commit=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"])
        write_json(OUT/"locked.json", entry)
        print("Locked before transfer", entry, flush=True)
