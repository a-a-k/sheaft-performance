"""Pair hardware blocks for timing and match each real observation by its pilot."""
import json
import os
from pathlib import Path
from statistics import median
import zipfile

from branch_cost import CHEAP, MODES, SCALE, verify
from load_report import publish
from score_load import in_tolerance
from service_replay import SOURCES, digest
from service_score import bounds, observe, pairs
from stand import sla
from stand_summary import METRICS, errors

ALL = MODES + CHEAP
REFERENCES = [("sheaft", "des"), ("sheaft", "grouped"), ("sheaft_des", "des"),
              ("sheaft", "sheaft_des"), ("grouped", "des"), ("sheaft_auto", "direct_auto"),
              ("sheaft_auto", "des"), ("direct_auto", "des")]


def summary(row):
    r = row["result"].copy()
    r["calls_seconds"] = r.pop("seconds", 0.)
    return dict(r, seconds=row["seconds"], driver_cpu_seconds=row["driver_cpu_seconds"],
                input_seconds=row["input_seconds"], path=row["path"])


def time_pairs(rows, key, ref):
    ratios = [r[ref]["seconds"] / r[key]["seconds"] for r in rows]
    kernels = [r[ref]["kernel_seconds"] / r[key]["kernel_seconds"] for r in rows]
    return dict(method=key, reference=ref, median=median(ratios), bounds=bounds(ratios),
                kernel=median(kernels), faster=sum(x>1 for x in ratios), values=ratios)


def synthetic(lines):
    lines.extend(["## 27,900 requests/s, 200 application slots, 100 shared DB slots", "",
        "Each topology gets its own DES. A gap is numerical disagreement with DES, not a measured client error. "
        "Times are medians of seven full calls through the common stopping rule. "
        "Paired ratios are calculated on each runner before taking the median.", "",
        "| Branches | Slots/branch | Method | Total s | Kernel s | Prepare ms | Peak MiB | Grouped starts % | p95 ms | Gap p95 % | Gap goodput % | Gap success pp | Precise |",
        "|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"])
    levels = {}
    for n in SCALE:
        rows = []
        for b in range(1,8):
            folder = Path(f"inputs/branch-block-{b}")
            case = json.loads((folder/f"synthetic-{b}-{n}.json").read_bytes())
            assert case["sha"] == os.environ["GITHUB_SHA"] and (case["branches"],case["block"]) == (n,b)
            assert digest((folder/f"model-{n}.json").read_bytes()) == case["model_sha"]
            verify(case["records"])
            rows.append({m: summary(case["records"][m]) for m in MODES})
        metrics = {}
        for m in MODES:
            values = [r[m] for r in rows]
            gaps = [errors(r["des"],r[m]) for r in rows]
            eps = [median(v[i] for v in gaps) for i in range(3)]
            s = {k: median(r[k] for r in values) for k in
                 ("seconds", "input_seconds", "kernel_seconds", "prepare_seconds", "rss_kib",
                  "cpu_seconds", "grouped_fraction", "p95_us", "success", "goodput", "events", "repetitions")}
            s.update(gaps=eps, precise=sum(r["precise"] for r in values),
                     all_gaps_in_limits=sum(in_tolerance(g) for g in gaps), path=values[0]["path"])
            metrics[m] = s
            lines.append(f"|{n}|{200//n}|{m}|{s['seconds']:.3f}|{s['kernel_seconds']:.3f}|"
                         f"{1000*s['prepare_seconds']:.3f}|{s['rss_kib']/1024:.2f}|{100*s['grouped_fraction']:.2f}|"
                         f"{s['p95_us']/1000:.2f}|{100*eps[1]:.2f}|{100*eps[0]:.4f}|{100*eps[2]:.3f}|{s['precise']}/7|")
        levels[n] = dict(metrics=metrics, blocks=rows, pairs=[time_pairs(rows,k,r) for k,r in REFERENCES])
    lines.extend(["", "| Branches | Time ratio | Median | Range | Kernel median | Faster denominator |",
                  "|---:|---|---:|---|---:|---:|"])
    for n, level in levels.items():
        for pair in level["pairs"]:
            lo, hi = pair["bounds"]
            lines.append(f"|{n}|{pair['reference']} / {pair['method']}|{pair['median']:.3f}|"
                         f"{lo:.3f}–{hi:.3f}|{pair['kernel']:.3f}|{pair['faster']}/7|")
    return levels


def external(lines):
    source = Path("archives/replay-summary.zip")
    assert digest(source.read_bytes()) == "9d33d848af0eb39897a27a561dcaf515029a03f7e03b4ae539f30de5d48cc734"
    with zipfile.ZipFile(source) as archive:
        previous = json.loads(archive.read("service.json"))["cells"]
    old = {(r["source"],r["block"],r["scenario"]):r for r in previous}
    cells, boots = [], set()
    for b in range(1,8):
        for run, (_, scenarios) in SOURCES.items():
            for sc in scenarios:
                p = Path(f"inputs/branch-block-{b}/external-{run}-{b}-{sc}.json")
                c = json.loads(p.read_bytes())
                assert (c["run"], c["block"], c["scenario"]) == (run,b,sc)
                verify(c["records"], external=True)
                obs = observe(c)
                boots.add(c["calibration"]["runner_boot_id"])
                src = old[run,b,sc]
                assert src["pilot_sha256"] == c["pilot_sha256"]
                methods = {}
                for m in ALL:
                    row = c["records"][m]
                    v = summary(row)
                    ref = src["methods"][m if m in CHEAP else "separate/sheaft"]
                    assert row["rate"] == obs["rate"]
                    assert all(ref[k] == v[k] and src["observed"][k] == obs[k] for k in METRICS)
                    err = errors(obs, v)
                    v.update(errors=err, passes=sla(v), in_tolerance=in_tolerance(err),
                             useful=v["precise"] and in_tolerance(err) and sla(v) == sla(obs))
                    methods[m] = v
                cells.append(dict(source=run, block=b, scenario=sc, rate=obs["rate"], methods=methods,
                                  passes=sla(obs), observed={k: obs[k] for k in (*METRICS,"offered")}))
    assert len(boots) == 14 and len(cells) == 28
    lines.extend(["", "## Archived WordPress · 28 forecasts on 14 hosts",
        "", "Each forecast uses its own pilot. All outcomes were recounted from the original client logs. "
        "Full times are sums of 28 isolated forecasts. Neither pilot acquisition nor building the generators is timed.",
        "", "| Method | Joint hits | False admits / rejects | Total ms | Kernel ms | Internal setup ms |",
        "|---|---:|---:|---:|---:|---:|"])
    totals = {}
    for m in ALL:
        vals = [c["methods"][m] for c in cells]
        t = {k:sum(v[k] for v in vals) for k in ("seconds","input_seconds","prepare_seconds","kernel_seconds","useful")}
        t["false_admit"] = sum(c["methods"][m]["passes"] and not c["passes"] for c in cells)
        t["false_reject"] = sum(not c["methods"][m]["passes"] and c["passes"] for c in cells)
        totals[m] = t
        kernel = f"{t['kernel_seconds']*1000:.2f}" if m not in ("capacity","interpolate") else "—"
        prep = f"{t['prepare_seconds']*1000:.2f}" if m not in ("capacity","interpolate") else "—"
        lines.append(f"|{m}|{t['useful']}/28|{t['false_admit']} / {t['false_reject']}|"
                     f"{1000*t['seconds']:.2f}|{kernel}|{prep}|")
    # A host contributes once per scenario. Never pool its four timing values as independent blocks.
    by_load = {sc:[pairs([c for c in cells if c["scenario"] == sc],k,r)
                    for k,r in REFERENCES + [("sheaft", m) for m in CHEAP]]
               for sc in ("0.50","0.95","1.10")}
    return dict(cells=cells,totals=totals,by_load=by_load)


if __name__ == "__main__":
    lines = ["# Cost of branching and service batching", ""]
    levels = synthetic(lines)
    stand = external(lines)
    publish("branching", lines, dict(sha=os.environ["GITHUB_SHA"], synthetic=levels, external=stand))
