"""Summarize frozen forecasts and diagnose the information available to them."""
import gzip
import json
from pathlib import Path
import zipfile

from load_report import publish
from service_replay import METHODS, archive, digest

SHA = {
    "summary": "9d33d848af0eb39897a27a561dcaf515029a03f7e03b4ae539f30de5d48cc734",
    "forecasts": "8d40a45813d3e3e13b093230a03f18529b23f5109f6b6f5903559ecfb35d80d6",
}


def checked(name):
    path = Path("archives") / f"replay-{name}.zip"
    if digest(path.read_bytes()) != SHA[name]:
        raise ValueError("replay evidence changed")
    return zipfile.ZipFile(path)


def queue_episode(case):
    cal = case["calibration"]
    record = case["records"]["varying/sheaft"]
    rates = record["profile"]["rates"]
    lam = record["rate"]
    # This is a fluid work balance on the *input* profile only. Two periods
    # cover all phases because total capacity exceeds demand over a period.
    assert abs(sum(rates) / len(rates) - cal["C"]) < 1e-8 and lam < cal["C"]
    peak, debt, longest, below = 0., 0., 0, 0
    for capacity in rates * 2:
        debt = max(0., debt + (lam - capacity) * 5)
        peak = max(peak, debt)
        below = below + 5 if capacity < lam else 0
        longest = max(longest, below)
    prefix = f"external-0.95-{case['block']}/"
    with archive(case["run"], case["block"], "external") as src:
        observed = json.loads(src.read(prefix+"observation.json"))["data"][0]
        origin = int(src.read(prefix+"control.tsv.origin"))
        telemetry = gzip.decompress(src.read(prefix+"control-telemetry.jsonl.gz"))
    # Span between the first and last consecutive positive samples. A gap
    # longer than 3 s breaks the series. No interpolation across missing data.
    first, last, span, count, qmax = None, None, 0, 0, 0
    for line in telemetry.splitlines():
        point = json.loads(line)
        t = point["unix_ms"] - origin
        if not 15_000 <= t < 615_000:
            continue
        q = point.get("backend_queue")
        if not q:
            first = last = None
            continue
        if last is None or t - last > 3000:
            first = t
        last = t
        count += 1
        span = max(span, t - first)
        qmax = max(qmax, q)
    assert qmax == observed["max_haproxy_backend_queue"] and lam == observed["rate"]
    return dict(source=case["run"], block=case["block"], rate=lam,
                min_calibrated_rate=min(rates), below_s=longest, fluid_deficit=peak,
                max_proxy_queue=qmax, consecutive_positive_span_s=span/1000, positive_samples=count,
                p95_us=observed["p95_us"], predicted_p95_us=record["result"]["p95_us"])


def audit():
    with checked("summary") as src:
        cells = json.loads(src.read("service.json"))["cells"]
    assert len(cells) == len({(c["source"],c["block"],c["scenario"]) for c in cells}) == 28
    totals, hosts = {}, []
    with checked("forecasts") as src:
        for c in cells:
            case = json.loads(src.read(f"case-{c['source']}-{c['block']}-{c['scenario']}.json"))
            for m in METHODS:
                assert case["records"][m]["seconds"] == c["methods"][m]["seconds"]
            if c["scenario"] == "0.95":
                hosts.append(queue_episode(case))
    lines = ["# Archived WordPress comparison · 28 forecasts on 14 hosts",
        "", "Times are sums of individual calls including input preparation and the selected solver repeats. "
        "They exclude the original physical pilots and client runs. A joint hit requires numerical precision, "
        "all three external error limits and the correct SLO decision.", "",
        "| Method | Joint hits | False admits / rejects | p95 better / worse than legacy | Input ms | Total ms |",
        "|---|---:|---:|---:|---:|---:|"]
    for m in METHODS:
        rows = [c["methods"][m] for c in cells]
        old = [c["methods"]["legacy/sheaft"] for c in cells]
        deltas = [x["errors"][1] - y["errors"][1] for x,y in zip(rows, old)]
        result = dict(joint=sum(r["useful"] for r in rows), gained=sum(x["useful"] and not y["useful"] for x,y in zip(rows,old)),
            lost=sum(y["useful"] and not x["useful"] for x,y in zip(rows,old)),
            false_admit=sum(r["false_admit"] for r in rows), false_reject=sum(r["false_reject"] for r in rows),
            p95_better=sum(x < 0 for x in deltas), p95_worse=sum(x > 0 for x in deltas),
            seconds=sum(r["seconds"] for r in rows), input_seconds=sum(r["input_seconds"] for r in rows))
        totals[m] = result
        lines.append(f"| {m} | {result['joint']} | {result['false_admit']} / {result['false_reject']} | "
                     f"{result['p95_better']} / {result['p95_worse']} | "
                     f"{result['input_seconds']*1000:.2f} | {result['seconds']*1000:.2f} |")
    lines += ["", "## Pilot variability and the actual 0.95 C controls", "",
        "The first two durations refer to different records. The pilot column measures the longest "
        "continuous sub-demand interval in the normalized cyclic input. The proxy column measures the span "
        "of consecutive non-empty backend queue samples on the actual stand. "
        "The deficit is the largest unserved work under the pilot rate curve alone. "
        "It excludes processing latency and is not a simulated proxy queue.", "",
        "| Source / host | Demand RPS | Min pilot RPS | Pilot below demand s | Peak fluid deficit | "
        "Proxy span s | Max queued | Varying forecast ms | Observed p95 ms |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
    for r in hosts:
        lines.append(f"| {r['source']} / {r['block']} | {r['rate']:.3f} | {r['min_calibrated_rate']:.3f} | "
                     f"{r['below_s']} | {r['fluid_deficit']:.2f} | {r['consecutive_positive_span_s']:.1f} | "
                     f"{r['max_proxy_queue']} | {r['predicted_p95_us']/1000:.1f} | {r['p95_us']/1000:.1f} |")
    publish("audit", lines, dict(source="48964659281", totals=totals, hosts=hosts))


if __name__ == "__main__":
    audit()
