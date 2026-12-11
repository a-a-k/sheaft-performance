"""Calibrate and exercise an isolated Actions runner using client-side Gatling records."""
import argparse
import collections
import csv
import gzip
import io
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import threading
import time
import urllib.request

OUT = Path(os.environ.get("PERFQA_RESULTS", "results"))
COMPOSE = ["docker", "compose", "-f", "stand/compose.yml"]
PILOT_RATES = [5, 15, 30, 60, 120, 240]
FACTORS = [0.50, 0.95, 1.10]


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2) + "\n")


def runner_boot():
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def capacity_reference(cal):
    pilot = cal.get("runner_boot_id")
    current = runner_boot()
    return dict(pilot_capacity_rps=cal["C"], pilot_boot_id=pilot, target_boot_id=current,
                same_runner=(pilot == current if pilot else None))


def percentile(values, q):
    return sorted(values)[math.ceil(q * len(values)) - 1] if values else None


def counters():
    paths = {}
    for service in ["wp1", "wp2", "nginx1", "nginx2", "db", "haproxy"]:
        cid = subprocess.check_output([*COMPOSE, "ps", "-q", service], text=True).strip()
        pid = subprocess.check_output(["docker", "inspect", "-f", "{{.State.Pid}}", cid], text=True).strip()
        group = next(line.split("::", 1)[1] for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                     if line.startswith("0::"))
        paths[service] = Path("/sys/fs/cgroup") / group.lstrip("/") / "cpu.stat"
    return paths


def monitor(stop, path, cpu_paths):
    with gzip.open(path, "wt") as stream:
        while not stop.is_set():
            point = {"unix_ms": time.time_ns() // 1_000_000}
            try:
                point["cpu_us"] = {name: int(dict(line.split() for line in f.read_text().splitlines())["usage_usec"])
                                   for name, f in cpu_paths.items()}
                with urllib.request.urlopen("http://127.0.0.1:18404/stats;csv", timeout=2) as body:
                    csv_text = body.read().decode().lstrip("# ")
                web = {row["svname"]: row for row in csv.DictReader(io.StringIO(csv_text)) if row["pxname"] == "web"}
                point["servers"] = {s: [int(web[s]["qcur"]), int(web[s]["scur"])] for s in ("a", "b")}
                point["backend_queue"] = int(web["BACKEND"]["qcur"])
            except (OSError, ValueError, KeyError) as exc:
                point["monitor_error"] = str(exc)
            stream.write(json.dumps(point) + "\n")
            stop.wait(2)


def load(rates, seconds, warm, gap, name):
    log = OUT / (name + ".tsv")
    env = dict(os.environ, PERF_LOG=str(log.resolve()), PERF_SECONDS=str(seconds),
               PERF_MAVEN_MIRROR="https://maven-central.storage-download.googleapis.com/maven2/",
               PERF_GAP=str(gap), PERF_RATES=",".join(str(r) for r in rates), CI="true")
    stop = threading.Event()
    thread = threading.Thread(target=monitor, args=(stop, OUT / (name + "-telemetry.jsonl.gz"), counters()))
    thread.start()
    try:
        subprocess.run(["mvn", "-B", "-o", "-q", "-s", "stand/gatling/settings.xml", "-f", "stand/gatling/pom.xml",
                        "-Dgatling.simulationClass=perfqa.FrontPage", "-Dgatling.noReports=true",
                        "io.gatling:gatling-maven-plugin:4.11.0:test"],
                       env=env, check=True, timeout=(seconds+gap)*len(rates)+360)
    finally:
        stop.set()
        thread.join()
    records = collections.defaultdict(list)
    with log.open() as stream, gzip.open(log.with_suffix(".tsv.gz"), "wt") as archive:
        for line in stream:
            archive.write(line)
            phase, start, latency, ok, status = map(int, line.split())
            records[phase].append((start, latency, ok, status))
    log.unlink()
    origin_ms = int(Path(str(log) + ".origin").read_text())
    with gzip.open(OUT / (name + "-telemetry.jsonl.gz"), "rt") as stream:
        telemetry = [json.loads(row) for row in stream]
    metrics = []
    for phase, rate in enumerate(rates):
        begin = phase * (seconds+gap)*1_000_000
        lo, hi = begin+warm*1_000_000, begin+seconds*1_000_000
        rows = records[phase]
        measured = [r for r in rows if lo <= r[0] < hi]
        valid = [r[1] for r in measured if r[2]]
        window = sum(1 for s, d, ok, _ in rows if ok and lo < s+d <= hi)
        ordered = sorted(r[0] for r in rows)
        if not measured:
            raise ValueError(f"no observed arrivals for {name} phase {phase}")
        times = [p for p in telemetry if "servers" in p and len(p["servers"]) == 2 and
                 lo <= (p["unix_ms"]-origin_ms)*1000 < hi]
        util = {}
        if len(times) > 1:
            span = (times[-1]["unix_ms"]-times[0]["unix_ms"])*1000
            util = {s: (times[-1]["cpu_us"][s]-times[0]["cpu_us"][s])/span
                    for s in times[0]["cpu_us"]}
        qmax = max((sum(v[0] for v in p["servers"].values()) for p in times), default=None)
        backend_max = max((p["backend_queue"] for p in times if "backend_queue" in p), default=None)
        before = [p for p in telemetry if "servers" in p and 0 <= begin-(p["unix_ms"]-origin_ms)*1000 <= 3_000_000]
        clean = bool(before and before[-1].get("backend_queue") == 0 and before[-1]["servers"]
                     and all(v == [0, 0] for v in before[-1]["servers"].values()))
        metrics.append(dict(rate=rate, offered=len(measured), ok=len(valid), success=len(valid)/len(measured),
            p95_us=percentile(valid, .95), goodput=window/(seconds-warm), completions=window,
            status_counts=dict(collections.Counter(r[3] for r in measured)), warm_s=warm,
            duration_s=seconds-warm, cpu_cores=util, max_haproxy_queue=qmax,
            max_haproxy_backend_queue=backend_max, idle_before=clean,
            starts_logged=len(rows), nominal_starts=round(rate*seconds),
            schedule_abs_p95_us=percentile([abs(t-(begin+i*1e6/rate)) for i,t in enumerate(ordered)], .95)))
    write_json(OUT / (name + ".json"), metrics)
    return metrics


def sla(row):
    return row["p95_us"] is not None and row["p95_us"] <= 1e6 and row["success"] >= .99


def grid(levels):
    passes = [all(sla(x) for x in pair) for pair in zip(*levels)]
    first = next((i for i, val in enumerate(passes) if not val), len(passes))
    if first == 0:
        low, high = PILOT_RATES[0]/2, PILOT_RATES[0]
    elif first == len(passes):
        low, high = PILOT_RATES[-1], PILOT_RATES[-1]*1.25
    else:
        low, high = PILOT_RATES[first-1], PILOT_RATES[first]
    n = math.ceil(math.log(high/low)/math.log(1.049))
    return [round(low*(high/low)**(i/n), 6) for i in range(n+1)]


def calibrate():
    for service in ("wp1","wp2"):
        subprocess.run([*COMPOSE,"exec","-T",service,"touch","/tmp/profile-on"], check=True)
    load([2], 45, 5, 0, "low")
    samples = []
    for service in ("wp1","wp2"):
        raw = subprocess.check_output([*COMPOSE,"exec","-T",service,"cat","/tmp/service.tsv"], text=True)
        (OUT / (service+"-service.tsv")).write_text(raw)
        samples.extend([tuple(map(float, row.split())) for row in raw.splitlines()[5:]])
        subprocess.run([*COMPOSE,"exec","-T",service,"rm","-f","/tmp/profile-on"], check=True)
    if len(samples) < 30:
        raise ValueError("missing low-load PHP/SQL observations")
    def law(data):
        return dict(kind="gamma", mean_us=statistics.mean(data), sd_us=max(1, statistics.stdev(data)),
                    resolution_us=100)
    app = law([max(1, total-db) for total, db, _ in samples])
    db = law([max(1, db) for _, db, _ in samples])
    stairs = [load(PILOT_RATES, 30, 5, 40, "stair-"+str(i)) for i in (1, 2)]
    paired = list(zip(*stairs))
    c = max(statistics.median(x["goodput"] for x in pair) for pair in paired)
    busy = [any((x["max_haproxy_queue"] or 0) > 0 or (x["max_haproxy_backend_queue"] or 0) > 0 or
            max((x["cpu_cores"].get(s, 0) for s in ("wp1", "wp2", "db")), default=0) >= .675
            for x in stair if x["rate"] >= c) for stair in stairs]
    saturated = all(busy) and all(s[-1]["goodput"] < .95*s[-1]["rate"] for s in stairs)
    write_json(OUT/"calibration.json", dict(C=c, saturated=saturated, runner_boot_id=runner_boot(),
        operation="HTTP GET /", profile_samples=len(samples), app=app, db=db,
        db_visits_per_operation=statistics.mean(r[2] for r in samples),
        grid=grid(stairs), factors=FACTORS, pilot_rates=PILOT_RATES, commit=os.getenv("GITHUB_SHA"),
        run=os.getenv("GITHUB_RUN_ID")))
    if not saturated:
        raise ValueError("pilot did not demonstrate saturation in both stairs; C cannot be frozen")


def schedule(cal, scenario):
    if scenario == "boundary":
        return [(r, 35, 5) for r in cal["grid"]]
    return [(cal["C"] * float(scenario), 615, 15)]


def predict(cal, scenario, bid):
    from series import block, setup, synthetic
    dest = OUT/"predictions"
    setup(dest)
    levels = schedule(cal, scenario)
    write_json(dest/"schedule.json", dict(levels=levels, phase=0, scenario=scenario, capacity_reference=capacity_reference(cal),
        offset_unit="s", spacing="periodic 1/r seconds", block=bid, pilot=cal["run"]))
    for rate, seconds, warm in levels:
        params = dict(synthetic(1, .95), phase=0, rate=rate, app=cal["app"], db=cal["db"],
                      warm_us=warm*1_000_000, duration_us=(seconds-warm)*1_000_000)
        # The curve uses the primary solvers and grid; three long loads also run the sensitivity matrix.
        block("./flow", dest, params, rate/cal["C"], bid, 1, scenario != "boundary", "external")
    (dest/"resources.tmp").unlink(missing_ok=True)


def observe(cal, scenario, bid):
    levels = schedule(cal, scenario)
    rates = [item[0] for item in levels]
    _, seconds, warm = levels[0]
    data = load(rates, seconds, warm, 40, "control")
    write_json(OUT/"observation.json", dict(scenario=scenario, block=bid, data=data, capacity_reference=capacity_reference(cal),
        pilot=cal["run"], run=os.getenv("GITHUB_RUN_ID"), commit=os.getenv("GITHUB_SHA")))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("stage", choices=["pilot","predict","observe"])
    p.add_argument("--scenario", choices=["0.50", "0.95", "1.10", "boundary"])
    p.add_argument("--block", type=int)
    p.add_argument("--same-runner", action="store_true", help="Require the pilot and this stage to share a VM boot ID")
    args = p.parse_args()
    OUT.mkdir(exist_ok=True)
    if args.stage == "pilot":
        calibrate()
    else:
        calibration = json.loads(Path("pilot/calibration.json").read_text())
        if args.same_runner and capacity_reference(calibration)["same_runner"] is not True:
            raise ValueError("the pilot was not recorded on this target VM")
        (predict if args.stage == "predict" else observe)(calibration, args.scenario, args.block)
