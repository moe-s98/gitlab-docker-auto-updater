<div align="center">

# 🐳 compose-updater

**Safe, config-driven automatic upgrades for docker-compose services.**
Backup → upgrade → healthcheck → rollback-on-failure — all from a single YAML file.

[![Python](https://img.shields.io/badge/Python-3.9+-3776AB?logo=python&logoColor=white)](#)
[![Docker Compose](https://img.shields.io/badge/Docker%20Compose-v2-2496ED?logo=docker&logoColor=white)](#)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![GitLab CE Proven](https://img.shields.io/badge/Proven%20on-GitLab%20CE%2019.0-FC6D26?logo=gitlab&logoColor=white)](#)

</div>

---

## Why this exists

Long-lived stateful services on `docker-compose` (databases, GitLab, Nextcloud, monitoring stacks…) are easy to bring up and **terrifying to upgrade**:

- Pulling the new image is the easy part.
- Forgetting the backup is the part that ends careers.
- Forgetting that the service requires intermediate-version stops is the part that *corrupts* careers.
- A broken healthcheck after the upgrade means traffic continues hitting a dead container.
- Rolling back manually under pressure at 3 AM is its own special kind of fun.

`compose-updater` is the boring, opinionated, **already-debugged-by-someone-else** script that does this for you:

1. Checks disk space.
2. Queries the registry for the latest tag matching your version pattern.
3. Computes the upgrade path through any required intermediate stops.
4. Runs your pre-update hooks (backup, secrets snapshot, sidecar copies).
5. Edits the compose file, pulls the new image, brings the service up.
6. Waits for healthy (docker / HTTP / command).
7. Runs your post-update hooks (DB migrations check, smoke tests, URL probe).
8. **Rolls back automatically on any failure**, including SIGKILL / power loss.
9. Sends a tidy HTML email and/or webhook with the full report.

## Origin

This is the **generalized, BYO-image version** of a Python upgrader I originally built for our self-hosted **GitLab CE** install. The original handled hundreds of GitLab patches and the high-stakes `18.11.3 → 19.0.0` major bump — including auto-rollback when a [misleading deprecation check](https://forum.gitlab.com/) bit us, then a clean re-upgrade once the fix was in place.

Now it works for any image with a Docker Hub registry source and a healthcheck.

## Features (v0.1)

- 📦 **YAML config** — declarative, env-var-substituted (`${VAR}` and `${VAR:-default}`)
- 🛤 **Version-stop policy** — GitLab-style required intermediate stops, per-major
- 🪜 **Same-major lock** — block automatic major-version bumps if you want manual review
- 🩺 **Pluggable healthcheck** — `docker` (uses the container's healthcheck), `http`, or `command`
- 🪝 **Pre/post hooks** — `command`, `command_until` (poll until condition), or `http` probe
- ♻️ **Auto-rollback** — restores the previous compose file + restarts on any failure (incl. SIGKILL recovery via state file)
- 🚦 **Stale-lock detection** — recovers cleanly if a previous run died mid-flight
- 📧 **Email + webhook notifications** — tidy HTML email; webhook fires JSON payload
- 🗂 **Backup retention** — glob-based cleanup of old backup tars/dumps
- 👯 **Companion images** — bump a sidekick image (e.g. GitLab Runner) in lockstep
- 💀 **Disk-space guard** — aborts before doing anything if free space is low
- 📁 **Per-service logs + log rotation**

## Quick start

```bash
# 1. Install
git clone https://github.com/YOUR-USERNAME/Docker-gitlab-auto-updater.git
cd Docker-gitlab-auto-updater
pip install -r requirements.txt

# 2. Copy + tailor an example
cp examples/postgres.yaml /etc/compose-updater/myservice.yaml
$EDITOR /etc/compose-updater/myservice.yaml

# 3. Dry-run first
python3 compose_updater.py /etc/compose-updater/myservice.yaml --dry-run

# 4. Run for real
python3 compose_updater.py /etc/compose-updater/myservice.yaml

# 5. Schedule it (Friday 5 AM example)
crontab -e
# Add:
# 0 5 * * 5 /usr/bin/python3 /path/to/compose_updater.py /etc/compose-updater/myservice.yaml >> /var/log/cron.log 2>&1
```

## CLI

```
usage: compose_updater.py CONFIG [OPTIONS]

  CONFIG                 path to YAML config

  --dry-run              plan + report what would happen; don't pull/up/restart
  --force-version X.Y.Z  target a specific version instead of latest
  --skip-backup          skip pre_update hooks (useful for retries)
  --check-only           print current + latest, exit (no file logging, no lock)
```

`--check-only` is handy for monitoring / dashboards:

```bash
$ compose_updater.py myservice.yaml --check-only
service:  gitlab
current:  18.11.3
latest:   19.0.0
action:   upgrade
```

## Configuration reference

See `examples/` for full, runnable configs. Quick anatomy:

```yaml
service:                          # REQUIRED — what to upgrade
  name: myservice
  container_name: myservice
  image: vendor/image             # registry path WITHOUT the tag
  compose_file: /path/to/docker-compose.yml

upgrade_policy:
  tag_pattern: '^(\d+)\.(\d+)\.(\d+)$'  # regex; capture groups become the version tuple
  tag_template: '{0}.{1}.{2}'           # how to format a version back into a tag
  same_major_only: false
  block_majors: false             # if true, refuses ANY major bump (manual only)
  required_stops:                 # optional, per-major intermediate stops
    18: [2, 5, 8, 11]

companion_images:                 # optional, images bumped in lockstep
  - image: vendor/sidekick
    compose_service: sidekick
    tag_template: 'v{0}.{1}.{2}'
    sync_version_with: service

disk:
  min_free_gb: 10
  check_path: /                   # mountpoint to check

pre_update:                       # backups, snapshots, anything pre-mutation
  - {name: "Backup", type: command, cmd: "...", timeout: 1800}

backup_files:                     # retention + sidecar copies (e.g. secrets.json)
  - {glob: "/backups/*.tar", keep: 1}
  - {copy: {from: ..., to: "...{timestamp}.bak"}}

healthcheck:                      # how to know the new container is up
  type: docker                    # | http | command
  timeout: 900
  poll_interval: 30

post_update:                      # migrations check, smoke tests, URL probe
  - {name: "Migrations done", type: command_until, cmd: "...",
     expect_output_match: '^\s*0\s*$', timeout: 10800}
  - {name: "URL probe", type: http, url: "https://...", expected_status: 200}

notifications:                    # email and/or webhook; ${VAR} substitution applies
  - type: email
    enabled: true
    smtp_host: ...
    smtp_user: ${SMTP_USER}
    smtp_password: ${SMTP_PASSWORD}
    from: ...
    to: ...
    on_status: [success, failure, no_update]
  - type: webhook
    enabled: false
    url: ${SLACK_WEBHOOK_URL}
    on_status: [success, failure]
```

### Hook types

| Type | Description | Required fields | Optional fields |
|---|---|---|---|
| `command` | Run shell, fail if exit-code ≠ 0 | `cmd` | `timeout` |
| `command_until` | Poll a command until output matches regex | `cmd`, `expect_output_match` | `timeout`, `poll_interval` |
| `http` | GET a URL, fail if status ≠ expected | `url` | `expected_status` (default 200), `insecure`, `timeout` |

### Healthcheck types

| Type | Description | Required | Optional |
|---|---|---|---|
| `docker` | Polls `.State.Health.Status` | — (uses `service.container_name`) | `timeout`, `poll_interval` |
| `http` | GET a URL until expected status | `url` | `expected_status`, `insecure`, `timeout`, `poll_interval` |
| `command` | Run a command until exit 0 (or output regex matches) | `cmd` | `expect_output_match`, `timeout`, `poll_interval` |

### Notification types

| Type | Required fields |
|---|---|
| `email` | `smtp_host`, `smtp_user`, `smtp_password`, `from`, `to` |
| `webhook` | `url` (defaults to POST + JSON body of the run report) |

Webhook payload schema:
```json
{
  "service":      "myservice",
  "status":       "success | no_update | failed | aborted_disk",
  "from":         "18.11.3",
  "to":           "19.0.0",
  "duration_s":   1815,
  "errors":       [...],
  "started_at":   "ISO timestamp",
  "finished_at":  "ISO timestamp"
}
```

## Rollback behavior

The updater is **safe-by-default**: it keeps a timestamped backup of your `docker-compose.yml` before any change, and a state file noting what it was upgrading to. On any failure (or even SIGKILL / power loss recovered on next run), it:

1. Restores the previous `docker-compose.yml`.
2. Re-pulls + brings up the previous image tag.
3. Reports the rollback in the email/webhook.

If something interrupts the script between "wrote new compose" and "restart succeeded," the **next** run sees a stale lock + state file and triggers a rollback before doing anything else.

## What's **not** in v0.1 (yet)

- Multi-registry support (GHCR, GitLab Registry, Quay, ECR). Right now Docker Hub only.
- SQLite/file state for multi-service orchestration.
- Web UI / status dashboard.
- Slack/Discord/Telegram notification types beyond generic webhook.
- Tested SemVer-aware policy beyond capture-groups-and-compare-tuples.

PRs welcome — see `examples/` for the format any new feature should be configurable in.

## Contributing

Issues, PRs, and "I used this on `<insert weird stack>`" reports are all appreciated.

Ground rules:
- One feature per PR. Smaller is better.
- Add a runnable example under `examples/` for any new config field.
- Keep the script single-file. v0.1 is intentionally pip-installable in one `pip install`.

## License

[MIT](LICENSE) — use it, fork it, ship it.

---

<div align="center">
<sub>Built by <a href="https://github.com/YOUR-USERNAME">Mohamed Samir</a> · Originally for GitLab CE · Now generic</sub>
</div>
