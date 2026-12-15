"""Pair one- and two-branch forecasts. Never reuse a solver or a prediction."""
import gzip
import json
import os
from pathlib import Path
import random
import shutil
from statistics import median
import time

from nine_block import REFERENCE
from nine_pair import InputCache, OUT, SEED, execute, write_json
from nine_scoring import ENGINES, KEYS, digest, reference

# Original SimPy REQUEST hashes, run 49003503118, trial-0 and trial-transfer.
HASHES = {1: "a389c215f9e4706cdbdc407e149f355b643cf0bc6e68c75027947bec51a8d21c",
          2: REFERENCE}
MODES = ("fresh", "starts", "shared", "warm")
REPEATS = 5


def batch(rep, engine, mode, order, cache):
    start = time.perf_counter()
    cpu = time.process_time()
    rows = []
    for n in order:
        folder = OUT/f"{rep}-{engine}-{mode}-{n}"
        row = execute(folder, n, engine, SEED, scoring="summary", cache=cache)
        row["folder"] = str(folder)
        rows.append(row)
    wall = time.perf_counter()-start
    return dict(repeat=rep, engine=engine, mode=mode, wall_s=wall,
                parent_cpu_s=time.process_time()-cpu, input_s=sum(r["input_s"] for r in rows),
                rows=rows)


def measure():
    records = []
    for rep in range(REPEATS):
        order = [1, 2] if rep%2==0 else [2, 1]
        jobs = [(engine, mode) for engine in ENGINES for mode in MODES[:3]]
        random.Random(SEED+rep).shuffle(jobs)
        for engine, mode in jobs:
            cache = None if mode == "fresh" else InputCache(share_service=mode == "shared")
            records.append(batch(rep, engine, mode, order, cache))
            if mode == "shared":
                records.append(batch(rep, engine, "warm", order, cache))
    return records


def verify(records):
    # Unmeasured, full-log controls. Both must match the archived SimPy output.
    expected, bins = {}, {}
    for n, sha in HASHES.items():
        folder = OUT/f"reference-{n}"
        row = execute(folder, n, "sheaft", SEED, scoring="twice")
        log = folder/"simulation.log"
        bins[n] = reference(log, sha)
        expected[n] = {k:row[k] for k in KEYS}
        write_json(folder/"seconds.json", bins[n])
        with log.open("rb") as src, gzip.open(folder/"simulation.log.gz", "wb", compresslevel=1) as dst:
            shutil.copyfileobj(src, dst)
    (OUT/"direct").mkdir()
    hashes = {}
    for key in ("starts", "service"):
        path = OUT/"reference-1"/f"{key}.bin"
        hashes[key] = digest(path)
        assert digest(OUT/"reference-2"/path.name) == hashes[key]
        shutil.copyfile(path, OUT/"direct"/path.name)

    for sample in records:
        assert sorted(r["branches"] for r in sample["rows"]) == [1, 2]
        hits = {"starts":0, "service":0}
        for row in sample["rows"]:
            n, folder = row["branches"], Path(row["folder"])
            assert row["detail"].pop("seconds") == bins[n]
            assert {k:row[k] for k in KEYS} == expected[n]
            assert json.loads((folder/"thresholds.json").read_bytes()) == expected[n]
            assert not (folder/"simulation.log").exists()
            counts = row["detail"]["counts"]
            assert counts["Started"] == 240600 and counts["Answered"] == expected[n]["requests"]
            assert counts["Pending"] == 240600-counts["Answered"]
            assert counts["OK"] == {1:126986, 2:206740}[n]
            for key in hashes:
                source = Path(row["detail"].get("sources", {}).get(key, folder/f"{key}.bin"))
                assert digest(source) == hashes[key]
                hits[key] += source.parent != folder
        sample["hits"] = hits
        assert (hits["starts"],hits["service"]) == {
            "fresh":(0,0), "starts":(1,0), "shared":(1,1), "warm":(2,2)
        }[sample["mode"]]
    return expected, hashes


def check_cache_keys():
    cache = InputCache()
    law = dict(mean_time=6, std_dev=5, dist_type="gamma")
    def prepare(i, seed, params):
        path = OUT/f"check-{i}"
        path.mkdir()
        return cache.prepare(path, seed, params)
    starts, draws = prepare(1, SEED, law)
    same, changed = prepare(2, SEED, dict(law, mean_time=7))
    assert same == starts and digest(changed) != digest(draws)
    other, new_draws = prepare(3, SEED+1, law)
    assert digest(other) != digest(starts) and digest(new_draws) != digest(draws)


def main():
    assert os.environ["NINE_TRACE"] == "0"
    cpu = min(os.sched_getaffinity(0))
    os.sched_setaffinity(0, {cpu})
    records = measure()
    expected, hashes = verify(records)
    check_cache_keys()
    lines = ["## Two forecasts per batch, one and two branches", "",
             "Five repeats per cell on one CPU. Each batch runs two fresh solver processes, "
             "including settings, file I/O, graph where applicable, scoring and output. "
             "Warm uses the preceding shared inputs. Checks occur after timing.", "",
             "| Solver | Inputs | Median ms | Min ms | Max ms | Median preparation ms |",
             "|---|---|---:|---:|---:|---:|"]
    stats = {}
    for engine in ENGINES:
        stats[engine] = {}
        for mode in MODES:
            group = [x for x in records if x["engine"]==engine and x["mode"]==mode]
            assert len(group) == REPEATS
            elapsed = [x["wall_s"]*1000 for x in group]
            values = dict(median_ms=median(elapsed), min_ms=min(elapsed), max_ms=max(elapsed),
                          input_ms=median(x["input_s"]*1000 for x in group))
            stats[engine][mode] = values
            lines.append(f"|{engine}|{mode}|"+"|".join(f"{x:.3f}" for x in values.values())+"|")
    lines += ["", f"{2*len(records)} forecasts verified against both SimPy reference series. "
              "Changing seed invalidates both inputs. Changing only service parameters reuses starts."]
    write_json(OUT/"reuse.json", dict(run=os.environ["GITHUB_RUN_ID"], sha=os.environ["GITHUB_SHA"],
               cpu=cpu, repeats=REPEATS, trace=False, reference_sha256=HASHES, inputs=hashes,
               expected=expected, results=stats, records=records))
    print("\n".join(lines))
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as summary:
        print("\n".join(lines), file=summary)


if __name__ == "__main__":
    main()
