#!/usr/bin/env bash
set -euo pipefail

[[ $GITHUB_REPOSITORY == one-zero-eight/server && $GITHUB_REF == refs/heads/main ]]
[[ $GITHUB_SHA =~ ^[0-9a-f]{40}$ ]]
[[ ${DEPLOYER_URL:-} == https://* && ${#WEBHOOK_SECRET} -ge 32 ]] || {
  echo 'Missing HTTPS endpoint or dedicated configuration webhook secret' >&2
  exit 1
}

args=(-q --proto '=https' --fail --no-buffer --silent --show-error
      --connect-timeout 10 --max-time 2100 --header 'Content-Type: application/json')
if [[ -n ${DEPLOYER_PROXY:-} ]]; then
  args+=(--proxy "$DEPLOYER_PROXY")
fi
# Never forward raw deploy-script output as Actions workflow commands.
last=$(curl "${args[@]}" --header "Authorization: Bearer $WEBHOOK_SECRET" \
  --data "$(jq -cn --arg commit "$GITHUB_SHA" '{commit: $commit}')" \
  "${DEPLOYER_URL%/}/deploy-config?repository=$GITHUB_REPOSITORY" | tail -n 1)
if [[ $last != 'Deployment completed successfully' ]]; then
  echo 'Deployer did not report final success; inspect the host journal.' >&2
  exit 1
fi
echo "Deployment verified for $GITHUB_SHA"
