#!/usr/bin/env bash
set -euo pipefail
# Exercise the client before caching Maven dependencies for offline measurement.
work=$(mktemp -d)
python3 -m http.server 18080 --bind 127.0.0.1 --directory "$work" > "$work/http.log" 2>&1 &
http_pid=$!
trap 'kill "$http_pid" 2>/dev/null || true' EXIT
export PERF_LOG="$work/smoke.tsv" PERF_SECONDS=2 PERF_GAP=0 PERF_RATES=2 CI=true
opts=(-B -C -ntp -U -s stand/gatling/settings.xml -f stand/gatling/pom.xml -Dgatling.simulationClass=perfqa.FrontPage -Dgatling.noReports=true)
for mirror in https://maven-central.storage-download.googleapis.com/maven2/ https://repo.maven.apache.org/maven2/; do
  export PERF_MAVEN_MIRROR="$mirror"
  if mvn "${opts[@]}" test-compile io.gatling:gatling-maven-plugin:4.11.0:test > "$work/maven.log" 2>&1; then
    cat "$work/maven.log"
    awk -F'\t' 'NF!=5 || $4!=1 || $5!=200 {exit 1} END {if (NR!=4) exit 1}' "$PERF_LOG"
    exit 0
  fi
  cat "$work/maven.log"
  if ! grep -Eiq 'could not transfer|could not resolve|could not be resolved|429|timed out|connection reset|bad gateway' "$work/maven.log"; then
    exit 1
  fi
done
exit 1
