# Security model

## Non-negotiable rules

- The organization variable is a routing hint, not a security boundary and not a spending limit.
- Untrusted pull-request code must never reach persistent or privileged self-hosted runners or production credentials.
- Billing, read, and write credentials are separate; the writer is never used for reads and never equals a reader.
- Never log tokens, authorization headers, webhook URLs, variable values containing secrets, or full provider responses.
- Never commit `.env`, snapshots containing account data, or database backups with production selectors without review.

## Trust zones

```text
untrusted PR workflow
  | may edit runs-on and workflow steps
  v
organization variable selector ---> runner label/group
  |                                 |
  | routing only                    +--> persistent runner: secrets, prod network
  |                                 +--> hosted/ephemeral: isolated
  v
router (trusted control plane)
  | read/billing/write tokens, config, snapshots
  v
GitHub API / SQLite / Discord
```

Controls that must exist **outside** this service:

- repository permissions and branch protection;
- environment protection rules and required reviewers;
- runner-group repository access and workflow restrictions;
- network isolation, ephemeral runner lifecycle, and secret scoping;
- GitHub/account budgets and provider spending limits.

This service can refuse to select risky providers, but it cannot stop a modified workflow from requesting any label/group that GitHub permits. A public repository's PR can change `runs-on`; only runner-group ACLs, environment rules, and permissions prevent access.

## Credential permissions

| Credential | Minimum permissions |
| --- | --- |
| Read | Organization self-hosted runners read, runner groups read, repository Actions variables read (shadow checks). |
| Billing | Classic PAT: organization admin/billing access to read billing usage. Fine-grained PATs are not accepted by the billing usage API. Enterprise billing needs enterprise admin/billing-manager access. |
| Write | Organization Actions variables read/write; repository metadata/contents read for scope and shadow checks. Do not grant repository write, workflow write, or admin beyond what variable management requires. |

Use organization-owned machine credentials, rotate on personnel changes, and scope tokens to the smallest organization/enterprise set. Do not reuse a human's CLI session token.

## Publisher safety

- Apply is explicit: `--apply` or `ROUTER_APPLY=1`. Dry-run is default and makes no write calls.
- Dry-run tracking uses a separate `simulated` table. It never reads or writes the verified `active` state used by apply mode.
- Variables must exist with `selected` visibility; `all` and `private` are rejected.
- Selected repositories must exactly match the route, including case-insensitive comparison; extras and omissions fail closed.
- Repository-level variables with the same name are rejected for every route repository because they override organization variables.
- The current value is compared with the last verified active value; an out-of-band value is a conflict, not something to overwrite.
- A write-ahead intent allows safe recovery after a crash or lost response.
- Selectors are compared structurally, so whitespace and JSON object-key order cannot trick the expected-value check.
- Runtime overrides are small transactional writes that do not take the publisher lock and cannot bypass eligibility, trust, budget, or publication checks.
- Read-back verification checks the value and selected repositories after PATCH.
- A single-host file lock prevents overlapping schedulers. Multiple containers on the same volume are also serialized.
- Cooldown and hysteresis reduce churn; switching only changes future job evaluation.

Residual risk: GitHub's PATCH endpoint has no conditional write. A determined concurrent writer can race the final read and PATCH. Own the variable exclusively; alert on conflicts and do not run two router instances against different volumes for the same variables.

## Accounting safety

- Unknown, malformed, stale, wrong-identity, or wrong-period data makes an account ineligible.
- Unknown Actions SKUs fail closed; SKUs must be explicitly classified `included` or `paid`.
- Missing usage is never zero.
- GitHub job collection is bounded, resumable, and idempotent; incomplete coverage is reported and fails closed by default. Pending jobs are persisted and survive restarts, polls, and rollover. They are excluded from pending totals only outside the configured lag with same-day, repository, and SKU billing evidence; this cannot prove per-job billing. Same-day billing is never treated as complete.
- Blacksmith CLI collection uses explicit arguments, `shell=False`, a minimal environment, a timeout, a bounded stdout pipe that kills oversize children at 4 MiB, one private `0700` home per account identity, and the token on stdin. Its estimated cost is pending exposure, never reported paid spend.
- Shared pools are allocated once per cycle across routes and organizations.
- The full forecast is charged to one pool; partial-credit optimism is not used.
- Reserves are held back; GitHub accounts require a positive USD/USD reserve.
- A live selector is reserved until its replacement is verified.
- Budgets are advisory forecasts and can be wrong when billing lags. Provider-native limits are authoritative.

## Untrusted workloads

- `audience: "untrusted"` rejects persistent runners unconditionally, rejects privileged runners, and rejects hosts without `allow_untrusted: true`.
- Persistent groups used by untrusted routes must not allow public repositories and must be visible only to the configured route repositories.
- Public repository PRs still control workflow labels. Do not register a public repository to a group that can reach secrets, private networks, production deploy keys, or cloud instance roles.
- Prefer isolated ephemeral runners per job for untrusted code, with no long-lived credentials and egress restrictions.
- Use `permissions: contents: read` in consumer workflows and avoid secrets in PR jobs.

## Self-hosted hardening

- One runner per job (ephemeral) for untrusted code; never a shared persistent runner.
- Restrict runner groups to explicit repositories; never "all repositories".
- Do not set `allows_public_repositories` for groups used by untrusted work.
- Keep deployment credentials in GitHub environments with required reviewers, not on runners reachable from PRs.
- Patch and monitor runner hosts; rotate registration tokens; isolate network egress.
- Treat `max_utilization`/`min_idle` as capacity controls, not security controls.

## Container security

- Non-root UID/GID 10001.
- Read-only root filesystem in Compose.
- All Linux capabilities dropped; `no-new-privileges`.
- No exposed ports.
- Only `/data` and the read-only config mount are writable.
- No runtime package installation; no third-party Python dependencies.
- The optional Blacksmith CLI is a separate build arg; it is not installed by default and runs only as UID 10001 with a private home.
- Health check reads local SQLite only.
- Secrets via environment; environment is still visible to the container runtime operator. Use a secrets manager where available.

For stricter deployments, pin the base image by digest, run on a dedicated host/namespace, add an egress allowlist for `api.github.com` and `discord.com`, and mount config/snapshots from a root-owned read-only path.

## Supply chain and updates

- Runtime has no pip dependencies.
- CI pins `actions/checkout` to a commit SHA and disables persisted credentials.
- The base image is a moving tag; pin a digest and rebuild regularly for security updates.
- Review changes to `router/providers.py` and `router/service.py` carefully: they contain all network, subprocess, and write paths.
- The optional Blacksmith installer is fetched during build and executes remote code as root. The build requires an explicit URL and SHA-256 and verifies the installer checksum first; there is no default URL. This does not pin binaries fetched by the script. The vendor bootstrap defaults to the moving `latest` channel; for reproducible builds use a vetted installer that verifies a fixed binary digest or a copied verified binary. It is disabled by default.
- Do not add an adapter that shells out to untrusted input or stores a token in a URL.

## Logging and notifications

- JSON logs contain identifiers and status only.
- HTTP failures log status class, never response bodies.
- Discord messages omit values, costs, tokens, and headers.
- The webhook URL is validated against Discord's host and never printed.
- Database stores usage/decision metadata and selectors; protect backups like CI configuration.
- If a token is exposed, revoke it, rotate all router credentials, inspect audit logs for variable writes and workflow runs, and re-run a dry-run cycle before re-enabling apply.

## Incident checklist

1. Set `ROUTER_APPLY=0` or stop the service.
2. Revoke/rotate affected tokens and the Discord webhook.
3. Read organization variables and repository scope; compare with the last verified active values and intent table.
4. Inspect `events` for switches, publish failures, conflicts, and unusual providers.
5. Check provider consoles for spend/anomalies; use provider-native limits immediately.
6. Fix config/permissions, run dry-run, then re-enable apply with a cooldown.
7. Document the incident and any changes to trust boundaries.

## Known security limitations

- Environment-level variables can shadow the organization selector; they cannot be enumerated generically.
- A public PR can request a different label than the router selected if GitHub permissions/group ACLs allow it.
- The router cannot verify that a self-hosted runner is clean, unprivileged, or secret-free; only labels, group visibility, and busy state.
- Snapshot and metrics producers are trusted; a compromised producer can misstate usage or capacity.
- No hard spending cap is enforced by this service.
- A narrow PATCH race with an external writer remains.
