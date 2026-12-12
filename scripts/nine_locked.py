"""Use locked one-server Optuna fits in the same Sheaft solver on both ramps."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil

from nine_pair import SEED, LIMIT, compare, compress, execute, requests, write_json

summary = {}
report = ["## Replaying one-server fits in Sheaft","","Selected parameters come from locked one-server trials. "
          "Original SimPy client outcomes are read from the source transfer for event-level comparison.","",
          "| Fit | Branches | Engine | Service law | Author RPS | Start RPS | Different outcomes |",
          "|---|---:|---|---|---|---|---:|"]


def levels(row, mode):
    values = row[mode]
    return f"{values['degradation_rps']} / {values['fail_rps']}"


for source in ("archive","fresh"):
    root = Path(f"recordings/nine-transfer-{source}")
    saved = (root/"locked.json").read_bytes()
    lock = json.loads(saved)
    assert lock["mode"]==source and lock["seed"]==SEED and str(lock["run"])==os.environ["STAND_ID"]
    law = lock["law"]
    for n in (1,2):
        folder = Path(f"external/{source}-{n}")
        ref = root/f"transfer-{n}"
        control = json.loads((ref/"summary.json").read_bytes())
        assert control["locked_sha"]==hashlib.sha256(saved).hexdigest() and control["law"]==law
        methods = {m:execute(folder/m,n,m,SEED,law) for m in ("sheaft","direct","fifo")}
        (folder/"original").mkdir(parents=True,exist_ok=True)
        with gzip.open(ref/"simulation.log.gz","rb") as src, (folder/"original/simulation.log").open("wb") as dest:
            shutil.copyfileobj(src,dest)
        methods["original"] = dict(legacy=control["thresholds"],**control["diagnostic"])
        agreement = compare(folder,methods,requests(SEED),LIMIT,"original")
        summary[f"{source}-{n}"] = dict(lock=lock,methods=methods,agreement=agreement)
        compress(folder)
        for method in ("original","sheaft","direct","fifo"):
            r = methods[method]
            report.append(f"|{source}|{n}|{method}|{law['dist_type']} {law['mean_time']}±{law['std_dev']}|"
                          f"{levels(r,'legacy')}|{levels(r,'by_start_second')}|{agreement[method]['event_diff']}|")
write_json(Path("external/validation.json"),summary)
print("\n".join(report))
with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as dest:
    print("\n".join(report),file=dest)
