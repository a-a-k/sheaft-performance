"""Replay only the observed arrival counts, never targeting a remote site."""
from collections import Counter
import csv
import gzip
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
import urllib.request

from stand import COMPOSE, counters, monitor, percentile, runner_boot, write_json


def schedule(n):
    name = "1_server" if n == 1 else "2_servers"
    source = Path("diploma/exps/predict_ability") / name
    report = (source / "index.html").read_text()
    records = json.loads(re.search(r"var container_requests = unpack\((.+?)\);", report)[1])
    t0 = records[0][0]
    rates = [0] * (records[-1][0] - t0 + 1)
    for stamp, (total, ko, ok) in records:
        assert ko+ok == total
        rates[stamp - t0] = total
    while rates and not rates[-1]:
        rates.pop()
    counts = json.loads((source/"js/global_stats.json").read_bytes())["numberOfRequests"]
    for i, label in enumerate(("total","ko","ok")):
        assert sum(values[i] for _,values in records)==int(counts[label]), label
    assert sum(rates) == int(counts["total"]) == 120300 and min(rates) >= 0
    return rates


def configure(n, out):
    cfg = Path("stand/haproxy.cfg")
    # Keep the second backend registered for monitoring, disabled during the pilot.
    base = subprocess.check_output(["git", "show", "HEAD:stand/haproxy.cfg"], text=True)
    cfg_text = base.replace("maxconn 32 maxqueue 992", "maxconn 1024 maxqueue 1024")
    if n == 1:
        cfg_text = re.sub(r"(?m)^(  server b .+)$", r"\1 disabled", cfg_text)
    cfg.write_text(cfg_text)
    (out/"haproxy.cfg").write_text(cfg_text)
    subprocess.run([*COMPOSE, "up", "-d", "--no-deps", "--force-recreate", "haproxy"], check=True)
    for _ in range(4*n):
        subprocess.run(["curl", "-fsS", "--retry", "15", "--retry-all-errors", "--retry-delay", "1",
                        "--max-time","6","http://127.0.0.1:18080/", "-o", "/dev/null"], check=True)
    with urllib.request.urlopen("http://127.0.0.1:18404/stats;csv", timeout=4) as response:
        (out / "before.csv").write_bytes(response.read())
    stats = backend_stats(out/"before.csv")
    for key in ("a","b")[:n]:
        assert int(stats[key]["hrsp_2xx"])>=4, (key, stats[key])
        assert int(stats[key]["scur"])==0 and int(stats[key]["qcur"])==0
    if n==1:
        assert stats["b"]["status"]=="MAINT" and int(stats["b"]["stot"])==0


def backend_stats(path):
    return {r["svname"]:r for r in csv.DictReader(path.read_text().lstrip("# ").splitlines())
            if r["pxname"]=="web"}


def measure(n):
    rates = schedule(n)
    out = Path("site") / str(n)
    out.mkdir(parents=True, exist_ok=True)
    configure(n, out)
    log = out/"clients.tsv"
    env = dict(os.environ, PERF_LOG=str(log.resolve()), PERF_SECONDS="1", NINE_RAMP="true",
               PERF_MAVEN_MIRROR="https://maven-central.storage-download.googleapis.com/maven2/",
               PERF_GAP="0", PERF_RATES=",".join(map(str, rates)), CI="true")
    write_json(out/"schedule.json", rates)
    stop = threading.Event()
    thread = threading.Thread(target=monitor, args=(stop, out/"monitor.jsonl.gz", counters()))
    thread.start()
    start = time.perf_counter()
    try:
        subprocess.run(["mvn", "-B", "-o", "-q", "-s", "stand/gatling/settings.xml", "-f", "stand/gatling/pom.xml",
                        "-Dgatling.simulationClass=perfqa.FrontPage", "-Dgatling.noReports=true",
                        "io.gatling:gatling-maven-plugin:4.11.0:test"], env=env, check=True, timeout=950)
    finally:
        stop.set()
        thread.join()
    wall = time.perf_counter() - start
    with urllib.request.urlopen("http://127.0.0.1:18404/stats;csv", timeout=4) as response:
        (out / "after.csv").write_bytes(response.read())
    before,after=backend_stats(out/"before.csv"),backend_stats(out/"after.csv")
    successes={k:int(after[k]["hrsp_2xx"])-int(before[k]["hrsp_2xx"]) for k in ("a","b")}
    print("Backend 2xx increments", successes, flush=True)
    with gzip.open(out/"clients.tsv.gz", "wb") as gz:
        gz.write(log.read_bytes())
    rows = [tuple(map(int, line.split())) for line in log.read_text().splitlines()]
    assert len(rows) == sum(rates) and all(x[2] >= 0 for x in rows)
    good = [x[2] for x in rows if x[3]]
    result = dict(replicas=n, starts=len(rows), ok=len(good), p95_us=percentile(good, .95),
                  backend_successes=successes, project=os.environ.get("COMPOSE_PROJECT_NAME"),
                  status=dict(Counter(x[4] for x in rows)), last_start_us=max(x[1] for x in rows),
                  boot=runner_boot(), seconds=wall, sha=os.environ["GITHUB_SHA"], run=os.environ["GITHUB_RUN_ID"])
    write_json(out/"site.json", result)
    print(result)
    assert successes["a"]>0 and (successes["b"]>0)==(n==2)


if __name__ == "__main__":
    if sys.argv[1] == "check":
        for n in [1, 2]:
            rates = schedule(n)
            print(n, len(rates), sum(rates), max(rates), flush=True)
    else:
        measure(int(sys.argv[1]))
