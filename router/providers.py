"""Read-only collectors. Unknown, incomplete, and stale usage are not zero."""
import datetime as dt
import email.utils
import hashlib
import json
import os
import selectors
import signal
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from decimal import Decimal

from runner_router import timestamp
from .config import REPO, decode, load, matches, period, quantity, require

DATA_ERRORS = (OSError, KeyError, TypeError, ValueError, ArithmeticError, RecursionError)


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


JOB_STATUSES = ('queued', 'in_progress', 'completed', 'waiting', 'requested', 'pending')
JOB_CONCLUSIONS = ('success', 'failure', 'neutral', 'cancelled', 'skipped', 'timed_out',
                   'action_required', 'startup_failure', 'stale', None)

def _job_labels(raw):
    """GitHub returns string labels. Reject malformed input instead of inventing [].

    An empty label list is a valid observation of an unknown job; it must not
    fabricate a route match, and it must not suppress the rest of the repository.
    """
    require(isinstance(raw, list))
    labels = []
    for item in raw:
        if isinstance(item, str):
            label = item
        elif isinstance(item, dict) and isinstance(item.get('name'), str):
            # Tolerate an older shape but never turn an unknown value into a label.
            label = item['name']
        else:
            raise ValueError('invalid job label')
        label = label.strip()
        require(bool(label) and len(label) <= 256)
        if label.lower() not in {x.lower() for x in labels}:
            labels.append(label)
    return labels

class _Budget(Exception):
    pass

def _request(api, path, budget):
    if budget[0] <= 0 or time.monotonic() >= budget[1]:
        raise _Budget()
    budget[0] -= 1
    return api.request(path)

def _discover_repos(api, state, account_id, a, org, now, budget):
    """One resumable repository pass. Returns complete/partial/stale/unavailable."""
    row = state.repo_page(account_id, org)
    epoch = int(now.timestamp())
    if row is None:
        state.set_repo_page(account_id, org, 1, 0, epoch)
        row = (1, 0, epoch)
    next_page, complete, started = row
    refresh = a.get('repo_refresh_seconds', 3600)
    if complete and now.timestamp() - started < refresh:
        return 'complete'
    if complete:
        # Begin a new pass; inventory is replaced only after the pass completes.
        next_page, complete, started = 1, 0, epoch
        state.set_repo_page(account_id, org, next_page, complete, started)
    try:
        while True:
            if budget[0] <= 0:
                return 'stale' if now.timestamp() - started > 2 * refresh else 'partial'
            try:
                repos = _request(api, f'/orgs/{org}/repos?type=all&per_page=100&page={next_page}', budget)
            except _Budget:
                return 'stale' if now.timestamp() - started > 2 * refresh else 'partial'
            require(isinstance(repos, list))
            require(len(repos) <= 100)
            for repo in repos:
                require(isinstance(repo, dict))
                full_name, archived = repo.get('full_name'), repo.get('archived')
                private = repo.get('private')
                require(matches(REPO, full_name) and type(archived) is bool and type(private) is bool)
                owner, slug = full_name.split('/')
                require(owner.lower() == org.lower() and slug not in ('.', '..'))
                state.upsert_repo(account_id, org, full_name.lower(), archived, private, epoch)
            if len(repos) < 100:
                state.forget_repos(account_id, org, started)
                state.set_repo_page(account_id, org, 1, 1, epoch)
                return 'complete'
            next_page += 1
            state.set_repo_page(account_id, org, next_page, 0, started)
    except (NotFound, OSError, KeyError, TypeError, ValueError):
        return 'unavailable'

def _scan_repo(api, state, account_id, repo, since, now, budget):
    """Resume one runs page and its job pages under the account request budget."""
    row = state.one('SELECT next_page, complete FROM scan_state WHERE account=? AND repo=?',
                    (account_id, repo))
    page, wrapped = row if row else (1, 0)
    extra = '&' + urllib.parse.urlencode({'created': '>=' + since.date().isoformat()})
    try:
        if budget[0] <= 0:
            return 'partial'
        data = _request(api, f'/repos/{repo}/actions/runs?per_page=100&page={page}{extra}', budget)
        runs, total = data['workflow_runs'], data['total_count']
        require(type(total) is int and total >= 0 and isinstance(runs, list))
        require(len(runs) == max(0, min(100, total - (page - 1) * 100)))
        capped = total >= 1000
        for listed in runs:
            require(isinstance(listed, dict))
            require(type(listed['id']) is int and listed['id'] > 0)
            require(type(listed.get('run_attempt', 1)) is int and 1 <= listed.get('run_attempt', 1) <= 100)
        require(len({r['id'] for r in runs}) == len(runs))
        attempts = [(run, attempt) for run in runs for attempt in range(1, run.get('run_attempt', 1) + 1)]
        signature = hashlib.sha256(json.dumps([(r['id'], i) for r, i in attempts]).encode()).hexdigest()
        progress = state.one('SELECT position, job_page FROM page_cursor '
                             'WHERE account=? AND repo=? AND page=? AND fingerprint=?',
                             (account_id, repo, page, signature)) or (0, 1)
        for index in range(progress[0], len(attempts)):
            listed, attempt = attempts[index]
            run_id = listed['id']
            historical = attempt < listed.get('run_attempt', 1)
            run = dict(listed, run_attempt=attempt)
            scanned = state.one('SELECT scanned FROM job_runs WHERE account=? AND repo=? AND run_id=? AND attempt=?',
                                (account_id, repo, run_id, attempt))
            if scanned and (historical or (run.get('status') == 'completed' and run.get('updated_at')
                                           and timestamp(run['updated_at']).timestamp() <= scanned[0])):
                continue
            job_page = progress[1] if index == progress[0] else 1
            while True:
                if budget[0] <= 0 or time.monotonic() >= budget[1]:
                    state.write('INSERT OR REPLACE INTO page_cursor VALUES (?, ?, ?, ?, ?, ?)',
                                (account_id, repo, page, signature, index, job_page))
                    state.set_scan_page(account_id, repo, page, int(now.timestamp()), wrapped)
                    return 'partial'
                payload = _request(
                    api, f'/repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs'
                         f'?per_page=100&page={job_page}', budget)
                jobs, count = payload['jobs'], payload['total_count']
                require(type(count) is int and count >= (job_page - 1) * 100)
                require(isinstance(jobs, list) and len(jobs) == min(100, count - (job_page - 1) * 100))
                malformed = False
                for job in jobs:
                    try:
                        item = _job_row(repo, run, job, now)
                    except DATA_ERRORS:
                        malformed = True
                        continue
                    state.save_job(account_id, item, int(now.timestamp()))
                if malformed:
                    return 'unavailable'
                if job_page * 100 >= count:
                    break
                job_page += 1
            if historical or run.get('status') == 'completed':
                state.mark_run(account_id, repo, run_id, attempt, int(now.timestamp()))
        state.write('DELETE FROM page_cursor WHERE account=? AND repo=?', (account_id, repo))
        epoch = int(now.timestamp())
        if capped and page >= 10:
            state.set_scan_page(account_id, repo, 1, epoch, 0)
            return 'partial'
        if page * 100 < total:
            next_page = page + 1
            state.set_scan_page(account_id, repo, next_page, epoch, wrapped)
            return 'partial'
        state.set_scan_page(account_id, repo, 1, epoch, epoch)
        # Offset pagination is not a stable snapshot. Never certify a multipage
        # scan complete until a stable-window reconciliation is implemented.
        return 'complete' if page == 1 else 'partial'
    except _Budget:
        return 'partial'
    except DATA_ERRORS:
        return 'unavailable'

def _job_row(repo, run, job, now):
    require(isinstance(job, dict))
    labels = _job_labels(job.get('labels'))
    status = job.get('status')
    require(status in JOB_STATUSES)
    name = job.get('name')
    require(isinstance(name, str) and 0 < len(name) <= 512)
    created = _time(job.get('created_at'))
    require(created is not None)
    started, completed = _time(job.get('started_at')), _time(job.get('completed_at'))
    require(completed is None or started is not None)
    require(completed is None or completed >= started)
    require(started is None or started >= created - dt.timedelta(seconds=60))
    duration = int((completed - started).total_seconds()) if started and completed else None
    queue = int((started - created).total_seconds()) if started and created else None
    require(duration is None or duration >= 0)
    require(queue is None or queue >= 0)
    attempt = job.get('run_attempt')
    expected_attempt = run.get('run_attempt', 1)
    attempt = expected_attempt if attempt is None else attempt
    require(type(attempt) is int and attempt == expected_attempt)
    require(type(job['id']) is int and job['id'] > 0)
    require(type(job.get('run_id', run['id'])) is int and job.get('run_id', run['id']) == run['id'])
    workflow_id = run.get('workflow_id')
    require(workflow_id is None or type(workflow_id) is int)
    group = job.get('runner_group_name')
    workflow_name = job.get('workflow_name') or run.get('name')
    workflow_path = run.get('path')
    conclusion = job.get('conclusion')
    require(conclusion in JOB_CONCLUSIONS)
    require(all(value is None or isinstance(value, str)
                for value in (group, workflow_name, workflow_path)))
    return {'identity': f'{repo}#{int(run["id"])}:{attempt}:{int(job["id"])}',
            'repo': repo, 'run_id': int(run['id']), 'attempt': attempt,
            'job_id': int(job['id']), 'name': name, 'labels': json.dumps(labels),
            'status': status, 'conclusion': conclusion,
            'started': int(started.timestamp()) if started else None,
            'completed': int(completed.timestamp()) if completed else None,
            'duration': duration, 'queue': queue, 'org': repo.split('/', 1)[0],
            'workflow_id': workflow_id, 'workflow_name': workflow_name,
            'workflow_path': workflow_path, 'runner_group': group}

def collect_github_jobs(api, a, start, end, now, state):
    """Bounded, resumable job observation. Returns (rows, coverage).

    Runs are scanned by time, not by billing period, so a run that spans a
    period rollover is still completed. Financial retention is longer than the
    scan window, so unresolved cost survives rollover until the billing lag has
    passed.
    """
    since = now - dt.timedelta(days=a.get('job_lookback_days', 2))
    organizations = [a['owner']] if a['source'] == 'github-org' else a['organizations']
    account_id = a['owner'].lower()
    budget = [a.get('job_request_budget', 300), time.monotonic() + 30]
    rows, results = [], []
    orgs = {org.lower() for org in organizations}
    for org in organizations:
        results.append(_discover_repos(api, state, account_id, a, org, now, budget))
    for repo, archived, _private, _updated, _page in state.repos(account_id):
        if archived or repo.split('/', 1)[0] not in orgs:
            continue
        if budget[0] <= 0 or time.monotonic() >= budget[1]:
            results.append('partial')
            break
        result = _scan_repo(api, state, account_id, repo, since, now, budget)
        results.append(result)
        if result == 'unavailable':
            # Rotate failed repositories behind peers on the next poll.
            cursor = state.one('SELECT next_page, complete FROM scan_state WHERE account=? AND repo=?',
                               (account_id, repo)) or (1, 0)
            state.set_scan_page(account_id, repo, cursor[0], int(now.timestamp()), cursor[1])
    if 'unavailable' in results:
        coverage = 'unavailable'
    elif 'partial' in results:
        coverage = 'partial'
    elif 'stale' in results:
        coverage = 'stale'
    else:
        coverage = 'complete'
    for item in state.pending_jobs(account_id):
        rows.append({'identity': item[0], 'repo': item[1], 'run_id': item[2], 'attempt': item[3],
                     'job_id': item[4], 'name': item[5], 'labels': item[6], 'status': item[7],
                     'conclusion': item[8], 'started': item[9], 'completed': item[10],
                     'duration': item[11], 'queue': item[12], 'org': item[13],
                     'workflow_id': item[14], 'workflow_name': item[15],
                     'workflow_path': item[16], 'runner_group': item[17]})
    return rows, coverage


def _job_provider(labels, providers):
    wanted = {x.lower() for x in labels}
    matches = [p for p in providers if {x.lower() for x in p['labels']} <= wanted]
    if not matches:
        return None
    # Labels cannot prove which rate or included pool applies to ambiguous jobs.
    fields = ('kind', 'sku', 'architecture', 'os', 'rate', 'duration', 'multiplier',
              'quantum', 'minimum', 'rounding')
    distinct = {tuple(str(p.get(key)) for key in fields) for p in matches}
    return matches[0] if len(distinct) == 1 else None


def _job_matches(route, provider, repo, labels, group, workflow):
    """True when a persisted job can be attributed to this route/provider.

    Labels alone are not attribution: a hosted label is shared by every
    repository and the same self-hosted group can serve several routes. The
    route's repository and (when configured) workflow path/name must also match.
    """
    if repo.lower() not in {x.lower() for x in route['repositories']}:
        return False
    wanted = route.get('workflows')
    if wanted:
        names = {x.lower() for x in (workflow.get('name'), workflow.get('path'),
                                     workflow.get('basename')) if x}
        if not names & {x.lower() for x in wanted}:
            return False
    if provider['kind'] == 'persistent' and provider.get('group'):
        if not group or group.lower() != provider['group'].lower():
            return False
    return {x.lower() for x in provider['labels']} <= labels


def job_statistics(config, state, now, days=7, minimum=3):
    """Aggregate completed job duration, queue, and reliability by route/provider.

    Attribution requires the repository (and workflow when the route declares
    one), not just runner labels: labels are shared across repositories and a
    self-hosted group can serve several routes. A job that matches more than one
    route/provider is skipped rather than counted twice. Ordinary test failures
    are not runner failures and are excluded from reliability; only a startup
    failure is evidence of a runner problem.
    """
    since = int(now.timestamp()) - days * 86400
    samples = {}
    for account, spec in config['accounts'].items():
        # Job rows use the provider identity that the collector used. For
        # GitHub that is the owner/enterprise slug, not the config key.
        if not spec['source'].startswith('github-'):
            continue
        owner = spec['owner'].lower()
        rows = state.db.execute(
            '''SELECT repo, labels, conclusion, duration, queue, runner_group,
                      workflow_name, workflow_path FROM jobs
               WHERE account=? AND status='completed' AND COALESCE(completed, observed)>=?
               ORDER BY COALESCE(completed, observed) DESC, identity LIMIT 5000''',
            (owner, since)).fetchall()
        for repo, raw_labels, conclusion, duration, queue, group, wf_name, wf_path in rows:
            try:
                labels = {x.lower() for x in _job_labels(json.loads(raw_labels))}
                require(isinstance(repo, str) and all(
                    value is None or isinstance(value, str) for value in (group, wf_name, wf_path)))
            except (TypeError, ValueError):
                continue
            workflow = {'name': wf_name, 'path': wf_path,
                        'basename': os.path.basename(wf_path) if wf_path else None}
            matches = []
            for route in config['routes']:
                key = f'{route["org"].lower()}/{route["variable"]}'
                for name in route['providers']:
                    p = config['providers'][name]
                    if p['account'] != account:
                        continue
                    if _job_matches(route, p, repo, labels, group, workflow):
                        matches.append((key, name))
            if len(set(matches)) != 1:
                continue  # Unknown or ambiguous attribution is not a sample.
            idx = matches[0]
            bucket = samples.setdefault(idx, [0, 0, 0, 0, 0, 0])
            if duration is not None and duration > 0:
                bucket[0] += int(duration)
                bucket[1] += 1
            if queue is not None and queue >= 0:
                bucket[2] += int(queue)
                bucket[3] += 1
            if conclusion in ('success', 'startup_failure'):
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

def estimate_jobs(rows, providers, now, billed_through=None, lag_days=2, unknown_seconds=3600,
                  account=None, reported_days=None):
    """Conservative pending forecast from persisted job observations.

    Queued jobs reserve a full forecast. Running jobs reserve at least their
    elapsed time and at least one forecast. Completed jobs remain pending until
    their completion day is older than the billing lag, because a daily billing
    row does not prove that the whole day was reported.
    """
    from .policy import billed, free_pool

    def price(provider, elapsed):
        return (billed(provider, elapsed) * quantity(provider['rate'])
                * quantity(provider.get('multiplier', 1)))

    seconds = included = payable = Decimal(0)
    hosted = [p for p in providers if p['kind'] == 'hosted']
    for row in rows:
        status = row['status']
        p = _job_provider(json.loads(row['labels']), providers)
        forecast = quantity(p.get('duration', 60)) if p else quantity(unknown_seconds)
        if status in ('queued', 'waiting', 'requested', 'pending'):
            elapsed = forecast
        elif status == 'in_progress':
            elapsed = forecast
            if row['started'] is not None:
                started = dt.datetime.fromtimestamp(row['started'], dt.timezone.utc)
                elapsed = max(forecast, Decimal(str((now - started).total_seconds())))
        elif status == 'completed':
            if row['completed'] and billed_through is not None:
                completed = dt.datetime.fromtimestamp(row['completed'], dt.timezone.utc)
                repo = row['repo'].lower()
                sku = p.get('sku') if p else None
                if (completed.date() < billed_through - dt.timedelta(days=lag_days)
                        and reported_days is not None and (completed.date(), repo, sku) in reported_days):
                    continue  # Same day/repo/SKU evidence, not exact job reconciliation.
            elapsed = Decimal(str(max(0, row.get('duration') or 0))) or forecast
        else:
            continue
        seconds += elapsed
        if p is not None:
            cost = price(p, elapsed)
            if account is not None and 'sku' in p and free_pool(p, account):
                included += cost
            else:
                payable += cost
        else:
            require(bool(hosted) and any(quantity(p['rate']) > 0 for p in hosted))
            payable += max(price(p, elapsed) for p in hosted)
    if account is None:
        return seconds / 60, included + payable
    return seconds / 60, included, payable


def github_observation(a, api, start, end, now, jobs=None, providers=None, job_coverage='complete'):
    prefix = 'organizations' if a['source'] == 'github-org' else 'enterprises'
    data = api.request(f'/{prefix}/{a["owner"]}/settings/billing/usage?year={start.year}&month={start.month}')
    credits = paid = Decimal(0)
    billed_days = []
    reported_days = set()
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
        # A negative usage row must not replenish the pool or reduce reported
        # spend silently. Reject the account instead of under-counting.
        require(gross >= 0 and net >= 0 and net <= gross)
        org, repo = row.get('organizationName'), row.get('repositoryName')
        if gross > 0 and isinstance(org, str) and isinstance(repo, str) and org and repo:
            full = repo if '/' in repo else f'{org}/{repo}'
            if full.split('/', 1)[0].lower() == org.lower():
                reported_days.add((day, full.lower(), row['sku']))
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
        # Daily billing lags and a row for a day does not prove that the whole
        # day was reported. Treat the newest reported day and the configured
        # uncertainty window as pending to stay conservative.
        through = max(billed_days) if billed_days else start.date() - dt.timedelta(days=1)
        minutes, cost, payable = estimate_jobs(
            jobs, providers or [], now, billed_through=through,
            lag_days=a.get('billing_lag_days', 2),
            unknown_seconds=a.get('unknown_job_seconds', 3600), account=a, reported_days=reported_days)
        pending_minutes += minutes
        # Reserve against included compute first; anything beyond the remaining
        # included pool is treated as payable. This never assumes a job is free.
        free_left = max(Decimal(0), quantity(a.get('free_usd', 0)) - credits - pending_usd)
        included = min(cost, free_left)
        pending_usd += included
        pending_paid += payable + cost - included
        coverage = {'complete': 'reported+jobs', 'partial': 'reported+partial',
                    'stale': 'reported+stale', 'unavailable': 'reported-only'}[job_coverage]
        if job_coverage != 'complete' and a.get('coverage_policy') == 'reserve':
            # Configured reserve for work that could not be observed.
            pending_paid += quantity(a.get('coverage_reserve_usd', 0))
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


def _field(obj, names):
    """Find exactly one distinct total in supported CLI envelopes."""
    def values(node, depth):
        require(depth <= 2)
        for key, value in node.items():
            if _normal(key) in names:
                yield _number(value)
            if key in ('summary', 'totals', 'total', 'usage') and isinstance(value, dict):
                yield from values(value, depth + 1)

    found = set(values(obj, 0))
    require(len(found) == 1)
    return found.pop()


CLI_OUTPUT_LIMIT = 4 * 1024 * 1024


def _cli(argv, timeout, env, token=None):
    """Run a CLI with a bounded pipe, a minimal environment, and no shell.

    stdout is drained in bounded chunks and the process is killed as soon as it
    exceeds the limit, so neither memory nor disk can grow without bound.
    stderr is discarded so a failing CLI cannot leak credentials into logs.
    """
    deadline = time.monotonic() + timeout
    pending = memoryview(token.encode('utf-8') if token else b'')
    output = bytearray()
    with subprocess.Popen(argv, stdin=subprocess.PIPE if token else subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          env=env, shell=False, start_new_session=True, bufsize=0) as proc:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                if proc.stdin is not None:
                    os.set_blocking(proc.stdin.fileno(), False)
                    selector.register(proc.stdin, selectors.EVENT_WRITE)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise ValueError('cli timeout')
                    for key, event in selector.select(remaining):
                        if event == selectors.EVENT_WRITE:
                            pending = pending[os.write(key.fd, pending[:4096]):]
                            if not pending:
                                selector.unregister(key.fileobj)
                                key.fileobj.close()
                        else:
                            chunk = os.read(key.fd, min(65536, CLI_OUTPUT_LIMIT - len(output) + 1))
                            if not chunk:
                                selector.unregister(key.fileobj)
                            else:
                                require(len(output) + len(chunk) <= CLI_OUTPUT_LIMIT)
                                output.extend(chunk)
            require(proc.wait(timeout=max(0, deadline - time.monotonic())) == 0)
        except subprocess.TimeoutExpired:
            raise ValueError('cli timeout') from None
        finally:
            if proc.returncode is None:
                # Descendants can keep stdout open even if the CLI has exited.
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
    return output.decode('utf-8')


def blacksmith_observation(a, start, end, now):
    cli = a.get('cli', 'blacksmith')
    root = os.environ.get('BLACKSMITH_HOME', '/data/blacksmith')
    digest = hashlib.sha256(a['identity'].encode()).hexdigest()[:16]
    home = os.path.join(root, digest)
    # Third-party CLIs get an explicit minimal environment. Router tokens and
    # webhook URLs must never be inherited by a child process.
    env = {'PATH': os.environ.get('PATH', '/usr/local/bin:/usr/bin:/bin'),
           'HOME': home, 'TMPDIR': home, 'LANG': os.environ.get('LANG', 'C.UTF-8'),
           'BLACKSMITH_DISABLE_AUTO_UPDATE': '1', 'BLACKSMITH_ORG': a['organization'],
           'BLACKSMITH_HOME': home}
    timeout = a.get('timeout', 60)
    token = os.getenv(a.get('token_env', 'BLACKSMITH_TOKEN'))
    os.makedirs(home, mode=0o700, exist_ok=True)
    os.chmod(home, 0o700)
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
    minutes = _field(data, {'billingminutes'})
    estimated = _field(data, {'estimatedcost', 'estimatedcostusd'})
    # The CLI documents an *estimated* cost and billing minutes, not net paid
    # expenditure. Keep both as pending exposure; never claim them as reported.
    return Observation(start, end, now, 'estimated', Decimal(0), Decimal(0), Decimal(0),
                       minutes, Decimal(0), estimated, True, 'blacksmith-cli')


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
        rows, coverage = None, 'complete'
        if enabled:
            rows, coverage = collect_github_jobs(api, a, start, end, now, self.state)
        providers = []
        if self.config:
            account_name = next((n for n, x in self.config['accounts'].items() if x == a), None)
            providers = [p for p in self.config['providers'].values() if p['account'] == account_name]
        return github_observation(a, api, start, end, now, rows, providers, coverage)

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
