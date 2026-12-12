"""Attribute signed p95 differences in the frozen 100x series."""
from collections import defaultdict
import json
from pathlib import Path
from statistics import mean, median

from load_report import publish

groups = defaultdict(dict)
for file in Path("inputs").glob("arrival-clock-*/clock.jsonl"):
    for line in file.read_text().splitlines():
        row = json.loads(line)
        key = (row["step_us"],row["block"])
        rep = row["repetition"]
        if rep in groups[key]:
            raise ValueError("duplicate repetition")
        groups[key][rep] = row

lines = ["# Effect of moving arrivals to their batch centers", "",
         "27,900 RPS, three matched seeds on each of seven blocks. Times below are simulated p95 latencies. "
         "The residual includes service approximation, tie handling and sampling differences.", "",
         "| Step ms | Original DES ms | Centered DES ms | Grouped ms | Arrival change ms | Residual ms |",
         "|---:|---:|---:|---:|---:|---:|"]
results = []
for step in (1000,5000,10000):
    blocks = []
    for bid in range(1,8):
        rows = groups[step,bid]
        if set(rows)!={0,1,2}:
            raise ValueError("incomplete matched seeds")
        d,c,g = [mean(r[key]["p95_us"] for r in rows.values())/1000 for key in ("des","centered","extension")]
        blocks.append(dict(block=bid,des=d,centered=c,extension=g,arrivals=c-d,residual=g-c,total=g-d))
    medians = [median(b[key] for b in blocks) for key in ("des","centered","extension","arrivals","residual")]
    lines.append(f"|{step/1000:g}|"+"|".join(f"{v:.3f}" for v in medians)+"|")
    results.append(dict(step_us=step,blocks=blocks))
publish("clock",lines,results)
