# Monitoring rollout

The workflow at `.github/workflows/deploy.yaml` uses GitHub-hosted runners, not SSH.
Validation runs on PRs and main. Only a push to main or a manual run on main in
`one-zero-eight/server` can deploy. There are no deployment credentials in PR jobs.

| Repository variable `MONITORING_ROLLOUT` | Actions on main |
| --- | --- |
| unset (default) | Validation only |
| `staging` | Validate, then call the staging webhook |
| `all` | Validate → staging → production → internal webhook |

Use the `staging`, `production` and `supervisor` GitHub environments. Restrict deployments
to main and configure required reviewers before adding credentials. Each deployment
job waits for the final success line from its own Deployer instance. The internal job
uses the existing `supervisor` environment and checks both Compose projects.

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

## Webhook configuration

Use one Deployer instance and one independent configuration key per host. The
following base URLs match the production gateway layout; the internal location
must be provisioned separately as described below. Do not append the endpoint
or query string to the secret: `request.sh` does that.

| GitHub environment | Host | `MONITORING_DEPLOYER_URL` |
| --- | --- | --- |
| staging | inh-staging | `https://api.innohassle.ru/deployer/staging-v0` |
| production | inh-production | `https://api.innohassle.ru/deployer/v0` |
| supervisor | inh-internal | `https://api.innohassle.ru/deployer/internal-v0` |

1. On staging and production, update the [existing Deployer](../deployer/README.md#updating)
   to a reviewed revision containing `POST /deploy-config`. Its checkout is separate
   from the monitoring checkout. Coordinate restarts with existing deploys. The
   default user `deployer` cannot manage a checkout owned by `ozzy`. Have the host
   administrator arrange checkout ownership, access to the Docker socket and
   required local settings first. Run the preflight above as that user.
2. Add this top-level mapping to each service's **private** settings file. Keep
   existing application keys and repositories unchanged. Generate a different
   random key per environment (e.g. 32 random bytes encoded in hex). Do not use
   the application key. Limit settings access to the service identity (0600).

```yaml
config_repositories:
  one-zero-eight/server:
    script: /usr/local/libexec/inh-deploy-monitoring
    webhook_secret: <dedicated-random-secret>
```

3. Configure the matching **environment secrets** on the `server` repository:
   `MONITORING_DEPLOYER_URL`, `MONITORING_WEBHOOK_SECRET` and, if needed,
   `DEPLOYER_PROXY`. Don't put credentials in the repository or Actions variables.
   Don't define shared fallback secrets at repository/organization scope.
4. First set the repository variable `MONITORING_ROLLOUT` to `staging` and dispatch
   the workflow on main. Confirm readiness and ingestion in Loki. Set it to `all`
   only after provisioning both other hosts. A failure prevents subsequent jobs;
   a newer main commit invalidates an older request.

## Internal Deployer and gateway

No timer or GitHub API token is needed on internal. Use a separate Deployer
checkout and service identity as on the other hosts. Follow the [service setup](../deployer/README.md#server-setup)
for prerequisites and the service account. If the application directory is empty,
clone the reviewed main branch into `/srv/innohassle/deployer` as that user first.
Initialize its private `deployer/settings.yaml` with the mapping above and these
additional top-level fields. The global key is required by the application, but
no image or static repositories are enabled. Generate it independently and keep
it off GitHub.

```yaml
webhook_secret: <separate-random-global-secret>
app_root_path: /deployer/internal-v0
repositories: {}
```

Use [the internal systemd unit](deployer-internal.service) **instead of** the generic
example. Verify the private addresses for vm23 and vm21, restrict TCP/9999 to the
production gateway at the host/network firewall, and allow only the trusted private
link between them. The forwarded-IP option is not a firewall. Do not expose port
9999 to the Internet. On internal, from the approved release tree:

```bash
sudo -u deployer -H sh -c 'cd /srv/innohassle/deployer/deployer && /usr/local/bin/uv sync --frozen'
sudo install -m 0644 monitoring/deployer-internal.service /etc/systemd/system/deployer.service
sudo systemctl daemon-reload
sudo systemctl enable --now deployer.service
sudo systemctl is-active deployer.service
```

On **production**, install [the location snippet](../nginx/deployer-internal.location)
in the live Nginx configuration directory mounted at `/etc/nginx/conf.d`, and add
`include /etc/nginx/conf.d/deployer-internal.location;` once inside the existing
`api.innohassle.ru` server block next to the staging route. Keep the .location
extension so it isn't included at HTTP scope. Back up the live config outside the
include path; **do not replace** the live API virtual host with the repository example.
Validate with `docker exec nginx nginx -t` before `docker exec nginx nginx -s reload`.
The existing HTTPS edge must forward this path without buffering. Only the exact
configuration POST is proxied, not image/static deployments or API docs.

Without credentials, the following must return 401 without triggering a deploy:

```bash
curl -sS -o /dev/null -w '%{http_code}\n' -H 'Content-Type: application/json' \
  --data '{"commit":"0000000000000000000000000000000000000000"}' \
  'https://api.innohassle.ru/deployer/internal-v0/deploy-config?repository=one-zero-eight/server'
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
Check the job result, service journal and ingestion for each host. Roll back via a
reviewed revert on main, not a hard reset. To pause, unset the rollout variable and
check in-flight runs. No action removes volumes or rolls back data automatically.

Local validation from the repo root:

```bash
(cd deployer && uv run --frozen --with pytest --with httpx python -m pytest -q . ../monitoring)
bash monitoring/validate.sh
bash monitoring/test-internal.sh  # isolated Nginx + Deployer; no deployment
```
