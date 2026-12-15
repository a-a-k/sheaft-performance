"""Retrospective WordPress transfer. Only the scoring step has the second recording."""
from bisect import bisect_left
from collections import defaultdict
from hashlib import sha256
import json
import math
import os
from pathlib import Path
import random
from statistics import mean, median, stdev
import sys
from time import perf_counter

import numpy as np
import optuna

from nine_external import CLOCK, KEYS, TARGET, calibrate, collect, initial_mean
from nine_pair import SEED, execute, levels, write_json
from nine_stand import schedule
from stand import percentile


def stats(total, durations):
    return dict(attempts=total, ok=len(durations), success=len(durations)/total,
                p95_ms=percentile(durations, .95))


def limit(curve):
    last = 0
    for rate, row in sorted(curve.items()):
        if row["success"] < .99 or row["p95_ms"] is None or row["p95_ms"] > 1000:
            break
        last = rate
    return last


def summarize(plan, successes, thresholds):
    # The Gatling ramp attaches the same phase ID to the entire staircase.
    # Reconstruct planned cohorts by start rank. Thresholds use clock seconds.
    counts, times = defaultdict(int), defaultdict(list)
    bounds = np.cumsum(plan).tolist()
    for rate in plan:
        if rate:
            counts[rate] += rate
    for index, elapsed in successes.items():
        assert 1 <= index <= bounds[-1] and elapsed >= 0
        times[plan[bisect_left(bounds, index)]].append(elapsed)
    curve = {r:stats(n, times[r]) for r,n in counts.items()}
    return dict(**stats(bounds[-1], list(successes.values())), curve=curve, limit=limit(curve),
                by_start_second=thresholds)


def read_site(n):
    site, rows = collect(n)
    plan = json.loads(Path(f"recordings/{n}/schedule.json").read_bytes())
    assert plan == schedule(n) and sum(plan) == len(rows)
    bins = [[0, 0, 0] for _ in range(rows[-1][1]//1000000+1)]
    successes = {}
    for i, (_, start, duration, ok, _) in enumerate(rows, 1):
        b = bins[start//1000000]
        b[0] += 1
        if ok:
            elapsed = (start+duration)//1000 - start//1000
            successes[i] = elapsed
            b[1] += 1
            b[2] += elapsed
    return site, rows, summarize(plan, successes, levels(bins))


def estimate(rows):
    # A free client's latency is 2 + 4 + 4 + service + 2 ms.
    # A busy server holds its slot through the final 2 ms of the response.
    failure = min(s+d for _,s,d,ok,_ in rows if not ok)
    busy, idle = [], []
    previous = high = inversions = clipped = late = 0
    for _, start, elapsed, ok, _ in rows:
        if not ok or start >= failure:
            break
        end = start+elapsed
        if end >= failure:
            late += 1
        elif end <= high:
            inversions += 1
        elif start >= high:
            idle.append(max(1., elapsed/1000-12))
        elif start+10000 <= previous == high:
            delta = (end-previous)/1000-2
            if delta > 0:
                busy.append(delta)
            else:
                clipped += 1
        previous, high = end, max(high, end)
    sample = busy if len(busy) >= 30 else idle
    assert len(sample) >= 2
    law = dict(dist_type="gamma", mean_time=mean(sample), std_dev=max(1., stdev(sample)))
    return law, dict(busy=len(busy), idle=len(idle), used="busy" if sample is busy else "idle",
                     inversions=inversions, nonpositive=clipped, late=late, first_error_us=failure)


def arrivals(starts, name):
    path = TARGET/name
    values = np.fromiter(starts, dtype="<u4")
    assert len(values) == 120300 and np.all(values[1:] >= values[:-1])
    values.tofile(path)
    return path, int(values[-1])+11000


def simulate(plan, engine, law):
    source, horizon = arrivals((sec*1000+i*1000//n for sec,n in enumerate(plan)
                                for i in range(n)), "planned.bin")
    result = execute(TARGET/"transfer", 2, engine, SEED, law, source, horizon, scoring="clients")
    detail = result["detail"]
    by_id = dict(detail["successes"] or [])
    bins = detail["seconds"]["ByStart"]
    assert result["requests"] == sum(plan) and [b[0] for b in bins] == plan
    assert len(by_id) == sum(b[1] for b in bins) and sum(by_id.values()) == sum(b[2] for b in bins)
    return summarize(plan, by_id, result[CLOCK])


def scale(pilot, plan):
    rates = sorted(pilot["curve"])
    curve = {}
    for rate in sorted(set(plan)-{0}):
        source = rates[bisect_left(rates, rate/2)]
        curve[rate] = dict(pilot["curve"][source], source_rps=source)
    return dict(curve=curve, limit=limit(curve), by_start_second={k:2*pilot[CLOCK][k] for k in KEYS})


def select(one, two, target):
    return 1 if one >= target else 2 if two >= target else None


def run(name):
    begin = perf_counter()
    site, rows, pilot = read_site(1)
    plan = schedule(2)
    assert pilot["limit"] > 0
    target = min(r for r in set(plan) & pilot["curve"].keys() if r >= 1.25*pilot["limit"])
    ready = perf_counter()
    rule, _, engine = name.partition("/")
    if rule == "hybrid":
        if abs(target-2*pilot["limit"]) <= .10*2*pilot["limit"]:
            rule, engine = "moments", "fifo"
        else:
            rule = "curve"
    law, audit, trials = None, {}, []
    if rule == "moments":
        law, audit = estimate(rows)
    elif rule in ("early", "optuna"):
        source, horizon = arrivals((s//1000 for _,s,_,_,_ in rows), "pilot.bin")
        fit = calibrate({CLOCK:pilot[CLOCK]}, source, horizon, scoring="summary", early=rule=="early")
        law, trials = fit["law"], fit["trials"]
        audit = dict(chosen=fit["number"], front=fit["front"])
    elif rule in ("guess", "diploma"):
        law = dict(dist_type="gamma", mean_time=6 if rule=="diploma" else initial_mean(pilot[CLOCK]),
                   std_dev=5)
    else:
        assert rule == "curve"
    fitted = perf_counter()
    prediction = simulate(plan, engine, law) if law else scale(pilot, plan)
    prediction.update(choice=select(pilot["limit"], prediction["limit"], target),
                      target_rps=target, at_target=prediction["curve"][target])
    write_json(TARGET/"decision.json", prediction)
    end = perf_counter()
    cost = dict(prepare_s=ready-begin, fit_s=fitted-ready, predict_s=end-fitted, total_s=end-begin,
                with_pilot_s=end-begin+site["seconds"])
    return dict(prediction=prediction, law=law, audit=audit, trials=trials, cost=cost,
                engine=engine or None), pilot, site


def prepare():
    assert not Path("recordings/2").exists()
    TARGET.mkdir(exist_ok=True)
    os.sched_setaffinity(0, {min(os.sched_getaffinity(0))})
    optuna.logging.set_verbosity(optuna.logging.WARNING)
    names = ["curve", "hybrid"] + [f"{rule}/{engine}" for rule in
             ("moments", "guess", "diploma", "early", "optuna") for engine in ("sheaft", "fifo")]
    rng = random.Random(SEED)
    methods, orders = {}, []
    for _ in range(3):
        rng.shuffle(names)
        orders.append(names.copy())
        for name in names:
            result, pilot, site = run(name)
            cost = result.pop("cost")
            saved = methods.setdefault(name, dict(result, timings=[]))
            assert all(saved[k] == result[k] for k in ("prediction", "law", "audit"))
            saved["timings"].append(cost)
            print(name, round(cost["total_s"], 3), result["prediction"][CLOCK], flush=True)
    for name, row in methods.items():
        row["median"] = {k:median(s[k] for s in row["timings"]) for k in row["timings"][0]}
        if name.endswith("/sheaft"):
            other = methods[name.replace("/sheaft", "/fifo")]
            assert row["prediction"] == other["prediction"] and row["law"] == other["law"]
    write_json(TARGET/"forecasts.json", dict(sha=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"],
               seed=SEED, site=site, pilot=pilot, orders=orders, methods=methods))


def score():
    raw = (TARGET/"forecasts.json").read_bytes()
    data = json.loads(raw)
    site, _, actual = read_site(2)
    assert site["boot"] == data["site"]["boot"] and data["run"] == os.environ["GITHUB_RUN_ID"]
    target = data["methods"]["curve"]["prediction"]["target_rps"]
    one = data["pilot"]["limit"]
    actual.update(choice=select(one, actual["limit"], target), at_target=actual["curve"][target])
    results = {}
    report = ["## Retrospective transfer on the WordPress ramp", "",
              f"Pilot SLO limit {one} RPS. Target {target} RPS. Observed limit {actual['limit']} RPS. "
              f"Observed thresholds {actual[CLOCK]}. Successful responses {actual['ok']}.",
              "", "|Method|Trials|Fit s|Total s|Degradation|Failure|OK|p95 ms|SLO limit|Choice|",
              "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
    for name, row in data["methods"].items():
        p, time = row["prediction"], row["median"]
        assert p["target_rps"] == target
        choice, best = p["choice"], actual["choice"]
        errors = {k:p[CLOCK][k]-actual[CLOCK][k] for k in KEYS}
        errors.update(limit_rps=p["limit"]-actual["limit"],
                      false_accept=choice is not None and (best is None or choice < best),
                      false_reject=choice is None and best is not None,
                      extra_branches=choice-best if best and choice and choice>=best else None)
        if "ok" in p:
            errors.update(ok=p["ok"]-actual["ok"], success_pp=100*(p["success"]-actual["success"]),
                          p95_ms=p["p95_ms"]-actual["p95_ms"])
        results[name] = dict(law=row["law"], audit=row["audit"], trials=len(row["trials"]),
                             median=time, errors=errors, **{k:v for k,v in p.items() if k!="curve"})
        report.append(f"|{name}|{len(row['trials'])}|{time['fit_s']:.5f}|{time['total_s']:.3f}|"
                      f"{p[CLOCK][KEYS[0]]}|{p[CLOCK][KEYS[1]]}|{p.get('ok','—')}|{p.get('p95_ms','—')}|"
                      f"{p['limit']}|{choice or 'none'}|")
    write_json(TARGET/"validation.json", dict(forecasts_sha256=sha256(raw).hexdigest(),
               pilot_s=data["site"]["seconds"], pilot_limit=one, target_rps=target,
               validation_s=site["seconds"], actual=actual, results=results))
    print("\n".join(report))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as out:
        print("\n".join(report), file=out)


if __name__ == "__main__":
    {"prepare":prepare, "score":score}[sys.argv[1]]()
