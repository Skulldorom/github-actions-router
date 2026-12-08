"""Continuous router with verified organization variable publication."""
import argparse
import datetime as dt
import json
import os
import signal
import sqlite3
import threading
import time
from dataclasses import asdict, replace

from runner_router import UTC
from .config import integer, load, matches, quantity, require, validate, validate_environment
from .policy import BLOCKED, Router, key_for, value_for
from .providers import Collectors, DATA_ERRORS, GitHub, HTTP, NotFound, Observation
from .state import State, lock, secure_creation


def log(event, **data):
    print(json.dumps({'at': dt.datetime.now(UTC).isoformat(), 'event': event, **data}, default=str), flush=True)


class Publisher:
    def __init__(self, api, state):
        self.api, self.state = api, state

    def read(self, route, path):
        data = self.api.request(path)
        require(data['visibility'] == 'selected' and isinstance(data['value'], str))
        repos = [r['full_name'].lower() for r in self.api.pages(path + '/repositories', 'repositories')]
        require(sorted(repos) == sorted(r.lower() for r in route['repositories']))
        return data['value']

    def verify_shadows(self, route):
        for repo in route['repositories']:
            root = f'/repos/{repo}/actions/variables'
            # A list request must succeed before a 404 can count as absence.
            listing = self.api.request(root + '?per_page=1')
            require(isinstance(listing['variables'], list))
            try:
                self.api.request(f'{root}/{route["variable"]}')
            except NotFound:
                continue
            raise ValueError('repository variable shadows organization variable')

    def publish(self, route, provider, value, now):
        key = key_for(route)
        path = f'/orgs/{route["org"]}/actions/variables/{route["variable"]}'
        active = self.state.active(key)
        pending = self.state.one('SELECT before, after FROM intent WHERE key=?', (key,))
        expected = active[1] if active else route['initial_value']
        current = self.read(route, path)
        # Recover from a lost response or process death after GitHub applies the PATCH.
        require(current == expected or (pending is not None and current in pending))
        changed = current != value
        if changed:
            self.state.write('INSERT OR REPLACE INTO intent VALUES (?, ?, ?)', (key, current, value))
            require(self.read(route, path) == current)
            self.api.request(path, 'PATCH', {'value': value})
            require(self.read(route, path) == value)
        self.state.complete(key, provider, value, now)
        return changed


class Alerts:
    def __init__(self, http, state, config, enabled):
        self.http, self.state, self.config = http, state, config
        candidate = os.getenv('ROUTER_DISCORD_WEBHOOK', '') if enabled else ''
        if candidate:
            require(matches(r'https://discord\.com/api/webhooks/[0-9]+/[A-Za-z0-9_-]+', candidate))
        self.url = candidate

    def set(self, key, status, now):
        if not self.url:
            return
        row = self.state.one('SELECT status, sent FROM notifications WHERE key=?', (key,))
        if row is None and status == 'ok':
            return
        if row and row[0] == status and (status == 'ok' or now - row[1] < self.config.get('notification_seconds', 3600)):
            return
        try:
            self.http.request(self.url, {'Content-Type': 'application/json', 'User-Agent': 'github-actions-router'},
                              'POST', {'content': f'Runner router: {key}: {status}', 'allowed_mentions': {'parse': []}})
            self.state.write('INSERT OR REPLACE INTO notifications VALUES (?, ?, ?)', (key, status, now))
            self.state.event(now, 'notification', key, {'status': status})
        except DATA_ERRORS:
            log('notification_failed', key=key)


def metrics(path, config, now):
    """Optional trusted pre-aggregated metrics. Invalid feed cannot imply spare capacity."""
    durations, queues, audit = {}, {}, {}
    if not path:
        return durations, queues, audit
    try:
        data = load(path)
        require(0 <= (now - timestamp(data['observed_at'])).total_seconds() <= 900)
        rows = data['rows']
        require(isinstance(rows, dict))
        for r in config['routes']:
            key = key_for(r)
            for p in r['providers']:
                route_rows = rows.get(key, {})
                require(isinstance(route_rows, dict))
                val = route_rows.get(p)
                if val is None:
                    continue
                require(isinstance(val, dict))
                idx = key, p
                sample = {}
                for k in ('avg_seconds', 'avg_queue_seconds', 'avg_billed_seconds', 'success_fraction'):
                    if k in val:
                        sample[k] = quantity(val[k])
                if 'success_fraction' in sample:
                    require(sample['success_fraction'] <= 1)
                if 'avg_seconds' in sample:
                    require(0 < sample['avg_seconds'] <= 86400)
                    durations[idx] = sample['avg_seconds']
                if 'queued' in val:
                    queues[idx] = sample['queued'] = integer(val['queued'], 0, 1000000)
                audit.setdefault(key, {})[p] = sample
    except DATA_ERRORS:
        log('metrics_unavailable')
        return {}, {}, {}
    return durations, queues, audit


def high_water(state, name, observation):
    """Never let a lagging or corrected report lower consumption within a period."""
    if not isinstance(observation, Observation) or not observation.source.startswith('reported'):
        return observation
    key = 'usage/' + name
    previous = state.meta(key)
    if previous:
        try:
            old = json.loads(previous)
            if old['start'] == observation.start.isoformat():
                observation = replace(
                    observation,
                    minutes=max(observation.minutes, quantity(old['minutes'])),
                    credits=max(observation.credits, quantity(old['credits'])),
                    paid=max(observation.paid, quantity(old['paid'])),
                )
        except DATA_ERRORS:
            pass
    state.set_meta(key, json.dumps({'start': observation.start.isoformat(),
                                    'minutes': str(observation.minutes),
                                    'credits': str(observation.credits),
                                    'paid': str(observation.paid)}))
    return observation


def account_status(config, observation, threshold):
    if not isinstance(observation, Observation):
        return observation
    if not observation.available:
        return 'unavailable'
    utilization = []
    for key, used, reserve in (
        ('free_usd', observation.credits + observation.pending_usd, 'reserve_usd'),
        ('free_minutes', observation.minutes + observation.pending_minutes, 'reserve_minutes'),
        ('paid_usd', observation.paid + observation.pending_paid, 'reserve_usd'),
    ):
        limit = quantity(config.get(key, 0))
        if limit > 0:
            utilization.append((used + quantity(config.get(reserve, 0))) / limit)
    high = max(utilization, default=0)
    return 'allowance-exhausted' if high >= 1 else ('approaching-limit' if high >= threshold else 'ok')


def poll(config, state, http, apply, stopping, now=None, metrics_path=None):
    now = now or dt.datetime.now(UTC)
    epoch = int(now.timestamp())
    collectors = Collectors(http)
    alerts = Alerts(http, state, config, True)
    observations = {}
    degraded = False
    for name, a in config['accounts'].items():
        if stopping.is_set():
            return 1
        obs = observations[name] = high_water(state, name, collectors.collect(name, a, now))
        status = account_status(a, obs, quantity(config.get('warning_fraction', '0.8')))
        state.event(epoch, 'usage', name, {'status': status, 'observation': asdict(obs) if isinstance(obs, Observation) else None})
        if status != 'ok':
            log('account_status', account=name, status=status)
        alerts.set('account/' + name, status, epoch)
    stats, queues, evidence = metrics(metrics_path, config, now)
    for key, sample in evidence.items():
        state.event(epoch, 'workload_stats', key, sample)
    router = Router(config, state, collectors, observations, epoch, stats, queues)
    publisher = Publisher(GitHub(http, os.environ['ROUTER_WRITE_TOKEN']), state) if apply else None
    failed = False
    live = {}
    uncertain_accounts = set()
    if publisher:
        for route in config['routes']:
            key = key_for(route)
            try:
                publisher.verify_shadows(route)
                current = publisher.read(route, f'/orgs/{route["org"]}/actions/variables/{route["variable"]}')
                if current == BLOCKED:
                    live[key] = []
                    continue
                # Compare labels structurally, allowing whitespace in the initial value.
                canonical = json.dumps(json.loads(current), separators=(',', ':'))
                owners = [name for name in config['providers']
                          if json.dumps(json.loads(value_for(config['providers'][name])), separators=(',', ':')) == canonical]
                if not owners:
                    # Recover a PATCH applied just before a lost response or crash.
                    pending = state.one('SELECT after FROM intent WHERE key=?', (key,))
                    require(pending is not None and pending[0] == canonical)
                    owners = [name for name in config['providers']
                              if json.dumps(json.loads(value_for(config['providers'][name])), separators=(',', ':')) == canonical]
                    state.complete(key, owners[0], canonical, epoch)
                require(bool(owners))
                live[key] = owners
                for name in owners:
                    router.reserve_live(route, name)
            except DATA_ERRORS:
                # The unknown live selector can belong to any account in the config.
                uncertain_accounts.update(config['accounts'])
                log('publication_preflight_failed', route=key)
                failed = True
        for account in uncertain_accounts:
            observations[account] = 'unknown-live-selector'
    for route in config['routes']:
        if stopping.is_set():
            return 1
        key = key_for(route)
        previous = live.get(key, [])
        if len(previous) == 1:
            router.reserve_live(route, previous[0], -1)
        choice, rejected, savings = router.decide(route)
        if len(previous) == 1 and (not choice or choice.name != previous[0]):
            router.reserve_live(route, previous[0])
        value = choice.value if choice else BLOCKED
        provider = choice.name if choice else '!'  # Not a valid provider identifier.
        decision = {'provider': choice.name if choice else None, 'value': value, 'rejected': rejected,
                    'estimated_usd_per_job': choice.estimated if choice else None, 'estimated_savings': savings,
                    'mode': 'apply' if apply else 'dry-run'}
        state.event(epoch, 'decision', key, decision)
        log('decision', route=key, **decision)
        outcome = 'ok' if choice else 'no-eligible-runner'
        degraded |= choice is None
        if publisher and key not in live:
            outcome = 'publish-preflight-failed'
        if publisher and key in live and (choice or route.get('exhaustion', 'block') == 'block'):
            try:
                active = state.active(key)
                # Refuse to overwrite a selector replaced after preflight.
                require(publisher.read(route, f'/orgs/{route["org"]}/actions/variables/{route["variable"]}')
                        in ([BLOCKED] if not live[key] else [value_for(config['providers'][n]) for n in live[key]]))
                changed = publisher.publish(route, provider, value, epoch)
                if changed or not active or active[0] != provider or active[1] != value:
                    state.event(epoch, 'switch', key, decision)
                    if changed:
                        alerts.set('switch/' + key, provider, epoch)
            except DATA_ERRORS:
                failed = True
                outcome = 'publish-failed' if choice else 'no-eligible-runner-and-publish-failed'
                log('publish_failed', route=key)
        alerts.set('route/' + key, outcome, epoch)
    days = config.get('summary_days', 0)
    if days and alerts.url:
        # Fixed UTC buckets; content is bounded independently of account count.
        bucket = epoch // (days * 86400)
        totals = [o.paid for o in observations.values() if isinstance(o, Observation)]
        alerts.set('summary', f'period {bucket}; observed compute paid USD {sum(totals)}; available reports {len(totals)}/{len(observations)}', epoch)
    state.clean(epoch, config.get('retention_days', 60))
    state.set_meta('completed', int(time.time()))
    state.set_meta('status', 'publish-failed' if failed else ('degraded' if degraded else 'ok'))
    return 1 if failed else (2 if degraded else 0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['serve', 'once', 'validate', 'health', 'override'])
    parser.add_argument('--config', default=os.getenv('ROUTER_CONFIG', 'config.json'))
    parser.add_argument('--db', default=os.getenv('ROUTER_DB', 'router.sqlite3'))
    parser.add_argument('--interval', type=int, default=None)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--metrics', default=os.getenv('ROUTER_METRICS'))
    parser.add_argument('--route')
    parser.add_argument('--provider')
    parser.add_argument('--seconds', type=int, default=3600)
    args = parser.parse_args(argv)
    secure_creation()
    try:
        interval = integer(args.interval if args.interval is not None else int(os.getenv('ROUTER_INTERVAL', '300')), 10, 86400)
        if args.command == 'health':
            with State(args.db, readonly=True) as state:
                status = state.meta('status')
                age = time.time() - int(state.meta('completed') or 0)
                log('health', status=status, age_seconds=int(age))
                return 0 if 0 <= age <= max(180, interval * 3) and status in ('ok', 'degraded') else 1
        config = validate(load(args.config))
        env_apply = os.getenv('ROUTER_APPLY', '0')
        require(env_apply in ('0', '1'))
        apply = args.apply or env_apply == '1'
        if args.command == 'validate':
            log('valid_configuration', routes=len(config['routes']), accounts=len(config['accounts']))
            return 0
        clock = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: clock.set())
        http = HTTP(clock)
        with lock(args.db), State(args.db) as state:
            if args.command == 'override':
                require(isinstance(args.route, str))
                route = next((r for r in config['routes'] if key_for(r) == args.route), None)
                require(route is not None)
                if args.provider:
                    require(args.provider in route['providers'])
                    until = int(time.time()) + integer(args.seconds, 1, 86400 * 7)
                    state.write('INSERT OR REPLACE INTO overrides VALUES (?, ?, ?)', (args.route, args.provider, until))
                else:
                    state.write('DELETE FROM overrides WHERE key=?', (args.route,))
                state.event(int(time.time()), 'override', args.route, {'provider': args.provider})
                return 0
            validate_environment(config, apply)
            Alerts(http, state, config, True)  # Validate before any provider calls.
            while not clock.is_set():
                try:
                    result = poll(config, state, http, apply, clock, metrics_path=args.metrics)
                except Exception as exc:  # Keep polling; health becomes stale on repeated failure.
                    log('poll_failed', error=type(exc).__name__)
                    result = 1
                if args.command == 'once':
                    return result
                clock.wait(interval)
            return 0
    except DATA_ERRORS + (sqlite3.Error,) as exc:
        log('router_failed', error=type(exc).__name__)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
