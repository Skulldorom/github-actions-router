# Provider research and integration notes

Last verified: 2026-12-08. Prices and free allowances change; re-check before enabling paid usage. This document records what was verified from official sources, what the service implements, and what it deliberately does not assume.

## Integration model

Every account is backed by a **collector** that returns one `Observation` per polling cycle. The default registry is in `router/providers.py`:

| Account source | Collector | Data class |
| --- | --- | --- |
| `github-org` | GitHub enhanced billing usage + either autonomous job estimates or optional pending overlay | `reported`, `reported+jobs`, `reported+partial`, `reported+stale`, `reported-only`, `reported+overlay` |
| `github-enterprise` | Enterprise enhanced billing usage, same job/overlay choice | same as above |
| `snapshot` | Trusted JSON file | Snapshot `source` verbatim (`measured`, `estimated`, `manual`) |
| `manual` | Inline JSON in the account | `manual` |
| `blacksmith-cli` | `blacksmith usage --format json` subprocess + optional snapshot fallback | `estimated` / `blacksmith-cli` |

An observation contains:

```text
period_start, period_end, observed_at
source: measured | estimated | manual | reported
coverage: reported | reported+jobs | reported+partial | reported+stale | reported-only | reported+overlay | snapshot | blacksmith-cli
available: bool
minutes, credits, paid            # reported consumption
pending_minutes, pending_usd, pending_paid  # estimated queued/in-flight
```

Shared accounts are fetched once per account per cycle, then allocated across all routes. A failed fetch is cached as a failure for that cycle and is never interpreted as zero.

### Adding an adapter

`Collectors(http, adapters={...})` accepts extra mappings of `source` name to a function:

```python
def collect_vendor(account, period_start, period_end, now) -> Observation:
    ...

Collectors(http, {"vendor-api": collect_vendor})
```

If you add a source, also extend the allowed `source` set in `router/config.py`, document the credential, and add deterministic tests with mocked HTTP. Do not add a source whose API is undocumented or whose authentication cannot be scoped read-only.

## GitHub-hosted runners

### Billing API

- Endpoint: `GET /organizations/{org}/settings/billing/usage?year=YYYY&month=M`
- Enterprise: `GET /enterprises/{enterprise}/settings/billing/usage?...`
- Authentication: classic personal access token; organization admin/billing manager permissions. The billing usage endpoints do **not** support fine-grained PATs (GitHub's own automation guide states this).
- Availability: organizations on the enhanced billing platform. Legacy plans may not have this endpoint; there is no silent fallback to a legacy minute counter in this service.
- Shape: `usageItems[]` with `date`, `product`, `sku`, `quantity`, `unitType`, `pricePerUnit`, `grossAmount`, `discountAmount`, `netAmount`, `repositoryName`.
- Granularity: daily usage rows filtered by month; data can lag. GitHub does not provide a real-time per-job ledger through this endpoint.

The router:

- filters `product == "Actions"` and unit types `minute`/`minutes`;
- rejects unknown Actions minute SKUs unless the account maps them to `included` or `paid`;
- treats `grossAmount` for `included` SKUs as consumption of the included compute allowance;
- treats `netAmount` as paid spend;
- ignores non-minute Actions SKUs (storage, etc.) rather than counting them as minutes;
- validates each row's date is within the configured month and does not accept future rows;
- optionally derives queued/running job estimates (`collect_jobs`) from the Actions API;
- adds an optional trusted pending overlay for legacy/external estimates.

### Job accounting

When `collect_jobs` is enabled (the default for GitHub accounts), the collector uses documented endpoints:

- `GET /orgs/{org}/repos` (paginated, resumable inventory; archived repositories skipped);
- `GET /repos/{owner}/{repo}/actions/runs?created=>=YYYY-MM-DD` (paginated, one page per repository per poll);
- `GET /repos/{owner}/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs` (paginated).

Bounds and rules:

- the run lookback is `job_lookback_days` (default 2, max 31) by creation time, not by billing period, so a run crossing rollover is completed;
- one repository run page per poll and `job_request_budget` requests per account per cycle (default 300); exhaustion reports `partial` and resumes from the persisted page on the next poll;
- repository discovery can read multiple pages within the budget. Completed inventory stays fresh for `repo_refresh_seconds` (default 3600), but lists only repositories the credential can see;
- `per_page=100`; incomplete pagination reports `partial`/`stale`, never zero;
- each `(repo, run, attempt)` is checkpointed only after every job row validated, so a malformed row cannot hide the attempt forever; unchanged completed attempts are skipped;
- job `labels` are an array of **strings** in the documented schema. Empty labels are persisted as an unknown job, never mapped to a provider and never priced at zero. Malformed labels fail that repository's coverage;
- queued jobs forecast the provider `duration` or `unknown_job_seconds`; in-progress jobs use at least elapsed time; completed jobs use measured duration;
- completed jobs remain pending through the billing-lag window and afterward unless the current report has positive evidence for their completion day, repository, and SKU; this is not exact reconciliation;
- pending rows are reread from SQLite across polls, restarts, and rollover. History cleanup never discards financial exposure based on age alone; monitor disk growth;
- reruns are distinct identities (`owner/repo#run:attempt:job`);
- labels, status, conclusion, start/completion, duration, queue seconds, org, repository, workflow, and runner group are stored in `jobs`;
- completed jobs feed bounded (7-day, 5,000-row) duration, queue, and reliability samples. Attribution requires the route repository and, when declared, a matching workflow; a job matching multiple routes/providers is skipped. Ordinary `failure` is excluded from reliability; only `startup_failure` is a runner fault;
- any permission/HTTP/shape error degrades coverage. `coverage_policy: "fail"` (default) makes the account ineligible; `reserve` keeps it eligible and adds `coverage_reserve_usd` to payable exposure.

#### Official documentation check

Verified 2026-12-08:

- workflow runs: <https://docs.github.com/en/rest/actions/workflow-runs>
- workflow jobs and run attempts: <https://docs.github.com/en/rest/actions/workflow-jobs>
- repositories: <https://docs.github.com/en/rest/repos/repos>

The job schema lists `labels` as `array of string` and provides `runner_group_name`, `run_attempt`, `workflow_name`, and timestamps. The organization-wide runs endpoint used in the earlier revision is not part of that documented contract and was removed.

`ROUTER_BILLING_TOKEN` (or the account's `token_env`) is used for both billing and job reads. If that credential lacks Actions read, coverage is incomplete; do not treat it as zero usage.

**Important interpretation:** GitHub's current documentation describes an included **compute usage** amount in USD per plan, not a fixed minute count (public-repository standard runners are free). The router models this as `free_usd`. A legacy minute-only model is not exposed because it would misrepresent current billing for Windows/macOS/larger runners. Do not configure both `free_usd` and `free_minutes`.

Plan included compute (from the official product billing page on 2026-12-08):

| Plan | Included compute/month |
| --- | --- |
| GitHub Free / Free for organizations | $12 |
| GitHub Pro / Team | $18 |
| GitHub Enterprise Cloud | $300 |

Public repositories: standard GitHub-hosted runners are free. Private repository usage draws from the included compute amount.

### Published per-minute prices

From GitHub's minute multiplier reference on 2026-12-08:

| Runner | SKU | USD/minute |
| --- | --- | --- |
| Linux 1-core x64 | `actions_linux_slim` | 0.002 |
| Linux 2-core x64 | `actions_linux` | 0.006 |
| Linux 2-core arm64 | `actions_linux_arm` | 0.005 |
| Windows 2-core x64 | `actions_windows` | 0.010 |
| macOS | `actions_macos` | 0.062 |
| Linux 4-core | `linux_4_core` | 0.012 |
| Linux 8-core | `linux_8_core` | 0.022 |
| Linux 16-core | `linux_16_core` | 0.042 |
| Linux 4-core arm64 | `linux_4_core_arm` | 0.008 |
| Linux 8-core arm64 | `linux_8_core_arm` | 0.014 |

The full table includes Windows, macOS, GPU, and larger SKUs. Configure every SKU you actually use in `sku_classes`; unknown SKUs fail closed. GitHub rounds each job's duration up to the next whole minute.

GitHub-hosted labels used in examples:

- `ubuntu-latest`, `ubuntu-24.04`, `ubuntu-24.04-arm`
- `windows-latest`, `windows-2025`
- `macos-latest`, `macos-15`
- larger runners use organization-defined labels

### Budgets and hard limits

GitHub documents included usage being blocked when the quota is exhausted unless a valid payment method allows metered spending, and account budgets can limit spending. There is **no documented REST endpoint used here to set a hard Actions spending cap**. GitHub budgets are configured in billing settings. The router's `paid_usd` is an advisory ceiling; it cannot enforce account spend. Never describe it as a hard limit.

## Blacksmith

Status: **experimental native CLI collector**, with an optional trusted snapshot fallback.

Verified capabilities:

- GitHub App-based hosted runners; replace `runs-on: ubuntu-latest` with a label such as `blacksmith-2vcpu-ubuntu-2404`.
- Instance labels include `blacksmith-{2,4,8,16,32}vcpu-ubuntu-{2204,2404,2604}`, ARM variants ending in `-arm`, Windows `blacksmith-*vcpu-windows-2025`, and macOS labels. See the official instance-types page.
- Pricing page (2026-12-08): Ubuntu x64 2 vCPU $0.004/min; Ubuntu ARM $0.0025/min; Windows x64 $0.008/min; macOS $0.08/min; 3,000 free x64 2-vCPU minutes/month. Larger sizes scale; sticky disks, static IPs, and other products are extra.
- Billing: per minute, **rounded to the nearest minute** per Blacksmith's pricing documentation. Configure `rounding: "nearest"`.
- Usage: `blacksmith usage` CLI, JSON by default, with an organization token minted by an org admin. `blacksmith usage storage` covers sticky-disk storage separately. This is a CLI interface, not a documented public REST billing API.
- Free minutes are consumed as weighted x64 2-vCPU minutes; macOS/larger runners consume ratios. Keep `multiplier` and `free_minutes` conservative, and verify the current ratio table.
- Right-sizing/flex scheduling can change effective cost and duration; the router uses observed durations when available and a configured forecast otherwise.

What this service does:

- invokes the CLI directly (no shell) with `usage --format json --start-time ... --end-time ...`;
- optionally authenticates first with `auth login --api-token - --non-interactive --organization <slug>`, passing the token on stdin (never argv);
- passes only a minimal child environment (`PATH`, `HOME`, `LANG`, `BLACKSMITH_*`); router tokens and webhook URLs are not inherited;
- sets `BLACKSMITH_DISABLE_AUTO_UPDATE=1`, a private `HOME`, and a timeout;
- gives each account identity its own private `HOME`/`TMPDIR` under `BLACKSMITH_HOME` so stored CLI credentials cannot cross accounts;
- drains stdout through a bounded pipe and kills the child once output exceeds 4 MiB, so neither memory nor disk grows without bound; stderr is discarded to avoid leaking credentials;
- requires an organization echo (`organization`, `org`, `org_slug`, or `orgSlug`) and compares it exactly;
- requires unambiguous `billingMinutes` and `estimatedCost` (or `estimatedCostUsd`) totals, allowing snake case but not generic `minutes` or `cost`;
- maps billing minutes to pending minutes and estimated list-price cost to pending paid exposure, never to reported paid spend. CLI 0.7.99 `usage --help` distinguishes billing minutes (platform-rate-adjusted, vCPU-weighted compute) from raw billable minutes and wall-clock runtime. Do not configure a runtime-minute allowance as a billing-minute allowance;
- marks the observation `estimated`, not verified;
- falls back to `snapshot_fallback` only when configured and the CLI fails or emits invalid data.

The CLI JSON schema is not fully documented. The parser intentionally rejects missing/ambiguous totals rather than guessing. Inspect your CLI version's output before relying on it. Fields are documented as jobs, billable minutes, billing minutes, runtime minutes, and estimated cost.

Recommended fallback collector:

```sh
blacksmith usage --since 30d --breakdown-by runner_type --format json > /secure/blacksmith-usage.json
blacksmith runners catalog --format json > /secure/blacksmith-catalog.json
```

Map the current period's billable minutes/estimated cost into the snapshot schema. Account identity must be stable and match `identity`. Storage (`blacksmith usage storage`) is separate and not modelled here.

## Ubicloud

Status: **experimental, trusted snapshot**.

Verified capabilities:

- Hosted GitHub Actions runners; replace `ubuntu-latest` with `ubicloud-standard-2` (or another documented size).
- Pricing page lists standard and premium GitHub runner rates; the integration guide says a $2.50/month account billing credit equals 1,250 free standard minutes.
- Labels follow `ubicloud-standard-N` / premium equivalents; verify the current runner-types page for ARM and larger sizes.
- Ubicloud has a documented infrastructure API, but no documented GitHub-runner **billing usage** API was found. Its API reference covers cloud resources, not a CI billing ledger.
- Billing is monthly, with a credit and per-minute charges. Do not assume the credit is a hard cap; a card is required.

Use a snapshot from a trusted export or manual reconciliation. Do not scrape the dashboard from a workflow.

## Sengi

Status: **experimental, trusted snapshot**.

Verified capabilities:

- Managed GitHub Actions runners with labels such as `sengi-basic-2-ubuntu-2404`, `sengi-basic-4-ubuntu-2404`, `sengi-basic-8-ubuntu-2404`, and `sengi-premium-*`.
- Pricing (2026-12-08): Basic $0.001/min at 2 vCPU, $0.002 at 4, $0.004 at 8; Premium $0.003/$0.006/$0.012. No subscription or base fee. First 3,000 Basic minutes per month free.
- Billing: per minute of job execution, rounded up per job.
- No documented public billing API was found. Use a trusted snapshot/manual limit. Do not infer usage from labels or repository activity.

## Other providers

RunsOn and other services may be supported through the generic snapshot adapter when they expose a trusted usage export. Their labels and billing granularity vary; set `rate`, `quantum`, `minimum`, and `rounding` from their documentation. The router makes no assumptions about an unverified provider's API or free tier.

## Self-hosted runners

GitHub's self-hosted runner REST API provides organization runner groups and runners, including online/busy status and labels. The router uses:

- `GET /orgs/{org}/actions/runner-groups?visible_to_repository=OWNER/REPO`
- `GET /orgs/{org}/actions/runner-groups/{group_id}/runners`

Checks:

- group ID/name exists and is visible to every route repository;
- `restricted_to_workflows` is false, because a workflow-restricted group may not accept the consumer job;
- untrusted routes require `allows_public_repositories == false`;
- labels include the configured labels plus GitHub's automatic `self-hosted`, OS, and architecture labels;
- online matching runners, idle count ≥ `min_idle`, busy fraction ≤ `max_utilization`.

Limitations:

- Enterprise-level runner groups use different endpoints and are not implemented.
- Runner inventory proves labels and visibility, not that a runner is free of secrets or safe for untrusted code. Trust is enforced by group ACLs, repository permissions, environment approvals, and network isolation.
- ARC/scale-to-zero runners need a trusted capacity snapshot; the router does not manage autoscaling.

## Workflow evaluation behavior

Verified from GitHub documentation:

- Configuration variables are exposed through the `vars` context at organization, repository, and environment levels.
- Precedence is environment > repository > organization. A same-named repository or environment variable shadows the organization variable.
- Variables are used when GitHub prepares/evaluates a job; a variable change is not a command to an already running job.
- GitHub does not document redirecting an already queued job to a different runner after its `runs-on` labels were evaluated. There is no documented API to requeue or migrate queued jobs.
- Changing a selector changes future job evaluations. Jobs already queued may still wait for the old labels; there is **no automatic queued-job failover**.
- All jobs referencing the same variable observe the same value at their own evaluation time; they may observe different values if a change occurs between evaluations.

Publisher implications:

- Publish at a low frequency with cooldowns to avoid churn.
- Do not cancel running workflows or rerun jobs just to apply a selector.
- Required status check names do not change when only the runner label changes, so branch protection remains valid.
- The preflight rejects repository-level shadows only for the configured route repositories. Environment-level shadows cannot be enumerated generically; audit them separately. If an environment variable with the same name exists, jobs in that environment will ignore the router. Use distinct variable names for environment-scoped overrides.

## Publisher conflict model

GitHub's PATCH variable endpoint has no ETag/conditional-write parameter. The router therefore:

1. verifies scope and shadows;
2. reads the current value and expected value;
3. compares with the last verified active value and any pending intent;
4. PATCHes;
5. reads back the value and repository list;
6. records the active selector or leaves a recoverable intent.

If another writer changes the variable between the final read and PATCH, the router's write can win and the last writer wins. The next cycle detects the out-of-band value as a conflict and stops publishing until an operator reconciles it. Use exclusive ownership and separate credentials per router instance.

## Snapshot and metrics trust

- Snapshot files must be written atomically, with a stable identity and the exact current period.
- The service enforces a maximum age and maximum file size, rejects non-finite numbers and duplicate keys, and never treats a missing file/field as zero.
- `pending_path` is an optional legacy overlay and requires `collect_jobs: false`; using both would double count queued/in-flight work.
- The job collector and `pending_path` overlay are additive to reported billing only for pending/unreported work. Completed jobs are not added again.
- The job collector is bounded and idempotent; reruns are distinct attempts. Unknown/incomplete coverage is an error, never zero.
- Metrics are optional, trusted, and discarded as a whole if malformed or stale. They cannot increase capacity; they only change forecasts, queue ceilings, estimated cost, and strategy ranking.

All prices and free allowances in this document are research notes, not contractual values. Provider terms control billing.
