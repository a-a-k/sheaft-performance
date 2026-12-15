"""One paired timing block with verification of the measured output, without a second simulation."""
import gzip
import hashlib
import json
import os
from pathlib import Path

from nine_pair import OUT, paired, write_json

# Run 49003503118, nine-validation.zip, case trial-transfer, original SimPy.
REFERENCE = "ce44c07e3366fdec7c02b323bf72b4afff0ca88e090ef235a499b8d598149aae"


def request_hash(method):
    digest = hashlib.sha256()
    with gzip.open(OUT/method/"simulation.log.gz", "rb") as stream:
        for line in stream:
            if line.startswith(b"REQUEST\t"):
                digest.update(line)
    return digest.hexdigest()


def main():
    assert os.getenv("NINE_TRACE") == "0"
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    paired(2, 20261211)
    run = json.loads((OUT/"comparison.json").read_bytes())
    methods = run["records"]
    ref = methods["original"]
    assert set(methods) == {"original", "simpy", "sheaft", "direct", "fifo"}
    checks = {}
    lines = ["## Same-run check against archived SimPy (49003503118)", "",
             "One CPU. Tracing disabled. All comparisons below are outside the timed calls.", "",
             "| Method | Wall s | Child CPU s | Child peak KiB | Pending | Different outcomes | Exact REQUEST and thresholds |",
             "|---|---:|---:|---:|---:|---:|---|"]
    for m, record in methods.items():
        check = run["agreement"][m]
        sha = request_hash(m)
        thresholds = all(record[key] == ref[key] for key in ("legacy", "by_start_second"))
        exact = (sha == REFERENCE and check["event_diff"] == 0 and check["order_equal"]
                 and (check["started"], check["outcomes"], check["pending"], check["ok"])
                 == (240600, 236962, 3638, 206740) and thresholds)
        checks[m] = dict(sha256=sha, thresholds=thresholds, exact=exact)
        lines.append(f"|{m}|{record['wall_s']:.4f}|{record['child_cpu_s']}|{record['peak_kib']}|"
                     f"{check['pending']}|{check['event_diff']}|{exact}|")
    measured = methods["sheaft"]["wall_s"]
    ratio = {m: r["wall_s"]/measured for m, r in methods.items()}
    lines += ["", f"Time ratios, original / Sheaft {ratio['original']:.2f}, direct / Sheaft {ratio['direct']:.3f}."]
    write_json(OUT/"block.json", dict(cpu=cpu, boot=Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
               trace=False, reference_sha256=REFERENCE, checks=checks, time_ratios=ratio, **run))
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print("\n".join(lines), file=summary)
    if not all(c["exact"] for c in checks.values()):
        raise ValueError("Measured output differs from the reference. See paired/block.json.")


if __name__ == "__main__":
    main()
