# GitHub Actions Router

**Use your included CI minutes first. Switch to alternative runners when your policy calls for it.**

A provider-agnostic, cost-aware routing project for GitHub Actions, designed to help teams balance CI spending, runner capacity and infrastructure ownership.

> **Early development:** The initial Python implementation is under review in [PR #1](https://github.com/Skulldorom/github-actions-router/pull/1). No production-ready release is available yet.

## How it works

The proposed router evaluates providers in your configured priority order and publishes the selected runner labels to an organization-level GitHub Actions variable.

```mermaid
flowchart TD
    A[Evaluate runner policy] --> B{GitHub allowance available?}
    B -->|Yes| C[GitHub-hosted]
    B -->|No| D{Self-hosted capacity available?}
    D -->|Yes| E[Self-hosted]
    D -->|No| F{Third-party budget available?}
    F -->|Yes| G[Third-party runner]
    F -->|No| H[No eligible provider - alert required]
```

This is one example policy; provider order is configurable.

## Features and roadmap

| Capability | Status |
|---|---|
| Priority-based routing and AMD64/ARM64 policies | Initial implementation in PR #1 |
| GitHub billing observations and usage buffers | Initial implementation in PR #1 |
| Persistent self-hosted runner inventory | Initial implementation in PR #1 |
| Dry-run and opt-in variable publishing | Initial implementation in PR #1 |
| Generic third-party usage snapshots | Initial implementation in PR #1 |
| Ubicloud, Blacksmith and Sengi native collectors | Planned |
| Coolify ephemeral runner capacity integration | Planned |
| Automated scheduling, notifications and repository overrides | Planned |

## Intended usage

Consumer workflows will select runners using a JSON-array organization variable:

```yaml
runs-on: ${{ fromJSON(vars.CI_RUNNER_AMD64) }}
```

The initial implementation uses Python 3.11+ and has no external runtime dependencies. See [the development branch documentation](https://github.com/Skulldorom/github-actions-router/blob/feat/router-core/README.md) for configuration, examples and testing instructions.

## Security and limitations

Routing decisions are advisory, not hard billing caps. Usage reports may lag; queued and running jobs are not automatically migrated. If no provider qualifies, the prototype exits without changing the existing variable. Separate enforcement is needed to stop spending. Keep credentials in a trusted management environment and never expose persistent runners or production secrets to untrusted pull requests.

## Contributing

Issues and pull requests are welcome. Provider integrations should be independently testable, use least-privilege credentials and reject stale or unknown usage rather than assume it is zero.
