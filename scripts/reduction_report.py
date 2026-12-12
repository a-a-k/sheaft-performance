"""Retrospective: separate numerical reduction error from external forecast accuracy."""
from collections import Counter
import json
import os
from pathlib import Path
from statistics import median

from branch_report import summary, time_pairs
from load_report import publish
from reduction import CASES, CHEAP, METHODS, SOURCE, SOURCES, digest, verify
from score_load import in_tolerance
from service_score import observe, pairs, summarize
from stand import sla
from stand_summary import METRICS, errors

ALL = list(METHODS) + list(CHEAP)
PAIRS = [("graph_one", "des"), ("graph_one", "direct_auto"), ("graph_one", "one"),
         ("graph_guard", "des"), ("graph_guard", "direct_auto"), ("graph_guard", "guard"),
         ("graph_guard", "sheaft_auto"), ("guard", "one"), ("guard", "direct_auto")]


def describe(row):
    value = summary(row)
    if row["draws"]:
        sample = row["draws"][0]["result"]
        choice = sample.get("reduction", {})
        value.update(choice=choice.get("path", value["path"]), factor=choice.get("factor", 1),
                     db_load=choice.get("db_load"), app_load=choice.get("app_load"),
                     offered=sum(d["result"]["offered"] for d in row["draws"]))
    else:
        value.update(choice=value["path"], factor=1)
    return value


def synthetic(lines):
    lines.extend(["## Periodic synthetic input at 27,900 requests/s",
        "", "B is the number of FIFO queues sharing a DB of capacity D. Each layout has its own full DES. "
        "Accuracy here means numerical agreement with that DES. Times include setup, repetitions and output. "
        "Entries are medians of seven paired blocks. Match requires all three tolerances, precision on both "
        "sides and an identical SLO decision.", "",
        "| B | D | Method | Path | Total s | Kernel s | Prep ms | Reps | p95 ms | Gap p95 % | Gap throughput % | Gap success pp | Precise | Match |",
        "|---:|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
    levels = {}
    for n, db in CASES:
        rows = []
        for b in range(1, 8):
            folder = Path(f"inputs/reduction-block-{b}")
            case = json.loads((folder/f"synthetic-{b}-{n}-{db}.json").read_bytes())
            assert case["sha"] == os.environ["GITHUB_SHA"] and case["source_run"] == SOURCE
            assert (case["branches"], case["db_slots"], case["block"]) == (n, db, b)
            for key in ("model", "input"):
                assert digest((folder/f"{key}-{n}.json").read_bytes()) == case[key + "_sha"]
            verify(case["records"])
            rows.append({m: describe(case["records"][m]) for m in METHODS})
        metrics = {}
        for m in METHODS:
            values = [r[m] for r in rows]
            gaps = [errors(r["des"], r[m]) for r in rows]
            eps = [median(v[i] for v in gaps) for i in range(3)]
            s = {k: median(r[k] for r in values) for k in
                 ("seconds", "input_seconds", "kernel_seconds", "prepare_seconds", "rss_kib",
                  "cpu_seconds", "driver_cpu_seconds", "p95_us", "success", "goodput", "events", "repetitions", "offered")}
            s.update(gaps=eps, precise=sum(r["precise"] for r in values), path=values[0]["choice"],
                     false_admit=sum(sla(r[m]) and not sla(r["des"]) for r in rows),
                     false_reject=sum(not sla(r[m]) and sla(r["des"]) for r in rows),
                     matched=sum(in_tolerance(g) and r[m]["precise"] and r["des"]["precise"] and
                                 sla(r[m]) == sla(r["des"]) for r, g in zip(rows, gaps)))
            metrics[m] = s
            lines.append(f"|{n}|{db}|{m}|{s['path']}|{s['seconds']:.4f}|{s['kernel_seconds']:.4f}|"
                         f"{1000*s['prepare_seconds']:.3f}|{s['repetitions']}|{s['p95_us']/1000:.2f}|"
                         f"{100*eps[1]:.2f}|{100*eps[0]:.4f}|{100*eps[2]:.3f}|{s['precise']}/7|{s['matched']}/7|")
        level = dict(metrics=metrics, blocks=rows, pairs=[time_pairs(rows, k, r) for k, r in PAIRS])
        if db == 100 and n > 2:
            level["two_branch_gaps"] = [errors(row["des"], two["des"])
                                        for row, two in zip(rows, levels["2-100"]["blocks"])]
        levels[f"{n}-{db}"] = level
    lines.extend(["", "Time ratios include all calls irrespective of numerical agreement. "
                  "Read the match column before interpreting them.", "",
                  "| B-D | Ratio | Median | Range | Kernel median | Faster denominator |",
                  "|---|---|---:|---|---:|---:|"])
    for key, level in levels.items():
        for pair in level["pairs"]:
            lo, hi = pair["bounds"]
            lines.append(f"|{key}|{pair['reference']} / {pair['method']}|{pair['median']:.3f}|"
                         f"{lo:.3f}–{hi:.3f}|{pair['kernel']:.3f}|{pair['faster']}/7|")
    return levels


def external(lines):
    cells, boots = [], set()
    for b in range(1, 8):
        for run, (_, scenarios) in SOURCES.items():
            for sc in scenarios:
                p = Path(f"inputs/reduction-block-{b}/external-{run}-{b}-{sc}.json")
                c = json.loads(p.read_bytes())
                assert (c["run"], c["block"], c["scenario"]) == (run, b, sc)
                verify(c["records"])
                obs = observe(c)
                boots.add(c["calibration"]["runner_boot_id"])
                methods = {}
                for m in ALL:
                    row = c["records"][m]
                    v = describe(row)
                    assert row["rate"] == obs["rate"]
                    err = errors(obs, v)
                    v.update(errors=err, passes=sla(v), in_tolerance=in_tolerance(err),
                             false_admit=sla(v) and not sla(obs), false_reject=sla(obs) and not sla(v),
                             useful=v["precise"] and in_tolerance(err) and sla(v) == sla(obs))
                    methods[m] = v
                cells.append(dict(source=run, block=b, scenario=sc, rate=obs["rate"], methods=methods,
                                  C=c["calibration"]["C"], pilot_sha256=c["pilot_sha256"],
                                  passes=sla(obs), observed={k: obs[k] for k in (*METRICS, "offered")}))
    assert len(boots) == 14 and len(cells) == 28
    lines.extend(["", "## Archived WordPress with two branches",
        "", "Client outcomes recounted from 28 windows on 14 hosts. Hits require numerical precision, "
        "three forecast tolerances and the correct SLO decision. Wall times begin with unpacked pilot "
        "files and end with each written forecast. The common pilot and software development are excluded.",
        "", "| Method | Hits | False admits / rejects | Total ms | Kernel ms | Setup ms |",
        "|---|---:|---:|---:|---:|---:|"])
    totals = {}
    for m in ALL:
        vals = [c["methods"][m] for c in cells]
        t = summarize(cells, m)
        t["paths"] = dict(Counter(v["choice"] for v in vals))
        for key in ("seconds", "input_seconds", "prepare_seconds", "kernel_seconds"):
            t[key] = sum(v[key] for v in vals)
        totals[m] = t
        lines.append(f"|{m}|{t['useful']}/28|{t['false_admit']} / {t['false_reject']}|"
                     f"{1000*t['seconds']:.2f}|{1000*t['kernel_seconds']:.2f}|{1000*t['prepare_seconds']:.2f}|")
    by_load = {}
    for sc in ("0.50", "0.95", "1.10"):
        group = [c for c in cells if c["scenario"] == sc]
        by_load[sc] = dict(methods={m: summarize(group, m) for m in ALL},
                           pairs=[pairs(group, k, r) for k, r in PAIRS + [("graph_guard", m) for m in CHEAP]])
    return dict(cells=cells, totals=totals, by_load=by_load)


if __name__ == "__main__":
    lines = ["# Model reduction of repeated branches", ""]
    levels = synthetic(lines)
    stand = external(lines)
    publish("reduction", lines, dict(sha=os.environ["GITHUB_SHA"], synthetic=levels, external=stand))
