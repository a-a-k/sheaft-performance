"""Score locked forecasts against whole independent physical runs."""
import collections
import json
import os
from pathlib import Path
import statistics
import sys

from series import precise
from stand import sla, write_json

METRICS = ("goodput", "p95_us", "success")
CAPS = (.10, .15, .02)
MARGINS = (.02, .03, .005)
PRIMARY = ("tsfg", 5000, 10000)
DES = ("des", 1000, 1000)
DIRECT = ("direct", 5000, 10000)


def errors(obs, pred):
    values = []
    for name in METRICS:
        a, b = obs[name], pred[name]
        if a is None or b is None or (name != "success" and a == 0):
            return None
        values.append(abs(a-b)/(1 if name == "success" else a))
    return values


def boundary(curve):
    low = None
    for r, ok in sorted(curve):
        if not ok:
            return [low, r]
        low = r
    return [low, None]


def distance(a, b):
    if None in a or None in b:
        return None
    # Range over all thresholds consistent with the two measured brackets.
    nearest = max(0, (b[0]-a[1])/a[1], (a[0]-b[1])/a[0])
    farthest = max(abs(b[1]-a[0])/a[0], abs(b[0]-a[1])/a[1])
    return [nearest, farthest]


def summarize(folder):
    details, comparisons, curves = [], [], []
    decisions = collections.Counter()
    for file in sorted(folder.glob("external-*/observation.json")):
        obs = json.loads(file.read_text())
        scenario, bid = obs["scenario"], obs["block"]
        source = folder/f"forecasts-{scenario}-{bid}"/"raw.jsonl"
        groups = collections.defaultdict(list)
        for line in source.read_text().splitlines():
            r = json.loads(line)
            c = r["config"]
            groups[c["rate"], (c["mode"], c["delta_us"], c["bin_us"])].append(r)
        by_solver = collections.defaultdict(list)
        observed_curve = []
        for target in obs["data"]:
            rate = target["rate"]
            observed_curve.append((rate, sla(target)))
            estimates = {}
            for (r, method), runs in groups.items():
                if r != rate:
                    continue
                vals = [x["result"] for x in runs]
                if not vals[0]["client_outcomes"]:
                    continue
                predictions = dict(goodput=statistics.mean(v["goodput"] for v in vals),
                    success=statistics.mean(v["ok"]/v["offered"] for v in vals),
                    p95_us=(statistics.mean(v["p95_us"] for v in vals)
                            if all(v["p95_us"] is not None for v in vals) else None))
                by_solver[method].append((rate, sla(predictions)))
                e = errors(target, predictions)
                row = dict(scenario=scenario, block=bid, rate=rate, method=method, prediction=predictions,
                    errors=e, precise=precise(vals), seconds=sum(x["seconds"] for x in runs),
                    observed={k:target[k] for k in METRICS})
                estimates[method] = row
                details.append(row)
                if method == PRIMARY:
                    decision = ("admitted" if sla(predictions) else "rejected")
                    truth = "passes" if sla(target) else "fails"
                    decisions[scenario, truth, decision] += 1
            if scenario == "0.95":
                candidate = estimates[PRIMARY]
                for base in (DES, DIRECT):
                    ref = estimates[base]
                    a, b = candidate["errors"], ref["errors"]
                    components = [] if a is None or b is None else [
                        *[x/cap for x,cap in zip(a,CAPS)], *[x/cap for x,cap in zip(b,CAPS)],
                        *[(x-y)/margin for x,y,margin in zip(a,b,MARGINS)]]
                    comparisons.append(dict(block=bid, baseline=base[0], ratio=ref["seconds"]/candidate["seconds"],
                        precise=candidate["precise"] and ref["precise"], joint_error=max(components, default=None)))
        if scenario == "boundary":
            for method, rows in by_solver.items():
                a, b = boundary(observed_curve), boundary(rows)
                curves.append(dict(block=bid, method=method, observed=a, forecast=b, relative_error=distance(a,b),
                    idle_before_all=all(row["idle_before"] for row in obs["data"][1:])))
    if len({(r["scenario"],r["block"]) for r in details}) != 28:
        raise ValueError("missing one or more of the required independent blocks")
    out=Path("summary")
    out.mkdir(exist_ok=True)
    write_json(out/"external.json", dict(program="cmd/flow", candidate="local cohort/event solver with graph routing",
        metrics=METRICS, all_cells=details, primary=comparisons, brackets=curves,
        decision_counts=[dict(scenario=k[0], observed=k[1], predicted=k[2], n=v) for k,v in sorted(decisions.items())],
        overprovision_cost=None, overprovision_reason="single physical configuration"))
    lines=["# WordPress external validation", "", "Candidate: the local cmd/flow cohort/event solver with graph routing. "
           "Primary cell at 0.95 C, 5 ms step, 10 ms age bins.",
           "", "| Baseline | Median paired time ratio | Range for the median | Paired blocks within precision and accuracy |",
           "|---|---:|---|---:|"]
    for method in ("des","direct"):
        rows=[r for r in comparisons if r["baseline"] == method]
        ratios=[r["ratio"] for r in rows]
        valid=sum(r["precise"] and r["joint_error"] is not None and r["joint_error"]<=1 for r in rows)
        lines.append(f"|{method}|{statistics.median(ratios):.3f}|{min(ratios):.3f}–{max(ratios):.3f}|{valid}/{len(rows)}|")
    lines += ["", "Intervals use whole runner blocks. The full record includes both types of decision error, "
              "censored SLO boundaries, per-metric errors and tests of noninferiority. Infrastructure overprovision "
              "cost requires priced configuration alternatives.", ""]
    report="\n".join(lines)
    (out/"external.md").write_text(report)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f:
            f.write(report)


if __name__ == "__main__":
    summarize(Path(sys.argv[1]))
