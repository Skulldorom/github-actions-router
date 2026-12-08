"""Read-only collectors. Unknown, incomplete, and stale usage are not zero."""
import datetime as dt
import email.utils
import json
import os
import subprocess
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from decimal import Decimal

from runner_router import timestamp
from .config import decode, load, period, quantity, require

DATA_ERRORS = (OSError, KeyError, TypeError, ValueError, ArithmeticError, RecursionError)
JOB_RUN_LIMIT = 100  # One runs page per org per cycle; avoid unbounded job calls.
JOB_REQUEST_LIMIT = 150  # Total job API requests per account per cycle.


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

    @staticmethod
    def _seconds(value):
        if not value:
            return None
        if value.isdecimal():
            return int(value)
        try:
            when = email.utils.parsedate_to_datetime(value)
            return max(0, int(when.timestamp() - time.time()))
        except (TypeError, ValueError, OverflowError):
            return None

    def request(self, url, headers, method='GET', payload=None):
        host = urllib.parse.urlsplit(url).netloc
        auth = headers.get('Authorization')
        # Primary and secondary limits are credential-scoped. Only an
        # unauthenticated request falls back to a host-wide block.
        key = (host, auth) if auth else host
        if self.blocked.get(key, 0) > time.monotonic():
            raise OSError('rate limited')
        req = urllib.request.Request(url, headers=headers, method=method,
                                     data=None if payload is None else json.dumps(payload).encode())
        attempts = 3 if method == 'GET' else 1
        for attempt in range(attempts):
            if self.stopping and self.stopping.is_set():
                raise OSError('stopping')
            try:
                with self.opener.open(req, timeout=8) as response:
                    body = response.read(16 * 1024 * 1024 + 1)
                    require(len(body) <= 16 * 1024 * 1024)
                    return decode(body) if body else None
            except urllib.error.HTTPError as e:
                remaining = e.headers.get('X-RateLimit-Remaining')
                retry = e.headers.get('Retry-After')
                e.close()
                if e.code == 429 or (e.code == 403 and (remaining == '0' or retry)):
                    reset = e.headers.get('X-RateLimit-Reset', '')
                    delay = self._seconds(retry) or 60
                    if remaining == '0' and reset.isdecimal():
                        delay = max(delay, int(reset) - int(time.time()))
                    self.blocked[key] = time.monotonic() + max(1, delay)
                    raise OSError('rate limited') from None
                if e.code == 404:
                    raise NotFound('HTTP 404') from None
                # 401 and permission 403 are permanent for this credential.
                if e.code not in (500, 502, 503, 504):
                    raise OSError(f'HTTP {e.code}') from None
            except OSError:
                pass
            # Non-GET requests (notably variable PATCH) are ambiguous and are
            # never retried automatically.
            if method != 'GET' or attempt == attempts - 1:
                raise OSError('request failed')
            delay = 2 ** attempt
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

    def pages(self, path, key, extra='', max_pages=50):
        results = []
        for page in range(1, max_pages + 1):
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
    coverage: str = 'reported'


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
                       quantity(s['pending_paid_usd']), s['available'], 'snapshot')


def _time(value):
    if not value:
        return None
    parsed = timestamp(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=dt.timezone.utc)


def collect_github_jobs(api, a, start, end, now, state):
    """Bounded job observation. Returns (rows, coverage); never raises API errors."""
    since = max(start, now - dt.timedelta(days=a.get('job_lookback_days', 2)))
    organizations = [a['owner']] if a['source'] == 'github-org' else a['organizations']
    account_id = a.get('identity', a['owner'])
    rows, coverage, used = [], 'jobs', 0
    for org in organizations:
        runs = []
        try:
            if used >= JOB_REQUEST_LIMIT:
                coverage = 'incomplete'
                break
            extra = '&' + urllib.parse.urlencode({'created': '>=' + since.date().isoformat()})
            data = api.request(f'/orgs/{org}/actions/runs?per_page=100&page=1{extra}')
            used += 1
            require(isinstance(data['workflow_runs'], list) and isinstance(data['total_count'], int))
            if data['total_count'] > JOB_RUN_LIMIT:
                # Too much work to enumerate safely in one cycle. Report
                # incomplete coverage rather than silently sampling.
                coverage = 'incomplete'
                continue
            require(len(data['workflow_runs']) == data['total_count'])
            runs = data['workflow_runs']
            for run in runs:
                repo = run['repository']['full_name']
                require(isinstance(repo, str) and '/' in repo)
                attempt = int(run['run_attempt'])
                scanned = state.one('SELECT scanned FROM job_runs WHERE account=? AND repo=? AND run_id=? AND attempt=?',
                                    (account_id, repo, int(run['id']), attempt))
                if scanned and run.get('status') == 'completed' and run.get('updated_at'):
                    if timestamp(run['updated_at']).timestamp() <= scanned[0]:
                        continue
                if used >= JOB_REQUEST_LIMIT:
                    coverage = 'incomplete'
                    break
                jobs = api.pages(f'/repos/{repo}/actions/runs/{int(run["id"])}/attempts/{attempt}/jobs',
                                 'jobs', max_pages=1)
                used += 1
                saved = []
                for job in jobs:
                    labels = [x['name'] for x in job.get('labels', []) if isinstance(x, dict)]
                    require(all(isinstance(x, str) for x in labels))
                    started, completed = _time(job.get('started_at')), _time(job.get('completed_at'))
                    created = _time(job.get('created_at'))
                    duration = int((completed - started).total_seconds()) if started and completed else None
                    queue = int((started - created).total_seconds()) if started and created else None
                    row = {'identity': f'{org}/{repo}#{run["id"]}:{attempt}:{job["id"]}',
                           'repo': repo, 'run_id': int(run['id']), 'attempt': attempt,
                           'job_id': int(job['id']), 'name': job.get('name'), 'labels': json.dumps(labels),
                           'status': job.get('status'), 'conclusion': job.get('conclusion'),
                           'started': int(started.timestamp()) if started else None,
                           'completed': int(completed.timestamp()) if completed else None,
                           'duration': duration, 'queue': queue}
                    require(row['status'] in ('queued', 'in_progress', 'completed', 'waiting', 'requested', 'pending'))
                    saved.append(row)
                # Checkpoint only after every job row validated. A checkpoint
                # written before a failed row would hide the run forever.
                for row in saved:
                    state.save_job(account_id, row, int(now.timestamp()))
                state.mark_run(account_id, repo, int(run['id']), attempt, int(now.timestamp()))
                rows.extend(saved)
        except (NotFound, OSError, KeyError, TypeError, ValueError):
            # Jobs need a separate read permission from billing. Missing
            # coverage is reported, never treated as zero usage.
            coverage = 'incomplete'
    return rows, coverage


def _job_provider(labels, providers):
    wanted = {x.lower() for x in labels}
    matches = [p for p in providers if {x.lower() for x in p['labels']} <= wanted]
    hosted = [p for p in matches if p['kind'] == 'hosted'] or matches
    if not hosted:
        return None
    # Labels alone cannot always distinguish architecture/OS variants. Treat an
    # ambiguous match as unknown so the caller uses the conservative max rate.
    distinct = {(p.get('architecture'), p.get('os'), str(p['rate']), str(p.get('duration', 60)))
                for p in hosted}
    return hosted[0] if len(distinct) == 1 else None


def job_statistics(config, state, now, days=7, minimum=3):
    """Aggregate completed job duration, queue, and success by route/provider.

    Billing remains the cost source of truth; these samples only replace the
    configured duration forecast and inform the performance strategy.
    """
    since = int(now.timestamp()) - days * 86400
    samples = {}
    for account in config['accounts']:
        rows = state.db.execute(
            '''SELECT labels, conclusion, duration, queue FROM jobs
               WHERE account=? AND status='completed' AND COALESCE(started, observed)>=?
               ORDER BY COALESCE(started, observed) DESC LIMIT 5000''',
            (account, since)).fetchall()
        for labels, conclusion, duration, queue in rows:
            try:
                wanted = {str(x).lower() for x in json.loads(labels)}
            except (TypeError, ValueError):
                continue
            for route in config['routes']:
                key = f'{route["org"].lower()}/{route["variable"]}'
                for name in route['providers']:
                    p = config['providers'][name]
                    if p['account'] != account or not {x.lower() for x in p['labels']} <= wanted:
                        continue
                    # duration total/count, queue total/count, successes, completed
                    bucket = samples.setdefault((key, name), [0, 0, 0, 0, 0, 0])
                    if duration is not None and duration > 0:
                        bucket[0] += int(duration)
                        bucket[1] += 1
                    if queue is not None and queue >= 0:
                        bucket[2] += int(queue)
                        bucket[3] += 1
                    if conclusion in ('success', 'failure', 'cancelled', 'timed_out'):
                        bucket[5] += 1
                        if conclusion == 'success':
                            bucket[4] += 1
    durations, queues, success = {}, {}, {}
    for idx, (total, count, queue_total, queue_count, wins, completed) in samples.items():
        if count >= minimum:
            durations[idx] = Decimal(total) / count
        if queue_count >= minimum:
            queues[idx] = Decimal(queue_total) / queue_count
        if completed >= minimum:
            success[idx] = Decimal(wins) / completed
    return durations, queues, success


def estimate_jobs(rows, providers, now, billed_through=None):
    """Conservative forecast for work not yet reflected in daily billing.

    Queued and in-progress jobs are always counted. Completed jobs are counted
    only when they finished after the newest daily billing row, so their cost
    is not double counted once the report lands.
    """
    from .policy import billed
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    seconds = Decimal(0)
    cost = Decimal(0)
    rates = [quantity(p['rate']) for p in providers if p['kind'] == 'hosted']
    for row in rows:
        if row['status'] in ('queued', 'waiting', 'requested', 'pending'):
            p = _job_provider(json.loads(row['labels']), providers)
            forecast = quantity(p.get('duration', 60)) if p else Decimal(60)
            seconds += forecast
            if p:
                cost += billed(p, forecast) * quantity(p['rate']) * quantity(p.get('multiplier', 1))
            elif rates:
                cost += forecast / 60 * max(rates)
        elif row['status'] == 'in_progress' and row['started']:
            started = dt.datetime.fromtimestamp(row['started'], dt.timezone.utc)
            if started >= today and started <= now:
                elapsed = max(Decimal(0), Decimal(str((now - started).total_seconds())))
                seconds += elapsed
                p = _job_provider(json.loads(row['labels']), providers)
                if p:
                    cost += billed(p, elapsed) * quantity(p['rate']) * quantity(p.get('multiplier', 1))
                elif rates:
                    cost += elapsed / 60 * max(rates)
        elif row['status'] == 'completed' and row.get('completed'):
            completed = dt.datetime.fromtimestamp(row['completed'], dt.timezone.utc)
            if completed <= now and (billed_through is None
                                     or completed.date() > billed_through):
                elapsed = Decimal(str(max(0, row.get('duration') or 0)))
                p = _job_provider(json.loads(row['labels']), providers)
                seconds += elapsed
                if p:
                    cost += billed(p, elapsed) * quantity(p['rate']) * quantity(p.get('multiplier', 1))
                elif rates:
                    cost += elapsed / 60 * max(rates)
    return seconds / 60, cost


def github_observation(a, api, start, end, now, jobs=None, providers=None):
    prefix = 'organizations' if a['source'] == 'github-org' else 'enterprises'
    data = api.request(f'/{prefix}/{a["owner"]}/settings/billing/usage?year={start.year}&month={start.month}')
    credits = paid = Decimal(0)
    billed_days = []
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
        billed_days.append(day)
        gross, net = quantity(row['grossAmount']), quantity(row['netAmount'])
        require(net <= gross)
        if cls == 'included':
            credits += gross  # Conservative: unrelated discounts do not replenish the pool.
        paid += net
    pending_usd = pending_paid = pending_minutes = Decimal(0)
    coverage = 'reported'
    if 'pending_path' in a:
        pending = load(a['pending_path'])
        overlay = from_snapshot({'source': 'snapshot', 'identity': a['owner'], 'max_age': a.get('max_age', 900)},
                                pending, start, end, now)
        pending_usd += overlay.pending_usd
        pending_paid += overlay.pending_paid
        pending_minutes += overlay.pending_minutes
        coverage = 'reported+overlay'
    if jobs is not None:
        # Daily billing lags. Count completed jobs that finished after the
        # newest reported day, which billing has not counted yet.
        through = max(billed_days) if billed_days else start.date() - dt.timedelta(days=1)
        minutes, cost = estimate_jobs(jobs, providers or [], now, billed_through=through)
        pending_minutes += minutes
        # Reserve against included compute first; anything beyond the remaining
        # included pool is treated as payable. This never assumes a job is free.
        free_left = max(Decimal(0), quantity(a.get('free_usd', 0)) - credits - pending_usd)
        included = min(cost, free_left)
        pending_usd += included
        pending_paid += cost - included
        coverage = 'reported+jobs'
    return Observation(start, end, now, 'reported', Decimal(0), credits, paid,
                       pending_minutes, pending_usd, pending_paid, True, coverage)


def _normal(value):
    return ''.join(ch for ch in value.lower() if ch.isalnum())


def _number(value):
    if isinstance(value, bool):
        raise ValueError('invalid number')
    if isinstance(value, str):
        value = value.replace(',', '').replace('$', '').strip()
    return quantity(value)


def _field(obj, names, depth=0):
    """Find exactly one distinct total in CLI JSON without guessing private schema."""
    if depth > 2 or not isinstance(obj, dict):
        raise ValueError('unsupported CLI output')
    found = set()
    for key, value in obj.items():
        if (_normal(key) in names and isinstance(value, (str, int, float))
                and not isinstance(value, bool)):
            found.add(_number(value))
    for key in ('summary', 'totals', 'total', 'usage'):
        if isinstance(obj.get(key), dict):
            try:
                found.add(_field(obj[key], names, depth + 1))
            except ValueError:
                pass
    if len(found) != 1:
        raise ValueError('ambiguous or missing CLI total')
    return found.pop()


CLI_OUTPUT_LIMIT = 4 * 1024 * 1024


def _cli(argv, timeout, env, token=None):
    """Run a CLI with a private environment and output captured off-heap.

    stdout goes to a temporary file so a runaway process cannot exhaust memory;
    oversized output is rejected after the write. stderr is discarded so a
    failing CLI cannot leak a token into logs.
    """
    with tempfile.TemporaryFile(mode='w+', encoding='utf-8') as out:
        result = subprocess.run(
            argv, input=token, stdin=subprocess.PIPE if token else subprocess.DEVNULL,
            stdout=out, stderr=subprocess.DEVNULL, timeout=timeout, env=env,
            check=False, shell=False, text=True)
        require(result.returncode == 0)
        require(os.fstat(out.fileno()).st_size <= CLI_OUTPUT_LIMIT)
        out.seek(0)
        return out.read()


def blacksmith_observation(a, start, end, now):
    cli = a.get('cli', 'blacksmith')
    home = os.environ.get('BLACKSMITH_HOME', '/data/blacksmith')
    # Third-party CLIs get a minimal environment. Router tokens and webhook URLs
    # must never be inherited by a child process.
    env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
           'HOME': home, 'LANG': os.environ.get('LANG', 'C.UTF-8'),
           'BLACKSMITH_DISABLE_AUTO_UPDATE': '1',
           'BLACKSMITH_ORG': a['organization']}
    for key, value in os.environ.items():
        if key.startswith('BLACKSMITH_'):
            env.setdefault(key, value)
    timeout = a.get('timeout', 60)
    token = os.getenv(a.get('token_env', 'BLACKSMITH_TOKEN'))
    try:
        os.makedirs(home, mode=0o700, exist_ok=True)
    except OSError:
        pass
    if token:
        _cli([cli, 'auth', 'login', '--api-token', '-', '--non-interactive',
              '--organization', a['organization']], timeout, env, token)
    text = _cli([cli, 'usage', '--format', 'json', '--start-time', start.isoformat(),
                 '--end-time', now.isoformat()], timeout, env)
    data = decode(text)
    require(isinstance(data, dict))
    identity = [data[key] for key in ('organization', 'org', 'org_slug', 'orgSlug')
                if key in data]
    require(bool(identity))
    require(all(str(value).lower() == a['organization'].lower() for value in identity))
    minutes = _field(data, {_normal(x) for x in ('billingMinutes', 'billableMinutes', 'minutes', 'totalMinutes')})
    paid = _field(data, {_normal(x) for x in ('estimatedCost', 'estimatedCostUsd', 'cost', 'totalCost')})
    return Observation(start, end, now, 'estimated', minutes, Decimal(0), paid,
                       Decimal(0), Decimal(0), Decimal(0), True, 'blacksmith-cli')


class Collectors:
    """One instance per poll. Failures are cached too, never reused next poll."""

    def __init__(self, http, adapters=None, config=None, state=None):
        self.http, self.config, self.state = http, config, state
        self.adapters = {'snapshot': self.snapshot, 'manual': self.snapshot,
                         'github-org': self.github, 'github-enterprise': self.github,
                         'blacksmith-cli': self.blacksmith}
        self.adapters.update(adapters or {})
        self.cache = {}

    def snapshot(self, a, start, end, now):
        s = a['manual'] if a['source'] == 'manual' else load(a['path'])
        return from_snapshot(a, s, start, end, now)

    def github(self, a, start, end, now):
        api = GitHub(self.http, os.environ[a.get('token_env', 'ROUTER_BILLING_TOKEN')])
        enabled = self.state is not None and a.get('collect_jobs', True)
        rows, coverage = None, 'reported'
        if enabled:
            rows, coverage = collect_github_jobs(api, a, start, end, now, self.state)
            if coverage == 'incomplete':
                rows = None
        providers = []
        if self.config:
            account_name = next((n for n, x in self.config['accounts'].items() if x == a), None)
            providers = [p for p in self.config['providers'].values() if p['account'] == account_name]
        obs = github_observation(a, api, start, end, now, rows, providers)
        if enabled and rows is None:
            coverage = 'reported-only'
        return replace(obs, coverage=coverage)

    def blacksmith(self, a, start, end, now):
        try:
            return blacksmith_observation(a, start, end, now)
        except DATA_ERRORS + (subprocess.SubprocessError,):
            if not a.get('snapshot_fallback'):
                raise
            view = {'source': 'snapshot', 'identity': a['identity'],
                    'max_age': a.get('max_age', 900)}
            for key in ('free_minutes', 'free_usd'):
                if key in a:
                    view[key] = a[key]
            return from_snapshot(view, load(a['snapshot_fallback']), start, end, now)

    def collect(self, account, a, now):
        if account not in self.cache:
            start, end = period(a.get('period', {}), now)
            try:
                self.cache[account] = self.adapters[a['source']](a, start, end, now)
            except DATA_ERRORS + (subprocess.SubprocessError,) as exc:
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
        if not matching:
            return False
        idle = sum(r['busy'] is False for r in matching)
        return (idle >= provider.get('min_idle', 1) and
                Decimal(len(matching) - idle) / len(matching) <= quantity(provider.get('max_utilization', '0.8')))
