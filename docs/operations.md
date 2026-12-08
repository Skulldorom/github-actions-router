# Operations guide

## Runtime contract

- One process for one service instance.
- One local SQLite database and an exclusive process lock beside it.
- No inbound port, domain, Redis, or PostgreSQL.
- Immediate first poll, then `ROUTER_INTERVAL` (default 300s, minimum 10s).
- SIGTERM/SIGINT stops the loop; in-flight HTTP waits are bounded by an 8s socket timeout.
- A poll that raises unexpectedly is logged and the service continues; health goes stale if failures repeat.
- Exit codes for `once`: `0` healthy, `1` publication/configuration/API failure, `2` no eligible runner.

The container command must be `serve`. Do not use `once` with `restart: unless-stopped`: a degraded cycle exits 2 and would restart-loop.

## Environment

| Variable | Default | Required | Purpose |
| --- | --- | --- | --- |
| `ROUTER_CONFIG` | `/etc/router/config.json` in the image (`config.json` locally) | yes | Config path. |
| `ROUTER_DB` | `/data/router.sqlite3` in the image | yes | SQLite path; its directory must be writable by UID 10001. |
| `ROUTER_INTERVAL` | `300` | no | Seconds between polls. |
| `ROUTER_APPLY` | `0` | no | `1` enables publishing. `--apply` also enables it for a CLI run. |
| `ROUTER_READ_TOKEN` | empty | for persistent runners and shadow checks | Organization runner/group/repo read token. |
| `ROUTER_BILLING_TOKEN` | empty | for GitHub accounts | Classic PAT for billing usage and job reads, unless the account sets `token_env`. |
| `ROUTER_WRITE_TOKEN` | empty | in apply mode | Organization variables write token; must differ from readers. |
| `<account token_env>` | empty | per account | Any per-account credential named in `token_env` (for example `ROUTER_BILLING_TOKEN_ACME`). |
| `BLACKSMITH_TOKEN` | empty | for Blacksmith CLI | Organization API token, passed on stdin. Name is configurable via `token_env`. |
| `BLACKSMITH_HOME` | `/data/blacksmith` | no | Root for per-account private CLI homes; each account identity gets a separate `0700` directory. |
| `INSTALL_BLACKSMITH` | `0` | no | Build arg; `1` installs the CLI into the image. Requires both installer args below. |
| `BLACKSMITH_INSTALLER` | empty | with install | Pinned installer URL. |
| `BLACKSMITH_INSTALLER_SHA256` | empty | with install | SHA-256 of the installer; verified during the build. |
| `ROUTER_DISCORD_WEBHOOK` | empty | no | Discord webhook URL. Used in dry-run and apply; validated at startup. |
| `ROUTER_METRICS` | empty | no | Trusted metrics JSON path. |

Secrets belong in Coolify's secret store, Docker secrets, or the host environment. Never commit `.env`. Compose passes `.env` through `env_file` so any credential referenced by `token_env` works without editing the Compose file. This uses the `env_file.required: false` syntax, which needs Docker Compose v2.24 or newer.

## Docker Compose

```sh
cp .env.example .env
mkdir -p config
cp examples/service.json config/config.json
# create any snapshot/fallback files referenced by config.json
$EDITOR config/config.json
docker compose config
docker compose up -d --build
docker compose ps
docker compose logs --no-color --tail=100
```

The Compose file uses:

- `read_only: true`, `cap_drop: [ALL]`, `no-new-privileges`;
- a named volume at `/data`;
- a read-only config directory at `/etc/router` that UID 10001 can traverse and read (including each parent directory inside the mount); mounting a host directory with mode `0700` owned by a different UID will prevent startup;
- `env_file: .env` (optional) for arbitrary per-account credentials, plus explicit known variables;
- `restart: unless-stopped`, `init: true`, `stop_grace_period: 30s`;
- `HEALTHCHECK` from the image;
- bounded json-file logs (5 MB × 2).

The build needs no network at runtime and no package manager inside the image. There is no published port. `INSTALL_BLACKSMITH=1` is an optional build arg and requires a pinned installer URL plus SHA-256; leave it `0` if you use snapshots only.

### Fresh-volume smoke test

Before trusting a deployment:

```sh
docker compose down -v
docker compose up -d --build
# wait for the first poll, then:
docker compose ps
docker compose logs --no-color --tail=100
docker inspect --format '{{json .State.Health}}' "$(docker compose ps -q router)"
docker compose stop router
docker compose start router
docker inspect --format '{{json .State.Health}}' "$(docker compose ps -q router)"
```

Confirm the database is created under ownership `10001`, the health check goes healthy, SIGTERM stops cleanly, and the restarted process recovers active selectors. Never enable apply against a real organization during this test.

### Multi-architecture

The Dockerfile uses a multi-arch Python slim base and contains no architecture-specific binaries. Build/publish:

```sh
docker buildx build --platform linux/amd64 -t registry.example/router:amd64 --load .
docker buildx build --platform linux/arm64 -t registry.example/router:arm64 --load .
docker buildx build --platform linux/amd64,linux/arm64 -t registry.example/router:latest --push .
```

ARM builds need an ARM builder or QEMU binfmt. On an x86 host without binfmt, an ARM `docker run` fails with `exec format error`; the build itself can still be validated by a buildx builder with QEMU. Do not claim ARM runtime validation unless it actually ran.

### Coolify

1. New resource → Docker Compose → repository/branch.
2. Compose path `compose.yaml`; no exposed ports.
3. Persistent storage: `/data`.
4. File mount: `/etc/router` read-only, containing `config.json` and snapshot files.
5. Environment: set secrets as described above. Keep `ROUTER_APPLY=0` initially.
6. Deploy and watch the first cycle. Health should become healthy after the first poll; the Dockerfile allows 60s start period.
7. After dry-run review, set `ROUTER_APPLY=1` and redeploy.
8. Use Coolify's logs view or `docker exec <container> python -m router.service health` for diagnostics.

Coolify may recreate containers on deploy. SQLite recovery and publication intent make this safe: the next process acquires the lock and reconciles the last verified selector before writing.

## Startup and health

Startup performs, in order:

1. environment/config size and schema validation;
2. interval validation;
3. secret presence checks (billing for GitHub accounts, read token for persistent runners, distinct writer in apply mode);
4. Discord webhook URL validation;
5. SQLite migration and process lock acquisition;
6. immediate first poll.

Health is based on the last completed poll and status:

- healthy (exit 0): `ok` or `degraded`, last completion within `max(180, 3 × interval)` seconds;
- unhealthy (exit 1): missing/stale completion, `poll-failed`, `publish-failed`, or unreadable DB.

`degraded` means no eligible provider on at least one route, but the publish path itself is working. It is healthy by design: a fail-closed route is an expected outcome. `publish-failed` means a write or preflight failed; keep it unhealthy so orchestration can react. Alert on `degraded` if you want notification, but do not restart-loop the container for it. Incomplete job/billing coverage produces a `coverage/<account>` notification. With the default `coverage_policy: "fail"` (or legacy `require_job_coverage`) the account becomes ineligible and the route is degraded; with `"reserve"` the account stays eligible and `coverage_reserve_usd` is added to payable exposure. Check that the billing token can read Actions runs/jobs before using `fail`.

## First-run dry-run checklist

- Validate config locally.
- Confirm every route's variable exists with `selected` visibility and exact repository scope.
- Confirm no repository variable shadows it.
- Confirm `initial_value` equals the current value (apply mode requires it).
- Confirm consumer guard (or accepted queueing) is deployed.
- Run at least one cycle in dry-run and inspect `decision` events: provider, rejected reasons, estimated cost, mode.
- Confirm account observations are fresh and the intended source class (`measured`/`estimated`/`manual`).
- Confirm billing SKU classifications cover every Actions minute SKU you use.
- Keep release/deploy workflows on trusted static labels.

Enable apply only after that review.

## Publishing recovery runbook

Normal apply cycle:

1. Preflight every route: repo-variable shadow checks, variable read, scope read, structural selector parsing.
2. Reserve the currently live selector's forecast against its account.
3. Decide; add cooldown/hysteresis.
4. If changing, verify the live value is still the one seen in preflight, commit intent, PATCH, verify value and scope.
5. Record active selector and switch event.

If preflight fails for a route (API error, scope mismatch, unknown value, shadow), that route is **not** published and its accounts are marked uncertain for the cycle. Do not manually "fix" it by rewriting a variable without checking the current value.

If the process dies after PATCH but before recording active:

- `intent.before`/`intent.after` remains;
- next preflight accepts the current value only if it is the known pending `after` (or the last verified active value);
- anything else is treated as a conflicting writer and requires operator reconciliation.

If a conflicting writer is suspected:

1. Set `ROUTER_APPLY=0` (or stop the container).
2. Read the organization variable and its selected repositories.
3. Decide the desired value.
4. Update `initial_value`/active expectations only after confirming no other automation owns the variable.
5. Restart in dry-run, then apply.

## Backup and restore

Online backup (SQLite backup API):

```sh
docker compose exec router python - <<'PY'
import sqlite3
src = sqlite3.connect('/data/router.sqlite3')
dst = sqlite3.connect('/data/backup.sqlite3')
src.backup(dst)
dst.close()
PY
docker compose cp router:/data/backup.sqlite3 ./router-backup.sqlite3
```

Stopped-volume copy is also valid:

```sh
docker compose stop router
docker run --rm -v router_router-data:/data -v "$PWD":/backup alpine \
  cp /data/router.sqlite3 /backup/router-backup.sqlite3
docker compose start router
```

Restore:

1. stop the service;
2. restore `router.sqlite3` (and no stale `-wal`/`-shm` unless they belong to the backup);
3. ensure ownership `10001:10001` and mode `0600`;
4. start, watch the first poll, confirm the active selectors match reality.

A copy of only the main DB while WAL is live can lose recent transactions. Use the backup API or stop first.

## Upgrade

1. Back up.
2. Pull/build the new image.
3. Start once in dry-run if the schema/config changed; inspect logs.
4. Start the new service. Migrations are additive; a newer schema than the binary refuses to start.
5. Verify active selectors and route decisions.

Downgrades are not supported across schema versions; restore a matching backup.

## Resource limits

Suggested container limits for a few dozen routes: 128–256 MB memory, 0.25–0.5 CPU, 256 MB–1 GB volume. Each poll is serial, uses bounded responses, and writes a handful of rows per route. Retention keeps state bounded. If you manage hundreds of routes, raise the interval before raising resources; API rate limits are the practical constraint.

## Rate limits and API outages

- GET retries: 3 attempts, exponential backoff 1s/2s.
- HTTP 429 and primary rate-limit 403 honor `Retry-After` and `X-RateLimit-Reset`.
- Limits are tracked per `(host, credential)`; a read-token limit does not block the write token. An unauthenticated request falls back to a host-wide key.
- Other 401/403 and 404 fail immediately; 5xx retry. PATCH/POST are never retried automatically because their outcome is ambiguous.
- Response bodies are bounded; redirects are disabled.
- Missing/stale data makes providers ineligible; no provider means `router-blocked` (default) or hold.
- Incomplete GitHub job coverage is reported and, under the default policy, fails the account closed. It never becomes zero usage. Pending jobs are persisted across restart/rollover and are not pruned by `retention_days` alone.
- Busy repositories can report `partial` while run pages advance. Increasing the logical request budget does not remove GitHub's filtered query cap or expand token visibility. The reserve policy and `exhaustion: "hold"` are explicit availability trade-offs, not guarantees against overspend.
- A failed publish leaves the previous selector and records failure; later routes continue only with conservative accounting for known live selectors.

## Runtime overrides

```sh
python -m router.service override --route example-org/CI_RUNNER_STANDARD \
  --provider blacksmith-amd64 --seconds 3600
python -m router.service override --route example-org/CI_RUNNER_STANDARD  # clear
```

The override is a small SQLite transaction and does not take the publisher lock, so it is safe while `serve` runs. It does not bypass eligibility, trust, budget, cooldown except for free recovery, or publication checks. The scheduler remains the only writer.

## Discord operations

- Webhook is only accepted from `discord.com/api/webhooks/...`.
- Notifications are deduplicated per key/status; `notification_seconds` sets the repeat interval.
- Test by temporarily setting an account budget to a tiny value in a staging org, or by pointing at a private test webhook. Never send production tokens.
- Messages intentionally omit values, costs, headers, and URLs.

## Log fields

Common fields: `at`, `event`, `route`, `account`, `status`, `provider`, `rejected`, `estimated_usd_per_job`, `estimated_savings`, `mode`, `error`.

Useful queries in Better Stack/Coolify:

- `event:decision` — each route decision.
- `event:publish_failed` or `status:publish-failed` — publication incidents.
- `event:account_status` — budget/store transitions.
- `event:poll_failed` — unexpected cycle errors.
- `event:notification_failed` — Discord transport failures.

Never enable body/header logging at a proxy in front of this service; there is no inbound traffic anyway.
