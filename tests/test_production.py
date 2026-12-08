"""Regression tests for the production-readiness audit (PR #2)."""
import contextlib
import datetime as dt
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
from decimal import Decimal
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch

from runner_router import UTC
from router.config import period, validate
from router.policy import BLOCKED, Router, canonical, key_for, value_for
from router.providers import (Collectors, HTTP, NotFound, Observation, blacksmith_observation,
                              collect_github_jobs, estimate_jobs, from_snapshot, github_observation,
                              job_statistics)
from router.service import Publisher, main, metrics, poll
from router.state import MIGRATIONS, State, lock

NOW = dt.datetime(2026, 12, 8, 12, tzinfo=UTC)
START, END = period({}, NOW)
EPOCH = int(NOW.timestamp())


def sample(**overrides):
    return dict({'observed_at': NOW.isoformat(), 'period_start': START.isoformat(),
                 'period_end': END.isoformat(), 'identity': 'one', 'source': 'measured',
                 'available': True, 'used_minutes': 0, 'pending_minutes': 0, 'paid_usd': 0,
                 'pending_paid_usd': 0}, **overrides)


def config():
    return {
        'version': 2,
        'accounts': {'shared': {'source': 'manual', 'identity': 'one', 'free_minutes': 10,
                                'manual': sample()}},
        'providers': {'free': {'account': 'shared', 'kind': 'hosted', 'architecture': 'amd64',
                               'os': 'linux', 'labels': ['free-runner'], 'workloads': ['standard'],
                               'rate': '0.002', 'duration': 60, 'free_eligible': True,
                               'allow_untrusted': True}},
        'routes': [{'org': 'first', 'variable': 'RUNNER', 'repositories': ['first/repo'],
                    'architecture': 'amd64', 'workload': 'standard', 'providers': ['free'],
                    'initial_value': '["free-runner"]'}],
    }


def cli(outputs, codes=None):
    """subprocess.run replacement that writes CLI output to the file argument."""
    outputs = list(outputs)
    codes = list(codes) if codes else [0] * len(outputs)
    def run(argv, **kwargs):
        text = outputs.pop(0) if outputs else ''
        if text:
            out = kwargs.get('stdout')
            if out is not None and hasattr(out, 'write'):
                out.write(text)
        return Mock(returncode=codes.pop(0) if codes else 0)
    return run

class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / 'db.sqlite3'
        self.state = self.enterContext(State(self.path))

    def router(self, cfg, simulated=False, stats=None, queue_times=None, success=None):
        obs = {}
        for name, a in cfg['accounts'].items():
            if a['source'] == 'manual':
                obs[name] = from_snapshot(a, a['manual'], START, END, NOW)
        return Router(cfg, self.state, Mock(), obs, EPOCH, stats, None, queue_times, success,
                      simulated=simulated)


class HTTPTests(unittest.TestCase):
    def setUp(self):
        self.http = HTTP()
        self.url = 'https://api.github.com/example'
        self.headers = {'Authorization': 'Bearer secret'}

    def error(self, code, **headers):
        hdr = Message()
        for key, value in headers.items():
            hdr[key.replace('_', '-')] = value
        return urllib.error.HTTPError(self.url, code, 'server secret', hdr, None)

    def test_permanent_errors_are_not_retried(self):
        for code, expected in ((401, 'HTTP 401'), (403, 'HTTP 403')):
            with self.subTest(code=code), \
                    patch.object(self.http.opener, 'open', side_effect=self.error(code)) as opener, \
                    patch('router.providers.time.sleep') as sleep:
                with self.assertRaisesRegex(OSError, '^' + expected + '$'):
                    self.http.request(self.url, self.headers)
                self.assertEqual(opener.call_count, 1)
                sleep.assert_not_called()

    def test_not_found_is_not_retried(self):
        with patch.object(self.http.opener, 'open', side_effect=self.error(404)) as opener:
            with self.assertRaises(NotFound):
                self.http.request(self.url, self.headers)
        self.assertEqual(opener.call_count, 1)

    def test_server_errors_retry_with_backoff(self):
        with patch.object(self.http.opener, 'open', side_effect=self.error(503)) as opener, \
                patch('router.providers.time.sleep') as sleep:
            with self.assertRaisesRegex(OSError, '^request failed$'):
                self.http.request(self.url, self.headers)
        self.assertEqual(opener.call_count, 3)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [1, 2])

    def test_retry_after_and_reset_are_honoured(self):
        with patch.object(self.http.opener, 'open',
                          side_effect=self.error(429, Retry_After='12')):
            with self.assertRaisesRegex(OSError, '^rate limited$'):
                self.http.request(self.url, self.headers)
        self.assertGreater(self.http.blocked[('api.github.com', 'Bearer secret')], 11)

        reset = str(int(__import__('time').time()) + 30)
        with patch.object(self.http.opener, 'open',
                          side_effect=self.error(429, X_RateLimit_Remaining='0',
                                                 X_RateLimit_Reset=reset)):
            with self.assertRaisesRegex(OSError, '^rate limited$'):
                self.http.request(self.url, {'Authorization': 'Bearer other'})
        self.assertGreater(self.http.blocked[('api.github.com', 'Bearer other')], 25)

        hdr_date = 'Wed, 09 Dec 2026 12:00:12 GMT'
        with patch.object(self.http.opener, 'open',
                          side_effect=self.error(429, Retry_After=hdr_date)):
            with self.assertRaisesRegex(OSError, '^rate limited$'):
                self.http.request(self.url, {'Authorization': 'Bearer third'})
        self.assertGreater(self.http.blocked[('api.github.com', 'Bearer third')], 1)

    def test_one_credential_limit_does_not_block_another(self):
        with patch.object(self.http.opener, 'open', side_effect=self.error(429, Retry_After='60')):
            with self.assertRaises(OSError):
                self.http.request(self.url, {'Authorization': 'Bearer blocked'})
        with patch.object(self.http.opener, 'open', return_value=Mock(
                __enter__=Mock(return_value=Mock(read=Mock(return_value=b'{"ok":true}'))),
                __exit__=Mock(return_value=False))) as opener:
            self.assertEqual(self.http.request(self.url, {'Authorization': 'Bearer healthy'}),
                             {'ok': True})
            opener.assert_called_once()

    def test_secondary_limit_is_credential_scoped_but_survives_cycles(self):
        with patch.object(self.http.opener, 'open',
                          side_effect=self.error(403, Retry_After='60')) as opener:
            for _ in range(2):
                with self.assertRaisesRegex(OSError, '^rate limited$'):
                    self.http.request(self.url, {'Authorization': 'Bearer one'})
        self.assertEqual(opener.call_count, 1)

    def test_patch_is_never_retried(self):
        with patch.object(self.http.opener, 'open', side_effect=self.error(500)) as opener:
            with self.assertRaisesRegex(OSError, '^request failed$'):
                self.http.request(self.url, self.headers, 'PATCH', {'value': 'x'})
        self.assertEqual(opener.call_count, 1)


class MetricsTests(Base):
    def write(self, data):
        path = Path(self.temp.name) / 'metrics.json'
        path.write_text(json.dumps(data))
        return str(path)

    def test_metrics_missing_stale_invalid_never_raise(self):
        cfg = config()
        self.assertEqual(metrics(None, cfg, NOW), ({}, {}, {}, {}, {}))
        self.assertEqual(metrics(str(Path(self.temp.name) / 'missing.json'), cfg, NOW),
                         ({}, {}, {}, {}, {}))
        stale = self.write({'observed_at': (NOW - dt.timedelta(seconds=1000)).isoformat(), 'rows': {}})
        self.assertEqual(metrics(stale, cfg, NOW), ({}, {}, {}, {}, {}))
        broken = self.write({'observed_at': NOW.isoformat(), 'rows': {'x': []}})
        self.assertEqual(metrics(broken, cfg, NOW), ({}, {}, {}, {}, {}))

    def test_valid_metrics_influence_decisions(self):
        cfg = config()
        path = self.write({'observed_at': NOW.isoformat(), 'rows': {
            key_for(cfg['routes'][0]): {'free': {'avg_seconds': 30, 'avg_queue_seconds': 600,
                                                  'success_fraction': '0.5', 'queued': 2}}}})
        durations, queues, queue_times, success, audit = metrics(path, cfg, NOW)
        idx = key_for(cfg['routes'][0]), 'free'
        self.assertEqual(durations[idx], 30)
        self.assertEqual(queue_times[idx], 600)
        self.assertEqual(success[idx], Decimal('0.5'))
        self.assertEqual(queues[idx], 2)
        self.assertIn('free', audit[key_for(cfg['routes'][0])])
        with patch('router.providers.GitHub', return_value=Mock()), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), False, threading.Event(), NOW,
                                  metrics_path=path), 0)

    def test_invalid_metrics_do_not_terminate_poll(self):
        cfg = config()
        broken = Path(self.temp.name) / 'broken.json'
        broken.write_text('{"observed_at": NaN}')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), False, threading.Event(), NOW,
                                  metrics_path=str(broken)), 0)


class SelfHostedTests(Base):
    def github_config(self, rate='0'):
        cfg = config()
        cfg['accounts'] = {'gh': {'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                                  'paid_usd': '1', 'reserve_usd': '0.01',
                                  'sku_classes': {'actions_linux': 'included'}}}
        cfg['providers'] = {'hosted': {
            'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64', 'os': 'linux',
            'labels': ['ubuntu-latest'], 'workloads': ['standard'], 'rate': '0.006',
            'sku': 'actions_linux', 'duration': 60, 'allow_untrusted': True}}
        cfg['providers']['self'] = {
            'account': 'gh', 'kind': 'persistent', 'architecture': 'amd64', 'os': 'linux',
            'labels': ['self-hosted', 'linux', 'x64'], 'workloads': ['standard'], 'rate': rate,
            'duration': 60, 'group': 'CI', 'group_id': 7, 'min_idle': 1,
            'max_utilization': '0.9', 'trusted': True}
        cfg['routes'][0]['providers'] = ['self']
        cfg['routes'][0]['audience'] = 'trusted'
        cfg['routes'][0]['initial_value'] = value_for(cfg['providers']['self'])
        return cfg

    def obs(self, cfg):
        return Observation(START, END, NOW, 'reported', Decimal(0), Decimal(0), Decimal(0),
                           Decimal(0), Decimal(0), Decimal(0), True, 'reported')

    def test_free_eligible_is_rejected_for_github_hosted(self):
        cfg = self.github_config()
        cfg['providers']['hosted']['free_eligible'] = True
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_zero_cost_self_hosted_needs_no_sku(self):
        cfg = self.github_config()
        r = self.router(cfg)
        r.observations = {'gh': self.obs(cfg)}
        r.collectors = Mock(capacity=Mock(return_value=True))
        choice, rejected, _ = r.decide(cfg['routes'][0])
        self.assertEqual(choice.name, 'self')
        self.assertEqual(choice.estimated, 0)

    def test_self_hosted_infrastructure_cost_uses_paid_budget(self):
        cfg = self.github_config(rate='0.01')
        r = self.router(cfg)
        r.observations = {'gh': self.obs(cfg)}
        r.collectors = Mock(capacity=Mock(return_value=True))
        self.assertEqual(r.decide(cfg['routes'][0])[0].name, 'self')
        cfg['accounts']['gh']['paid_usd'] = '0.005'
        r = self.router(cfg)
        r.observations = {'gh': self.obs(cfg)}
        r.collectors = Mock(capacity=Mock(return_value=True))
        self.assertEqual(r.decide(cfg['routes'][0])[1]['self'], 'budget-exhausted')

    def test_complete_apply_lifecycle_for_github_self_hosted(self):
        cfg = self.github_config()
        cfg['providers']['self']['allow_untrusted'] = False
        cfg['routes'][0]['audience'] = 'trusted'
        api = FakeGitHub()
        api.value = cfg['routes'][0]['initial_value']
        with patch('router.service.GitHub', return_value=api), \
                patch('router.providers.GitHub', return_value=api), \
                patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'write', 'ROUTER_READ_TOKEN': 'read',
                                       'ROUTER_BILLING_TOKEN': 'bill'}):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(poll(cfg, self.state, Mock(), True, threading.Event(), NOW), 0)
        self.assertEqual(api.value, value_for(cfg['providers']['self']))
        self.assertEqual(self.state.active(key_for(cfg['routes'][0]))[0], 'self')


class FakeGitHub:
    def __init__(self):
        self.value = '["self-hosted","linux","x64"]'
        self.patches = 0

    def request(self, path, method='GET', payload=None):
        if method == 'PATCH':
            self.patches += 1
            self.value = payload['value']
            return None
        if path.startswith('/repos/') and path.endswith('?per_page=1'):
            return {'variables': []}
        if '/settings/billing/usage' in path:
            return {'usageItems': []}
        if '/orgs/' in path and '/repos' in path:
            return [{'full_name': 'first/repo', 'archived': False, 'private': False}]
        if '/actions/runs/' in path and '/attempts/' in path:
            return {'total_count': 0, 'jobs': []}
        if '/actions/runs?' in path:
            return {'total_count': 0, 'workflow_runs': []}
        if path.startswith('/repos/'):
            raise NotFound('no variable')
        if '/runner-groups?' in path:
            return {'runner_groups': [{'id': 7, 'name': 'CI', 'restricted_to_workflows': False,
                                       'allows_public_repositories': False}]}
        if path.endswith('/runners?per_page=100&page=1'):
            return {'runners': [{'status': 'online', 'busy': False,
                                 'labels': [{'name': x} for x in ('self-hosted', 'linux', 'x64')]}]}
        return {'value': self.value, 'visibility': 'selected'}

    def pages(self, path, key, extra=''):
        if key == 'repositories':
            return [{'full_name': 'first/repo'}]
        if key == 'runner_groups':
            return [{'id': 7, 'name': 'CI', 'restricted_to_workflows': False,
                     'allows_public_repositories': False}]
        if key == 'runners':
            return [{'status': 'online', 'busy': False,
                     'labels': [{'name': x} for x in ('self-hosted', 'linux', 'x64')]}]
        return []


class SelectorTests(Base):
    class API:
        def __init__(self, value):
            self.value = value
            self.patches = 0

        def request(self, path, method='GET', payload=None):
            if method == 'PATCH':
                self.patches += 1
                self.value = payload['value']
                return None
            return {'value': self.value, 'visibility': 'selected'}

        def pages(self, path, key):
            return [{'full_name': 'first/repo'}]

    def route(self, initial='[ "free-runner" ]'):
        return {'org': 'first', 'variable': 'RUNNER', 'repositories': ['first/repo'],
                'initial_value': initial}

    def test_equivalent_values_do_not_republish(self):
        api = self.API('[ "free-runner" ]')
        pub = Publisher(api, self.state)
        self.assertFalse(pub.publish(self.route(), 'free', value_for({'labels': ['free-runner']}), EPOCH))
        self.assertEqual(api.patches, 0)
        self.assertEqual(self.state.active(key_for(self.route()))[1], '["free-runner"]')

    def test_group_key_order_and_pending_intent(self):
        first = value_for({'labels': ['x'], 'group': 'CI'})
        reordered = '{"labels":["x"],"group":"CI"}'
        route = self.route(initial=reordered)
        api = self.API(reordered)
        pub = Publisher(api, self.state)
        self.assertFalse(pub.publish(route, 'p', first, EPOCH))
        self.state.write('INSERT INTO intent VALUES (?, ?, ?)', (key_for(route), '["old"]', first))
        api.value = first
        self.assertFalse(pub.publish(route, 'p', first, EPOCH + 1))
        self.assertIsNone(self.state.one('SELECT * FROM intent WHERE key=?', (key_for(route),)))

    def test_conflicting_external_change_still_fails(self):
        api = self.API('["other"]')
        with self.assertRaises(ValueError):
            Publisher(api, self.state).publish(self.route(), 'free', '["free-runner"]', EPOCH)
        self.assertEqual(api.patches, 0)

    def test_blocked_is_distinct_from_labels(self):
        self.assertNotEqual(canonical(BLOCKED), canonical('["free-runner"]'))
        cfg = config()
        cfg['providers']['free']['labels'] = ['router-blocked']
        with self.assertRaises(ValueError):
            validate(cfg)


class FreeRecoveryTests(Base):
    def cfg(self):
        cfg = config()
        cfg['accounts']['paid'] = {'source': 'manual', 'identity': 'two', 'paid_usd': '10',
                                   'manual': sample(identity='two')}
        cfg['providers']['paid'] = dict(cfg['providers']['free'], account='paid', rate='0.01',
                                        labels=['paid-runner'], free_eligible=False)
        cfg['routes'][0]['providers'] = ['free', 'paid']
        cfg['routes'][0]['cooldown'] = 3600
        cfg['routes'][0]['recovery_grace'] = 300
        return cfg

    def decide(self, cfg, now=EPOCH):
        r = self.router(cfg, simulated=True)
        r.now = now
        return r.decide(cfg['routes'][0])[0]

    def test_paid_cooldown_does_not_block_free_recovery(self):
        cfg = self.cfg()
        key = key_for(cfg['routes'][0])
        self.state.simulate(key, 'paid', value_for(cfg['providers']['paid']), EPOCH - 400)
        self.assertEqual(self.decide(cfg).name, 'free')

    def test_recovery_waits_for_grace_to_avoid_flapping(self):
        cfg = self.cfg()
        key = key_for(cfg['routes'][0])
        self.state.simulate(key, 'paid', value_for(cfg['providers']['paid']), EPOCH - 10)
        self.assertEqual(self.decide(cfg).name, 'paid')
        cfg['routes'][0]['free_recovery'] = False
        self.state.simulate(key, 'paid', value_for(cfg['providers']['paid']), EPOCH - 4000)
        self.assertEqual(self.decide(cfg).name, 'paid')

    def test_dry_run_keeps_simulated_state_and_switches(self):
        cfg = self.cfg()
        cfg['routes'][0]['cooldown'] = 0
        key = key_for(cfg['routes'][0])
        self.state.simulate(key, 'paid', value_for(cfg['providers']['paid']), EPOCH - 400)
        with contextlib.redirect_stdout(io.StringIO()):
            poll(cfg, self.state, Mock(), False, threading.Event(), NOW)
        self.assertEqual(self.state.simulated(key)[0], 'free')
        self.assertIsNone(self.state.active(key))


class OverrideTests(Base):
    def test_override_while_scheduler_holds_lock(self):
        cfg = config()
        cfg['accounts']['paid'] = {'source': 'manual', 'identity': 'two', 'paid_usd': '10',
                                   'manual': sample(identity='two')}
        cfg['providers']['paid'] = dict(cfg['providers']['free'], account='paid',
                                        labels=['paid-runner'], free_eligible=False)
        cfg['routes'][0]['providers'] = ['free', 'paid']
        config_path = Path(self.temp.name) / 'config.json'
        config_path.write_text(json.dumps(cfg))
        route = key_for(cfg['routes'][0])
        with lock(self.path):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['override', '--config', str(config_path), '--db',
                                       str(self.path), '--route', route, '--provider', 'paid']), 0)
            self.assertEqual(self.state.one('SELECT provider FROM overrides')[0], 'paid')
            with contextlib.redirect_stdout(io.StringIO()):
                poll(cfg, self.state, Mock(), False, threading.Event(), NOW)
            self.assertEqual(self.state.simulated(route)[0], 'paid')
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(['override', '--config', str(config_path), '--db',
                                       str(self.path), '--route', route]), 0)
        self.assertIsNone(self.state.one('SELECT provider FROM overrides'))


class BlacksmithTests(Base):
    counter = 0

    def setUp(self):
        super().setUp()
        environment = patch.dict(os.environ, {'BLACKSMITH_HOME': self.temp.name, 'BLACKSMITH_TOKEN': ''})
        environment.start()
        self.addCleanup(environment.stop)

    def account(self, **overrides):
        return dict({'source': 'blacksmith-cli', 'identity': 'acme', 'organization': 'acme',
                     'free_minutes': 100, 'reserve_minutes': 5, 'token_env': 'BLACKSMITH_TOKEN',
                     'timeout': 5}, **overrides)

    def script(self, payload='{}', code=0, auth_payload='{}', auth_code=0, padding=0,
               record=None, sleep=0):
        """A real executable that mimics the CLI, so Popen/pipe behaviour is tested."""
        BlacksmithTests.counter += 1
        path = Path(self.temp.name) / f'fake-cli-{BlacksmithTests.counter}.py'
        source = """#!%(python)s
import json, os, sys, time
if %(sleep)d:
    time.sleep(%(sleep)d)
args = sys.argv[1:]
if args and args[0] == "auth":
    data = sys.stdin.read()
    home = os.environ.get("HOME", "")
    if home:
        with open(os.path.join(home, "token"), "w") as handle:
            handle.write(data)
    sys.stdout.write(%(auth_payload)r)
    sys.exit(%(auth_code)d)
if %(record)r:
    with open(%(record)r, "w") as handle:
        json.dump({"argv": args, "env": dict(os.environ),
                   "home": os.environ.get("HOME")}, handle)
sys.stdout.write(%(payload)r + " " * %(padding)d)
sys.exit(%(code)d)
""" % {'python': sys.executable, 'sleep': sleep, 'auth_payload': auth_payload,
       'auth_code': auth_code, 'record': str(record) if record else None,
       'payload': payload, 'padding': padding, 'code': code}
        path.write_text(source)
        path.chmod(0o755)
        return str(path)

    def test_real_subprocess_uses_stdin_token_and_isolated_home(self):
        record = Path(self.temp.name) / 'invocation.json'
        payload = json.dumps({'organization': 'acme', 'summary': {'billingMinutes': 42,
                                                                 'estimatedCost': '0.21'}})
        cli = self.script(payload, record=record)
        root = Path(self.temp.name) / 'blacksmith'
        with patch.dict(os.environ, {'BLACKSMITH_TOKEN': 'top-secret',
                                     'BLACKSMITH_HOME': str(root),
                                     'ROUTER_WRITE_TOKEN': 'must-not-leak'}):
            obs = blacksmith_observation(self.account(cli=cli), START, END, NOW)
        self.assertEqual(obs.pending_minutes, 42)
        # Estimated cost is exposure, never reported paid expenditure.
        self.assertEqual(obs.paid, Decimal(0))
        self.assertEqual(obs.pending_paid, Decimal('0.21'))
        self.assertEqual(obs.source, 'estimated')
        seen = json.loads(record.read_text())
        self.assertEqual(seen['argv'][0], 'usage')
        self.assertNotIn('top-secret', seen['argv'])
        homes = [p for p in root.iterdir() if p.is_dir()]
        self.assertEqual(len(homes), 1)
        self.assertEqual((homes[0] / 'token').read_text(), 'top-secret')
        self.assertEqual(Path(seen['home']).resolve(), homes[0].resolve())
        self.assertNotIn('ROUTER_WRITE_TOKEN', seen['env'])
        self.assertEqual(seen['env']['BLACKSMITH_DISABLE_AUTO_UPDATE'], '1')
        self.assertEqual(seen['env']['BLACKSMITH_HOME'], seen['home'])

    def test_distinct_accounts_get_distinct_blacksmith_homes(self):
        root = Path(self.temp.name) / 'blacksmith'
        cli = self.script('{"organization": "acme", "billingMinutes": 1, "estimatedCost": 0}')
        with patch.dict(os.environ, {'BLACKSMITH_TOKEN': 'one', 'BLACKSMITH_HOME': str(root)}):
            blacksmith_observation(self.account(cli=cli), START, END, NOW)
            with patch.dict(os.environ, {'BLACKSMITH_TOKEN': 'two'}):
                blacksmith_observation(self.account(identity='other', organization='acme',
                                                    cli=cli), START, END, NOW)
        homes = sorted(p for p in root.iterdir() if p.is_dir())
        self.assertEqual(len(homes), 2)
        self.assertEqual(sorted((p / 'token').read_text() for p in homes), ['one', 'two'])

    def test_identity_mismatch_and_failure_are_rejected(self):
        other = json.dumps({'organization': 'other', 'billingMinutes': 1, 'estimatedCost': 0})
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=self.script(other)), START, END, NOW)
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=self.script('{}', code=2)), START, END, NOW)

    def test_missing_identity_echo_is_rejected(self):
        out = json.dumps({'billingMinutes': 1, 'estimatedCost': 0})
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=self.script(out)), START, END, NOW)

    def test_oversized_output_is_rejected_while_running(self):
        out = json.dumps({'organization': 'acme', 'billingMinutes': 1, 'estimatedCost': 0})
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=self.script(out, padding=5 * 1024 * 1024)),
                                   START, END, NOW)

    def test_timeout_kills_the_child(self):
        cli = self.script('{}', sleep=5)
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=cli, timeout=1), START, END, NOW)

    def test_timeout_covers_child_that_never_reads_stdin(self):
        cli = self.script('{}', sleep=5)
        with patch.dict(os.environ, {'BLACKSMITH_TOKEN': 'x' * (1024 * 1024)}):
            with self.assertRaisesRegex(ValueError, 'cli timeout'):
                blacksmith_observation(self.account(cli=cli, timeout=1), START, END, NOW)

    def test_ambiguous_totals_are_rejected(self):
        out = json.dumps({'organization': 'acme', 'billingMinutes': 10,
                          'summary': {'billing_minutes': 20}, 'estimatedCost': 1})
        with self.assertRaises(ValueError):
            blacksmith_observation(self.account(cli=self.script(out)), START, END, NOW)

    def test_raw_billable_minutes_do_not_replace_normalized_billing_minutes(self):
        for fields in ({'billableMinutes': 8}, {'billableMinutes': 8, 'billingMinutes': 5}):
            with self.subTest(fields=fields):
                out = json.dumps(dict(fields, organization='acme', estimatedCost=1))
                account = self.account(cli=self.script(out))
                if 'billingMinutes' not in fields:
                    with self.assertRaises(ValueError):
                        blacksmith_observation(account, START, END, NOW)
                else:
                    self.assertEqual(blacksmith_observation(account, START, END, NOW).pending_minutes, 5)

    def test_snapshot_fallback(self):
        fallback = Path(self.temp.name) / 'fallback.json'
        fallback.write_text(json.dumps(sample(identity='acme', used_minutes=7,
                                              pending_minutes=3)))
        account = self.account(snapshot_fallback=str(fallback))
        with patch('router.providers.blacksmith_observation', side_effect=OSError('down')):
            obs = Collectors(Mock()).collect('bs', account, NOW)
        self.assertEqual(obs.minutes, 7)
        self.assertEqual(obs.pending_minutes, 3)
        self.assertEqual(obs.source, 'measured')

class JobAPI:
    """Documented GitHub REST shapes: repo list, repo runs, attempt jobs."""

    def __init__(self):
        self.repos = {'first': [{'full_name': 'first/repo', 'archived': False,
                                 'private': False}]}
        self.runs = {'first/repo': []}
        self.jobs = {}
        self.calls = []
        self.fail = None

    def request(self, path):
        self.calls.append(path)
        if self.fail and self.fail in path:
            raise OSError('HTTP 403')
        resource, _, query = path.partition('?')
        page = int(dict(x.split('=') for x in query.split('&') if x.startswith('page='))
                   .get('page', 1))
        if resource.startswith('/orgs/') and resource.endswith('/repos'):
            org = resource.split('/orgs/')[1].split('/')[0]
            rows = self.repos.get(org, [])
            return rows[(page - 1) * 100:page * 100]
        if resource.endswith('/actions/runs'):
            repo = resource[len('/repos/'):-len('/actions/runs')]
            rows = self.runs.get(repo, [])
            return {'total_count': len(rows), 'workflow_runs': rows[(page - 1) * 100:page * 100]}
        if '/actions/runs/' in resource and resource.endswith('/jobs'):
            bits = resource.split('/')
            run_id = int(bits[bits.index('runs') + 1])
            attempt = int(bits[bits.index('attempts') + 1])
            rows = self.jobs.get((run_id, attempt), self.jobs.get(run_id, []) if attempt == 1 else [])
            return {'total_count': len(rows), 'jobs': rows[(page - 1) * 100:page * 100]}
        raise AssertionError(path)


class GitHubJobsTests(Base):
    def setUp(self):
        super().setUp()
        self.api = JobAPI()
        self.api.runs['first/repo'] = [self.make_run()]

    def account(self, **overrides):
        return dict({'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                     'paid_usd': '10', 'reserve_usd': '0.01',
                     'sku_classes': {'actions_linux': 'included'},
                     'job_lookback_days': 2, 'billing_lag_days': 2,
                     'job_request_budget': 1000}, **overrides)

    def make_run(self, **overrides):
        return dict({'id': 1, 'run_attempt': 1, 'status': 'in_progress',
                     'updated_at': NOW.isoformat(), 'name': 'CI', 'path': '.github/workflows/ci.yml',
                     'workflow_id': 7}, **overrides)

    def job(self, **overrides):
        return dict({'id': 11, 'name': 'test', 'status': 'in_progress', 'conclusion': None,
                     'created_at': (NOW - dt.timedelta(minutes=10)).isoformat(),
                     'started_at': (NOW - dt.timedelta(minutes=5)).isoformat(),
                     'completed_at': None, 'labels': ['ubuntu-latest'],
                     'runner_group_name': 'Default'}, **overrides)

    def provider(self):
        return {'kind': 'hosted', 'labels': ['ubuntu-latest'], 'rate': '0.006',
                'duration': 60, 'account': 'gh', 'quantum': 60, 'rounding': 'up',
                'multiplier': 1, 'architecture': 'amd64', 'os': 'linux', 'sku': 'actions_linux'}

    def test_running_and_queued_jobs_are_estimated_and_persisted(self):
        self.api.jobs[1] = [self.job(),
                            self.job(id=12, status='queued', started_at=None),
                            self.job(id=13, status='completed', completed_at=NOW.isoformat())]
        rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(coverage, 'complete')
        self.assertEqual(len(self.state.jobs('first')), 3)
        minutes, cost = estimate_jobs(rows, [self.provider()], NOW)
        self.assertGreater(minutes, 5)
        self.assertGreater(cost, 0)
        obs = github_observation(self.account(), Mock(request=Mock(return_value={'usageItems': []})),
                                 START, END, NOW, rows, [self.provider()])
        self.assertEqual(obs.coverage, 'reported+jobs')
        self.assertGreater(obs.pending_usd + obs.pending_paid, 0)

    def test_completed_runs_are_not_rescanned(self):
        self.api.runs['first/repo'] = [self.make_run(status='completed')]
        self.api.jobs[1] = [self.job(status='completed', completed_at=NOW.isoformat())]
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.api.calls.clear()
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertFalse([p for p in self.api.calls if '/attempts/' in p])

    def test_malformed_job_does_not_checkpoint_the_run(self):
        self.api.jobs[1] = [self.job(status='exploded')]
        rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual((rows, coverage), ([], 'unavailable'))
        self.api.calls.clear()
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertTrue([p for p in self.api.calls if '/attempts/' in p])

    def test_request_budget_is_resumable_and_explicit(self):
        self.api.jobs[1] = [self.job()]
        rows, coverage = collect_github_jobs(
            self.api, self.account(job_request_budget=1), START, END, NOW, self.state)
        self.assertEqual((rows, coverage), ([], 'partial'))
        self.assertFalse([p for p in self.api.calls if '/attempts/' in p])
        rows, coverage = collect_github_jobs(
            self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(coverage, 'complete')
        self.assertEqual(len(rows), 1)

    def test_fixed_budget_resumes_inside_a_page_of_active_runs(self):
        self.api.runs['first/repo'] = [self.make_run(id=i) for i in range(1, 21)]
        self.api.jobs = {i: [self.job(id=i, run_id=i)] for i in range(1, 21)}
        for _ in range(3):
            rows, coverage = collect_github_jobs(
                self.api, self.account(job_request_budget=10), START, END, NOW, self.state)
        self.assertEqual(coverage, 'complete')
        self.assertEqual({row['job_id'] for row in rows}, set(range(1, 21)))

    def test_short_run_page_cannot_claim_complete_when_count_is_larger(self):
        request = self.api.request
        with patch.object(self.api, 'request', side_effect=lambda path: (
            {'workflow_runs': [], 'total_count': 1600} if '/actions/runs?' in path else request(path)
        )):
            _, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(coverage, 'unavailable')

    def test_run_pagination_is_not_silently_capped(self):
        self.api.runs['first/repo'] = [self.make_run(id=i, status='completed',
                                                updated_at=(NOW - dt.timedelta(days=1)).isoformat())
                                       for i in range(1, 251)]
        for _ in range(3):
            rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW,
                                                 self.state)
        self.assertEqual(coverage, 'partial')
        self.assertEqual(len([p for p in self.api.calls if '/attempts/' in p]), 250)
        self.assertEqual(self.state.one('SELECT next_page FROM scan_state WHERE account=? AND repo=?',
                                        ('first', 'first/repo'))[0], 1)

    def test_completed_job_stays_pending_inside_billing_lag(self):
        self.api.runs['first/repo'] = [self.make_run(status='completed', updated_at=NOW.isoformat())]
        self.api.jobs[1] = [self.job(status='completed', completed_at=NOW.isoformat())]
        rows, _ = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        today = {'usageItems': [{'product': 'Actions', 'unitType': 'minutes',
                                 'sku': 'actions_linux', 'date': NOW.date().isoformat(),
                                 'grossAmount': '100', 'netAmount': '0'}]}
        obs = github_observation(self.account(), Mock(request=Mock(return_value=today)),
                                 START, END, NOW, rows, [self.provider()])
        self.assertGreater(obs.pending_usd + obs.pending_paid, 0)

    def test_negative_billing_rows_do_not_replenish_the_pool(self):
        negative = {'usageItems': [{'product': 'Actions', 'unitType': 'minutes',
                                    'sku': 'actions_linux', 'date': NOW.date().isoformat(),
                                    'grossAmount': '-1', 'netAmount': '-1'}]}
        with self.assertRaises(ValueError):
            github_observation(self.account(), Mock(request=Mock(return_value=negative)),
                               START, END, NOW, [], [self.provider()])

    def test_reported_day_beyond_the_lag_is_not_pending_again(self):
        old = NOW - dt.timedelta(days=7)
        self.api.runs['first/repo'] = [self.make_run(status='completed', updated_at=old.isoformat())]
        self.api.jobs[1] = [self.job(status='completed',
                                      created_at=(old - dt.timedelta(minutes=10)).isoformat(),
                                      started_at=(old - dt.timedelta(minutes=5)).isoformat(),
                                      completed_at=old.isoformat())]
        rows, _ = collect_github_jobs(self.api, self.account(job_lookback_days=10),
                                      START, END, NOW, self.state)
        billed = {'usageItems': [{'product': 'Actions', 'unitType': 'minutes',
                                  'sku': 'actions_linux',
                                  'date': (NOW - dt.timedelta(days=3)).date().isoformat(),
                                  'grossAmount': '100', 'netAmount': '0',
                                   'organizationName': 'first', 'repositoryName': 'repo'}]}
        billed['usageItems'].append(dict(billed['usageItems'][0], date=old.date().isoformat()))
        obs = github_observation(self.account(), Mock(request=Mock(return_value=billed)),
                                 START, END, NOW, rows, [self.provider()])
        self.assertGreater(obs.credits, 0)
        self.assertEqual(obs.pending_usd + obs.pending_paid, 0)

    def test_unreported_jobs_survive_short_history_retention(self):
        self.api.runs['first/repo'] = [self.make_run(status='completed')]
        self.api.jobs[1] = [self.job(status='completed', completed_at=NOW.isoformat())]
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        later = NOW + dt.timedelta(days=8)
        self.state.clean_jobs(int(later.timestamp()), 1)
        self.api.runs['first/repo'] = []
        rows, _ = collect_github_jobs(self.api, self.account(), START, END, later, self.state)
        unrelated = {'product': 'Actions', 'unitType': 'minutes', 'sku': 'actions_linux',
                     'date': later.date().isoformat(), 'grossAmount': '1', 'netAmount': '0',
                     'organizationName': 'first', 'repositoryName': 'other'}
        obs = github_observation(self.account(), Mock(request=Mock(return_value={'usageItems': [unrelated]})),
                                 START, END, later, rows, [self.provider()])
        self.assertEqual(len(rows), 1)
        self.assertEqual(obs.pending_usd + obs.pending_paid, Decimal('0.030'))

    def test_paid_sku_does_not_spend_free_credit(self):
        self.api.jobs[1] = [self.job()]
        a = self.account(sku_classes={'actions_linux': 'paid'})
        rows, _ = collect_github_jobs(self.api, a, START, END, NOW, self.state)
        obs = github_observation(a, Mock(request=Mock(return_value={'usageItems': []})),
                                 START, END, NOW, rows, [self.provider()])
        self.assertEqual(obs.pending_usd, 0)
        self.assertEqual(obs.pending_paid, Decimal('0.030'))

    def test_empty_labels_are_unknown_not_free(self):
        self.api.jobs[1] = [self.job(status='completed', labels=[],
                                     completed_at=NOW.isoformat())]
        rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(coverage, 'complete')
        minutes, cost = estimate_jobs(rows, [self.provider()], NOW, unknown_seconds=3600)
        self.assertGreater(minutes, 0)
        self.assertGreater(cost, 0)

    def test_reruns_keep_separate_attempts(self):
        self.api.jobs[1] = [self.job(id=11, status='completed', completed_at=NOW.isoformat())]
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        later = NOW + dt.timedelta(minutes=2)
        self.api.runs['first/repo'] = [self.make_run(run_attempt=2, updated_at=later.isoformat())]
        self.api.jobs[1, 2] = [self.job(id=21, run_attempt=2, status='completed', completed_at=later.isoformat())]
        collect_github_jobs(self.api, self.account(), START, END, later, self.state)
        executions = sorted((row[3], row[4]) for row in self.state.jobs('first'))
        self.assertEqual(executions, [(1, 11), (2, 21)])

    def test_first_encounter_at_rerun_includes_original_attempt(self):
        self.api.runs['first/repo'] = [self.make_run(run_attempt=2)]
        self.api.jobs[1, 1] = [self.job(id=11, run_attempt=1, status='completed', completed_at=NOW.isoformat())]
        self.api.jobs[1, 2] = [self.job(id=21, run_attempt=2)]
        rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(coverage, 'complete')
        self.assertEqual(sorted((row['attempt'], row['job_id']) for row in rows), [(1, 11), (2, 21)])

    def test_archived_repositories_are_not_scanned(self):
        self.api.repos['first'] = [
            {'full_name': 'first/repo', 'archived': False, 'private': False},
            {'full_name': 'first/old', 'archived': True, 'private': False}]
        self.api.runs['first/old'] = [self.make_run(id=2, status='completed')]
        collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertFalse([p for p in self.api.calls if '/first/old/' in p])

    def test_jobs_permission_failure_reports_unavailable_not_zero(self):
        self.api.fail = '/actions/runs'
        rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, self.state)
        self.assertEqual(rows, [])
        self.assertEqual(coverage, 'unavailable')

    def test_jobs_permission_failure_can_reserve_exposure(self):
        rows = [dict({'identity': 'x', 'repo': 'first/repo', 'run_id': 1, 'attempt': 1,
                      'job_id': 1, 'name': 'test', 'labels': '["ubuntu-latest"]',
                      'status': 'in_progress', 'conclusion': None,
                      'started': EPOCH - 300, 'completed': None, 'duration': None,
                      'queue': 0}, **{})]
        account = self.account(coverage_policy='reserve', coverage_reserve_usd='2')
        obs = github_observation(account, Mock(request=Mock(return_value={'usageItems': []})),
                                 START, END, NOW, rows, [self.provider()], 'unavailable')
        self.assertEqual(obs.coverage, 'reported-only')
        self.assertGreaterEqual(obs.pending_paid, Decimal('2'))

    def test_pending_cost_uses_free_allowance_then_payable_headroom(self):
        rows = [dict({'identity': 'x', 'repo': 'first/repo', 'run_id': 1, 'attempt': 1,
                      'job_id': 1, 'name': 'test', 'labels': '["ubuntu-latest"]',
                      'status': 'completed', 'conclusion': 'success',
                      'started': EPOCH - 6100, 'completed': EPOCH - 100,
                      'duration': 6000, 'queue': 0})]
        account = self.account(free_usd='0.1', paid_usd='10')
        obs = github_observation(account, Mock(request=Mock(return_value={'usageItems': []})),
                                 START, END, NOW, rows, [self.provider()])
        self.assertEqual(obs.pending_usd, Decimal('0.1'))
        self.assertEqual(obs.pending_paid, Decimal('0.5'))

    def test_pending_overlay_and_job_collection_cannot_double_count(self):
        cfg = config()
        cfg['accounts'] = {'gh': dict(self.account(), pending_path='/tmp/pending.json')}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg['accounts']['gh']['collect_jobs'] = False
        self.assertEqual(validate(cfg)['accounts']['gh']['collect_jobs'], False)
        cfg['accounts']['gh']['require_job_coverage'] = True
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_completed_jobs_feed_duration_queue_and_success_statistics(self):
        cfg = config()
        # The config key deliberately differs from the GitHub owner: job rows
        # are keyed by the collector identity, statistics must find them.
        cfg['accounts'] = {'team': self.account()}
        cfg['providers'] = {'g': {'account': 'team', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        for index, (duration, queue, conclusion) in enumerate(
                ((120, 10, 'success'), (150, 20, 'failure'), (180, 30, 'success'))):
            self.state.save_job('first', {
                'identity': f'run#{index}', 'repo': 'first/repo', 'run_id': index, 'attempt': 1,
                'job_id': index, 'name': 'test', 'labels': '["ubuntu-latest"]',
                'status': 'completed', 'conclusion': conclusion,
                'started': EPOCH - 3600, 'completed': EPOCH - 3600 + duration,
                'duration': duration, 'queue': queue}, EPOCH)
        stats, queue_times, success = job_statistics(cfg, self.state, NOW, minimum=1)
        idx = key_for(cfg['routes'][0]), 'g'
        self.assertEqual(stats[idx], Decimal(150))
        self.assertEqual(queue_times[idx], Decimal(20))
        # Ordinary test failures are not runner failures.
        self.assertEqual(success[idx], Decimal(1))

    def test_job_statistics_requires_repository_and_workflow_match(self):
        cfg = config()
        cfg['accounts'] = {'gh': self.account()}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0].update(providers=['g'], repositories=['first/repo', 'first/docs'],
                                 workflows=['ci.yml'])
        rows = [('first/repo', '["ubuntu-latest"]', 'success', 120, 10, 'Default', 'CI', '.github/workflows/ci.yml'),
                ('first/other', '["ubuntu-latest"]', 'success', 600, 60, 'Default', 'CI', '.github/workflows/ci.yml'),
                ('first/docs', '["ubuntu-latest"]', 'success', 300, 30, 'Default', 'Docs', '.github/workflows/docs.yml'),
                ('first/repo', '["ubuntu-latest"]', 'success', 900, 90, 'Default', 'Docs', '.github/workflows/docs.yml')]
        for index, row in enumerate(rows):
            self.state.db.execute('''INSERT INTO jobs(identity, account, repo, run_id, attempt,
                job_id, name, labels, status, conclusion, started, completed, duration, queue,
                observed, workflow_name, workflow_path) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (f'j{index}', 'first', row[0], index, 1, index, 'test', row[1], 'completed',
                 row[2], EPOCH - 3600, EPOCH - 3600 + row[3], row[3], row[4], EPOCH,
                 row[6], row[7]))
        self.state.db.commit()
        stats, _, success = job_statistics(cfg, self.state, NOW, minimum=1)
        idx = key_for(cfg['routes'][0]), 'g'
        # Only the repository + workflow pair is attributable.
        self.assertEqual(stats[idx], Decimal(120))
        self.assertEqual(success[idx], Decimal(1))

    def test_schema_three_upgrade_does_not_duplicate_pending_execution(self):
        path = Path(self.temp.name) / 'v3.sqlite3'
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.executescript(''.join(MIGRATIONS[:3]) + 'PRAGMA user_version=3;')
            with db:
                db.execute('INSERT INTO jobs VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                           ('first/first/repo#1:1:11', 'FIRST', 'first/repo', 1, 1, 11, 'test',
                            '["ubuntu-latest"]', 'in_progress', None, EPOCH - 300,
                            None, None, 0, EPOCH))
        self.api.jobs[1] = [self.job()]
        with State(path) as state:
            rows, coverage = collect_github_jobs(self.api, self.account(), START, END, NOW, state)
            self.assertEqual(coverage, 'complete')
            self.assertEqual([row['identity'] for row in rows], ['first/repo#1:1:11'])
        with State(path) as state:
            self.assertEqual(len(state.pending_jobs('first')), 1)

    def test_pending_survives_billing_rollover_and_restart(self):
        path = Path(self.temp.name) / 'rollover.sqlite3'
        before = dt.datetime(2026, 12, 31, 23, 30, tzinfo=UTC)
        api = JobAPI()
        api.runs['first/repo'] = [self.make_run(id=9, status='completed',
                                           updated_at=before.isoformat())]
        api.jobs[9] = [self.job(id=90, status='completed',
                                created_at='2026-12-31T22:50:00+00:00',
                                started_at='2026-12-31T22:55:00+00:00',
                                completed_at='2026-12-31T23:10:00+00:00')]
        with State(path) as state:
            account = self.account(job_lookback_days=1)
            start, end = period({}, before)
            collect_github_jobs(api, account, start, end, before, state)
        after = dt.datetime(2027, 1, 1, 12, tzinfo=UTC)
        with State(path) as state:
            empty = JobAPI()
            account = self.account(job_lookback_days=1)
            start, end = period({}, after)
            rows, coverage = collect_github_jobs(empty, account, start, end, after, state)
            self.assertEqual(coverage, 'complete')
            self.assertEqual(len(rows), 1)
            obs = github_observation(account, Mock(request=Mock(return_value={'usageItems': []})),
                                     start, end, after, rows, [self.provider()])
            self.assertGreater(obs.pending_usd + obs.pending_paid, 0)

    def test_account_requires_coverage_can_fail_closed(self):
        cfg = config()
        cfg['accounts'] = {'gh': dict(self.account(), require_job_coverage=True)}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        bad = Mock()
        bad.request.side_effect = [OSError('HTTP 403'), {'usageItems': []}]
        with patch('router.providers.GitHub', return_value=bad), \
                patch.dict(os.environ, {'ROUTER_BILLING_TOKEN': 'fixture'}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), False, threading.Event(), NOW), 2)
        self.assertEqual(bad.request.call_count, 2)
        usage = self.state.one("SELECT data FROM events WHERE kind='usage' AND key='gh'")[0]
        self.assertEqual(json.loads(usage)['status'], 'incomplete-coverage')

class ConfigAccountingTests(unittest.TestCase):
    def github(self, **overrides):
        return dict({'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                     'paid_usd': '10', 'reserve_usd': '0.01',
                     'sku_classes': {'actions_linux': 'included'}}, **overrides)

    def cfg(self):
        cfg = config()
        cfg['accounts'] = {'org': self.github()}
        cfg['providers'] = {'gh': {'account': 'org', 'kind': 'hosted',
                                   'architecture': 'amd64', 'os': 'linux',
                                   'labels': ['ubuntu-latest'], 'workloads': ['standard'],
                                   'rate': '0.006', 'sku': 'actions_linux',
                                   'duration': 60, 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['gh']
        return cfg

    def test_enterprise_and_organization_accounts_cannot_overlap(self):
        cfg = self.cfg()
        cfg['accounts']['ent'] = self.github(source='github-enterprise', owner='acme',
                                             organizations=['first'])
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg['accounts']['ent']['organizations'] = ['second']
        self.assertEqual(validate(cfg)['accounts']['ent']['owner'], 'acme')
        cfg['accounts']['more'] = self.github(source='github-enterprise', owner='other',
                                             organizations=['second'])
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_coverage_reserve_requires_explicit_positive_reserve(self):
        cfg = self.cfg()
        cfg['accounts']['org']['coverage_policy'] = 'reserve'
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg['accounts']['org']['coverage_reserve_usd'] = '1.25'
        self.assertEqual(validate(cfg)['accounts']['org']['coverage_reserve_usd'], '1.25')
        cfg['accounts']['org']['coverage_policy'] = 'fail'
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_new_account_bounds_are_enforced(self):
        for key, value in (('job_lookback_days', 0), ('job_request_budget', 9),
                           ('billing_lag_days', 8), ('repo_refresh_seconds', 59),
                           ('unknown_job_seconds', 59)):
            with self.subTest(key=key):
                cfg = self.cfg()
                cfg['accounts']['org'][key] = value
                with self.assertRaises(ValueError):
                    validate(cfg)

    def test_route_workflows_are_bounded_and_unique(self):
        cfg = self.cfg()
        cfg['routes'][0]['workflows'] = ['ci.yml', 'CI.yml']
        with self.assertRaises(ValueError):
            validate(cfg)
        cfg['routes'][0]['workflows'] = ['ci.yml']
        self.assertEqual(validate(cfg)['routes'][0]['workflows'], ['ci.yml'])

class StrategyTests(Base):
    def test_quota_first_prefers_github_included_then_other_free(self):
        cfg = config()
        cfg['accounts']['gh'] = {'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                                 'paid_usd': '10', 'reserve_usd': '0.01',
                                 'sku_classes': {'actions_linux': 'included'}}
        cfg['providers']['ghfree'] = {'account': 'gh', 'kind': 'hosted',
                                      'architecture': 'amd64', 'os': 'linux',
                                      'labels': ['gh-runner'], 'workloads': ['standard'],
                                      'rate': '0.02', 'sku': 'actions_linux',
                                      'duration': 60, 'allow_untrusted': True}
        cfg['routes'][0]['providers'] = ['free', 'ghfree']
        obs = {'shared': from_snapshot(cfg['accounts']['shared'], cfg['accounts']['shared']['manual'],
                                       START, END, NOW),
               'gh': Observation(START, END, NOW, 'reported', 0, 0, 0, 0, 0, 0, True)}
        r = Router(cfg, self.state, Mock(), obs, EPOCH)
        self.assertEqual(r.decide(cfg['routes'][0])[0].name, 'ghfree')

    def test_performance_uses_queue_and_reliability(self):
        cfg = config()
        cfg['accounts']['fast'] = {'source': 'manual', 'identity': 'two', 'paid_usd': '10',
                                   'manual': sample(identity='two')}
        cfg['providers']['cheap'] = dict(cfg['providers']['free'], rate='0.001',
                                         labels=['cheap'], free_eligible=False, duration=600)
        cfg['providers']['fast'] = dict(cfg['providers']['free'], account='fast', rate='0.002',
                                        labels=['fast'], free_eligible=False, duration=60)
        cfg['routes'][0]['providers'] = ['cheap', 'fast']
        cfg['routes'][0]['strategy'] = 'performance'
        key = key_for(cfg['routes'][0])
        r = Router(cfg, self.state, Mock(), {'shared': Observation(
            START, END, NOW, 'measured', 0, 0, 0, 0, 0, 0, True),
            'fast': Observation(START, END, NOW, 'measured', 0, 0, 0, 0, 0, 0, True)}, EPOCH,
            stats={}, queue_times={(key, 'cheap'): 3600}, success={(key, 'cheap'): Decimal('0.5')})
        self.assertEqual(r.decide(cfg['routes'][0])[0].name, 'fast')

    def test_shared_account_free_pool_is_allocated_across_routes(self):
        cfg = config()
        cfg['accounts']['gh'] = {'source': 'github-org', 'owner': 'first', 'free_usd': '0.008',
                                 'paid_usd': '0', 'reserve_usd': '0.001',
                                 'sku_classes': {'actions_linux': 'included'}}
        cfg['providers']['ghfree'] = {'account': 'gh', 'kind': 'hosted',
                                      'architecture': 'amd64', 'os': 'linux',
                                      'labels': ['gh-runner'], 'workloads': ['standard'],
                                      'rate': '0.006', 'sku': 'actions_linux',
                                      'duration': 60, 'allow_untrusted': True}
        second = dict(cfg['routes'][0], variable='RUNNER_TWO', providers=['ghfree'])
        cfg['routes'][0]['providers'] = ['ghfree']
        obs = {'gh': Observation(START, END, NOW, 'reported', 0, 0, 0, 0, 0, 0, True)}
        router = Router(cfg, self.state, Mock(), obs, EPOCH)
        self.assertEqual(router.decide(cfg['routes'][0])[0].name, 'ghfree')
        choice, rejected, _ = router.decide(second)
        self.assertIsNone(choice)
        self.assertEqual(rejected['ghfree'], 'budget-exhausted')

    def test_savings_are_labelled_estimated(self):
        cfg = config()
        cfg['routes'][0]['baseline'] = 'free'
        with contextlib.redirect_stdout(io.StringIO()):
            poll(cfg, self.state, Mock(), False, threading.Event(), NOW)
        event = self.state.one("SELECT data FROM events WHERE kind='decision'")
        self.assertIn('estimated', event[0])


class ServiceSafetyTests(Base):
    def test_unknown_live_selector_never_zeroes_usage(self):
        cfg = config()
        api = FakeGitHub()
        api.value = '["unknown-runner"]'
        cfg['accounts'] = {'gh': {'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                                  'paid_usd': '1', 'reserve_usd': '0.01',
                                  'sku_classes': {'actions_linux': 'included'},
                                  'collect_jobs': False}}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        cfg['routes'][0]['initial_value'] = '["ubuntu-latest"]'
        with patch('router.service.GitHub', return_value=api), \
                patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'write'}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), True, threading.Event(), NOW), 1)
        decision = json.loads(self.state.one(
            "SELECT data FROM events WHERE kind='decision' ORDER BY at DESC LIMIT 1")[0])
        self.assertIsNone(decision['provider'])
        self.assertFalse(any(row[0] == key_for(cfg['routes'][0])
                             for row in self.state.db.execute('SELECT key FROM intent')))


    def test_pending_intent_with_unknown_selector_fails_closed(self):
        cfg = config()
        api = FakeGitHub()
        api.value = '["unknown-runner"]'
        cfg['accounts'] = {'gh': {'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                                  'paid_usd': '1', 'reserve_usd': '0.01',
                                  'sku_classes': {'actions_linux': 'included'},
                                  'collect_jobs': False}}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        cfg['routes'][0]['initial_value'] = '["ubuntu-latest"]'
        self.state.write('INSERT OR REPLACE INTO intent VALUES (?, ?, ?)',
                         (key_for(cfg['routes'][0]), '["ubuntu-latest"]', '["unknown-runner"]'))
        with patch('router.service.GitHub', return_value=api), \
                patch.dict(os.environ, {'ROUTER_WRITE_TOKEN': 'write'}), \
                contextlib.redirect_stdout(io.StringIO()):
            # Must degrade, not raise IndexError out of the polling cycle.
            self.assertEqual(poll(cfg, self.state, Mock(), True, threading.Event(), NOW), 1)

class CoveragePolicyTests(Base):
    def test_reserve_policy_keeps_route_eligible_with_payable_reserve(self):
        cfg = config()
        cfg['accounts'] = {'gh': {'source': 'github-org', 'owner': 'first', 'free_usd': '10',
                                  'paid_usd': '10', 'reserve_usd': '0.01',
                                  'sku_classes': {'actions_linux': 'included'},
                                  'coverage_policy': 'reserve',
                                  'coverage_reserve_usd': '1'}}
        cfg['providers'] = {'g': {'account': 'gh', 'kind': 'hosted', 'architecture': 'amd64',
                                  'os': 'linux', 'labels': ['ubuntu-latest'],
                                  'workloads': ['standard'], 'rate': '0.006',
                                  'sku': 'actions_linux', 'allow_untrusted': True}}
        cfg['routes'][0]['providers'] = ['g']
        with patch('router.providers.collect_github_jobs', return_value=([], 'partial')), \
                patch('router.providers.GitHub', return_value=Mock(
                    request=Mock(return_value={'usageItems': []}))), \
                patch.dict(os.environ, {'ROUTER_BILLING_TOKEN': 'bill'}), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), False, threading.Event(), NOW), 0)
        usage = json.loads(self.state.one(
            "SELECT data FROM events WHERE kind='usage' AND key='gh'")[0])['observation']
        self.assertEqual(usage['coverage'], 'reported+partial')
        self.assertEqual(Decimal(usage['pending_paid']), Decimal('1'))
        decision = json.loads(self.state.one(
            "SELECT data FROM events WHERE kind='decision' ORDER BY at DESC LIMIT 1")[0])
        self.assertEqual(decision['provider'], 'g')

class HoldTests(Base):
    def test_hold_keeps_provider_identity_and_old_value(self):
        cfg = config()
        cfg['routes'][0]['exhaustion'] = 'hold'
        key = key_for(cfg['routes'][0])
        self.state.simulate(key, 'free', value_for(cfg['providers']['free']), EPOCH - 100)
        # Make the observation unusable so no candidate remains.
        cfg['accounts']['shared']['manual']['observed_at'] = (NOW - dt.timedelta(days=30)).isoformat()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(poll(cfg, self.state, Mock(), False, threading.Event(), NOW), 2)
        row = self.state.simulated(key)
        self.assertEqual(row[0], 'free')
        self.assertEqual(row[1], canonical(value_for(cfg['providers']['free'])))
        event = json.loads(self.state.one(
            "SELECT data FROM events WHERE kind='decision' ORDER BY at DESC LIMIT 1")[0])
        self.assertTrue(event['held'])
        self.assertIsNone(event['provider'])


class HealthTests(Base):
    def check(self, status, completed):
        self.state.set_meta('status', status)
        self.state.set_meta('completed', int(completed))
        with contextlib.redirect_stdout(io.StringIO()):
            return main(['health', '--db', str(self.path)])

    def test_health_distinguishes_ok_degraded_failed_and_stale(self):
        import time
        now = time.time()
        self.assertEqual(self.check('ok', now), 0)
        self.assertEqual(self.check('degraded', now), 0)
        self.assertEqual(self.check('publish-failed', now), 1)
        self.assertEqual(self.check('poll-failed', now), 1)
        self.assertEqual(self.check('ok', now - 100000), 1)


class GuardExampleTests(unittest.TestCase):
    def test_guard_fails_before_the_routed_job(self):
        path = Path(__file__).resolve().parents[1] / 'examples' / 'workflow-guard.yml'
        text = path.read_text()
        self.assertIn('router-blocked', text)
        self.assertIn('needs: preflight', text)
        self.assertIn('exit 1', text)
        self.assertIn('fromJSON(vars.CI_RUNNER_STANDARD)', text)
