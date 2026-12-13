#!/usr/bin/env bash
# Real HTTPS gateway -> Deployer -> inert script. Only Unix sockets leave the
# network-disabled Nginx container; no live settings or host TCP ports are used.
set -euo pipefail
umask 077
tmp=$(mktemp -d)
cleanup() {
  if [[ -n $NGINX_ID ]]; then docker rm -f "$NGINX_ID" >/dev/null; fi
  if [[ -n $API_PID ]]; then kill "$API_PID" 2>/dev/null || true; wait "$API_PID" || true; fi
  rm -rf "$tmp"
}
NGINX_ID='' API_PID=''
trap cleanup EXIT

export GITHUB_REPOSITORY=one-zero-eight/server GITHUB_REF=refs/heads/main
export GITHUB_SHA=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
export DEPLOYER_URL=https://hook.test/deployer/internal-v0 DEPLOYER_PROXY=''
WEBHOOK_SECRET=$(openssl rand -hex 32)
export WEBHOOK_SECRET
mkdir "$tmp/gateway"
printf '%s\n' '#!/bin/sh' 'test "$1" = --commit && test "$2" = "$GITHUB_SHA"' > "$tmp/check"
chmod 700 "$tmp/check"
printf '%s\n' "webhook_secret: $(openssl rand -hex 32)" 'repositories: {}' \
  'app_root_path: /deployer/internal-v0' 'config_repositories:' '  one-zero-eight/server:' \
  "    script: $tmp/check" "    webhook_secret: $WEBHOOK_SECRET" > "$tmp/settings.yaml"
(cd deployer && UV_PROJECT_ENVIRONMENT="$tmp/venv" uv sync --frozen)
SETTINGS_PATH="$tmp/settings.yaml" "$tmp/venv/bin/uvicorn" deploy:app --app-dir deployer \
  --uds "$tmp/gateway/api.sock" --no-access-log &
API_PID=$!

openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=hook.test \
  -addext subjectAltName=DNS:hook.test -keyout "$tmp/gateway/key" -out "$tmp/gateway/cert" 2>/dev/null
printf '%s\n' 'proxy_set_header Host $http_host;' > "$tmp/gateway/proxy_params"
cp nginx/deployer-internal.location "$tmp/gateway/"
printf '%s\n' 'pid /tmp/test.pid;
error_log stderr;
events {}
http {
  access_log off;
  client_body_temp_path /tmp/body;
  proxy_temp_path /tmp/proxy;
  fastcgi_temp_path /tmp/fastcgi;
  uwsgi_temp_path /tmp/uwsgi;
  scgi_temp_path /tmp/scgi;
  server {
    listen unix:/work/edge.sock ssl;
    ssl_certificate /work/cert;
    ssl_certificate_key /work/key;
    include /work/deployer-internal.location;
    location / { return 404; }
  }
  server {
    listen 127.0.0.1:9999;
    location / { proxy_pass http://unix:/work/api.sock; }
  }
}' > "$tmp/gateway/nginx.conf"
NGINX_ID=$(docker run -d --network none --user "$(id -u):$(id -g)" \
  --add-host inh-internal:127.0.0.1 -v "$tmp/gateway:/work" --entrypoint nginx \
  nginx:alpine -c /work/nginx.conf -g 'daemon off;')
for i in {1..50}; do
  if [[ -S $tmp/gateway/edge.sock && -S $tmp/gateway/api.sock ]]; then break; fi
  sleep 0.2
done
if [[ ! -S $tmp/gateway/edge.sock ]]; then docker logs "$NGINX_ID"; exit 1; fi

# Route the actual Actions client to the isolated TLS socket.
REAL_CURL=$(command -v curl)
export REAL_CURL TEST_GATEWAY="$tmp/gateway"
printf '%s\n' '#!/bin/sh' 'exec "$REAL_CURL" -q --noproxy "*" --unix-socket "$TEST_GATEWAY/edge.sock" --cacert "$TEST_GATEWAY/cert" "$@"' > "$tmp/curl"
chmod 700 "$tmp/curl"
export PATH="$tmp:$PATH"
url="$DEPLOYER_URL/deploy-config?repository=$GITHUB_REPOSITORY"
status() { curl -sS -o /dev/null -w '%{http_code}' "$@"; }
[[ $(status "$DEPLOYER_URL/docs") == 404 ]]
[[ $(status "$url") == 403 ]]
[[ $(status -H 'Content-Type: application/json' --data "{\"commit\":\"$GITHUB_SHA\"}" "$url") == 401 ]]
bash monitoring/request.sh
if GITHUB_SHA=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb bash monitoring/request.sh 2>"$tmp/rejected"; then
  echo 'Client accepted failed script' >&2; exit 1
fi
grep -q 'Deployer did not report final success' "$tmp/rejected"
echo 'Internal webhook integration passed'
