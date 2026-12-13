#!/usr/bin/env bash
# Run from the repository root. No live credentials or host mounts required.
set -euo pipefail

docker compose -f supervisor/docker-compose.yaml config -q
for server in inh-staging inh-production inh-internal; do
  PROMTAIL_SERVER="$server" docker compose -f observable/docker-compose.yaml config --format json |
    jq -e --arg host "$server" '.services.promtail.environment.PROMTAIL_SERVER == $host' >/dev/null
done

# Use the same images as Compose, with no network or access to Docker's socket.
image() {
  docker compose -f "$1/docker-compose.yaml" config --format json |
    jq -er --arg service "$2" '.services[$service].image'
}
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp supervisor/prometheus/{prometheus,alert_rules}.yaml "$tmp/"
echo validation-only > "$tmp/monorepo_metrics_bearer.token"
docker run --rm --network none --user "$(id -u):$(id -g)" --entrypoint /bin/promtool \
  -v "$tmp:/etc/prometheus:ro" "$(image supervisor prometheus)" check config /etc/prometheus/prometheus.yaml
docker run --rm --network none --entrypoint /bin/amtool \
  -v "$PWD/supervisor/alertmanager:/etc/alertmanager:ro" "$(image supervisor alertmanager)" \
  check-config /etc/alertmanager/alertmanager-config.yaml
docker run --rm --network none -v "$PWD/supervisor/loki:/etc/loki:ro" \
  "$(image supervisor loki)" -config.file=/etc/loki/loki-config.yaml -verify-config=true
docker run --rm --network none -e PROMTAIL_SERVER=inh-staging \
  -v "$PWD/observable/promtail:/etc/promtail:ro" "$(image observable promtail)" \
  -config.file=/etc/promtail/promtail-config.yaml -config.expand-env=true -check-syntax
