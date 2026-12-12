"""Audit frozen overload scenarios. Never use these traced executions as timings."""
from collections import deque
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import numpy as np

from nine_pair import execute, LIMIT, outcomes, simpy, write_json


def first_grant(folder, n, seed):
    """Stop at the first disagreement about who got CPU, before scoring."""
    from load_testing_sim import stand
    from load_testing_sim.framework.simple import System

    class Mismatch(Exception):
        pass

    previous = deque(maxlen=5)
    grants = iter((folder/"simulation.log.grants").read_text().splitlines())
    original = System.process_
    trace = {}

    def watch(self, request):
        event = [self.shared_data.env.now, request.number]
        expected = list(map(int, next(grants, "").split()))
        if event != expected:
            trace.update(previous=list(previous), simpy=event, sheaft=expected,
                         arrival=request.start_time, cancelled=request.cancelled.triggered)
            raise Mismatch("different service grant")
        previous.append(event)
        yield from original(self, request)

    target = folder/"diagnostic"
    target.mkdir()
    for name in ("settings.json", "starts.bin", "service.bin"):
        shutil.copyfile(folder/name, target/name)
    System.process_ = watch
    try:
        simpy(target, n, seed, taped=True)
    except Mismatch:
        pass
    write_json(folder/"grant.json", trace)


def digest(log):
    result = hashlib.sha256()
    with log.open("rb") as f:
        for row in f:
            if row.startswith(b"REQUEST\t"):
                result.update(row)
    return result.hexdigest()


def check(tag, meta, source, before, tape=None, ref_hash=None):
    folder = Path("audit")/tag
    n, seed = meta["branches"], meta["seed"]
    stop = LIMIT if tape is None else int(np.fromfile(tape, dtype="<u4")[-1])+11000
    r = execute(folder, n, "sheaft", seed, meta["law"], tape, stop)
    control, log = folder/"simpy.log", folder/"simulation.log"
    with gzip.open(source, "rb") as f, control.open("wb") as out:
        shutil.copyfileobj(f, out)
    expected = digest(control)
    if ref_hash is not None:
        assert expected == ref_hash
    ref, starts, _ = outcomes(control)
    got, offered, _ = outcomes(log)
    assert offered == starts
    diff = [i for i in sorted(got.keys() | ref.keys()) if got.get(i) != ref.get(i)]
    report = dict(name=tag, law=meta["law"], starts=len(starts), answers=len(ref),
                  before=before, differences=len(diff), reference_sha=expected,
                  request_sha=digest(log), successes=sum(v[2]=="OK" for v in got.values()),
                  legacy_equal=r["legacy"]==meta["legacy"],
                  grouped_equal=r["by_start_second"]==meta["by_start_second"],
                  examples=[[i, ref.get(i), got.get(i)] for i in diff[:2]])
    if diff:
        subprocess.run([sys.executable, __file__, str(folder), str(n), str(seed)], check=True)
        report["first_grant"] = json.loads((folder/"grant.json").read_bytes())
    print(json.dumps(report), flush=True)
    return report


def audit():
    os.environ["NINE_TRACE"] = "1"
    root = Path("recordings")
    study = json.loads((root/"nine-search-summary/study/validation.json").read_bytes())
    assert str(study["run"]) == os.environ["STAND_ID"]
    forecast = root/"forecast/external"
    cost = json.loads((forecast/"cost.json").read_bytes())
    assert str(cost["run"]) == os.environ["FORECAST_ID"]
    cases = []
    for n, law in [(2, "fit"), (1, "fit"), (2, "diploma")]:
        d = forecast/str(n)/law
        saved = json.loads((d/"predictions.json").read_bytes())
        cases.append(check(f"wp-{n}-{law}", saved["records"]["simpy"], d/"simpy/simulation.log.gz",
                           saved["agreement"]["sheaft"]["event_diff"], d.parent/"starts.bin"))
    original = study["results"]["original"]
    for tag in [*map(str,range(8)), "transfer"]:
        meta = original["transfer"] if tag=="transfer" else original["locked"]["trials"][int(tag)]["result"]
        old = study["comparisons"][tag]["sheaft"]
        assert old["same_law"] and old["starts_equal"]
        cases.append(check("trial-"+tag, meta, root/"nine-search-logs/original"/tag/"simulation.log.gz",
                           old["differences"], ref_hash=old["reference_sha"]))
    dest = Path("external")
    dest.mkdir(exist_ok=True)
    write_json(dest/"validation.json", dict(search=study["run"], transfer=cost["run"],
               sha=os.environ["GITHUB_SHA"], cases=cases))
    lines = ["## Cancellation and release ordering against recorded SimPy", "",
             "All inputs and laws fixed. This diagnostic includes tracing and is excluded from timings.", "",
             "| Case | SimPy answers | Differences before | Differences now | Identical REQUEST bytes | Both thresholds equal |",
             "|---|---:|---:|---:|---|---|"]
    for r in cases:
        lines.append(f"|{r['name']}|{r['answers']}|{r['before']}|{r['differences']}|"
                     f"{r['reference_sha']==r['request_sha']}|{r['legacy_equal'] and r['grouped_equal']}|")
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        print("\n".join(lines), file=f)


if __name__=="__main__":
    if len(sys.argv)>1:
        first_grant(Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]))
    else:
        audit()
