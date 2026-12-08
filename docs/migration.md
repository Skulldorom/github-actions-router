# Migration from static labels

This guide moves an organization from hard-coded `runs-on` labels (GitHub-hosted or Blacksmith) to the router without a risky big-bang cutover.

## 0. Decide what must stay static

Keep these on explicit, trusted labels and do not route them through a shared variable:

- releases, publishing, deployments;
- anything with production credentials or cloud roles;
- privileged self-hosted or persistent infrastructure;
- workflows triggered by `pull_request_target`;
- jobs that must run on a specific OS/architecture for compliance reasons (you can still use a dedicated, audited route).

## 1. Inventory and classify

For every job, record its current label, OS, architecture, typical duration, and trust level. Classify into workloads:

| Workload | Typical jobs |
| --- | --- |
| `light` | lint, format, release metadata/classification, PR label validation |
| `standard` | unit tests, ordinary CI, type checks, builds |
| `heavy` | Playwright, integration/E2E, large compiles, expensive matrices |
| `docker-amd64` | Docker build/publish on x64 |
| `docker-arm64` | Docker build/publish on ARM64 |

Add your own classes if needed; they are just strings shared by routes and providers.

## 2. Build provider entries

Map each current label to a provider. Example for an organization currently on GitHub-hosted and Blacksmith:

```json
"github-amd64": {
  "account": "github-team", "kind": "hosted", "architecture": "amd64", "os": "linux",
  "labels": ["ubuntu-latest"], "workloads": ["light", "standard", "heavy"],
  "rate": "0.006", "sku": "actions_linux", "duration": 240,
  "allow_untrusted": true
},
"blacksmith-amd64": {
  "account": "blacksmith", "kind": "hosted", "architecture": "amd64", "os": "linux",
  "labels": ["blacksmith-2vcpu-ubuntu-2404"], "workloads": ["standard", "heavy"],
  "rate": "0.004", "duration": 200, "quantum": 60, "rounding": "nearest"
}
```

Use the current static label as the route's `initial_value`, so the first apply is a no-op. Configure `rate`, `quantum`, `minimum`, and `rounding` from current provider documentation, not from this example.

## 3. Create accounts and budgets

- GitHub: `source: "github-org"`, `owner`, included compute amount for your plan (`free_usd`), paid ceiling (`paid_usd`), reserve (`reserve_usd`), and every SKU you use in `sku_classes`. Keep `collect_jobs` enabled to estimate queued/running work. Decide coverage policy explicitly: `coverage_policy: "fail"` (default) blocks when job reads are incomplete; `"reserve"` with `coverage_reserve_usd` keeps routing with a conservative payable reserve. Tune `billing_lag_days` to the plan's observed delay and set `workflows` on routes you want attributed precisely.
- Blacksmith: prefer `source: "blacksmith-cli"` with `organization`, `token_env`, and an optional `snapshot_fallback`; use `source: "snapshot"` for Ubicloud/Sengi or when the CLI is unavailable.
- `pending_path` remains optional for GitHub when an external trusted collector should overlay queued/in-flight work instead.

Start with a deliberately small `paid_usd` and a large reserve in staging. Remember: these are advisory. Set provider-native budgets and spending limits too.

## 4. Create organization variables

For each route, create an organization variable with `selected` visibility and exactly the repositories that should consume it:

```text
CI_RUNNER_LIGHT         ["ubuntu-latest"]
CI_RUNNER_STANDARD      ["ubuntu-latest"]
CI_RUNNER_HEAVY         ["ubuntu-latest"]
CI_RUNNER_DOCKER_AMD64  ["ubuntu-latest"]
CI_RUNNER_DOCKER_ARM64  ["ubuntu-24.04-arm"]
```

Existing architecture-based variables (`CI_RUNNER_AMD64`, `CI_RUNNER_ARM64`) are valid names; keep them and add workload-specific variables as needed. The publisher requires exact pre-existing variables and does not create them.

Remove same-named repository variables in those repositories. Audit environment variables with the same names; they override organization variables and are not automatically detectable.

## 5. Dry-run onboarding

```sh
ROUTER_APPLY=0 python3 -m router.service serve --config config.json --db /data/router.sqlite3
```

Run for several days, including:

- a normal CI day;
- a heavy/Playwright day;
- a weekend or low-activity period;
- a billing period boundary if possible.

Review:

- `decision` events: provider, rejected reasons, estimated cost;
- account status: fresh vs stale, source class, pending overlay;
- whether the route would have switched unnecessarily;
- cooldowns/hysteresis.

## 6. Add consumer guards and switch jobs

Add the guard from the README to workflows that must fail fast when routing is blocked. Switch one workload class at a time:

```yaml
runs-on: ${{ fromJSON(vars.CI_RUNNER_STANDARD) }}
```

Keep job names unchanged. Do not rename required checks during migration. Commit the workflow change and let existing jobs finish; do not cancel runs just to test routing.

Release/deploy jobs stay on their static trusted labels.

### SQLite upgrade

Back up the database before starting the new version. Schema 5 normalizes legacy GitHub job IDs, deduplicates rows for the same attempt, and rebuilds scan inventory and checkpoints. The first dry-run after upgrade can report partial coverage while scanning. Financial job rows are not discarded by history retention; monitor database growth.

## 7. Enable apply

1. Confirm the route's `initial_value` equals the current variable exactly (JSON-equivalent, e.g. compact or spaced arrays are normalized for comparison).
2. Confirm `ROUTER_WRITE_TOKEN` is distinct from read/billing tokens and has only variable-management permissions.
3. Set `ROUTER_APPLY=1`, deploy, and watch the first cycle.
4. Verify the variable value, selected repositories, and a newly scheduled workflow.
5. Confirm branch protection still sees the expected check names.

## 8. Enable paid providers gradually

Start with free allowances only (`rate` still set; paid ceiling small). Add paid capacity after:

- observed durations are stable;
- pending overlay is trusted;
- provider-native budgets are set;
- fallback behavior has been tested with a staging account that is artificially exhausted.

## 9. Rollback

Safe rollback options, in order:

1. Set `ROUTER_APPLY=0`; the current selector stays until changed manually.
2. Set routes to `exhaustion: "hold"` if you want a no-write behavior on exhaustion.
3. Manually set organization variables back to static labels and remove `fromJSON` from workflows.
4. Stop the service and restore the last SQLite backup only if state is corrupt; state loss does not change GitHub selectors, but it loses cooldown/accounting history.

Do not delete organization variables while consumer workflows still reference them; an empty `vars` value causes `fromJSON` to fail. Roll back workflows and variables together.

## 10. Verify

- A new workflow run dispatches to the expected runner.
- A queued job is not expected to move when the variable changes.
- An exhausted account produces a blocked selector (or hold) and the guard fails the job quickly.
- Switching does not cancel running jobs or rename required checks.
- Discord alerts and health are visible in Coolify.
- Backup/restore was rehearsed.
