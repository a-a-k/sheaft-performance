"""Time actual Optuna studies with a fresh input cache per study, then audit each trial."""
import gzip
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
from statistics import median
from tempfile import TemporaryDirectory
import time
from zipfile import ZipFile

from nine_pair import SEED, execute, write_json
from nine_scoring import ENGINES, KEYS, digest, reference
from nine_search import OUT, search

REPEATS = 3
# (scoring, share inputs, run search)
MODES = {
    "original-io": ("twice", False, True),
    "memory": ("memory", False, True),
    "combined": ("memory", True, True),
    "summary": ("summary", True, True),
    "known": ("memory", False, False),
    "known-summary": ("summary", False, False),
}


def known(root, method, scoring, seconds):
    start = time.perf_counter()
    row = execute(root/"transfer", 2, method, SEED, scoring=scoring)
    seconds["transfer"] = row["detail"].pop("seconds")
    write_json(root/"transfer.json", row)
    return dict(transfer=row, total_s=time.perf_counter()-start)


def rows(study):
    return {**{str(i): t["result"] for i, t in enumerate(study.get("locked", {}).get("trials", []))},
            "transfer": study["transfer"]}


def fingerprint(bins):
    return hashlib.sha256(json.dumps(bins, sort_keys=True).encode()).hexdigest()


def audit(root, result, seconds, mode, archive, checks):
    """The search never consults the archived outcomes. Only this untimed check does."""
    scoring, reuse, fitted = MODES[mode]
    target = archive["results"]["original"]
    if fitted:
        locked = result["locked"]
        for key in ("trial", "losses", "law", "front"):
            assert locked[key] == target["locked"][key], (root, key)
        assert len(locked["trials"]) == 8
        assert [x["losses"] for x in locked["trials"]] == [x["losses"] for x in target["locked"]["trials"]]
    sources = {"starts": set(), "service": set()}
    for tag, row in rows(result).items():
        expected = rows(target)[tag]
        for key in (*KEYS, "law", "seed", "branches"):
            assert row[key] == expected[key], (root, tag, key)
        folder = root/tag
        assert json.loads((folder/"thresholds.json").read_bytes()) == {k:expected[k] for k in KEYS}
        control = checks.setdefault(tag, {})
        for key in sources:
            path = Path(row["detail"].get("sources", {}).get(key, folder/f"{key}.bin"))
            sources[key].add(path)
            value = digest(path)
            assert control.setdefault(key, value) == value
        log = folder/"simulation.log"
        if scoring == "summary":
            assert not log.exists()
        else:
            whole = digest(log)
            if "log" not in control:
                sha = archive["comparisons"][tag]["sheaft"]["reference_sha"]
                series = fingerprint(reference(log, sha))
                assert control.setdefault("seconds", series) == series
                control.update(log=whole, simpy_request=sha)
                # One representative of each identical full log is sufficient.
                dest = OUT/"verified"/tag/"simulation.log.gz"
                dest.parent.mkdir(parents=True)
                with log.open("rb") as src, gzip.open(dest, "wb", compresslevel=1) as out:
                    shutil.copyfileobj(src, out)
            assert whole == control["log"], (root, tag, "log")
        if scoring != "twice":
            series = fingerprint(seconds[tag])
            assert control.setdefault("seconds", series) == series, (root, tag, "seconds")
    counts = {key:len(files) for key, files in sources.items()}
    assert counts["starts"] == (1 if reuse else len(rows(result)))
    laws = {json.dumps(r["law"], sort_keys=True) for r in rows(result).values()}
    assert counts["service"] == (len(laws) if reuse else len(rows(result)))
    return counts


def report(records, checks, cpu):
    lines = ["## Cold Optuna search, one to two branches", "",
             "Three runs per cell, one CPU. Full log except summary modes. "
             "Known Gamma uses a fresh input and no search. Each complete study has eight trials and a transfer.",
             "All proposed laws, losses, selections, both scores and saved logs verified against SimPy.", "",
             "| Engine | Mode | Fit s | Total median s | Min s | Max s | Start arrays | Service arrays |",
             "|---|---|---:|---:|---:|---:|---:|---:|"]
    times = {}
    for engine in ENGINES:
        times[engine] = {}
        for mode in MODES:
            cell = [r for r in records if r["engine"]==engine and r["mode"]==mode]
            assert len(cell)==REPEATS
            costs = [r["total_s"] for r in cell]
            fit = median(r.get("fit_s", 0) for r in cell)
            times[engine][mode] = median(costs)
            arrays = cell[0]["arrays"]
            lines.append(f"|{engine}|{mode}|{fit:.4f}|{median(costs):.4f}|{min(costs):.4f}|{max(costs):.4f}|"
                         f"{arrays['starts']}|{arrays['service']}|")
    write_json(OUT/"verification.json", checks)
    write_json(OUT/"validation.json", dict(run=os.environ["GITHUB_RUN_ID"], sha=os.environ["GITHUB_SHA"],
               cpu=cpu, trace=False, archive=48993177671, medians_s=times, repeats=REPEATS, records=records))
    print("\n".join(lines), flush=True)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
        print("\n".join(lines), file=f)


def main():
    assert os.environ["NINE_TRACE"] == "0"
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    with ZipFile("nine-search-summary.zip") as z:
        archive = json.loads(z.read("study/validation.json"))
    assert str(archive["run"])=="48993177671"
    OUT.mkdir()
    records, checks = [], {}
    for repeat in range(REPEATS):
        order = [(m, mode) for m in ENGINES for mode in MODES]
        random.Random(SEED+repeat).shuffle(order)
        for method, mode in order:
            scoring, reuse, fitted = MODES[mode]
            name = f"{repeat}-{method}-{mode}"
            seconds = {}
            with TemporaryDirectory(dir=OUT) as tmp:
                root = Path(tmp)/name
                start_cpu = time.process_time()
                if fitted:
                    result = search(method, root=root, scoring=scoring, reuse=reuse, seconds=seconds)
                else:
                    result = known(root, method, scoring, seconds)
                parent_cpu = time.process_time()-start_cpu
                result.pop("fixed", None)
                arrays = audit(root, result, seconds, mode, archive, checks)
                (OUT/name).mkdir()
                for file in root.glob("*.json"):
                    shutil.copyfile(file, OUT/name/file.name)
                result.update(engine=method, mode=mode, repeat=repeat, arrays=arrays, parent_cpu_s=parent_cpu)
                records.append(result)
                print(name, result["total_s"], arrays, flush=True)
    assert len(checks)==9 and all("simpy_request" in c for c in checks.values())
    report(records, checks, cpu)


if __name__=="__main__":
    main()
