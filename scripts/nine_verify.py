"""Re-execute with pinned inputs and compare the actual REQUEST stream, including ties."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
from statistics import median

from nine_pair import compress, execute, outcomes, write_json


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def stream(log):
    with log.open("rb") as f:
        return [row for row in f if row.startswith(b"REQUEST\t")]


def errors(events, ref):
    return sum(events.get(i)!=ref.get(i) for i in events.keys() | ref.keys())


def check(source):
    prior = json.loads((source/"comparison.json").read_bytes())
    assert prior["run"] == os.environ["STAND_ID"]
    n, seed = prior["branches"], prior["seed"]
    folder = Path(f"external/{n}-{seed}")
    folder.mkdir(parents=True,exist_ok=True)
    old = folder/"control.log"
    with gzip.open(source/"original/simulation.log.gz","rb") as src, old.open("wb") as dest:
        shutil.copyfileobj(src,dest)
    ref, starts, ids = outcomes(old)
    raw = stream(old)
    records = {}
    for key in ("sheaft","direct","fifo"):
        out = folder/key
        row = execute(out,n,key,seed)
        for tape in ("service.bin","starts.bin"):
            assert digest(source/"direct"/tape)==digest(out/tape)
        got, offered, order = outcomes(out/"simulation.log")
        assert starts==offered
        request_rows = stream(out/"simulation.log")
        diff = errors(got,ref)
        changed = sum(x!=y for x,y in zip(request_rows, raw)) + abs(len(raw)-len(request_rows))
        r = dict(metrics=row, different_clients=diff, different_request_lines=changed,
                 identical_order=ids==order, same_legacy=prior["records"]["original"]["legacy"]==row["legacy"],
                 same_grouped=prior["records"]["original"]["by_start_second"]==row["by_start_second"],
                 examples=[[i,ref.get(i),got.get(i)] for i in sorted(got.keys()|ref.keys()) if got.get(i)!=ref.get(i)][:6])
        print(n, seed, key, r, flush=True)
        records[key] = r
    compress(folder)
    return dict(n=n, seed=seed, offered=len(starts), answered=len(ref), audit=records, original=prior)


data = [check(path) for path in sorted(Path("recordings").glob("nine-pair-*/paired"))]
assert len(data)>=2 and {r["n"] for r in data}=={1,2}
summary = []
lines = ["# Verification of the archived REQUEST event stream", "",
         "Previous timings are reported only from the original matched run. A wrong order is counted separately from a wrong outcome.", "",
         "| Servers | Seed | SimPy responses | Client mismatches | Different REQUEST lines | Legacy RPS | By start RPS |",
         "|---:|---:|---:|---:|---:|---|---|"]
for r in data:
    v = r["audit"]["sheaft"]
    def levels(key):
        t = v["metrics"][key]
        return f"{t['degradation_rps']} / {t['fail_rps']}"
    lines.append(f"|{r['n']}|{r['seed']}|{r['answered']}|{v['different_clients']}|{v['different_request_lines']}|"
                 f"{levels('legacy')}|{levels('by_start_second')}|")
for n in (1,2):
    rows = [v["original"]["records"] for v in data if v["n"]==n]
    summary.append(dict(branches=n, samples=len(rows),
                        seconds={k:median(row[k]["wall_s"] for row in rows) for k in rows[0]},
                        ratios={k:median(row[k]["wall_s"]/row["sheaft"]["wall_s"] for row in rows) for k in rows[0]}))
write_json(Path("external/validation.json"),dict(data=data, timing=summary))
print(summary)
print("\n".join(lines))
with open(os.environ["GITHUB_STEP_SUMMARY"],"a") as out:
    print("\n".join(lines),file=out)
