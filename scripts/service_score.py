"""Join the archived client outcomes only after all replay outputs have been stored."""
import json
import math
import os
from pathlib import Path
from statistics import median
import tempfile

from load_report import publish
from score_load import in_tolerance, verify_requests
from service_replay import LAWS, METHODS, OUT, SOURCES, archive, digest
from stand import schedule, sla
from stand_summary import MARGINS, METRICS, check_schedule, errors


def observe(case):
    run, bid, key = case["run"], case["block"], case["scenario"]
    cal = case["calibration"]
    with archive(run, bid, "pilot") as raw:
        pilot = raw.read("calibration.json")
        if digest(pilot) != case["pilot_sha256"] or json.loads(pilot) != cal:
            raise ValueError("changed calibration")
    if case["solver_sha"] != os.environ["GITHUB_SHA"]:
        raise ValueError("different replay revision")
    prefix = f"external-{key}-{bid}/"
    with archive(run, bid, "external") as source, tempfile.TemporaryDirectory() as tmp:
        obs = json.loads(source.read(prefix + "observation.json"))
        if obs["run"] != run or obs["commit"] != cal["commit"]:
            raise ValueError("unmatched controls")
        boot = cal["runner_boot_id"]
        check_schedule(obs, dict(scenario=key, block=bid, pilot=run,
            levels=[list(s) for s in schedule(cal, key)], capacity_reference=dict(
                pilot_capacity_rps=cal["C"], pilot_boot_id=boot, target_boot_id=boot, same_runner=True)), True)
        folder = Path(tmp)
        (folder / "control.tsv.gz").write_bytes(source.read(prefix + "control.tsv.gz"))
        verify_requests(folder, obs["data"])
    return obs["data"][0]


def compare(case):
    obs = observe(case)
    results = {}
    if set(case["records"]) != set(METHODS):
        raise ValueError("incomplete solver comparison")
    for method, row in case["records"].items():
        if row["rate"] != obs["rate"]:
            raise ValueError("different offered loads")
        v = row["result"]
        err = errors(obs, v)
        if err is None:
            raise ValueError("missing required client outcome")
        passed = sla(v)
        results[method] = dict(**{k: v[k] for k in METRICS}, errors=err, passes=passed,
            false_admit=passed and not sla(obs), false_reject=not passed and sla(obs),
            precise=v["precise"], in_tolerance=in_tolerance(err),
            useful=v["precise"] and in_tolerance(err) and passed == sla(obs),
            repetitions=v["repetitions"], seconds=row["seconds"], input_seconds=row["input_seconds"],
            kernel_seconds=v["kernel_seconds"], path=row["path"],
            rss_kib=v.get("rss_kib"), process_cpu_seconds=v.get("cpu_seconds"),
            driver_cpu_seconds=row["driver_cpu_seconds"])
    profile = case["records"]["varying/sheaft"]["profile"]
    return dict(source=case["run"], block=case["block"], scenario=case["scenario"],
                C=case["calibration"]["C"], pilot_sha256=case["pilot_sha256"],
                varying_fallback=profile["fallback"], windows=len(profile["rates"]),
                rate=obs["rate"], observed={k: obs[k] for k in (*METRICS, "offered", "status_counts")},
                passes=sla(obs), methods=results)


def bounds(values):
    # Central order statistics, at least 95% coverage under independent,
    # identically distributed continuous pairs. Descriptive on these archives.
    x = sorted(values)
    n = len(x)
    rank = max(k for k in range(n) if sum(math.comb(n, i) for i in range(k)) * 2 <= .05 * 2**n)
    return [x[rank-1], x[-rank]] if rank else None


def pairs(cells, key, ref):
    a = [r["methods"][key] for r in cells]
    b = [r["methods"][ref] for r in cells]
    ratios = [y["seconds"] / x["seconds"] for x, y in zip(a, b)]
    qualified = [x["useful"] and y["useful"] and
                 all(u-v <= m for u,v,m in zip(x["errors"], y["errors"], MARGINS))
                 for x, y in zip(a, b)]
    matched = [ratio for ratio, good in zip(ratios, qualified) if good]
    delta = [y["seconds"]-x["seconds"] for x, y in zip(a, b)]
    return dict(solver=key, reference=ref, median_ratio=median(ratios),
                median_seconds_saved=median(delta), median_interval=bounds(ratios),
                range=[min(ratios), max(ratios)], comparable=len(matched),
                comparable_ratio=median(matched) if matched else None,
                corrected=sum(x["useful"] and not y["useful"] for x,y in zip(a,b)),
                lost=sum(y["useful"] and not x["useful"] for x,y in zip(a,b)),
                p95_improved=sum(x["errors"][1] < y["errors"][1] for x,y in zip(a,b)),
                p95_worse=sum(x["errors"][1] > y["errors"][1] for x,y in zip(a,b)))


def summarize(cells, key):
    values = [c["methods"][key] for c in cells]
    return {**{k: sum(v[k] for v in values) for k in
               ("precise", "in_tolerance", "useful", "false_admit", "false_reject")},
            "median_errors": [median(v["errors"][i] for v in values) for i in range(3)],
            "median_seconds": median(v["seconds"] for v in values),
            "median_input_seconds": median(v["input_seconds"] for v in values),
            "median_repeats": median(v["repetitions"] for v in values),
            "median_output_over_C": median(v["goodput"]/c["C"] for v,c in zip(values,cells))}


def score():
    cells, seen = [], {}
    for run, (_, scenarios) in SOURCES.items():
        for bid in range(1, 8):
            for key in scenarios:
                case = json.loads((OUT/f"case-{run}-{bid}-{key}.json").read_bytes())
                boot = case["calibration"]["runner_boot_id"]
                if (run, bid, key) != (case["run"], case["block"], case["scenario"]):
                    raise ValueError("repeated or mismatched case")
                if seen.setdefault((run, bid), boot) != boot:
                    raise ValueError("pilot changed within a host")
                cells.append(compare(case))
    if len(cells) != 28 or len(set(seen.values())) != 14:
        raise ValueError("missing independent calibration hosts")
    lines = ["# Retrospective comparison on 14 WordPress hosts", "",
        "The same client windows were inspected in previous studies. "
        "Only each host's pilot and offered load were used to build its forecasts. "
        "Throughput and latency errors are relative. Success error is in percentage points. "
        "The joint count requires all three tolerances, statistical precision and the correct SLO decision.", "",
        f"Verified {sum(c['observed']['offered'] for c in cells)} starts across {len(cells)} windows. "
        f"Constant fallback in {sum(c['varying_fallback'] for c in cells)} windows."]
    stats = {}
    for key in ("0.50", "0.95", "1.10"):
        subset = [c for c in cells if c["scenario"] == key]
        comparisons = [pairs(subset, f"{law}/sheaft", f"{law}/{base}")
                       for law in LAWS for base in ("grouped", "des")]
        comparisons += [pairs(subset, f"{law}/sheaft", ref) for law in ("separate","varying")
                        for ref in ("legacy/sheaft", "interpolate", "hybrid", "capacity")]
        comparisons.append(pairs(subset, "varying/sheaft", "separate/sheaft"))
        methods = {m: summarize(subset, m) for m in METHODS}
        stats[key] = dict(n=len(subset), passed=sum(r["passes"] for r in subset), methods=methods,
                          pairs=comparisons, measured_over_C=median(c["observed"]["goodput"]/c["C"] for c in subset))
        lines += ["", f"## {key} C · {len(subset)} hosts · {stats[key]['passed']} passed the SLO", "",
            "| Method | Goodput % | p95 % | Success pp | 3 metrics | Precise | Joint | False admit / reject | Pilot ms | Total ms |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for m, v in methods.items():
            g, p, s = v["median_errors"]
            lines.append(f"| {m} | {100*g:.3f} | {100*p:.2f} | {100*s:.3f} | {v['in_tolerance']} | "
                f"{v['precise']} | {v['useful']} | {v['false_admit']} / {v['false_reject']} | "
                f"{v['median_input_seconds']*1e3:.3f} | {v['median_seconds']*1e3:.3f} |")
        lines += ["", "Median time in one pinned process includes pilot reading, preparation, all solver calls "
            "through early stopping and writing the result. Preparation is part of total time.", ""]
        for p in comparisons[:6]:
            lines.append(f"- {p['reference']} / {p['solver']} · {p['median_ratio']:.3f} across all hosts. "
                         f"Comparable on {p['comparable']}/{len(subset)} hosts.")
    lines += ["", "## Actual SLO violations at 0.95 C", "",
        "| Source and host | RPS | Actual p95 ms | Legacy ms | Separate ms | Varying ms | Actual success |",
        "|---|---:|---:|---:|---:|---:|---:|"]
    for c in cells:
        if c["scenario"] == "0.95" and not c["passes"]:
            values = " | ".join(f"{c['methods'][k+'/sheaft']['p95_us']/1000:.1f}" for k in LAWS)
            lines.append(f"| {c['source']} / {c['block']} | {c['rate']:.3f} | "
                f"{c['observed']['p95_us']/1000:.1f} | {values} | {c['observed']['success']:.2%} |")
    publish("service", lines, dict(design="retrospective", cells=cells, by_load=stats,
                                  solver_sha=os.environ["GITHUB_SHA"]))
