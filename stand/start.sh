#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
# Each measurement VM uses the common image digests resolved before calibration.
out=${PERFQA_RESULTS:-../results}
mkdir -p "$out"
dc=(docker compose -f compose.yml)
start_services() {
  # A registry timeout before measurement can be retried on the same VM.
  for delay in 3 10; do
    if "${dc[@]}" up -d "$@"; then return 0; fi
    sleep "$delay"
  done
  "${dc[@]}" up -d "$@"
}
start_services db wp1
for i in {1..120}; do
  if "${dc[@]}" exec -T db healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 &&
     "${dc[@]}" exec -T wp1 test -s /var/www/html/wp-config.php; then break; fi
  sleep 1
done
"${dc[@]}" exec -T wp1 php < install.php > /dev/null
start_services wp2 nginx1 nginx2 haproxy
curl -fsS --retry 25 --retry-all-errors --retry-delay 1 http://127.0.0.1:18080/ -o /tmp/perfqa-home
if ! grep -qi 'PerfQA' /tmp/perfqa-home; then echo "WordPress installation check failed"; exit 1; fi
for pair in 'wp1 WP_IMAGE' 'nginx1 NGINX_IMAGE' 'haproxy HAPROXY_IMAGE' 'db DB_IMAGE'; do
  read -r service variable <<< "$pair"
  id=$("${dc[@]}" ps -q "$service")
  img=$(docker inspect --format '{{.Image}}' "$id")
  echo "$variable=$(docker image inspect --format '{{index .RepoDigests 0}}' "$img")"
done > "$out/images.env"
lscpu > "$out/host.txt"
