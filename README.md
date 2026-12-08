# GitHub Actions Router

A dependency-free Python 3.11+ routing prototype for GitHub-hosted, self-hosted and third-party runners. Runs as a CLI or from a trusted scheduler; no server required.

## Quick start

```sh
uv run --no-project python runner_router.py --config examples/config.json --refresh-github
python -m unittest discover -s tests -v
```

Copy the example configuration, set your organization, verify all billing SKU multipliers against your billing plan, and configure labels and limits. Set ROUTER_READ_TOKEN with access to organization billing and self-hosted runner inventory. GitHub billing quantities are weighted using explicit SKU mappings; unknown minute SKUs reject that provider rather than silently undercounting. Billing data can lag; reserve minutes for in-flight jobs and release workloads. Check the organization's billing cycle (the prototype assumes UTC calendar months).

The CLI is dry-run by default. For third-party providers supply a JSON snapshot file via --snapshots from a trusted collector. Example shape:

```json
{"third-party":{"period":"2026-12","observed_at":"2026-12-08T10:00:00+00:00","available":true,"used_minutes":100,"used_usd":"0.25"}}
```

Each enabled provider is considered in configuration order; stale, missing, exhausted or unavailable observations are rejected. For persistent self-hosted runners, live matching online idle runners are counted. Organization inventory does not prove repository access; restrict labels and runner groups to intended repositories. Scale-to-zero ephemeral runners need an external capacity adapter (not included). Paid and free tiers can be separate policy entries but must share the same account usage source and appropriate limits.

## Applying a decision

Create organization variables CI_RUNNER_AMD64 and CI_RUNNER_ARM64 scoped to selected trusted repositories; initialize their values to JSON arrays, e.g. ["ubuntu-latest"]. Use a separate ROUTER_WRITE_TOKEN with organization Variables write permission. The CLI only updates existing selected-scope variables, with explicit --apply. Keep credentials in a trusted private management repository or external scheduler, never in a public PR workflow. Run one scheduler per target variable and serialize invocations.

In consumer workflows:

```yaml
runs-on: ${{ fromJSON(vars.CI_RUNNER_AMD64) }}
```

Use hardcoded GitHub labels for release/deployment/control-plane jobs. Never route untrusted PRs to persistent runners or runners with production secrets. Runner selection changes future workflow runs only. There is no automatic requeue or per-job reservation.

Exit 2 means no eligible provider; the CLI leaves existing variables unchanged. **This is not a hard spending stop:** stop new jobs separately or use provider-enforced limits. Exit 1 means configuration/API failure. Alert on either exit. Verify runner permissions and current API behavior before enabling writes.

## Scope

Implemented: policy selection, architecture filtering, safe manual override, usage freshness and budget buffers, GitHub billing and persistent runner inventory, opt-in variable publishing, generic external snapshot interface.

Not implemented: native vendor billing collectors (Ubicloud, Blacksmith, Sengi), Discord alerts, scheduled deployment, hard budget enforcement, repository overrides, ephemeral capacity integration or live integration validation. See official GitHub REST documentation for [billing](https://docs.github.com/en/rest/billing/usage), [variables](https://docs.github.com/en/rest/actions/variables) and [runners](https://docs.github.com/en/rest/actions/self-hosted-runners).
