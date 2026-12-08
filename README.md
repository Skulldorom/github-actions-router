# GitHub Actions Router

A small, self-hosted Python service that chooses GitHub Actions runners by policy, keeps organization variables up to date, and accounts for included and paid CI capacity across accounts. It runs continuously in Docker/Coolify, stores state in SQLite, and needs no inbound port, PostgreSQL, or Redis.

**Status:** production-hardening draft. Keep autonomous accounting in dry-run until token-visible inventory, stable pagination, and billing coverage are verified for your deployment. Review [Known limitations](#known-limitations).

## Contents

- [What it does](#what-it-does)
- [Implemented, experimental, planned](#implemented-experimental-planned)
- [Architecture](#architecture)
- [Quick start (dry run)](#quick-start-dry-run)
- [Configuration](#configuration)
- [Cost and billing model](#cost-and-billing-model)
- [Consumer workflow contract](#consumer-workflow-contract)
- [Deployment](#deployment)
- [GitHub setup and credentials](#github-setup-and-credentials)
- [Self-hosted runners](#self-hosted-runners)
- [Providers and verified capabilities](#providers-and-verified-capabilities)
- [Notifications and logs](#notifications-and-logs)
- [CLI, state, backup](#cli-state-backup)
- [Security](#security)
- [Testing and CI](#testing-and-ci)
- [Troubleshooting](#troubleshooting)
- [Migration from static labels](#migration-from-static-labels)
- [Known limitations](#known-limitations)
- [Validation evidence](#validation-evidence)
- [References](#references)

## What it does

The router evaluates, for each configured route (organization + variable + workload + architecture):

1. Provider eligibility: architecture, OS, workload, trust audience, runner-group access, online/idle capacity, queue congestion, observation freshness, availability.
2. Account budget: included compute/credits, paid budget, safety reserves, already-allocated work in this cycle, and trusted pending/in-flight estimates.
3. Strategy: quota-first (default), explicit priority, lowest estimated billed cost, or performance-aware (cost adjusted by queue time and observed success rate).
4. Stability: cooldowns, hysteresis, and a grace period avoid switching for small savings or transient differences. A route on paid capacity returns to free capacity once the grace period elapses, even inside the paid cooldown.
5. Publication (apply mode only): verify variable scope and repository variables, compare the current value, PATCH, read back and verify. A blocked route receives `["router-blocked"]` unless configured to hold the old selector.

The service never relies on GitHub Actions scheduled workflows. It polls immediately at startup and then every `ROUTER_INTERVAL` seconds (default 300). A process lock plus SQLite WAL state prevents overlapping cycles and conflicting local publishers. Dry-run keeps a separate simulated active state, so it never corrupts the values used by apply mode.

## Implemented, experimental, planned

| Capability | State | Notes |
| --- | --- | --- |
| GitHub organization/enterprise Actions billing usage | Implemented | Enhanced billing API; classic PAT with admin access required. |
| GitHub Actions job accounting (`collect_jobs`) | Implemented, experimental shape | Reads queued/running/completed workflow jobs, durations, queue time, labels, identities, attempts; bounded lookback and pagination. |
| GitHub self-hosted inventory, runner groups, repo visibility, online/idle/utilization | Implemented | Persisted runners only. |
| Policy engine, workloads, architectures, per-route overrides, multi-org, strategies | Implemented | `priority`, `quota-first`, `lowest-cost`, `performance`. |
| Shared-account accounting, reserves, job/pending overlays, fail-closed/blocked route | Implemented | See limitations on estimates and hard limits. |
| Dry-run default, explicit apply, scope verification, read-back, conflict detection | Implemented | Dry-run uses a separate simulated state. |
| SQLite migrations, retention cleanup, publication intent recovery, locking | Implemented | Single host / local volume only. |
| Runtime route overrides without stopping the scheduler | Implemented | Small transactional SQLite write; the scheduler remains the only publisher. |
| Discord notifications, JSON logs, no-HTTP health command | Implemented | Recovery and coverage alerts included. |
| Dockerfile, Compose, Coolify, AMD64 image | Implemented | Non-root, read-only root FS, health check, `env_file` passthrough. |
| ARM64 image | Built from a multi-arch base | Hosted CI builds AMD64; ARM64 should be built with Buildx on an ARM runner or QEMU host. |
| Blacksmith usage | Experimental, native CLI collector | `blacksmith usage --format json` invoked directly (no shell), org token on stdin, per-account private `HOME`, minimal child environment, timeout, output drained through a bounded pipe (process killed over 4 MiB), optional trusted snapshot fallback. Estimated cost is pending exposure, not reported paid spend. CLI JSON shape is not fully documented. |
| Ubicloud usage | Experimental | Trusted snapshot; no documented runner-billing API. Infrastructure API is not a billing ledger. |
| Sengi usage | Experimental | Trusted snapshot; no documented billing API found. |
| Generic third-party snapshot adapter | Implemented | Extensible adapter mapping in `router/providers.py`. |
| Native vendor REST collectors, ephemeral autoscaler inventory | Planned | Needs a supported provider API. |
| Web dashboard / HTTP API | Planned, intentionally absent | State schema is dashboard-ready. |
| Hard spend enforcement | Not provided by the router | Use provider-native budgets/spending limits and consumer guards. |

## Architecture

```text
                 +---------------------------+
GitHub REST <----| collectors (read token)   |----> billing usage, runners, groups
Provider files <-| snapshots / pending overlay|----> Blacksmith, Ubicloud, Sengi, manual
                 +-------------+-------------+
                               |
                     one fetch per account per cycle
                               v
                 +---------------------------+
                 | policy + shared allocator |  eligibility, budgets, cooldown,
                 |     (router/policy.py)    |  hysteresis, expected duration
                 +-------------+-------------+
                               v
                 +---------------------------+
                 | SQLite (router/state.py)  |  observations, decisions, active values,
                 |  lock + intent recovery   |  switches, notifications, overrides
                 +-------------+-------------+
                               v
                 +---------------------------+
                 | publisher (write token)   |  dry-run by default; scope + shadow
                 |   (router/service.py)     |  checks, PATCH, read-back verification
                 +-------------+-------------+
                               v
                 GitHub org variables consumed with fromJSON(vars.NAME)
```

Modules:

- `runner_router.py` — preserved legacy dry-run policy CLI and its compatibility tests. Legacy `--apply` is retired and exits 1.
- `router/config.py` — strict configuration validation and billing period arithmetic.
- `router/providers.py` — HTTP client, collectors, observations, capacity inventory, adapter registry.
- `router/policy.py` — candidates, budgets, shared allocation, strategy, output values.
- `router/state.py` — SQLite migrations, lock, intent and active state.
- `router/service.py` — polling service, publisher, alerts, CLI.

## Quick start (dry run)

Requirements: Python 3.11+; no third-party runtime packages.

```sh
python3 -m router.service validate --config examples/snapshot-only.json
python3 -m unittest discover -s tests -v
ROUTER_INTERVAL=300 python3 -m router.service once --config examples/snapshot-only.json --db /tmp/router.sqlite3
```

`examples/snapshot-only.json` is fully offline: no tokens, no provider calls, and it demonstrates a manual observation with a pending estimate. `examples/service.json` is the full GitHub/Blacksmith/Ubicloud template; it requires credentials and real snapshot files. Missing or stale files make those accounts ineligible; the cycle reports `degraded` and publishes nothing in dry-run. Exit codes:

- `0` all routes selected, no publication failure.
- `1` publication/configuration/API failure.
- `2` at least one route has no eligible runner (degraded).

`serve` keeps polling. `once` exits with the cycle result and is for diagnostics or an external scheduler, not the container entrypoint.

## Configuration

Configuration is JSON, size-limited, strictly validated, and rejects duplicate keys, non-finite numbers, unknown fields, duplicate account identities, invalid periods, and unsafe combinations. Start from [`examples/service.json`](examples/service.json).

### Accounts

An account is one billing allowance pool. Every provider points at exactly one account. Shared allowances are fetched once per poll and allocated across all routes that use the account, regardless of organization.

```json
"github-team": {
  "source": "github-org",
  "owner": "example-org",
  "free_usd": "18",
  "paid_usd": "20",
  "reserve_usd": "2",
  "collect_jobs": true,
  "job_lookback_days": 2,
  "sku_classes": {
    "actions_linux": "included",
    "actions_linux_arm": "included",
    "linux_4_core": "paid"
  },
  "token_env": "ROUTER_BILLING_TOKEN"
}
```

| Field | Meaning |
| --- | --- |
| `source` | `github-org`, `github-enterprise`, `snapshot`, `manual`, or `blacksmith-cli`. |
| `owner` / `identity` | GitHub owner, or the exact identity that snapshots must echo. Snapshot identity mismatch is rejected. |
| `period` | `{"day": 1}` (default) or `{"days": 7, "anchor": "2026-12-01T00:00:00Z"}`. GitHub sources must use calendar months. |
| `free_usd`, `free_minutes` | Included allowance. Mutually exclusive. `free_minutes` is consumed by forecast billable minutes × multipliers. |
| `paid_usd` | Paid ceiling for this account. Advisory, not a provider-enforced cap. |
| `reserve_usd`, `reserve_minutes` | Safety reserve; must be positive for GitHub accounts. |
| `max_age` | Maximum observation age in seconds (default 900). |
| `sku_classes` | GitHub only: every Actions minute SKU must be `included` or `paid`, including zero-cost SKUs. Unknown SKUs fail the account closed. |
| `collect_jobs` | GitHub only: derive queued/running/completed job estimates from the documented repository/runs/jobs APIs (default true). |
| `job_lookback_days` | GitHub only: bounded run lookback (default 2, max 31). Runs are scanned by time, not by billing period, so a run crossing rollover is still completed. |
| `job_request_budget` | GitHub only: total REST requests for discovery and job reads per account per cycle (default 300, 10-5000). A smaller budget yields resumable `partial` coverage, never a silent sample. |
| `repo_refresh_seconds` | GitHub only: how long a completed repository inventory stays fresh (default 3600, 60–86400). |
| `billing_lag_days` | GitHub only: uncertainty window relative to the newest reported day (default 2, 0–7). Timely retirement also requires billing evidence for the completed job's day, repository, and SKU. |
| `coverage_policy` | GitHub only: `fail` (default) makes the account ineligible when coverage is partial/stale/unavailable; `reserve` keeps it eligible and adds `coverage_reserve_usd` to pending paid exposure. |
| `coverage_reserve_usd` | Required positive amount when `coverage_policy` is `reserve`; must be absent or zero for `fail`. |
| `unknown_job_seconds` | GitHub only: forecast seconds for a queued/running job whose labels match no configured provider (default 3600). Unknown work is never free. |
| `require_job_coverage` | Legacy alias for fail-closed coverage. Requires `collect_jobs`; prefer `coverage_policy`. |
| `pending_path` | Optional legacy trusted overlay for work not yet in reported usage. Requires `collect_jobs: false` so pending work is never counted twice. |
| `path` | Snapshot file for `snapshot` accounts. |
| `manual` | Inline snapshot for tests/manual accounts; same schema as a snapshot file. |
| `organizations` | Enterprise only: explicit GitHub organizations whose routes may use this pool. |
| `token_env` | Environment variable holding the billing classic PAT (default `ROUTER_BILLING_TOKEN`). It is also used for job reads. |
| `organization` | Blacksmith only: organization slug whose usage is collected and verified in the CLI output. |
| `cli` | Blacksmith only: executable name/path (default `blacksmith`). Invoked with an explicit argument list, never a shell. |
| `timeout` | Blacksmith only: subprocess timeout in seconds (default 60). |
| `snapshot_fallback` | Blacksmith only: optional trusted snapshot used when the CLI is unavailable or its output is invalid. |

Snapshot/overlay schema (times are RFC 3339 with timezone):

```json
{
  "observed_at": "2026-12-08T10:00:00+00:00",
  "period_start": "2026-12-01T00:00:00+00:00",
  "period_end": "2027-01-01T00:00:00.000000+00:00",
  "identity": "example-org",
  "source": "measured",
  "available": true,
  "used_minutes": 0,
  "pending_minutes": 0,
  "paid_usd": 0,
  "pending_usd": 0,
  "pending_paid_usd": 0
}
```

`source` is `measured`, `estimated`, or `manual`, and is stored verbatim. A GitHub **overlay** must contain only pending/unreported values; reported values are added separately. Missing fields are errors, never zero. A snapshot older than `max_age` or belonging to another period is rejected.

### Providers

```json
"github-amd64": {
  "account": "github-team",
  "kind": "hosted",
  "architecture": "amd64",
  "os": "linux",
  "labels": ["ubuntu-latest"],
  "workloads": ["light", "standard", "heavy", "docker-amd64"],
  "rate": "0.006",
  "sku": "actions_linux",
  "duration": 240,
  "quantum": 60,
  "minimum": 0,
  "rounding": "up",
  "multiplier": "1",
  "allow_untrusted": true
}
```

| Field | Meaning |
| --- | --- |
| `kind` | `hosted`, `persistent`, or `ephemeral`. `ephemeral` uses snapshot capacity and is not inventory-verified. |
| `architecture`, `os` | Route must match exactly. |
| `labels` | Exact `runs-on` labels. For persistent runners, validation requires `self-hosted`, OS, and `x64`/`arm64`. |
| `workflows` | Optional route scope for job attribution: workflow names or `.github/workflows/*.yml` paths. Without it, a job is attributed only when repository + provider labels identify exactly one route. |
| `workloads` | Eligible workload classes. |
| `rate` | Price per billable minute in USD. Required for GitHub and any account with a paid ceiling. |
| `sku` | GitHub only; must exist in the account's `sku_classes`. Free-pool eligibility comes from this classification, not a separate flag. |
| `duration` | Conservative forecast job duration in seconds when no observed average exists. |
| `quantum`, `minimum`, `rounding` | Billing granularity: quantum seconds, minimum seconds, `up` or `nearest`. |
| `multiplier` | Billing multiplier applied to billable minutes (for weighted SKUs). |
| `free_eligible` | Non-GitHub hosted providers only; default true. Rejected for GitHub-hosted providers because the SKU class decides the pool. |
| `trusted`, `privileged`, `allow_untrusted` | Trust audience. A privileged runner cannot also allow untrusted work. |
| `group`, `group_id` | Persistent only. Published as `{"group": ..., "labels": [...]}` and checked against GitHub group visibility and workflow restrictions. |
| `min_idle`, `max_utilization` | Persistent capacity thresholds. |
| `max_queue` | Optional per-route/provider queue ceiling from the metrics feed; unknown queue is ineligible. |

Routes may specify `strategy` (`quota-first` default, `priority`, `lowest-cost`, `performance`), `demand_jobs`, `cooldown` (default 900s), `hysteresis` (default 0.1), `free_recovery` (default true), `recovery_grace` (default 300s), `queue_penalty` (default 0.5), `audience` (`untrusted` default, `trusted`, `privileged`), `exhaustion` (`block` default or `hold`), `baseline`, `override`, and `initial_value`. `["router-blocked"]` is reserved and cannot be configured as a provider label.

### Routes and repository scope

```json
{
  "org": "example-org",
  "variable": "CI_RUNNER_STANDARD",
  "repositories": ["example-org/app", "example-org/lib"],
  "architecture": "amd64",
  "workload": "standard",
  "providers": ["github-amd64", "blacksmith-amd64"],
  "strategy": "quota-first",
  "audience": "untrusted",
  "demand_jobs": 8,
  "initial_value": "[\"ubuntu-latest\"]"
}
```

- The org variable must already exist with `visibility: selected`.
- Its selected repositories must exactly equal `repositories`; extra or missing scope fails closed.
- Repository-level variables with the same name are rejected because they shadow organization variables. Environment-level variables also take precedence, but they cannot be enumerated generically; audit them separately.
- A repository-specific override is a separate route with a different variable (or a repository-scoped variable managed outside this service). Publishing repository variables is not implemented.
- Any variable name is accepted, so existing `CI_RUNNER_AMD64` / `CI_RUNNER_ARM64` still work.

## Cost and billing model

Cost is per provider, per job:

```text
billable_minutes = round(max(seconds, minimum) / quantum) * quantum / 60
cost             = billable_minutes * rate * multiplier
```

- GitHub rounds each job up to a whole minute. That is `quantum: 60, rounding: "up"`.
- Blacksmith's documented billing rounds to the nearest minute: `rounding: "nearest"`.
- Sengi documents per-job rounding up: `rounding: "up"`.
- The forecast uses the larger of the configured `duration` and observed average duration from the trusted metrics feed or the autonomous job collector. This is a conservative estimate, not a quote.
- `lowest-cost` compares estimated cost, not the per-minute sticker price. A faster runner at a higher minute rate can win.
- `quota-first` prefers included GitHub capacity first, then other zero-cost candidates, then paid candidates, preserving configured order within each group.
- `performance` ranks by estimated cost plus a queue-time penalty, divided by observed success rate. Queue and success come from the trusted metrics feed or completed job history. Unknown success is treated as 1; a floor of 0.05 prevents division by zero.
- `priority` strictly respects configured order.

Accounts are allocated conservatively in route order within one poll:

1. Reported included usage/credits, paid spend, and pending/job estimates are subtracted from the account pool.
2. Forecast consumption for each selected route is reserved against exactly one pool.
3. If the whole forecast does not fit the included pool, the whole job is treated as paid. No partial-credit assumption is made.
4. Reserves are always held back.
5. GitHub live selectors are accounted before a route decision and kept reserved until a change is verified.

GitHub's enhanced billing API reports Actions usage by SKU, day, and repository. The router treats the `grossAmount` of an `included` SKU as consumption of the included compute allowance and `netAmount` as paid spend. This matches GitHub's current dollar-denominated included compute model; it deliberately ignores non-minute SKUs such as storage. See [provider notes](docs/providers.md) for the exact interpretation and caveats.

Billing periods support calendar months (`day`) and anchored fixed-length periods (`days`). Period rollover is local to the configured timezone-less UTC convention; there is no DST ambiguity.

### Delayed data, autonomous job accounting, and pending work

Billing data lags and a daily row does not prove that the whole day is complete. The service keeps a per-account high-water mark of reported consumption within a billing period: a later report that regresses (lag/correction) cannot lower the accounted usage. At period rollover the mark resets. Negative usage rows are rejected rather than treated as a credit.

For `github-org` and `github-enterprise` accounts, `collect_jobs` (default true) uses documented GitHub REST endpoints:

- organizations are discovered with `GET /orgs/{org}/repos` (paginated, resumable); archived repositories are skipped;
- runs come from `GET /repos/{owner}/{repo}/actions/runs?created=>=...`, one page per repository per poll, and jobs from `GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs`;
- every `(repo, run, attempt)` is checkpointed only after all job rows validated; a malformed row cannot hide the attempt forever, and completed attempts are skipped when unchanged;
- each repository advances at most one runs page per poll, with saved progress inside the page when its run list is unchanged; multipage and capped searches remain `partial` because offset pagination does not establish complete coverage;
- the request budget counts logical reads per account per cycle. The collector stops starting reads after 30 seconds; in-flight HTTP requests and retries can extend that time. Exhaustion reports `partial`;
- queued jobs use the provider forecast or `unknown_job_seconds`; in-progress jobs use at least their elapsed time; completed jobs use measured duration;
- a completed job stays pending unless its completion day is outside `billing_lag_days` and the report contains a positive row for that day, repository, and SKU; there is no exact per-job match;
- financial job rows survive polls, restarts, rollover, and history cleanup. Missing billing evidence or an unresolved old run can keep exposure pending indefinitely; monitor database growth;
- a job identity is `owner/repo#run:attempt:job`, so reruns are separate;
- job labels, status, conclusion, start/completion, duration, queue time, repository, workflow, runner group, and org are persisted;
- a missing jobs permission, unreadable page, or incomplete pagination degrades coverage to `partial`, `stale`, or `unavailable`; it is never zero usage;
- `coverage_policy: "fail"` (default) makes the account ineligible; `reserve` adds the configured reserve to payable exposure.

GitHub does not expose a real-time per-job price feed. The service deliberately counts both reported and pending exposure inside the uncertainty window. A report for the same repository, SKU, and day is evidence of some usage, not proof that every job was billed. Inventory visibility is limited to the token, and offset pages can shift during active scans. Do not treat coverage as proof of all organization or enterprise activity.

Job history also feeds duration, queue, and reliability samples. Attribution requires the route repository and, when configured, workflow; runner labels alone are never treated as sufficient because labels are shared across repositories and groups. A job matching more than one route/provider is skipped rather than counted twice. Ordinary test failures are excluded from reliability; only `startup_failure` is treated as runner fault.

`pending_path` remains as an optional legacy overlay for trusted collectors that publish queued/in-flight estimates. It requires `collect_jobs: false` so the two pending models cannot double count. It is:

- strict about period, identity, and freshness;
- additive to reported paid/credit values;
- labelled `estimated` or `manual` in state;
- never inferred from missing data.

Without either source, repeated polling can admit successive forecasts against an unchanged, lagged ledger. The budget number is therefore advisory. **The router does not enforce a hard spending limit.** Configure provider-native budgets/spending limits and fail-closed consumer guards.

## Consumer workflow contract

Use the organization variable as a selector, not as a security boundary:

```yaml
jobs:
  guard:
    runs-on: ubuntu-latest
    outputs:
      runner: ${{ steps.select.outputs.runner }}
    steps:
      - id: select
        env:
          SELECTOR: ${{ vars.CI_RUNNER_STANDARD }}
        run: |
          if [ "$SELECTOR" = '["router-blocked"]' ]; then
            echo "Runner routing is unavailable; refusing to spend or run." >&2
            exit 1
          fi
          echo "runner=$SELECTOR" >> "$GITHUB_OUTPUT"

  test:
    needs: guard
    runs-on: ${{ fromJSON(needs.guard.outputs.runner) }}
    steps:
      - uses: actions/checkout@11bd71901bbe5b1630ceea73d27597364c9af683
        with:
          persist-credentials: false
      - run: make test
```

For a static third-party label with no dynamic selection:

```yaml
runs-on: blacksmith-2vcpu-ubuntu-2404
```

For a self-hosted group selector, the published value is an object:

```yaml
runs-on: ${{ fromJSON(vars.CI_RUNNER_HEAVY) }}
# {"group":"CI-heavy","labels":["self-hosted","linux","x64","heavy"]}
```

Notes:

- `router-blocked` is not a real runner label. Without the guard, jobs **queue indefinitely** rather than fail fast. It stops spending but is not a friendly failure mode.
- GitHub reads configuration variables when a job is prepared/scheduled. Changes affect future evaluations; they cannot redirect a job already queued. GitHub does not document queued-job failover, and this router does not implement it. See [GitHub behavior](docs/providers.md#workflow-evaluation-behavior).
- Reusable workflows and matrix jobs evaluate `runs-on` per job. All jobs sharing a selector switch together by design.
- Never place production secrets or privileged self-hosted capacity behind a selector that untrusted pull requests can reach. `audience: "untrusted"` rejects persistent and privileged providers, but a public repository's workflow file can still be modified in a PR to request a different label directly. Use runner-group ACLs, environment approvals, and separate trusted routes.
- Keep release, deployment, and privileged workflows on explicitly trusted static labels or trusted routes. Do not route them by a variable shared with PR CI.
- Changing only the runner label does not rename jobs, so branch-protection required check names remain stable. Do not cancel or rerun jobs merely to apply a routing change.

## Deployment

### Docker Compose

```sh
cp .env.example .env
mkdir -p config
cp examples/service.json config/config.json
# edit config/config.json and add the snapshot files referenced by it
docker compose up -d --build
docker compose ps
docker compose logs --no-color --tail=100
```

The image:

- `python:3.13-slim-bookworm`, no pip dependencies, no shell in the app entrypoint;
- runs as UID/GID `10001`, root filesystem read-only in Compose, all capabilities dropped;
- persists `/data/router.sqlite3` on a named volume;
- has a Docker health check (`router.service health`) and handles `SIGTERM` gracefully;
- exposes no ports and needs no domain;
- passes every referenced credential through Compose `env_file` (`.env`), so multi-org `ROUTER_BILLING_TOKEN_<ORG>` and `BLACKSMITH_TOKEN` work without editing the Compose file;
- optionally installs the Blacksmith CLI when built with `INSTALL_BLACKSMITH=1`; the base image stays minimal.

`ROUTER_CONFIG_DIR` defaults to `./config`; mount a directory containing `config.json` and snapshots. Keep secrets in the environment, not in the config file.

The `build.args.INSTALL_BLACKSMITH` path requires an explicit `BLACKSMITH_INSTALLER` URL and `BLACKSMITH_INSTALLER_SHA256`. The build fails without both and verifies the checksum before running the installer; there is no mutable default URL. Prefer a pinned release or a mounted, vetted CLI binary. The runtime invokes the CLI with explicit arguments and `shell=False`; it never evaluates installer or dashboard text.

### Coolify

1. Create a Docker Compose resource from this repository.
2. Set the Compose file to `compose.yaml`.
3. Add persistent storage for `/data`.
4. Add a file mount for `/etc/router` containing `config.json` plus trusted snapshot files; mark it read-only.
5. Add environment variables as **secrets**: `ROUTER_READ_TOKEN`, `ROUTER_BILLING_TOKEN`, `ROUTER_WRITE_TOKEN`, optional `ROUTER_DISCORD_WEBHOOK`, optional `ROUTER_METRICS`, and any per-account `token_env`/`BLACKSMITH_TOKEN`. Use Coolify's bulk env editor so `env_file` passthrough receives them.
6. Keep `ROUTER_APPLY=0` for onboarding. Watch logs for at least one full cycle.
7. Set `ROUTER_APPLY=1` only after variables, scope, and consumer guards are ready. Redeploy.
8. Do not expose a public port. Use Coolify's logs/health view or `docker exec ... python -m router.service health`.

Coolify's Docker health status is the container health check. During rollout, the first poll runs immediately; `start-period=60s` prevents a slow provider from causing a restart loop. Health distinguishes `ok`, `degraded` (a route has no eligible runner), and `publish-failed`; a stale last cycle also fails. The full runbook, fresh-volume test, backup/restore, rollover, and outage procedures are in the [operations guide](docs/operations.md).

### Resource use

Idle operation is one Python process with no threads, one SQLite writer, small HTTP responses, and bounded state. Expected steady-state memory is roughly 30–60 MB; disk is dominated by the SQLite database and WAL, bounded by `retention_days` (default 60). CPU is negligible between five-minute polls. The image is a standard slim Python base with no compiled third-party packages.

## GitHub setup and credentials

Use three separate credentials. The service refuses to start in apply mode if the writer is also a reader.

| Variable | Permission | Use |
| --- | --- | --- |
| `ROUTER_READ_TOKEN` | Organization self-hosted runners: read; runner groups: read; repo variables/actions: read for shadow checks | Runner inventory, groups, route scope verification. |
| `ROUTER_BILLING_TOKEN` | Classic PAT with organization admin and billing access (fine-grained PATs are not supported by billing usage endpoints); enterprise billing needs the corresponding enterprise permission | Actions billing usage. |
| `ROUTER_WRITE_TOKEN` | Organization Actions variables: write (admin:org), repository contents: read for scope/shadow checks | Organization variable updates. Never use this for reads. |

GitHub App installation tokens are not a drop-in replacement for the billing endpoint, which requires a classic PAT. If you only use snapshot providers, no GitHub token is required for billing, but persistent self-hosted providers still need `ROUTER_READ_TOKEN`.

Organization setup:

1. Create organization variables with `visibility: selected` and the exact repositories listed in each route. Initialize each value to the current selector, e.g. `["ubuntu-latest"]`.
2. Grant the selected repositories access. Do not use `all` or `private` visibility; the publisher rejects anything but `selected`.
3. Remove or never create repository variables with the same names.
4. Ensure the write token can list selected repositories for each variable.
5. For self-hosted groups, create groups with restricted repository access and explicit workflow restrictions where appropriate. The router rejects groups that are not visible to every route repository or that are restricted to specific workflows.

Enterprise accounts: set `source: "github-enterprise"`, `owner`, and the exact `organizations` list. Routes using that account must belong to one of those organizations. Do not also configure a `github-org` account for one of those organizations; overlap is rejected to prevent double counting.

## Self-hosted runners

`persistent` providers are verified live on every poll:

- organization runner groups include the configured group ID/name;
- the group is visible to every route repository (`visible_to_repository` check);
- untrusted routes additionally require `allows_public_repositories: false`;
- the group is not restricted to specific workflows (otherwise the consumer workflow cannot use it);
- labels include `self-hosted`, OS, and architecture;
- matching online runners meet `min_idle`;
- busy fraction does not exceed `max_utilization`;
- optional `max_queue` from the metrics feed is not exceeded.

The router does not start runners. `ephemeral` providers represent scale-to-zero capacity and are accepted from a trusted snapshot only; the service cannot prove live availability for them. Native autoscaler inventory is planned.

Untrusted routes can never use persistent or privileged providers, even if `allow_untrusted` is set. This is a deliberate security restriction. Do not run untrusted pull-request code on shared persistent infrastructure with production credentials. Use isolated ephemeral runners, environment approvals, and least-privilege tokens.

## Providers and verified capabilities

See [docs/providers.md](docs/providers.md) for full research notes, prices, free allowances, labels, API limitations, and adapter contracts.

Summary as of December 2026 (verify before relying on prices):

| Provider | Native billing API | Integration | Free allowance | Notes |
| --- | --- | --- | --- | --- |
| GitHub-hosted | Yes, enhanced billing REST + Actions jobs API | Implemented | Plan included compute: $12 Free, $18 Pro/Team, $300 Enterprise Cloud/month (public repos free) | Classic PAT; data delayed; job estimates reconciled against billing; billed per job rounded up. |
| Blacksmith | CLI `blacksmith usage --format json` with org token; no documented public billing REST | Experimental native collector | 3,000 x64 2-vCPU minutes/month per org | Ubuntu x64 2 vCPU ~$0.004/min, ARM ~$0.0025/min, Windows ~$0.008/min; nearest-minute rounding; untrusted JSON shape. |
| Ubicloud | No documented runner billing API | Experimental snapshot | $2.50/month credit (~1,250 standard minutes) | Labels `ubicloud-standard-2`, etc.; API documents infrastructure, not runner usage. |
| Sengi | No documented billing API found | Experimental snapshot | 3,000 Basic minutes/month | Basic $0.001/min at 2 vCPU; per-job rounding up. |
| RunsOn or other | Not verified | Generic snapshot | Varies | Add a trusted collector; no endpoint assumptions. |
| Self-hosted persistent | GitHub inventory API | Implemented | Your infrastructure | Group and capacity checks; untrusted is rejected. |
| Ephemeral/ARC | Snapshot only | Experimental | Your infrastructure | No native capacity adapter yet. |

The router never calls an undocumented vendor billing endpoint. A snapshot must be produced by a trusted collector outside the untrusted workflow path. Keep collector credentials out of this service and out of repositories.

## Notifications and logs

Set `ROUTER_DISCORD_WEBHOOK` to a Discord webhook URL. Only exact `https://discord.com/api/webhooks/<id>/<token>` URLs are accepted. Notifications are emitted for:

- provider switches (route + provider);
- accounts approaching `warning_fraction` (default 0.8);
- exhausted allowances and unavailable/unreachable/stale accounts;
- publish failures;
- no eligible runner;
- recovery to `ok`;
- optional daily/weekly summary (`summary_days`: 1 or 7).

Deduplication uses a persistent `(key, status, sent_at)` row. Repeated identical failures are suppressed for `notification_seconds` (default 3600). Recovery always sends. Messages contain only route/account identifiers and status, never tokens, headers, values, or webhook secrets.

Logs are one JSON object per line on stdout, suitable for Coolify and Better Stack. They never include credentials or authorization headers. `router.service health` reads SQLite and prints one JSON line; it returns nonzero if the last successful cycle is older than `max(180, 3 × interval)` or the status is `poll-failed`/unknown.

Optional metrics feed (`ROUTER_METRICS`) is a trusted JSON file:

```json
{
  "observed_at": "2026-12-08T10:00:00+00:00",
  "rows": {
    "example-org/CI_RUNNER_STANDARD": {
      "github-amd64": {"avg_seconds": 185, "avg_queue_seconds": 12, "queued": 3, "success_fraction": "0.98"},
      "blacksmith-amd64": {"avg_seconds": 140, "queued": 1}
    }
  }
}
```

Malformed or stale metrics are discarded as a whole; they never imply spare capacity. Queue values are used only where a provider sets `max_queue`.

## CLI, state, backup

```sh
# validate configuration (no network)
router-service validate --config /etc/router/config.json

# one diagnostic cycle; dry-run unless --apply or ROUTER_APPLY=1
router-service once --config /etc/router/config.json --db /data/router.sqlite3

# continuous service (container default)
router-service serve --config /etc/router/config.json --db /data/router.sqlite3

# health without HTTP
router-service health --db /data/router.sqlite3

# manual override for a route (safe while the scheduler runs; the scheduler
# remains the only publisher and the next cycle validates the override)
router-service override --route example-org/CI_RUNNER_STANDARD --provider blacksmith-amd64 --seconds 3600
router-service override --route example-org/CI_RUNNER_STANDARD
```

Overrides are a small transactional SQLite write and do not take the publisher lock. They are validated against the route's provider list and still flow through normal eligibility, budget, trust, and publication checks.

The legacy `python runner_router.py --config ...` dry-run CLI remains for compatibility. `--apply` exits with an error because publishing now requires scope verification and initial values.

SQLite tables (schema versioned with `PRAGMA user_version`):

- `events` — usage observations, decisions, switches, workload statistics, notification events;
- `active` — last verified provider/value per route, with change time (cooldown/hysteresis);
- `simulated` — dry-run equivalent of `active`; never read by apply mode;
- `jobs` — autonomous job/label/duration/queue observations;
- `job_runs` — per-run-attempt scan checkpoints (dedupe and bounded rescans);
- `intent` — publication write-ahead intent for crash recovery;
- `notifications` — deduplication state;
- `overrides` — manual route overrides;
- `meta` — health, cleanup, schema bookkeeping.

Retention (`retention_days`, default 60) cleans events, notifications, and expired overrides once per day, then checkpoints the WAL. Back up with SQLite's online backup or a stopped container:

```sh
docker compose exec router python -c "import sqlite3; s=sqlite3.connect('/data/router.sqlite3'); d=sqlite3.connect('/data/backup.sqlite3'); s.backup(d)"
```

Restore into a stopped container, keep file ownership UID 10001, then start. Never copy a live WAL database without the `-wal`/`-shm` files or a proper backup.

Migrations are additive and idempotent. A database with a newer schema than the binary refuses to start. Publication recovery: before a PATCH, the intended before/after values are committed. If the process dies after GitHub applies the write, the next preflight accepts only that exact pending value or the known live value; anything else is treated as a conflicting writer.

## Security

Threat model and controls:

- **Untrusted PRs**: persistent and privileged providers are rejected for `audience: untrusted`; public-repository group access is rejected; consumer workflows alone cannot enforce this if the PR can edit `runs-on`. Keep secrets and privileged runners out of reach of fork PRs through repository/runner-group/environment controls, not just variables.
- **Tokens**: separate read/billing/write credentials, least privilege, environment secrets only, no tokens in config, commits, logs, or Discord. Writer cannot equal any reader (startup check).
- **Publishing**: `selected` visibility only, exact repository set, repository-variable shadow rejection, read-before-write, expected-value check, read-back verification, intent recovery, and a single-host lock. GitHub has no conditional update API, so a very narrow lost-update race remains with another writer; use exclusive ownership of these variables.
- **Network**: only HTTPS GitHub API and Discord webhook; redirects disabled; 8s connect/read timeout; bounded body size; bounded retries with exponential backoff; per-credential rate-limit backoff; no inbound server.
- **Input**: strict config schema, size limits, duplicate-key rejection, Decimal quantities, finite checks, identity/period/freshness validation, unknown SKU rejection, and no `eval`/shell execution.
- **Container**: non-root, read-only root filesystem, `no-new-privileges`, all capabilities dropped, no ports, persistent volume only.
- **Data**: SQLite files created with umask 077; route values and status are stored; no secrets are stored. Discord webhook URL is held in memory only.
- **Supply chain**: zero runtime dependencies; CI uses a pinned checkout action and immutable base image tag (pin a digest for stricter control).

Do not treat the organization variable as a spend control or a security control. It is a routing hint. Provider-native budgets and GitHub/org permissions remain authoritative. The full threat model, credential matrix, and incident checklist are in the [security model](docs/security.md).

## Testing and CI

```sh
python3 -m unittest discover -s tests -v
python3 -m router.service validate --config examples/service.json
docker build -t router:local .
```

Coverage includes policy priority, fallback, free-first selection, architecture and trust rejection, shared allowances across orgs, pending and paid accounting, billing periods and rollover, granularity/rounding, stale/malformed snapshots, unknown SKUs, API timeouts/retries/rate limits (including credential-scoped limits and non-retried writes), pagination completeness, runner-group eligibility, persistent capacity, concurrent scheduler locking, conflicting publishers, SQLite migrations and restart recovery, notification deduplication, dry-run/apply state separation, runtime overrides, documented GitHub repository/run/attempt/job collection with checkpointing and resumable coverage, persisted pending jobs across restart/rollover, negative billing rows, Blacksmith real-subprocess argument/stdin/timeout/output-bound/home-isolation behavior, selector canonicalization, free-capacity recovery, and secret redaction. Provider HTTP is mocked; no live provider calls, charges, or variable changes are made.

CI conventions (also in [AGENTS.md](AGENTS.md)):

- one fast Python job first; compile/validate before tests;
- no matrix expansion for the same Python version; no duplicate push+PR run of the same commit (push workflow is limited to `main`);
- concurrency cancels superseded runs;
- Docker validation is a separate job; expensive multi-architecture builds belong on a manual/ARM runner workflow;
- required checks stay meaningful; do not add checks that always pass;
- live provider integration tests are opt-in only, use read-only credentials, and never modify production variables or incur charges.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `no eligible runner` / exit 2 | Account observation stale or missing; SKU unclassified; budget/reserve exhausted; no idle persistent runner; route arch/workload mismatch; audience rejected. Read the decision event `rejected` map. |
| `publish-failed` | Variable missing, not `selected`, wrong repository set, repository shadow exists, writer equals reader, or out-of-band change. |
| `health` fails after start | First poll has not completed, provider calls are failing, or status is `poll-failed`; check JSON logs. |
| Container restarts | Startup validation failed (missing tokens/config), config invalid, or image/volume permissions. Check logs; UID 10001 must own `/data`. |
| Provider remains selected at zero | It should not: exhausted candidates are removed and the route is blocked (default) or held. If apply is off, only logs change. |
| Billing seems low | Billing data lags. Enable `collect_jobs` or configure `pending_path`; do not assume missing data is zero. |
| Jobs queue forever | The route is `router-blocked`; use the consumer guard. Also verify labels/groups exactly match a real runner. |

## Migration from static labels

1. Inventory current static labels and map each job to a workload class: `light`, `standard`, `heavy`, `docker-amd64`, `docker-arm64`, or your own names.
2. Create provider entries for current labels and third-party runners. Use the current static label as `initial_value`.
3. Create organization variables (e.g. `CI_RUNNER_STANDARD`) with selected-repository scope. Keep workflow files on static labels for now.
4. Run the service in dry-run for at least several business days. Validate decisions, rejected reasons, budgets, and billing freshness.
5. Add the consumer guard and switch workflows one class at a time to `fromJSON(vars.CI_RUNNER_*)`. Keep release/deploy workflows static and trusted.
6. Initialize the variable to the exact previous label so apply is a no-op on the first cycle.
7. Enable `ROUTER_APPLY=1` during a low-risk window. Watch the first switch and verify branch-protection checks still run.
8. Only then enable third-party paid providers, with reserves and provider-native budgets.

A static-label organization can also skip dynamic routing entirely and use this service only for accounting/alerts, keeping `ROUTER_APPLY=0`. The step-by-step version with rollback and staging guidance is in the [migration guide](docs/migration.md).

## Known limitations

- **No hard spend stop.** Budgets are forecasts with reserves. GitHub has no API-driven spending cap used here. Use provider budgets and guards.
- **Billing lag.** GitHub data is delayed, daily, and revisable. Pending estimates deliberately over-count inside the uncertainty window. Pending overlays are only as good as their trusted source. Reserves and provider limits are the mitigation.
- **No queued-job redirection.** Variable changes affect future job scheduling only. GitHub does not document moving already queued jobs.
- **Single host.** SQLite locking protects processes on one local volume. Do not run replicas on a shared network filesystem.
- **One writer.** Exclusive ownership of managed variables is assumed. GitHub's PATCH has no conditional write; a concurrent external writer can race between verification and update.
- **Repository scope is exact and pre-created.** The service does not create variables, repos, runner groups, or tokens, and does not manage repository-scoped variables.
- **Persistent only for self-hosted inventory.** ARC/scale-to-zero needs a trusted snapshot until an adapter exists.
- **Vendor integrations are snapshot-based unless noted.** Blacksmith has an experimental native CLI collector; its JSON shape is not fully documented, so parsing is defensive and a trusted snapshot fallback is recommended. Ubicloud/Sengi remain trusted-snapshot only. A snapshot is only as trustworthy as its producer.
- **Included compute is modeled in USD** for GitHub's enhanced billing platform, not legacy minute counters. Public repositories' free use can make the report show zero; do not infer a pool balance from that alone.
- **Job estimates are not billed truth.** Queued/in-progress durations are forecasts. Completed work remains pending through the configured billing-lag window and is then assumed reported; a late or corrected billing report is handled by the high-water mark. Same-day billing is never assumed complete.
- **Metrics are optional and trusted.** There is no built-in queue exporter; the GitHub job collector supplies recent job data where its permission is available. Without either source, forecasts use `duration` and `demand_jobs`.
- **ARM64 image is not built in the standard hosted CI job.** Build with an ARM runner or QEMU if you need a published ARM image.
- **Blocked jobs queue.** The consumer guard is required for a fast failure.
- **No dashboard.** Data is in SQLite and logs; a dashboard can be added without changing the publisher interface.

## Validation evidence

Validation is recorded on the draft pull request. Local evidence on this branch:

- `python3 -m compileall -q runner_router.py router tests` — pass.
- `python3 -m unittest discover -s tests -v` — 104 tests on Python 3.11 and 3.13, pass; provider HTTP is mocked, while the Blacksmith pipe/timeout/isolation cases run real subprocesses.
- `python3 -m router.service validate --config examples/service.json` — valid (5 routes, 3 accounts).
- `python3 -m router.service validate --config examples/snapshot-only.json` — valid (1 route, 1 account).
- `docker build -t router:prod-audit .` — AMD64 image built; minimal (Blacksmith installer disabled).
- `docker compose config --quiet` — valid, including optional `env_file` passthrough.
- Fresh-volume Compose smoke: started in dry-run, reached `healthy`, decision logged, SIGTERM exit 0, restart reached `healthy`, `health` reported `ok` with recovered state.
- Optional AMD64 image: Blacksmith CLI 0.7.99 started as UID 10001 with a read-only root filesystem, dropped capabilities, and networking disabled. A fresh volume initialized schema 4; snapshot-only dry-run was healthy before and after SIGTERM (exit 0). Idle sample: 17.77 MiB RAM, 0.00% CPU. A separate fixture CLI exercised auth via stdin, usage parsing, and private storage under the same filesystem restrictions. With schema 5 on a fresh volume and networking disabled, the fixture service reported healthy before and after SIGTERM (exit 0); idle sample was 19.06 MiB RAM and 0.00% CPU. This does not validate live Blacksmith authentication or billing.
- Billing-cycle simulation tests cover month rollover, shared accounts, pending/estimated usage, exhaustion, and blocked publication.
- Follow-up audit findings fixed in this revision: undocumented organization runs endpoint replaced with repository discovery plus documented repo runs/attempt jobs; GitHub job labels parsed as strings; pending jobs persisted across polls, restarts, and rollover instead of being hidden by checkpoints; same-day billing treated as incomplete with a configurable lag and explicit coverage reserve; `subprocess.run(input=..., stdin=PIPE)` `ValueError` replaced by a real bounded `Popen` pipe with per-account Blacksmith homes; estimated Blacksmith cost moved from paid to pending exposure; job statistics attributed by repository/workflow, not labels, and ordinary test failures no longer count as runner failures. Earlier audit fixes remain.
- ARM64 build/runtime was **not** validated on this x86 host (no QEMU/binfmt). Build with an ARM runner or QEMU host before publishing an ARM image.
- Hosted CI result — see PR checks.

## References

- GitHub Actions billing and included compute: <https://docs.github.com/en/billing/concepts/product-billing/github-actions>
- GitHub Actions minute multipliers and prices: <https://docs.github.com/en/billing/reference/actions-minute-multipliers>
- Billing usage REST API: <https://docs.github.com/en/rest/billing/usage>
- Automating usage reporting (classic PAT caveat): <https://docs.github.com/en/billing/tutorials/automate-usage-reporting>
- Actions variables REST API: <https://docs.github.com/en/rest/actions/variables>
- Workflow runs REST API: <https://docs.github.com/en/rest/actions/workflow-runs>
- Workflow jobs REST API (including run attempts): <https://docs.github.com/en/rest/actions/workflow-jobs>
- Repositories REST API: <https://docs.github.com/en/rest/repos/repos>
- Self-hosted runner groups REST API: <https://docs.github.com/en/rest/actions/self-hosted-runner-groups>
- Configuration variables: <https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables>
- Blacksmith pricing: <https://www.blacksmith.sh/pricing>
- Blacksmith instance types: <https://docs.blacksmith.sh/blacksmith-runners/overview>
- Blacksmith usage CLI: <https://docs.blacksmith.sh/blacksmith-cli/usage>
- Blacksmith billing rounding and free minutes: <https://docs.blacksmith.sh/runners/pricing>
- Ubicloud GitHub Actions: <https://www.ubicloud.com/use-cases/github-actions>
- Ubicloud integration guide: <https://www.ubicloud.com/docs/github-actions-integration>
- Sengi pricing: <https://sengi.run/pricing>
- Sengi docs/labels: <https://sengi.run/docs>
- RunsOn pricing (other-provider example): <https://runs-on.com/pricing/>
