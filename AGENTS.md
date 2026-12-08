# AGENTS.md

Guidance for coding agents and maintainers. Keep changes lightweight, deterministic, and safe for a service that can spend money and change CI routing.

## Non-negotiables

- Preserve the dependency-free Python architecture. Do not add a web framework, Redis, PostgreSQL, or an ORM without a demonstrated operational need.
- Dry-run is the default. Any change touching `router/service.py` publication must keep apply explicit and fail closed.
- Never log or commit credentials, authorization headers, webhook URLs, `.env` files, or production snapshots.
- Do not call vendor billing APIs that are not documented. Do not assume a billing API exists.
- Do not run live provider integration tests, create cloud resources, modify production variables, or enable paid services from CI.
- Keep untrusted workloads away from persistent/privileged runners. Do not weaken `audience` checks without a security review and tests.
- Update tests and documentation with behavior changes.

## Architecture boundaries

- `router/config.py`: strict input validation, periods, environment checks. No network.
- `router/providers.py`: HTTP, adapters, observations, inventory. Bounded timeouts/retries, no hidden zero-defaults.
- `router/policy.py`: pure-ish decisions, account allocation, costs. No network; keep it testable with in-memory state.
- `router/state.py`: SQLite migrations, lock, durable intent. Migrations are additive.
- `router/service.py`: orchestration and publishing. Avoid growing business logic here.
- `runner_router.py`: legacy dry-run CLI. Keep it working; publishing is retired.

## Coding conventions

- Standard library only at runtime.
- Python 3.11+.
- Prefer explicit `ValueError`/`OSError` raises over broad catches. Catch only where recovery or user-facing degradation is defined.
- Use `Decimal` for money/minutes; never floats in policy.
- Validate shapes before attribute access. Unknown usage/SKU/data is an error, never zero.
- Keep secrets out of exception messages and logs. Log type/status, not bodies.
- Add a test for every new rejection path, fallback, rollover, or dedupe rule.
- Keep JSON config strict: reject unknown fields and duplicate keys.
- Do not add shell execution to the runtime. Snapshot collection is external and trusted.
- Container must remain non-root, read-only root FS compatible, and multi-arch buildable.

## CI cost conventions

Keep hosted CI cheap and meaningful:

1. Run a single fast Python job first (compile, config validation, unit tests). Do not add a Python version matrix unless a compatibility issue requires it.
2. Use one OS (`ubuntu-latest`) for normal checks. Do not expand matrices for speed.
3. Avoid duplicate validation of the same commit: the push workflow runs on `main`; pull requests validate the PR. Do not add a second identical workflow.
4. Use `concurrency` with cancel-in-progress for superseded runs.
5. Run Docker build/validation in a separate job after the fast tests. Cache layers; do not build multi-arch images on every PR.
6. Expensive platform/emulator builds belong in a manual `workflow_dispatch` job or a dedicated ARM runner, not the required PR path.
7. Do not add checks that always pass or duplicate an existing required check. Keep required check names stable; branch protection depends on them.
8. Change detection is acceptable for optional Docker-specific checks, but the required unit/config checks must always run.
9. Mocks are mandatory for provider APIs. Live tests must be opt-in (`ROUTER_LIVE_TESTS=1` or equivalent), read-only, use a dedicated staging account, and never modify production variables.
10. If you add a test that sleeps or polls, replace it with a deterministic mock/clock. No network waits in unit tests.

## Validation before handoff

```sh
python3 -m compileall -q runner_router.py router tests
python3 -m router.service validate --config examples/service.json
python3 -m unittest discover -s tests -v
docker build -t router:local .
docker compose config --quiet
```

Run a local compose smoke test when changing the Dockerfile/Compose/state:

- remove any old volume and temp DB;
- start in dry-run with a complete example config;
- wait for health; inspect `docker inspect` and logs;
- stop with SIGTERM, restart, check health and active state recovery;
- never enable apply against a real organization from a test.

Migrations or publisher changes require an explicit restart-recovery test using a mocked API.

## Provider adapter checklist

- Cite official documentation and mark unverified behavior as experimental.
- Define identity, billing period, free allowance, architecture labels, freshness, and error behavior.
- Use `HTTP` for timeouts, redirects disabled, body limits, rate limits, and backoff.
- Fetch shared account usage once per cycle; do not duplicate calls per route.
- Return `Observation`; do not interpret missing fields as zero.
- Add deterministic tests for malformed data, stale data, rate limits, incomplete coverage, and unknown SKUs.
- For job collectors: bound lookback/pagination, checkpoint scanned run attempts, make retries idempotent, and never add completed jobs on top of billing.
- For subprocess collectors: explicit argument lists, `shell=False`, bounded output, a timeout, token on stdin (never argv), a private home, and a documented fallback. Pin or vet installers.
- Document whether the adapter is implemented, experimental, or planned.

## Policy and accounting conventions

- Money and minutes use `Decimal`, never floats.
- Every rejection, fallback, rollover, dedupe, and recovery path gets a test.
- `quota-first`, `priority`, `lowest-cost`, and `performance` must remain deterministic; ties keep configured order.
- Savings are labelled estimated unless they come from verified reported billing.
- Dry-run state must stay separate from verified apply state.
- Runtime overrides are validated SQLite writes and must not bypass eligibility, trust, or budgets.
- `router-blocked` is reserved and cannot be a provider label.

## Security review triggers

Request an independent review for changes involving:

- trust audience, self-hosted groups, repository scope, or token separation;
- publication, expected-value checks, intent recovery, or conflict handling;
- billing/source interpretation or budget fail-open behavior;
- snapshot/metric trust and external process execution;
- Docker privileges, mounts, or network access.
