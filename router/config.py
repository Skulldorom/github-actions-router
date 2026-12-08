"""Service configuration and billing period arithmetic."""
import calendar
import datetime as dt
import json
import os
import re
from pathlib import Path

from runner_router import UTC, number, timestamp

IDENT = r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}"
ORG = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
REPO = ORG + r"/[A-Za-z0-9_.-]{1,100}"
VAR = r"[A-Z_][A-Z0-9_]{0,99}"
LABEL = r"[A-Za-z0-9][A-Za-z0-9_.:+@ /=-]{0,127}"


def require(condition):
    if not condition:
        raise ValueError("invalid configuration or data")


def matches(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def fields(obj, allowed):
    require(isinstance(obj, dict) and obj.keys() <= set(allowed.split()))


def integer(value, low, high):
    require(type(value) is int and low <= value <= high)
    return value


def quantity(value):
    n = number(value)
    require(n <= 10**12)
    return n


def fraction(value):
    n = quantity(value)
    require(n <= 1)
    return n


def strings(values, pattern):
    require(isinstance(values, list) and 0 < len(values) <= 100
            and all(matches(pattern, x) for x in values)
            and len({x.lower() for x in values}) == len(values))


def period(spec, now):
    now = now.astimezone(UTC)
    if "days" in spec:
        anchor = timestamp(spec["anchor"]).astimezone(UTC)
        length = dt.timedelta(days=spec["days"])
        start = anchor + ((now - anchor) // length) * length
        return start, start + length
    day = spec.get("day", 1)
    start = now.replace(day=day, hour=0, minute=0, second=0, microsecond=0)
    if now < start:
        start = (start - dt.timedelta(days=day)).replace(day=day)
    return start, start + dt.timedelta(days=calendar.monthrange(start.year, start.month)[1])


def decode(text):
    def unique(pairs):
        result = dict(pairs)
        require(len(result) == len(pairs))
        return result
    def invalid(_):
        raise ValueError("nonfinite JSON number")
    return json.loads(text, object_pairs_hook=unique, parse_constant=invalid)


def load(path, max_bytes=8 * 1024 * 1024):
    with Path(path).open("rb") as f:
        data = f.read(max_bytes + 1)
    require(len(data) <= max_bytes)
    return decode(data)


def validate(c):
    fields(c, "version accounts providers routes retention_days notification_seconds warning_fraction summary_days")
    require(type(c['version']) is int and c['version'] == 2)
    accounts, providers, routes = c['accounts'], c['providers'], c['routes']
    for mapping in (accounts, providers):
        require(isinstance(mapping, dict) and 0 < len(mapping) <= 100)
        strings(list(mapping), IDENT)
    require(isinstance(routes, list) and 0 < len(routes) <= 100)
    identities = set()
    for a in accounts.values():
        fields(a, "source owner identity period max_age free_minutes free_usd paid_usd reserve_minutes reserve_usd sku_classes path manual token_env organizations pending_path collect_jobs job_lookback_days job_request_budget billing_lag_days coverage_policy coverage_reserve_usd repo_refresh_seconds unknown_job_seconds require_job_coverage organization cli timeout snapshot_fallback")
        source = a['source']
        require(source in ('github-org', 'github-enterprise', 'snapshot', 'manual', 'blacksmith-cli'))
        identity = a['owner'] if source.startswith('github-') else a['identity']
        require(matches(ORG if source.startswith('github-') else IDENT, identity))
        key = ('github' if source.startswith('github-') else 'external', identity.lower())
        require(key not in identities)
        identities.add(key)
        spec = a.get('period', {})
        fields(spec, 'day days anchor')
        if 'days' in spec:
            require(spec.keys() == {'days', 'anchor'})
            integer(spec['days'], 1, 366)
            timestamp(spec['anchor'])
        else:
            integer(spec.get('day', 1), 1, 28)
            require('anchor' not in spec)
        integer(a.get('max_age', 900), 1, 86400 * 31)
        for key in ('free_minutes', 'free_usd', 'paid_usd', 'reserve_minutes', 'reserve_usd'):
            if key in a:
                quantity(a[key])
        require(not ('free_minutes' in a and 'free_usd' in a))
        if source.startswith('github-'):
            require('identity' not in a)
            require(spec.get('day', 1) == 1 and 'days' not in spec and 'free_minutes' not in a)
            require('reserve_usd' in a and quantity(a['reserve_usd']) > 0)
            require(isinstance(a['sku_classes'], dict) and a['sku_classes'])
            require(all(isinstance(k, str) and k and v in ('included', 'paid')
                        for k, v in a['sku_classes'].items()))
            require(matches(VAR, a.get('token_env', 'ROUTER_BILLING_TOKEN')))
            if 'pending_path' in a:
                require(isinstance(a['pending_path'], str) and bool(a['pending_path']))
                # The legacy overlay and autonomous job estimates both model
                # pending work; never add both and double count it.
                require(a.get('collect_jobs', True) is False)
            integer(a.get('job_lookback_days', 2), 1, 31)
            integer(a.get('job_request_budget', 300), 10, 5000)
            integer(a.get('repo_refresh_seconds', 3600), 60, 86400)
            integer(a.get('unknown_job_seconds', 3600), 60, 86400)
            integer(a.get('billing_lag_days', 2), 0, 7)
            require(a.get('coverage_policy', 'fail') in ('fail', 'reserve'))
            if a.get('coverage_policy') == 'reserve':
                require(a.get('collect_jobs', True) and not a.get('require_job_coverage'))
                require(quantity(a.get('coverage_reserve_usd', 0)) > 0)
            elif 'coverage_reserve_usd' in a:
                require(quantity(a['coverage_reserve_usd']) == 0)
            for flag in ('collect_jobs', 'require_job_coverage'):
                if flag in a:
                    require(type(a[flag]) is bool)
            if a.get('require_job_coverage'):
                require(a.get('collect_jobs', True))
            if source == 'github-enterprise':
                strings(a['organizations'], ORG)
        elif source == 'blacksmith-cli':
            require(isinstance(a['identity'], str) and matches(IDENT, a['identity']))
            require(isinstance(a.get('organization'), str) and matches(ORG, a['organization']))
            require(isinstance(a.get('cli', 'blacksmith'), str) and 0 < len(a['cli']) <= 200)
            integer(a.get('timeout', 60), 1, 300)
            if 'snapshot_fallback' in a:
                require(isinstance(a['snapshot_fallback'], str) and bool(a['snapshot_fallback']))
        elif source == 'snapshot':
            require(isinstance(a['path'], str) and bool(a['path']))
        else:
            require(isinstance(a['manual'], dict))
    # One billing identity may not be covered by two accounts: enterprise and
    # organization accounts can overlap, which would double count usage.
    covered = {}
    for name, a in accounts.items():
        if a['source'] == 'github-org':
            orgs = [a['owner']]
        elif a['source'] == 'github-enterprise':
            orgs = a['organizations']
        else:
            continue
        for org in orgs:
            require(org.lower() not in covered)
            covered[org.lower()] = name
    for p in providers.values():
        fields(p, 'account kind architecture os labels workloads rate quantum minimum duration multiplier free_eligible sku rounding trusted privileged allow_untrusted group group_id min_idle max_utilization max_queue')
        require(p['account'] in accounts and p['kind'] in ('hosted', 'persistent', 'ephemeral'))
        require(p['architecture'] in ('amd64', 'arm64') and p['os'] in ('linux', 'windows', 'macos'))
        strings(p['labels'], LABEL)
        require('router-blocked' not in {label.lower() for label in p['labels']})
        strings(p['workloads'], IDENT)
        quantity(p['rate'])
        require(0 < quantity(p.get('duration', 60)) <= 86400)
        require(quantity(p.get('multiplier', 1)) > 0)
        integer(p.get('quantum', 60), 1, 3600)
        require(p.get('rounding', 'up') in ('up', 'nearest'))
        integer(p.get('minimum', 0), 0, 86400)
        if accounts[p['account']]['source'].startswith('github-') and p['kind'] == 'hosted':
            require(p['sku'] in accounts[p['account']]['sku_classes'] and quantity(p['rate']) > 0)
            # The GitHub SKU class decides the pool; the flag would be ignored.
            require('free_eligible' not in p)
        require('group' not in p or p['kind'] == 'persistent')
        for flag in ('free_eligible', 'trusted', 'privileged', 'allow_untrusted'):
            if flag in p:
                require(type(p[flag]) is bool)
        require(not (p.get('privileged') and p.get('allow_untrusted')))
        if p['kind'] == 'persistent':
            require(matches(LABEL, p['group']) and not p.get('allow_untrusted'))
            require({'self-hosted', p['os'], 'x64' if p['architecture'] == 'amd64' else 'arm64'}
                    <= {label.lower() for label in p['labels']})
            integer(p['group_id'], 1, 2**63 - 1)
            integer(p.get('min_idle', 1), 1, 10000)
            fraction(p.get('max_utilization', '0.8'))
        if 'max_queue' in p:
            integer(p['max_queue'], 0, 100000)
    keys = set()
    for r in routes:
        fields(r, 'org variable repositories architecture os workload providers strategy audience demand_jobs cooldown hysteresis exhaustion initial_value baseline override free_recovery recovery_grace queue_penalty workflows')
        require(matches(ORG, r['org']) and matches(VAR, r['variable']) and not r['variable'].startswith('GITHUB_'))
        key = (r['org'].lower(), r['variable'])
        require(key not in keys)
        keys.add(key)
        strings(r['repositories'], REPO)
        require(all(x.split('/')[0].lower() == key[0] for x in r['repositories']))
        if 'workflows' in r:
            require(isinstance(r['workflows'], list) and 0 < len(r['workflows']) <= 100
                    and all(isinstance(x, str) and 0 < len(x) <= 200 for x in r['workflows'])
                    and len({x.lower() for x in r['workflows']}) == len(r['workflows']))
        require(r['architecture'] in ('amd64', 'arm64') and r.get('os', 'linux') in ('linux', 'windows', 'macos'))
        require(matches(IDENT, r['workload']))
        strings(r['providers'], IDENT)
        require(all(p in providers for p in r['providers']))
        for name in r['providers']:
            a = accounts[providers[name]['account']]
            if a['source'] == 'github-org':
                require(a['owner'].lower() == key[0])
            if a['source'] == 'github-enterprise':
                require(key[0] in {org.lower() for org in a['organizations']})
                require(not any(x['source'] == 'github-org' and x['owner'].lower() == key[0] for x in accounts.values()))
        require(r.get('override') is None or r['override'] in r['providers'])
        require(r.get('baseline') is None or r['baseline'] in r['providers'])
        require(r.get('audience', 'untrusted') in ('untrusted', 'trusted', 'privileged'))
        require(r.get('strategy', 'quota-first') in ('priority', 'quota-first', 'lowest-cost', 'performance'))
        require(r.get('exhaustion', 'block') in ('block', 'hold'))
        if 'free_recovery' in r:
            require(type(r['free_recovery']) is bool)
        integer(r.get('recovery_grace', 300), 0, 86400)
        quantity(r.get('queue_penalty', '0.5'))
        integer(r.get('demand_jobs', 1), 1, 100000)
        integer(r.get('cooldown', 900), 0, 86400 * 7)
        fraction(r.get('hysteresis', '0.1'))
        if 'initial_value' in r:
            require(isinstance(r['initial_value'], str) and len(r['initial_value']) <= 4096)
    integer(c.get('retention_days', 60), 1, 730)
    integer(c.get('notification_seconds', 3600), 60, 86400 * 7)
    fraction(c.get('warning_fraction', '0.8'))
    require(c.get('summary_days', 0) in (0, 1, 7))
    return c


def validate_environment(config, apply):
    readers = {os.getenv('ROUTER_READ_TOKEN')}
    for a in config['accounts'].values():
        if a['source'].startswith('github-'):
            token = os.getenv(a.get('token_env', 'ROUTER_BILLING_TOKEN'))
            require(bool(token))
            readers.add(token)
    if any(p['kind'] == 'persistent' for p in config['providers'].values()):
        require(bool(os.getenv('ROUTER_READ_TOKEN')))
    if apply:
        writer = os.getenv('ROUTER_WRITE_TOKEN')
        require(bool(writer) and writer not in readers)
        require(all('initial_value' in r for r in config['routes']))
        for a in config['accounts'].values():
            if a['source'] == 'snapshot':
                require(Path(a['path']).is_file())
            if a['source'] == 'blacksmith-cli' and a.get('snapshot_fallback'):
                require(Path(a['snapshot_fallback']).is_file())
            if a['source'].startswith('github-') and a.get('pending_path'):
                require(Path(a['pending_path']).is_file())
