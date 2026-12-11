"""Aggregate whole paired runner blocks. Write machine-readable results and the job summary."""
import collections
import json
import os
import statistics
import sys
from pathlib import Path

from series import METHOD_NAMES, precise


def summarize(root):
    blocks = collections.defaultdict(list)
    for path in root.rglob("raw.jsonl"):
        for line in path.read_text().splitlines():
            r = json.loads(line)
            c = r["config"]
            key = (r["scale"], r["factor"], r["block"], c["mode"], c["delta_us"], c["bin_us"])
            blocks[key].append(r)
    if not blocks:
        raise ValueError("no raw blocks")
    cells = collections.defaultdict(list)
    for (scale, factor, bid, mode, delta, width), rows in sorted(blocks.items()):
        base = blocks[scale, factor, bid, "des", 1000, 1000]
        ref = [r["result"] for r in base]
        vals = [r["result"] for r in rows]
        seconds = sum(r["seconds"] for r in rows)
        ratio = sum(r["seconds"] for r in base) / seconds
        cells[scale, factor, mode, delta, width].append(dict(block=bid, seconds=seconds,
             speedup=ratio, rss=max(r["rss_kib"] for r in rows), cpu=sum(r["cpu"] for r in rows),
             precise=precise(vals) and precise(ref), count=len(rows),
             p95_us=statistics.mean(v["p95_us"] for v in vals) if all(v["p95_us"] is not None for v in vals) else None,
             goodput=statistics.mean(v["goodput"] for v in vals) if vals[0]["client_outcomes"] else None,
             success=statistics.mean(v["ok"]/v["offered"] for v in vals) if vals[0]["client_outcomes"] else None))
    records = []
    lines = ["# Synthetic pilot", "", "All modes belong to the local cmd/flow binary. The archival key tsfg "
             "is its cohort/event implementation with graph routing. Paired time to precision. "
             "RPS at 1× in the primary cell is 279.",
             "", "| Scale | Load / reference | Solver | Step/bin ms | Seconds | DES / solver | Range across blocks | RSS MiB | Precise blocks |",
             "|---:|---:|---|---|---:|---:|---|---:|---|"]
    for key, data in sorted(cells.items()):
        scale,factor,mode,delta,width = key
        ratios = [d["speedup"] for d in data]
        sec = statistics.median(d["seconds"] for d in data)
        rss = statistics.median(d["rss"] for d in data)/1024
        lines.append(f"|{scale}|{factor}|{METHOD_NAMES[mode]}|{delta/1000:g}/{width/1000:g}|{sec:.3f}|{statistics.median(ratios):.3f}|{min(ratios):.3f}–{max(ratios):.3f}|{rss:.2f}|{sum(d['precise'] for d in data)}/{len(data)}|")
        records.append(dict(program="cmd/flow", scale=scale, factor=factor, mode=mode,
                            delta_us=delta, bin_us=width, blocks=data))
    lines.extend(["", "For seven independent runner blocks, the observed minimum and maximum give a conservative 98.44% sign interval for a continuous population median. All seven blocks must meet precision for a time-to-precision claim. External accuracy requires the stand."])
    output=Path("summary");output.mkdir(exist_ok=True)
    (output/"series.json").write_text(json.dumps(records,indent=2))
    report="\n".join(lines)+"\n"
    (output/"series.md").write_text(report)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as f: f.write(report)


if __name__=="__main__":
    summarize(Path(sys.argv[1]))
