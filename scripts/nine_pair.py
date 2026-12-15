"""Same upstream configuration, arrivals, service draws and scoring of the diploma."""
import argparse
from collections import Counter
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import random
import runpy
import shutil
import subprocess
import sys
import time

import numpy as np

from ninevskiy import inspect_start_order
from stand import write_json

ROOT = Path("diploma").resolve()
EXPS = ROOT / "exps/predict_ability"
sys.path.insert(0, str(ROOT / "simulations"))
from load_testing_sim.optimization.stats import get_degradation_level, get_fail_level, get_stats

SEED = 20261211
LIMIT = 1_200_000
OUT = Path("paired")
BINARY = "./build/sheaft-nine"


def graph(n, dest):
    # This topology mirrors stand.create_stand. There is no extra DB queue.
    obj = json.loads(Path("stand/sheaft/model.json").read_bytes())
    allowed = ["haproxy"] + [f"{s}{j}" for j in range(1, n+1) for s in ("nginx", "wp")]
    obj["services"] = [s for s in obj["services"] if s["id"] in allowed]
    obj["edges"] = [e for e in obj["edges"] if e["to"] in allowed]
    pred = obj["predicates"]["front-page.available"]
    if n == 1:
        pred.clear()
        pred.update(type="all_of", services=allowed)
    else:
        pred["services"] = ["haproxy"]
    obj["metadata"]["source_ref"] = ("https://github.com/NinevskiyK/diploma/blob/"
        "536e96eb67150d00a8326f05bdba9cfb9ff83dad/simulations/load_testing_sim/stand.py")
    write_json(dest, obj)


def config(n):
    cfg = json.loads((EXPS/f"{n}_server_sim/settings.json").read_bytes())
    rs, ss = cfg["request_settings"], cfg["stand_settings"]
    assert rs["type"] == "opened" and rs["timeout"] == 10000 and rs["step_time"] == 3000
    assert rs["new_users_per_step"] == [1]*400
    assert len(ss["wp_settings"]) == len(ss["nginx_settings"]) == n
    for wp in ss["wp_settings"]:
        assert wp["core_num"] == 1 and wp["queue_size"] == 1024 and wp["timeout"] == 20000
        assert wp["process_time"] == dict(mean_time=6, std_dev=5, dist_type="gamma")
    for gate in [ss["haproxy_setting"], *ss["nginx_settings"]]:
        assert (gate["queue_size"],gate["max_conn"],gate["timeout"]) == (20,1024,30000)
        assert gate["kernel_settings"]["kernel_queue_size"] == 0
    return cfg


def requests(seed):
    rng = random.Random(seed)
    return np.sort(np.fromiter((t*1000 + rng.randint(0,1000) for t in range(1200)
                                for _ in range(1+t//3)), dtype="<u4", count=240600), kind="stable")


def service(seed, law, count):
    rng = np.random.RandomState(seed)
    avg, sd = law["mean_time"], law["std_dev"]
    if law["dist_type"] == "gamma":
        scale = sd**2 / avg
        values = rng.gamma(avg / scale, scale, count)
    elif law["dist_type"] == "lognorm":
        variance = np.log(1 + sd**2/avg**2)
        values = np.exp(np.log(avg)-variance/2) * np.exp(np.sqrt(variance)*rng.standard_normal(count))
    elif law["dist_type"] == "weibull":
        values = avg / math.gamma(1.5) * rng.weibull(2., count)
    else:
        raise ValueError(law)
    return np.rint(values).astype("<u4")


def simpy(folder, n, seed, taped=False):
    # The native path executes the author's runner unchanged. In the paired
    # path only the input clock and draw source change. All SimPy components,
    # timeout logic, events, logging and queue operations are upstream.
    from load_testing_sim import stand
    random.seed(seed)
    np.random.seed(seed)
    if taped:
        arrivals = np.fromfile(folder/"starts.bin", dtype="<u4").tolist()
        times = iter(np.fromfile(folder/"service.bin", dtype="<u4").tolist())
        stand.wp_time = lambda **kw: next(times)

        def inject(request_settings, system, shared_data, **kw):
            i = 0
            for t in range(0, request_settings.step_time*len(request_settings.new_users_per_step), 1000):
                while i < len(arrivals) and arrivals[i] < t+1000:
                    user = stand.User(shared_data=shared_data, service=system, timeout=request_settings.timeout,
                                      name="user", request_time=lambda: 0)
                    req = stand.Request(name="request", shared_data=shared_data, enable_tracing=False)
                    shared_data.env.process(user.request(request=req, pre_wait=arrivals[i]-t))
                    i += 1
                yield shared_data.env.timeout(1000)
        stand.run_steps = inject
    src = EXPS/f"{n}_server_sim"
    sys.argv = ["run_sim.py", str(folder/"settings.json"), str(folder)]
    stamp = time.perf_counter()
    runpy.run_path(str(src/"run_sim.py"), run_name="__main__")
    write_json(folder/"native.json", dict(simulation_including_user_log=time.perf_counter()-stamp))


def levels(bins):
    counts, means, failures = [], [], []
    for total, ok, elapsed in bins:
        counts.append(total)
        means.append(elapsed//ok if ok else (10**10 if total else 0))
        failures.append((total-ok)/total if total else 0)
    return dict(degradation_rps=get_degradation_level(counts, means, 1000),
                fail_rps=get_fail_level(counts, failures, .10))


class InputCache:
    """Share only immutable, generated inputs within a single experiment."""

    def __init__(self, share_service=True):
        self.share_service = share_service
        self.starts = {}
        self.draws = {}

    def prepare(self, folder, seed, law):
        # requests() has a single fixed ramp. A trace from a real host is
        # never eligible. Duration draws are indexed by service start order.
        if seed not in self.starts:
            starts = requests(seed)
            path = folder/f"starts-{seed}.bin"
            starts.tofile(path)
            self.starts[seed] = path, len(starts)
        path, size = self.starts[seed]
        key = (seed, size, law["dist_type"], law["mean_time"], law["std_dev"])
        if key not in self.draws:
            draws = folder/f"service-{seed}-{len(self.draws)}.bin"
            service(seed, law, size).tofile(draws)
            if self.share_service:
                self.draws[key] = draws
        else:
            draws = self.draws[key]
        return path, draws


def execute(folder, n, engine, seed, law=None, actual=None, horizon=LIMIT, scoring="twice", cache=None):
    folder.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    cfg = config(n)
    wp = cfg["stand_settings"]["wp_settings"]
    if law is None:
        law = wp[0]["process_time"]
    for item in wp:
        item["process_time"] = law
    if actual is not None:
        if engine == "original":
            raise ValueError("custom arrival times require the controlled source")
        cfg["request_settings"].update(step_time=horizon, new_users_per_step=[1])
    write_json(folder/"settings.json", cfg)
    starts, draws = folder/"starts.bin", folder/"service.bin"
    if cache is not None:
        if actual is not None or horizon != LIMIT or engine not in ("direct", "sheaft", "fifo"):
            raise ValueError("input sharing requires the fixed synthetic ramp and the Go solver")
        starts, draws = cache.prepare(folder, seed, law)
    elif engine != "original":
        if actual is None:
            arrivals = requests(seed)
        else:
            arrivals = np.fromfile(actual, dtype="<u4")
        arrivals.tofile(starts)
        service(seed, law, len(arrivals)).tofile(draws)
    if engine == "sheaft":
        graph(n, folder/"model.json")
    log = folder/"simulation.log"
    req = dict(Branches=n, Horizon=horizon, Gate=20, Connections=1024, Timeout=10000,
               Engine=engine, Model=str(folder/"model.json"), Starts=str(starts),
               Service=str(draws), Log=str(log))
    if scoring != "twice":
        if engine in ("original", "simpy"):
            raise ValueError("inline scoring requires the Go solver")
        req["Scoring"] = scoring
    cmd = ([sys.executable, __file__, engine, str(n), str(seed), str(folder)]
           if engine in ("simpy","original") else [BINARY])
    ready = time.perf_counter()
    timer = (["/usr/bin/time", "-f", "%U %S %M", "-o", str(folder/"usage")]
             if Path("/usr/bin/time").exists() else [])
    result = subprocess.run([*timer, *cmd],
                            text=True, input=json.dumps(req), stdout=subprocess.PIPE, check=True, timeout=420)
    returned = time.perf_counter()
    detail = (json.loads((folder/"native.json").read_bytes()) if engine in ("original","simpy")
              else json.loads(result.stdout))
    if engine == "sheaft":
        assert detail["paths"] == [["haproxy", f"nginx{i}", f"wp{i}"] for i in range(1,n+1)]
    if scoring == "twice":
        legacy = get_stats(str(log), 1000, 10)
        diagnostic = inspect_start_order(log)
    else:
        bins = detail["seconds"]
        legacy = levels(bins["Legacy"])
        diagnostic = dict(requests=sum(b[0] for b in bins["ByStart"]),
                          starts_before_running_max_second=bins["Late"],
                          by_start_second=levels(bins["ByStart"]))
    write_json(folder/"thresholds.json", dict(legacy=legacy, **diagnostic))
    done = time.perf_counter()
    if cache is not None:
        detail["sources"] = dict(starts=str(starts), service=str(draws))
    cpu_u, cpu_s, rss = map(float,(folder/"usage").read_text().split()) if timer else (None,None,None)
    return dict(method=engine, branches=n, seed=seed, law=law, legacy=legacy, **diagnostic,
                input_s=ready-start, call_s=returned-ready, score_s=done-returned, wall_s=done-start,
                child_cpu_s=cpu_u+cpu_s if timer else None, peak_kib=rss, detail=detail)


def outcomes(path):
    events, starts, answers = {}, [], []
    with path.open() as src:
        for line in src:
            row = line.split("\t")
            if row[0] == "USER" and row[3] == "START":
                assert int(row[2]) == len(starts)+1
                starts.append(int(row[4]))
            if row[0] != "REQUEST":
                continue
            ident = int(row[1])
            assert ident not in events
            events[ident] = (int(row[4]), int(row[5]), row[6])
            answers.append(ident)
    return events, starts, answers


def compare(folder, names, arrivals, horizon, ref):
    reference, original_starts, reference_order = outcomes(folder/ref/"simulation.log")
    expected = arrivals[arrivals<horizon].tolist()
    if original_starts:
        assert original_starts == expected
    result = {}
    for m in names:
        actual, starts, order = outcomes(folder/m/"simulation.log")
        assert not starts or starts == expected
        assert all(expected[i-1] == t and t <= end < horizon for i,(t,end,_) in actual.items())
        ids = sorted(reference.keys() | actual.keys())
        mismatch = [i for i in ids if reference.get(i) != actual.get(i)]
        status = sum((reference[i][2] if i in reference else None) != (actual[i][2] if i in actual else None)
                     for i in ids)
        result[m] = dict(started=len(expected), pending=len(expected)-len(actual), outcomes=len(actual),
                         status_or_presence_diff=status, event_diff=len(mismatch), order_equal=order==reference_order,
                         ok=sum(x[2]=="OK" for x in actual.values()),
                         examples=[[i,reference.get(i),actual.get(i)] for i in mismatch[:5]])
        if m in ("sheaft", "fifo") and "direct" in names:
            direct, _, _ = outcomes(folder/"direct/simulation.log")
            if direct != actual:
                raise ValueError(f"{m} and direct differ")
        print(m, result[m], flush=True)
    return result


def compress(folder):
    for log in folder.glob("*/simulation.log"):
        with log.open("rb") as src, gzip.open(log.with_suffix(".log.gz"), "wb", compresslevel=2) as dst:
            shutil.copyfileobj(src,dst)


def paired(n, seed, law=None, original=True):
    OUT.mkdir(exist_ok=True)
    methods = ["simpy", "sheaft", "direct", "fifo"]
    if original:
        methods.append("original")
    order = methods.copy()
    random.Random(seed+n).shuffle(order)
    rows = {}
    graph(n,OUT/"model.json")
    subprocess.run(["./build/sheaft", "simulate", "--model", str(OUT/"model.json"),
                    "--analysis", "stand/sheaft/analysis.yaml", "--out", str(OUT/"structural.json")],check=True)
    for m in order:
        rows[m] = execute(OUT/m, n, m, seed, law=law)
        print(m, rows[m], flush=True)
    reference = "original" if original else "simpy"
    agreement = compare(OUT,methods,requests(seed),LIMIT,reference)
    for m in ("simpy","sheaft","direct","fifo"):
        for tape in ("starts.bin","service.bin"):
            assert (OUT/m/tape).read_bytes()==(OUT/"direct"/tape).read_bytes()
    manifest = dict(sha=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"], branches=n,
                    seed=seed, records=rows, agreement=agreement, order=order, reference=reference)
    write_json(OUT/"comparison.json", manifest)
    compress(OUT)
    report = [f"## {n} WordPress branch(es), seed {seed}", "",
              "All durations include input, solver, USER and REQUEST logging and both scoring passes.",
              "", "| Method | Author RPS | By start RPS | Wall s | Input s | Call s | Scoring s | Unanswered | Different IDs/times/status |",
              "|---|---|---|---:|---:|---:|---:|---:|---:|"]
    for m in methods:
        r,a = rows[m],agreement[m]
        fmt = lambda x: f"{x['degradation_rps']} / {x['fail_rps']}"
        report.append(f"|{m}|{fmt(r['legacy'])}|{fmt(r['by_start_second'])}|{r['wall_s']:.3f}|"
                      f"{r['input_s']:.3f}|{r['call_s']:.3f}|{r['score_s']:.3f}|{a['pending']}|{a['event_diff']}|")
    with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
        print("\n".join(report), file=out)
    print("\n".join(report))


if __name__ == "__main__":
    if sys.argv[1] in ("original", "simpy"):
        simpy(Path(sys.argv[4]), int(sys.argv[2]), int(sys.argv[3]), sys.argv[1]=="simpy")
    else:
        paired(int(sys.argv[1]),int(sys.argv[2]))
