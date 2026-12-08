"""Read-only collectors. Unknown, incomplete, and stale usage are not zero."""
import datetime as dt
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from decimal import Decimal

from runner_router import timestamp
from .config import decode, load, period, quantity, require

DATA_ERRORS = (OSError, KeyError, TypeError, ValueError, ArithmeticError)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class NotFound(OSError):
    pass


class HTTP:
    def __init__(self, stopping=None):
        self.opener = urllib.request.build_opener(NoRedirect())
        self.stopping = stopping
        self.blocked = {}

    def request(self, url, headers, method='GET', payload=None):
        host = urllib.parse.urlsplit(url).netloc
        credential = (host, headers.get('Authorization'))
        if max(self.blocked.get(host, 0), self.blocked.get(credential, 0)) > time.monotonic():
            raise OSError('rate limited')
        req = urllib.request.Request(url, headers=headers, method=method,
                                     data=None if payload is None else json.dumps(payload).encode())
        for attempt in range(3 if method == 'GET' else 1):
            if self.stopping and self.stopping.is_set():
                raise OSError('stopping')
            delay = 2 ** attempt
            try:
                with self.opener.open(req, timeout=8) as response:
                    body = response.read(16 * 1024 * 1024 + 1)
                    require(len(body) <= 16 * 1024 * 1024)
                    return decode(body) if body else None
            except urllib.error.HTTPError as e:
                with e:
                    remaining = e.headers.get('X-RateLimit-Remaining')
                    retry = e.headers.get('Retry-After')
                    if e.code == 429 or (e.code == 403 and (remaining == '0' or retry)):
                        reset = e.headers.get('X-RateLimit-Reset', '')
                        delay = max(1, int(retry)) if retry and retry.isdecimal() else 60
                        if remaining == '0' and reset.isdecimal():
                            delay = max(delay, int(reset) - time.time())
                        self.blocked[credential if remaining == '0' else host] = time.monotonic() + delay
                        raise OSError('rate limited') from None
                    if e.code == 404:
                        raise NotFound('HTTP 404') from None
                    if e.code not in (500, 502, 503, 504):
                        raise OSError(f'HTTP {e.code}') from None
            except OSError:
                pass
            if method != 'GET' or attempt == 2:
                raise OSError('request failed')
            if self.stopping:
                self.stopping.wait(delay)
            else:
                time.sleep(delay)


class GitHub:
    def __init__(self, http, token):
        self.http = http
        self.headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                        'X-GitHub-Api-Version': '2022-11-28', 'Content-Type': 'application/json',
                        'User-Agent': 'github-actions-router'}

    def request(self, path, method='GET', payload=None):
        return self.http.request('https://api.github.com' + path, self.headers, method, payload)

    def pages(self, path, key, extra=''):
        results = []
        for page in range(1, 51):
            data = self.request(f'{path}?per_page=100&page={page}{extra}')
            rows = data[key]
            require(isinstance(rows, list) and len(rows) <= 100)
            results.extend(rows)
            if len(rows) >= 100:
                continue
            require(type(data['total_count']) is int and len(results) == data['total_count'])
            return results
        raise ValueError('pagination limit')


@dataclass(frozen=True)
class Observation:
    start: dt.datetime
    end: dt.datetime
    at: dt.datetime
    source: str
    minutes: Decimal
    credits: Decimal
    paid: Decimal
    pending_minutes: Decimal
    pending_usd: Decimal
    pending_paid: Decimal
    available: bool


def from_snapshot(a, s, start, end, now):
    require(s['identity'] == a['identity'])
    at = timestamp(s['observed_at'])
    require(timestamp(s['period_start']) == start and timestamp(s['period_end']) == end)
    require(type(s['available']) is bool)
    require(start <= at < end and 0 <= (now - at).total_seconds() <= a.get('max_age', 900))
    source = 'manual' if a['source'] == 'manual' else s['source']
    require(source in ('manual', 'measured', 'estimated'))
    return Observation(start, end, at, source,
                       quantity(s['used_minutes'] if 'free_minutes' in a else s.get('used_minutes', 0)),
                       quantity(s['used_usd'] if 'free_usd' in a else s.get('used_usd', 0)),
                       quantity(s['paid_usd']),
                       quantity(s['pending_minutes'] if 'free_minutes' in a else s.get('pending_minutes', 0)),
                       quantity(s['pending_usd'] if 'free_usd' in a else s.get('pending_usd', 0)),
                       quantity(s['pending_paid_usd']), s['available'])


def github_observation(a, api, start, end, now):
    prefix = 'organizations' if a['source'] == 'github-org' else 'enterprises'
    data = api.request(f'/{prefix}/{a["owner"]}/settings/billing/usage?year={start.year}&month={start.month}')
    credits = paid = Decimal(0)
    require(isinstance(data['usageItems'], list))
    for row in data['usageItems']:
        require(isinstance(row['product'], str) and isinstance(row['unitType'], str))
        if row['product'].lower() != 'actions':
            continue
        unit = row['unitType'].lower()
        if unit not in ('minute', 'minutes'):
            continue  # Storage and other non-compute charges are outside this ledger.
        cls = a['sku_classes'][row['sku']]
        day = dt.date.fromisoformat(row['date'][:10])
        require(start.date() <= day <= now.date())
        gross, net = quantity(row['grossAmount']), quantity(row['netAmount'])
        require(net <= gross)
        if cls == 'included':
            credits += gross  # Conservative: unrelated discounts do not replenish the pool.
        paid += net
    pending = load(a['pending_path'])
    overlay = from_snapshot({'source': 'snapshot', 'identity': a['owner'], 'max_age': a.get('max_age', 900)},
                            pending, start, end, now)
    # The overlay contains only work not yet reflected in reported usage.
    return Observation(start, end, overlay.at, 'reported-plus-overlay', Decimal(0), credits,
                       paid, Decimal(0), overlay.pending_usd, overlay.pending_paid, overlay.available)


class Collectors:
    """One instance per poll. Failures are cached too, never reused next poll."""

    def __init__(self, http, adapters=None):
        self.http = http
        self.adapters = {'snapshot': self.snapshot, 'manual': self.snapshot,
                         'github-org': self.github, 'github-enterprise': self.github}
        self.adapters.update(adapters or {})
        self.cache = {}

    def snapshot(self, a, start, end, now):
        s = a['manual'] if a['source'] == 'manual' else load(a['path'])
        return from_snapshot(a, s, start, end, now)

    def github(self, a, start, end, now):
        api = GitHub(self.http, os.environ[a.get('token_env', 'ROUTER_BILLING_TOKEN')])
        return github_observation(a, api, start, end, now)

    def collect(self, account, a, now):
        if account not in self.cache:
            start, end = period(a.get('period', {}), now)
            try:
                self.cache[account] = self.adapters[a['source']](a, start, end, now)
            except DATA_ERRORS as exc:
                self.cache[account] = 'invalid-or-stale' if isinstance(exc, (KeyError, ValueError, TypeError, ArithmeticError)) else 'unreachable'
        return self.cache[account]

    def pages(self, api, path, key, extra=''):
        index = (path, key, extra)
        if index not in self.cache:
            try:
                self.cache[index] = api.pages(path, key, extra)
            except DATA_ERRORS:
                self.cache[index] = None
        if self.cache[index] is None:
            raise ValueError('inventory unavailable')
        return self.cache[index]

    def capacity(self, route, provider):
        if provider['kind'] != 'persistent':
            return True
        api = GitHub(self.http, os.environ['ROUTER_READ_TOKEN'])
        root = f'/orgs/{route["org"]}/actions/runner-groups'
        gid = provider['group_id']
        for repo in route['repositories']:
            extra = '&' + urllib.parse.urlencode({'visible_to_repository': repo})
            groups = self.pages(api, root, 'runner_groups', extra)
            if not any(g['id'] == gid and g['name'] == provider['group']
                       and g.get('restricted_to_workflows') is False
                       and (route.get('audience', 'untrusted') != 'untrusted'
                            or g.get('allows_public_repositories') is False) for g in groups):
                return False
        rows = self.pages(api, f'{root}/{gid}/runners', 'runners')
        arch = 'x64' if provider['architecture'] == 'amd64' else 'arm64'
        wanted = {x.lower() for x in provider['labels']} | {arch, provider['os']}
        matching = [r for r in rows if r['status'] == 'online'
                    and wanted <= {x['name'].lower() for x in r['labels']}]
        idle = sum(r['busy'] is False for r in matching)
        return (idle >= provider.get('min_idle', 1) and
                Decimal(len(matching) - idle) / len(matching) <= quantity(provider.get('max_utilization', '0.8')))
