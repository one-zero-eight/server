# Monitoring rollout

The workflow at `.github/workflows/deploy.yaml` uses GitHub-hosted runners, not SSH.
Validation runs on PRs and main. Only a push to main or a manual run on main in
`one-zero-eight/server` can deploy. There are no deployment credentials in PR jobs.

| Repository variable `MONITORING_ROLLOUT` | Actions on main |
| --- | --- |
| unset (default) | Validation only |
| `staging` | Validate, then call the staging webhook |
| `all` | Validate → staging → production → authorize internal pull |

Use the `staging`, `production` and `supervisor` GitHub environments. Restrict deployments
to main and configure required reviewers as appropriate. The supervisor job **authorizes**
the timer; it does not report whether the internal server has applied the commit.
Check the timer journal and the deployed SHA separately.

## Host prerequisites

These instructions update an **existing working installation**, not an empty host.
The script assumes the initial checked-out revision was already applied. Do not remove
volumes, local tokens or `.env` files. Reconcile any tracked edits before switching over.

- `inh-staging` and `inh-production` use only the `observable` project. Set the exact
  hostname in `observable/.env` as `PROMTAIL_SERVER=inh-staging` or `PROMTAIL_SERVER=inh-production`.
- `inh-internal` uses both `supervisor` and `observable`. Its Loki data must already be on
  `supervisor_loki_data` mounted at `/tmp/loki`. Back up and migrate any legacy container
  storage before using this automation.
- Python 3.8+, Git, curl, Docker Compose v2 with JSON config and `up --wait` support.
  The service identity must own the clean `main` checkout at `/srv/innohassle/server`,
  have access to Docker and the local config files, and be able to fetch the public
  origin `https://github.com/one-zero-eight/server.git`. This is a privileged operator
  role. Don't use global Git ownership exceptions or make secrets world-readable.
- Install a **reviewed copy** of the helper outside the repository. Updating the
  checkout does not update this program or the Deployer application. Reinstall after
  reviewing changes to the helper. From the approved release tree, as administrator:

```bash
sudo install -D -o root -g root -m 0755 monitoring/sync.py /usr/local/libexec/inh-deploy-monitoring
```

As the actual execution user, check the candidate and running services:

```bash
cd /srv/innohassle/server
sha=$(git ls-remote origin refs/heads/main | cut -f1)
/usr/local/libexec/inh-deploy-monitoring --check --commit "$sha"
```

This fetches Git metadata and locks the local checkout but does not advance HEAD or
change services. It checks Compose rendering, Promtail labels, Loki volume identity on
internal, and local readiness. It is not a test of API credentials or write permissions.

## Staging first, then production

1. Update the [Deployer service](../deployer/README.md#updating) on **one host at a time**
   to a reviewed revision containing `POST /deploy-config`. Its checkout is separate
   from the monitoring checkout. Coordinate restarts with existing deploys. Ensure
   the service identity is authorized to manage the monitoring checkout: the default
   `deployer` user cannot update a checkout owned by `ozzy`. Have the administrator
   explicitly provision ownership and access on these two hosts before enabling.
2. Add the following top-level mapping to the service's **private** settings file.
   Keep existing application secrets and repositories unchanged. Use an independent
   random key per environment (e.g. 32 random bytes encoded in hex), never the global
   application key. Limit settings access to the service user (mode 0600).

```yaml
config_repositories:
  one-zero-eight/server:
    script: /usr/local/libexec/inh-deploy-monitoring
    webhook_secret: <dedicated-random-secret>
```

3. Use the existing HTTPS reverse proxy. Allow the new route only where intended;
   don't expose the raw service port. Set these **environment secrets** on the
   `server` repo: `MONITORING_DEPLOYER_URL` (HTTPS base URL including any prefix),
   `MONITORING_WEBHOOK_SECRET` (the matching key), optional `DEPLOYER_PROXY`.
   No cross-environment fallback is used. Do not put keys in variables or logs.
4. First set the repository variable to `staging` and manually run the workflow on
   main. Confirm the final success line, host readiness and ingestion in Loki. Only
   then provision production and switch to `all`. A skipped or failed staging job
   cannot promote production. A new main commit invalidates an older request.

## Internal host (outbound only)

No new listener, SSH credentials or GitHub token. The timer queries the public GitHub
Actions API over HTTPS for the current upstream SHA. It requires the latest matching
push/dispatch run and the exact `Authorize internal sync` job in that attempt to have
succeeded. Skips, PRs, unrelated/old runs and API failures never grant approval.
Polling needs access to GitHub and api.github.com. The API lookup is skipped when the
checkout and the last applied SHA already match. From the reviewed release tree:

```bash
# Run this as the monitoring user. Waiting for approval is expected before rollout.
/usr/local/libexec/inh-deploy-monitoring --poll --check
# Review User=ozzy and the paths in the unit first.
sudo install -m 0644 monitoring/inh-monitoring-sync.{service,timer} /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now inh-monitoring-sync.timer
systemctl list-timers inh-monitoring-sync.timer
journalctl -u inh-monitoring-sync.service -n 30
```

## Verification and recovery

The helper serializes deployments per checkout, validates the requested SHA before
fast-forwarding and only reconciles changed manifests. It reloads bind-mounted files
via HUP (Promtail), HTTP (Prometheus and Alertmanager) or restart (Loki). Compose
manifest changes can recreate containers. Check the positions file and Loki ingestion
when changing Promtail, and point-in-time backups before changing storage.

Check `git status -sb`, `git rev-parse HEAD` and `git rev-parse --verify origin/main`
in the monitoring checkout. The success marker `.git/monitoring-applied` must also
match; a failed reload may have moved HEAD. Fix the issue and rerun on main to retry.
A green internal authorization job alone is insufficient. Roll back via a reviewed
revert on main, not a hard reset. To pause, unset the variable and stop the timer;
stop any pending deployment and check for already authorized runs. No action removes
volumes or rolls back data automatically.

Local validation from the repo root:

```bash
(cd deployer && uv run --frozen --with pytest --with httpx python -m pytest -q . ../monitoring)
bash monitoring/validate.sh
```
