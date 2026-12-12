"""Score frozen Sheaft load predictions against independent WordPress requests."""
import argparse
import collections
import gzip
import hashlib
import json
import os
from pathlib import Path
from statistics import mean, median
import time

from load_report import paired, publish, read_blocks
from stand import percentile, schedule, sla, write_json
from stand_summary import CAPS, MARGINS, METRICS, boundary, check_schedule, distance, errors

SCENARIOS = ("0.50", "0.95", "1.10", "boundary")
METHODS = ("sheaft", "grouped", "des")


def interpolate(stairs, rate):
    # Use the two pilot staircases and only adjacent measured levels.
    for lower, upper in zip(stairs, stairs[1:]):
        a, b = lower[0]["rate"], upper[0]["rate"]
        if a <= rate <= b:
            weight = (rate-a)/(b-a)
            return {k: (1-weight)*mean(r[k] for r in lower)+weight*mean(r[k] for r in upper)
                    if all(r[k] is not None for r in (*lower,*upper)) else None for k in METRICS}
    return None


def freeze_linear(pilot, output, scenarios):
    start = time.perf_counter()
    raw = (pilot/"calibration.json").read_bytes()
    cal = json.loads(raw)
    legs = [json.loads((pilot/f"stair-{i}.json").read_text()) for i in (1,2)]
    if any([r["rate"] for r in leg] != cal["pilot_rates"] for leg in legs):
        raise ValueError("pilot staircase rates differ")
    stairs = list(zip(*legs))
    estimates = {key:[interpolate(stairs,rate) for rate,_,_ in schedule(cal,key)] for key in scenarios}
    write_json(output,dict(pilot_sha256=hashlib.sha256(raw).hexdigest(),
               estimates=estimates, in_process_seconds=time.perf_counter()-start))


def verify_requests(folder, data):
    phases = collections.defaultdict(list)
    with gzip.open(folder/"control.tsv.gz","rt") as stream:
        for line in stream:
            phase, start, latency, ok, code = map(int,line.split())
            phases[phase].append((start,latency,ok,code))
    if set(phases) != set(range(len(data))):
        raise ValueError("missing or unexpected client phases")
    for index, row in enumerate(data):
        length = row["warm_s"]+row["duration_s"]
        origin = index*(length+40)*1_000_000
        lo, hi = origin+row["warm_s"]*1_000_000, origin+length*1_000_000
        requests = phases[index]
        starts = [req for req in requests if lo <= req[0] < hi]
        latency = [d for _,d,ok,_ in starts if ok]
        completions = sum(1 for t,d,ok,_ in requests if ok and lo < t+d <= hi)
        actual = dict(p95_us=percentile(latency,.95), success=len(latency)/len(starts),
            goodput=completions/row["duration_s"], ok=len(latency), offered=len(starts),
            status_counts=dict(collections.Counter(str(req[3]) for req in starts)))
        if any(row[k]!=v for k,v in actual.items()):
            raise ValueError(f"client journal and counters disagree in {folder} at phase {index}")


def in_tolerance(err):
    return err is not None and all(value <= cap for value, cap in zip(err,CAPS))


def compare(row, base):
    a, b = row["errors"]["sheaft"], row["errors"][base]
    return (row["sheaft"]["precise"] and row[base]["precise"] and in_tolerance(a) and in_tolerance(b)
            and all(x-y <= margin for x,y,margin in zip(a,b,MARGINS)))


def evaluate(predictions, controls, prospective):
    cells, curves, seen = [], [], set()
    for info, groups in read_blocks(predictions):
        bid, cal = info["block"],info["calibration"]
        boot = cal["runner_boot_id"]
        if not boot or boot in seen:
            raise ValueError("shared or missing pilot VM")
        seen.add(boot)
        if bool(info.get("prospective")) != prospective:
            raise ValueError("prospective and retrospective runs must be scored separately")
        baseline = predictions/f"load-predictions-{bid}"/"linear.json" if prospective else Path("linear")/f"{bid}.json"
        simple = json.loads(baseline.read_text())
        if info["pilot_sha256"] != simple["pilot_sha256"]:
            raise ValueError("methods were calibrated on different pilot data")
        for scenario in (("0.95",) if prospective else SCENARIOS):
            folder = controls/f"external-{scenario}-{bid}"
            obs = json.loads((folder/"observation.json").read_text())
            if obs["run"] != cal["run"] or obs["commit"] != cal["commit"]:
                raise ValueError("wrong control run or revision")
            check_schedule(obs, dict(block=bid,scenario=scenario,pilot=cal["run"],
                levels=[list(level) for level in schedule(cal,scenario)],
                capacity_reference=dict(pilot_capacity_rps=cal["C"],pilot_boot_id=boot,
                    target_boot_id=boot,same_runner=True)), True)
            verify_requests(folder,obs["data"])
            curve = collections.defaultdict(list)
            for index, target in enumerate(obs["data"]):
                rate = target["rate"]
                estimates = {mode: groups[scenario,1,rate,mode,5000,10000] for mode in ("sheaft","grouped")}
                estimates["des"] = groups[scenario,1,rate,"des",1000,1000]
                estimates["linear"] = simple["estimates"][scenario][index]
                observed = {k:target[k] for k in METRICS}
                row = dict(block=bid,scenario=scenario,rate=rate,observed=observed,
                           linear_in_process_seconds=simple["in_process_seconds"],**estimates)
                row["errors"] = {k:errors(observed,v) if v else None for k,v in estimates.items()}
                row["decisions"] = {k:sla(v) if v else None for k,v in estimates.items()}
                row["passes"] = sla(observed)
                row["qualified"] = {base:compare(row,base) for base in ("des","grouped")}
                cells.append(row)
                curve["observed"].append((rate,row["passes"]))
                for k,v in row["decisions"].items():
                    if v is not None:
                        curve[k].append((rate,v))
            if scenario == "boundary":
                observed = boundary(curve["observed"])
                for k in (*METHODS,"linear"):
                    bracket = boundary(curve[k]) if len(curve[k])==len(obs["data"]) else [None,None]
                    curves.append(dict(block=bid,method=k,observed=observed,predicted=bracket,
                        error_interval=distance(observed,bracket),
                        idle_before_all=all(t["idle_before"] for t in obs["data"][1:])))
    return cells,curves


def report(cells, curves, prospective):
    primary = sorted((r for r in cells if r["scenario"]=="0.95"),key=lambda r:r["block"])
    if len(primary)!=7:
        raise ValueError("incomplete primary comparison")
    design = "Prospective" if prospective else "Retrospective"
    lines = [f"# {design} evaluation of the Sheaft load extension on WordPress", "",
        "Every control VM has its own pilot. "
        "Each recorded time covers all calls up to the common stopping rule. "
        "The timing ratio alone does not establish an advantage at the required accuracy.", "",
        "| Block | RPS | Goodput forecast / actual | p95 ms forecast / actual | Success forecast / actual | SLO forecast / actual |",
        "|---:|---:|---:|---:|---:|---|"]
    def latency(row):
        return f"{row['p95_us']/1000:.1f}" if row["p95_us"] is not None else "unknown"
    for row in primary:
        p,o = row["sheaft"],row["observed"]
        lines.append(f"|{row['block']}|{row['rate']:.3f}|{p['goodput']:.2f} / {o['goodput']:.2f}|"
                     f"{latency(p)} / {latency(o)}|{p['success']:.2%} / {o['success']:.2%}|"
                     f"{sla(p)} / {sla(o)}|")
    lines += ["","| Method | Median ms | All 3 metrics in tolerance | False admits | False rejects | Unknown |",
              "|---|---:|---:|---:|---:|---:|"]
    for method in (*METHODS,"linear"):
        cost = f"{1000*median(r[method]['seconds'] for r in primary):.2f}" if method in METHODS else "separate pilot lookup"
        pairs = [(r["decisions"][method], r["passes"]) for r in primary]
        valid = sum(in_tolerance(r["errors"][method]) for r in primary)
        lines.append(f"|{method}|{cost}|{valid}/7|{pairs.count((True,False))}|{pairs.count((False,True))}|"
                     f"{sum(p is None for p,_ in pairs)}|")
    for base in ("des","grouped"):
        valid = sum(r["qualified"][base] for r in primary)
        lines += ["",f"{base} / extension at 0.95 C, median and range {paired(primary,base)}. "
                  f"Within all accuracy, noninferiority and precision limits in {valid}/7 blocks."]
    lines += ["", "Interpolation uses the pilot staircases alone. Its separate in-process timing is in the JSON report. "
              "The raw predictions include the sensitivity grid. Monetary overprovisioning cost needs priced alternatives."]
    publish("external",lines,dict(design=design,cells=cells,brackets=curves,stand=os.environ.get("STAND_RUN"),
        forecasts=os.environ.get("FORECAST_RUN"),overprovision_cost=None))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=("baseline","score"))
    parser.add_argument("--prospective",action="store_true")
    args = parser.parse_args()
    if args.stage == "baseline":
        if args.prospective:
            freeze_linear(Path("pilot"),Path("results/linear.json"),("0.95",))
        else:
            Path("linear").mkdir(exist_ok=True)
            for bid in range(1,8):
                freeze_linear(Path(f"pilots/pilot-block-{bid}"),Path(f"linear/{bid}.json"),SCENARIOS)
    else:
        report(*evaluate(Path("predictions"),Path("controls"),args.prospective),args.prospective)
