import contextlib
from decimal import Decimal
import datetime as dt
import io
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

from runner_router import UTC
from router.config import decode, period, validate, validate_environment
from router.policy import BLOCKED, Router, billed, key_for
from router.providers import Collectors, GitHub, HTTP, NotFound, Observation, from_snapshot, github_observation
from router.service import Alerts, Publisher, high_water, main, poll
from router.state import MIGRATIONS, Locked, State, lock

NOW = dt.datetime(2026, 12, 8, tzinfo=UTC)
START, END = period({}, NOW)
EPOCH = int(NOW.timestamp())


def sample(**overrides):
    return dict({'observed_at': NOW.isoformat(), 'period_start': START.isoformat(), 'period_end': END.isoformat(),
                 'identity': 'one', 'source': 'measured', 'available': True, 'used_minutes': 0,
                 'pending_minutes': 0, 'paid_usd': 0, 'pending_paid_usd': 0}, **overrides)


def fixture():
    p = {'account': 'shared', 'kind': 'hosted', 'architecture': 'amd64', 'os': 'linux',
         'labels': ['ubuntu-latest'], 'workloads': ['standard'], 'rate': '0.006',
         'sku': 'actions_linux', 'free_eligible': True, 'allow_untrusted': True}
    return {'version': 2, 'accounts': {'shared': {'source': 'manual', 'identity': 'one', 'free_minutes': 2,
                                                'manual': sample()}},
            'providers': {'github': p}, 'routes': [{'org': 'first', 'variable': 'RUNNER', 'repositories': ['first/repo'],
                'architecture': 'amd64', 'workload': 'standard', 'providers': ['github'], 'initial_value': '["ubuntu-latest"]'}]}


class FakeAPI:
    def __init__(self):
        self.value = '["ubuntu-latest"]'
        self.repos = ['first/repo']
        self.patches = 0
        self.lose_patch_response = False

    def request(self, path, method='GET', payload=None):
        if method == 'PATCH':
            self.patches += 1
            self.value = payload['value']
            if self.lose_patch_response:
                raise OSError('lost response')
            return None
        if path.startswith('/repos/'):
            if path.endswith('?per_page=1'):
                return {'variables': []}
            raise NotFound('not found')
        return {'value': self.value, 'visibility': 'selected'}

    def pages(self, path, key):
        return [{'full_name': name} for name in self.repos]


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'db.sqlite3'
        self.config = fixture()
        self.route = self.config['routes'][0]
        self.account = self.config['accounts']['shared']
        self.collectors = Collectors(Mock())
        self.state = self.enterContext(State(self.path))

    def router(self, **overrides):
        obs = from_snapshot(self.account, sample(**overrides), START, END, NOW)
        return Router(self.config, self.state, self.collectors, {'shared': obs}, EPOCH)

    def test_billing_granularity(self):
        p = {'quantum': 60}
        self.assertEqual(billed(p, 1), Decimal(1))
        self.assertEqual(billed(dict(p, rounding='nearest'), 29), Decimal(0))
        self.assertEqual(billed(dict(p, rounding='nearest'), 31), Decimal(1))
        self.assertAlmostEqual(float(billed(dict(p, quantum=1), 30)), 0.5)
        self.assertEqual(billed(dict(p, minimum=120), 1), Decimal(2))

    def test_priority_fallback(self):
        self.config['accounts']['second'] = {'source': 'manual', 'identity': 'two', 'free_minutes': 10,
                                             'manual': sample(identity='two')}
        self.config['providers']['backup'] = dict(self.config['providers']['github'], account='second')
        self.route['providers'].append('backup')
        obs = from_snapshot(self.account, sample(used_minutes=2), START, END, NOW)
        other = from_snapshot(self.config['accounts']['second'], sample(identity='two'), START, END, NOW)
        router = Router(self.config, self.state, self.collectors, {'shared': obs, 'second': other}, EPOCH)
        choice, rejected, _ = router.decide(self.route)
        self.assertEqual(choice.name, 'backup')
        self.assertEqual(rejected['github'], 'budget-exhausted')

    def test_full_billing_cycle_simulation(self):
        self.account.update(free_minutes=60, reserve_minutes=5)
        self.config['providers']['github']['duration'] = 60
        self.config['providers']['github']['rate'] = '0.001'
        self.route['demand_jobs'] = 1

        def decision(now, used):
            start, end = period({}, now)
            obs = from_snapshot(self.account, sample(identity='one', observed_at=now.isoformat(),
                                                     period_start=start.isoformat(), period_end=end.isoformat(),
                                                     used_minutes=used), start, end, now)
            return Router(self.config, self.state, self.collectors, {'shared': obs},
                          int(now.timestamp())).decide(self.route)[0]

        for day in range(1, 29):
            self.assertIsNotNone(decision(dt.datetime(2026, 12, day, 12, tzinfo=UTC), (day - 1) * 2))
        for day in range(29, 32):
            self.assertIsNone(decision(dt.datetime(2026, 12, day, 12, tzinfo=UTC), (day - 1) * 2))
        self.assertIsNotNone(decision(dt.datetime(2027, 1, 1, 12, tzinfo=UTC), 0))

    def test_reported_usage_never_regresses(self):
        def reported(credits, paid):
            return Observation(START, END, NOW, 'reported-plus-overlay', Decimal(0), Decimal(credits),
                               Decimal(paid), Decimal(0), Decimal(0), Decimal(0), True)
        self.assertEqual(high_water(self.state, 'acct', reported('1.0', '0.2')).credits, Decimal(1))
        self.assertEqual(high_water(self.state, 'acct', reported('0.5', '0.1')).paid, Decimal('0.2'))
        later = Observation(END, END + dt.timedelta(days=31), END, 'reported', Decimal(0), Decimal(0),
                            Decimal(0), Decimal(0), Decimal(0), Decimal(0), True)
        self.assertEqual(high_water(self.state, 'acct', later).credits, 0)

    def test_identity_and_config_cross_checks(self):
        self.account.update(source='snapshot', path='/data/missing.json')
        with self.assertRaises(ValueError):
            from_snapshot(self.account, sample(identity='other'), START, END, NOW)
        self.account.update(free_usd='1', free_minutes=2)
        with self.assertRaises(ValueError):
            validate(self.config)

    def test_environment_separation(self):
        with patch.dict(os.environ, {'ROUTER_READ_TOKEN': 'read', 'ROUTER_WRITE_TOKEN': 'write'}, clear=True):
            validate_environment(self.config, True)
        with patch.dict(os.environ, {'ROUTER_READ_TOKEN': 'same', 'ROUTER_WRITE_TOKEN': 'same'}, clear=True):
            with self.assertRaises(ValueError):
                validate_environment(self.config, True)

    def test_shared_across_orgs_and_pending(self):
        other = dict(self.route, org='second', repositories=['second/repo'])
        r = self.router(pending_minutes=1)
        self.assertEqual(r.decide(self.route)[0].name, 'github')
        self.assertIsNone(r.decide(other)[0])
        self.assertIsNone(self.router(pending_minutes=2).decide(self.route)[0])

    def test_distinct_paid_pending_and_budget(self):
        self.account.update(free_minutes=0, paid_usd='0.009')
        self.assertIsNotNone(self.router(pending_paid_usd='0.003').decide(self.route)[0])
        self.assertIsNone(self.router(pending_paid_usd='0.004').decide(self.route)[0])

    def test_billing_periods_and_cycle(self):
        for month in (11, 12, 1, 2, 3):
            year = 2026 if month >= 11 else 2027
            now = dt.datetime(year, month, 20, tzinfo=UTC)
            start, end = period({}, now)
            self.assertEqual(start.day, 1)
            before = end - dt.timedelta(seconds=1)
            s = sample(observed_at=before.isoformat(), period_start=start.isoformat(), period_end=end.isoformat(), used_minutes=2)
            old = from_snapshot(self.account, s, start, end, before)
            self.assertEqual(old.minutes, 2)
            start2, end2 = period({}, end)
            with self.assertRaises(ValueError):
                from_snapshot(self.account, s, start2, end2, end)
            reset = from_snapshot(self.account, dict(s, observed_at=end.isoformat(), period_start=start2.isoformat(),
                                                     period_end=end2.isoformat(), used_minutes=0), start2, end2, end)
            self.assertEqual(reset.minutes, 0)
        self.assertEqual(period({'day': 15}, NOW)[0].day, 15)
        self.assertEqual(period({'days': 7, 'anchor': '2026-12-01T00:00:00Z'}, NOW)[0], NOW)

    def test_snapshot_stale_missing_wrong_type(self):
        self.account.update(source='snapshot', max_age=30)
        for data in [sample(available='true'), sample(observed_at=(NOW - dt.timedelta(seconds=31)).isoformat()),
                     sample(used_minutes='NaN'), sample(source='unknown')]:
            with self.assertRaises(ValueError):
                from_snapshot(self.account, data, START, END, NOW)
        data = sample()
        del data['pending_paid_usd']
        with self.assertRaises(KeyError):
            from_snapshot(self.account, data, START, END, NOW)

    def test_shared_fetch_cached_including_failure(self):
        adapter = Mock(side_effect=OSError('token data is never returned'))
        collector = Collectors(None, {'manual': adapter})
        self.assertEqual(collector.collect('shared', self.account, NOW), 'unreachable')
        self.assertEqual(collector.collect('shared', self.account, NOW), 'unreachable')
        adapter.assert_called_once()

    def test_github_sku(self):
        api = Mock()
        row = {'product': 'Actions', 'unitType': 'minutes', 'sku': 'actions_linux',
               'date': '2026-12-01', 'grossAmount': '0.40', 'netAmount': '0.10'}
        api.request.return_value = {'usageItems': [row, dict(row, sku='large', grossAmount='0.50', netAmount='0.50')]}
        pending = Path(self.temp.name) / 'pending.json'
        pending.write_text(json.dumps(sample(identity='ent', pending_usd='0.10', pending_paid_usd='0.02')))
        account = {'source': 'github-enterprise', 'owner': 'ent', 'pending_path': str(pending),
                   'sku_classes': {'actions_linux': 'included', 'large': 'paid'}}
        obs = github_observation(account, api, START, END, NOW)
        self.assertEqual(str(obs.credits), '0.40')
        self.assertEqual(str(obs.paid), '0.60')
        self.assertEqual(str(obs.pending_usd), '0.10')
        self.assertEqual(str(obs.pending_paid), '0.02')
        api.request.assert_called_once_with('/enterprises/ent/settings/billing/usage?year=2026&month=12')
        del account['sku_classes']['large']
        with self.assertRaises(KeyError):
            github_observation(account, api, START, END, NOW)

    def test_priority_and_faster_cost(self):
        p = self.config['providers']['github']
        p['duration'] = 180
        self.config['providers']['fast'] = dict(p, rate='0.012', duration=40, quantum=1)
        self.route['providers'].append('fast')
        self.account.update(free_minutes=0, paid_usd=1)
        self.route['strategy'] = 'priority'
        self.assertEqual(self.router().decide(self.route)[0].name, 'github')
        self.route['strategy'] = 'lowest-cost'
        self.assertEqual(self.router().decide(self.route)[0].name, 'fast')
        self.state.complete(key_for(self.route), 'github', '["ubuntu-latest"]', EPOCH - 1)
        self.assertEqual(self.router().decide(self.route)[0].name, 'github')
        p['architecture'] = 'arm64'
        choice, rejected, _ = self.router().decide(self.route)
        self.assertEqual(choice.name, 'fast')
        self.assertEqual(rejected['github'], 'incompatible')

    def test_untrusted_persistent_guard_and_group(self):
        p = self.config['providers']['github']
        p.update(kind='persistent', group='CI', group_id=123, labels=['self-hosted', 'linux', 'x64'], allow_untrusted=False)
        self.assertEqual(self.router().decide(self.route)[1]['github'], 'untrusted-rejected')
        p['allow_untrusted'] = True
        self.assertEqual(self.router().decide(self.route)[1]['github'], 'untrusted-rejected')
        api = Mock()
        group = {'id': 123, 'name': 'CI', 'restricted_to_workflows': False, 'allows_public_repositories': False}
        runner = {'status': 'online', 'busy': False, 'labels': [{'name': x} for x in p['labels']]}
        api.pages.side_effect = [[group], [runner, dict(runner, status='offline')]]
        with patch.dict(os.environ, {'ROUTER_READ_TOKEN': 'test'}), patch('router.providers.GitHub', return_value=api):
            self.assertTrue(self.collectors.capacity(self.route, p))
        api.pages.side_effect = [[], []]
        with patch.dict(os.environ, {'ROUTER_READ_TOKEN': 'test'}), patch('router.providers.GitHub', return_value=api):
            self.assertFalse(Collectors(Mock()).capacity(dict(self.route, repositories=['first/other']), p))
        api.pages.side_effect = [[dict(group, restricted_to_workflows=True)], [runner]]
        with patch.dict(os.environ, {'ROUTER_READ_TOKEN': 'test'}), patch('router.providers.GitHub', return_value=api):
            self.assertFalse(Collectors(Mock()).capacity(self.route, p))

    def test_lock_migrations_and_restart_recovery(self):
        old = Path(self.temp.name) / 'v1.sqlite3'
        with contextlib.closing(sqlite3.connect(old)) as db:
            db.executescript(MIGRATIONS[0] + 'PRAGMA user_version=1;')
        with lock(old), State(old) as s:
            self.assertEqual(s.one('PRAGMA user_version')[0], len(MIGRATIONS))
            with self.assertRaises(Locked):
                with lock(old):
                    self.fail('overlapping service')
            api = FakeAPI()
            api.lose_patch_response = True
            with self.assertRaises(OSError):
                Publisher(api, s).publish(self.route, '!', BLOCKED, EPOCH)
        with lock(old), State(old) as s:
            self.assertFalse(Publisher(api, s).publish(self.route, '!', BLOCKED, EPOCH + 1))
            self.assertEqual(api.patches, 1)
            self.assertEqual(s.active(key_for(self.route))[1], BLOCKED)

    def test_scope_conflicts_and_verification(self):
        api = FakeAPI()
        pub = Publisher(api, self.state)
        api.repos.append('first/other')
        with self.assertRaises(ValueError):
            pub.publish(self.route, '!', BLOCKED, EPOCH)
        api.repos.pop()
        api.value = 'changed-out-of-band'
        with self.assertRaises(ValueError):
            pub.publish(self.route, '!', BLOCKED, EPOCH)
        self.assertEqual(api.patches, 0)

    def test_poll_modes_and_secret_redaction(self):
        self.account['manual']['used_minutes'] = 2
        api = FakeAPI()
        with patch('router.service.GitHub', return_value=api), patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'hidden'}):
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(poll(self.config, self.state, Mock(), False, threading.Event(), NOW), 2)
                self.assertEqual(api.patches, 0)
                self.assertEqual(poll(self.config, self.state, Mock(), True, threading.Event(), NOW), 2)
        self.assertNotIn('hidden', output.getvalue())
        self.assertEqual(api.value, BLOCKED)

    def test_poll_shadow_and_unknown_selector_fail_closed(self):
        class ShadowAPI(FakeAPI):
            def request(self, path, method='GET', payload=None):
                if path.startswith('/repos/') and not path.endswith('?per_page=1'):
                    return {'value': 'local', 'visibility': 'selected'}
                return super().request(path, method, payload)

        with patch('router.service.GitHub', return_value=ShadowAPI()), \
                patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'hidden'}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(poll(self.config, self.state, Mock(), True, threading.Event(), NOW), 1)
        self.assertFalse(any(row[0] == key_for(self.route) for row in self.state.db.execute('SELECT key FROM intent')))

        class UnknownAPI(FakeAPI):
            def __init__(self):
                super().__init__()
                self.value = '["someone-elses-runner"]'

        with patch('router.service.GitHub', return_value=UnknownAPI()), \
                patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'hidden'}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(poll(self.config, self.state, Mock(), True, threading.Event(), NOW), 1)
        self.assertIsNone(self.state.active(key_for(self.route)))

    def test_alert_dedupe(self):
        http = Mock()
        env = {'ROUTER_DISCORD_WEBHOOK': 'https://discord.com/api/webhooks/123/not-a-real-secret'}
        with patch.dict(os.environ, env):
            alerts = Alerts(http, self.state, self.config, True)
            for status in ('ok', 'unavailable', 'unavailable', 'ok', 'ok'):
                alerts.set('provider', status, EPOCH)
        self.assertEqual(http.request.call_count, 2)

    def test_validate(self):
        self.assertEqual(validate(self.config), self.config)
        for text in ('{"duplicate":1,"duplicate":2}', '{"bad":NaN}'):
            with self.assertRaises(ValueError):
                decode(text)
        self.config['accounts']['duplicate'] = dict(self.account, source='snapshot', path='/data.json',
                                                    manual=None, identity='one')
        with self.assertRaises(ValueError):
            validate(self.config)
        path = Path(self.temp.name) / 'invalid'
        path.write_text(json.dumps(self.config))
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(['validate', '--config', str(path)]), 1)
        self.assertNotIn('/data.json', output.getvalue())

    def test_retries_rate_limit_and_redaction(self):
        http = HTTP()
        url = 'https://api.github.com/example'
        hdr = Message()
        hdr['Retry-After'] = '10'
        with patch.object(http.opener, 'open', side_effect=urllib.error.HTTPError(url, 429, 'secret', hdr, None)) as req:
            for _ in range(2):
                with self.assertRaisesRegex(OSError, '^rate limited$'):
                    http.request(url, {})
            req.assert_called_once()
        http.blocked.clear()
        with patch.object(http.opener, 'open', side_effect=OSError('secret')) as req, patch('router.providers.time.sleep') as sleep:
            with self.assertRaisesRegex(OSError, '^request failed$'):
                http.request(url, {})
            self.assertEqual(req.call_count, 3)
            self.assertEqual([arg.args[0] for arg in sleep.call_args_list], [1, 2])

    def test_pagination_incomplete(self):
        api = GitHub(Mock(), 'token')
        api.http.request.return_value = {'total_count': 2, 'repositories': [{'full_name': 'first/repo'}]}
        with self.assertRaises(ValueError):
            api.pages('/path', 'repositories')
