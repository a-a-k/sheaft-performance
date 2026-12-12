"""Summarize paired costs of the Sheaft extension using whole runner blocks."""
import collections
import json
import os
from pathlib import Path
from statistics import mean, median
import sys

from series import precise
from stand import write_json


def estimate(rows):
    samples = [r["result"] for r in rows]
    starts = sum(x["service_starts"] for x in samples)
    return dict(
        goodput=mean(s["goodput"] for s in samples),
        success=mean(s["ok"]/s["offered"] for s in samples),
        p95_us=mean(s["p95_us"] for s in samples) if all(s["p95_us"] is not None for s in samples) else None,
        seconds=sum(r["seconds"] for r in rows),
        kernel_seconds=sum(s["kernel_seconds"] for s in samples),
        prepare_seconds=sum(s["prepare_seconds"] for s in samples),
        cpu_seconds=sum(r["cpu"] for r in rows),
        rss_kib=max(r["rss_kib"] for r in rows),
        grouped_fraction=sum(s.get("grouped_starts",0) for s in samples)/starts,
        group_draws=mean(s.get("binomial_draws",0) for s in samples),
        single_draws=mean(s["service_draws"] for s in samples),
        events=mean(s["service_events"] for s in samples),
        queue_expired=mean(s.get("queue_expired",0) for s in samples),
        precise=precise(samples), repetitions=len(samples))


def read_blocks(folder):
    seen = set()
    for path in sorted(folder.glob("load-predictions-*/raw.jsonl")):
        info = json.loads((path.parent/"input.json").read_text())
        bid = info["block"]
        if bid in seen:
            raise ValueError(f"duplicate block {bid}")
        seen.add(bid)
        groups = collections.defaultdict(list)
        for line in path.read_text().splitlines():
            r = json.loads(line)
            c = r["config"]
            if r["block"] != bid:
                raise ValueError("block mismatch")
            groups[r["label"],r["scale"],c["rate"],c["mode"],c["delta_us"],c["bin_us"]].append(r)
        yield info, {key: estimate(group) for key, group in groups.items()}
    if seen != set(range(1,8)):
        raise ValueError("all seven independent blocks are required")


def paired(rows, key):
    ratios = [r[key]["seconds"]/r["sheaft"]["seconds"] for r in rows]
    return f"{median(ratios):.3f} ({min(ratios):.3f}–{max(ratios):.3f})"


def publish(name, lines, data):
    out = Path("summary")
    out.mkdir(exist_ok=True)
    write_json(out/f"{name}.json", data)
    report = "\n".join(lines)+"\n"
    (out/f"{name}.md").write_text(report)
    print(report)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as stream:
            stream.write(report)


def synthetic(folder):
    lines = ["# Sheaft research extension, synthetic scaling", "",
        "One model of two branches and a shared DB. Each time includes all calls up to the stopping rule. "
        "Ratios are paired medians and observed ranges. The p95 gap uses DES as a numerical reference. "
        "External accuracy requires the separate client journals.", "",
        "| RPS | Step (ms) | Sheaft extension (ms) | DES (ms) | Direct (ms) | DES / extension | Direct / extension | Grouped starts | p95 gap | Precise triples |",
        "|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|"]
    cells = collections.defaultdict(list)
    for info, groups in read_blocks(folder):
        for (label,scale,rate,mode,step,width), value in groups.items():
            if label != "synthetic" or mode != "sheaft":
                continue
            cells[scale,step,width].append(dict(block=info["block"], rate=rate, sheaft=value,
                des=groups[label,scale,rate,"des",1000,1000],
                grouped=groups[label,scale,rate,"grouped",step,width]))
    results = []
    for (scale,step,width), rows in sorted(cells.items()):
        if len(rows) != 7:
            raise ValueError("incomplete synthetic cell")
        methods = ("sheaft","des","grouped")
        wall = [median(r[k]["seconds"] for r in rows)*1000 for k in methods]
        fraction = median(r["sheaft"]["grouped_fraction"] for r in rows)
        valid = sum(all(r[k]["precise"] for k in methods) for r in rows)
        gap = median(abs(r["sheaft"]["p95_us"]/r["des"]["p95_us"]-1) for r in rows)
        lines.append(f"|{rows[0]['rate']:.0f}|{step/1000:g}|{wall[0]:.2f}|{wall[1]:.2f}|{wall[2]:.2f}|"
                     f"{paired(rows,'des')}|{paired(rows,'grouped')}|{fraction:.2%}|{gap:.2%}|{valid}/7|")
        results.append(dict(scale=scale,delta_us=step,bin_us=width,blocks=rows))
    if len(results) != 5:
        raise ValueError("missing scaling or step sensitivity measurements")
    publish("synthetic", lines, results)


if __name__ == "__main__":
    synthetic(Path(sys.argv[1]))
