"""Policy evaluation and account-wide provisional allocation per cycle."""
import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from .config import decode, quantity
from .providers import DATA_ERRORS, Observation

BLOCKED = '["router-blocked"]'
ZERO = Decimal(0)


def canonical(selector):
    """Structural selector identity: whitespace and object-key order do not matter."""
    value = decode(selector) if isinstance(selector, str) else selector
    if not isinstance(value, (list, dict)):
        raise ValueError('runner selector must be an array or object')
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def key_for(route):
    return f'{route["org"].lower()}/{route["variable"]}'


def billed(provider, seconds):
    q = Decimal(provider.get('quantum', 60))
    units = max(quantity(seconds), quantity(provider.get('minimum', 0))) / q
    rounding = 'ROUND_HALF_UP' if provider.get('rounding', 'up') == 'nearest' else 'ROUND_CEILING'
    return units.to_integral_value(rounding=rounding) * q / 60


def value_for(p):
    runs_on = p['labels']
    if 'group' in p:
        runs_on = {'group': p['group'], 'labels': runs_on}
    return canonical(runs_on)


def free_pool(provider, account):
    """A hosted GitHub SKU can draw the included pool; self-hosted cost is explicit."""
    if account['source'].startswith('github-') and provider['kind'] == 'hosted':
        return account['sku_classes'][provider['sku']] == 'included'
    if provider['kind'] in ('persistent', 'ephemeral'):
        return not quantity(provider['rate'])
    return provider.get('free_eligible', True)


@dataclass(frozen=True)
class Candidate:
    name: str
    account: str
    value: str
    estimated: Decimal
    exposure: tuple


class Router:
    def __init__(self, config, state, collectors, observations, now, stats=None, congestion=None,
                 queue_times=None, success=None, simulated=False):
        self.config, self.state, self.collectors = config, state, collectors
        self.observations, self.now = observations, now
        self.stats, self.congestion = stats or {}, congestion or {}
        self.queue_times, self.success = queue_times or {}, success or {}
        self.simulated = simulated
        self.allocated = defaultdict(lambda: (ZERO, ZERO, ZERO))

    def active(self, key):
        return self.state.simulated(key) if self.simulated else self.state.active(key)

    def reserve_live(self, route, name, sign=1):
        p = self.config['providers'][name]
        aid = p['account']
        a = self.config['accounts'][aid]
        forecast = max(quantity(p.get('duration', 60)), self.stats.get((key_for(route), name), ZERO))
        units = billed(p, forecast) * route.get('demand_jobs', 1) * quantity(p.get('multiplier', 1))
        price = units * quantity(p['rate'])
        free = free_pool(p, a)
        # The old selector can consume either pool until publishing is verified.
        exposure = (units if price and free and 'free_minutes' in a else ZERO,
                    price if free and 'free_usd' in a else ZERO, price if a.get('paid_usd') else ZERO)
        self.allocated[aid] = tuple(x + sign * y for x, y in zip(self.allocated[aid], exposure))

    def candidate(self, route, name):
        p = self.config['providers'][name]
        audience = route.get('audience', 'untrusted')
        if (route['architecture'] != p['architecture'] or route.get('os', 'linux') != p['os']
                or route['workload'] not in p['workloads']):
            return 'incompatible'
        if audience == 'untrusted':
            if p['kind'] == 'persistent' or p.get('privileged') or not p.get('allow_untrusted'):
                return 'untrusted-rejected'
        elif not p.get('trusted') or (audience == 'privileged' and not p.get('privileged')):
            return 'trusted-runner-required'
        key = key_for(route)
        if 'max_queue' in p:
            queue = self.congestion.get((key, name))
            if queue is None or queue > p['max_queue']:
                return 'queue-congestion-or-unknown'
        aid = p['account']
        a, obs = self.config['accounts'][aid], self.observations.get(aid)
        if not isinstance(obs, Observation):
            return 'missing-or-stale-usage'
        if not obs.available:
            return 'provider-unavailable'
        try:
            if not self.collectors.capacity(route, p):
                return 'runner-capacity'
        except DATA_ERRORS:
            return 'inventory-unavailable'
        forecast = quantity(p.get('duration', 60))
        expected = self.stats.get((key, name), forecast)
        rate = quantity(p['rate'])
        mult = quantity(p.get('multiplier', 1))
        units = billed(p, max(expected, forecast)) * route.get('demand_jobs', 1)
        m, usd, paid = self.allocated[aid]
        paid_headroom = (quantity(a.get('paid_usd', 0)) - obs.paid - obs.pending_paid - paid
                         - quantity(a.get('reserve_usd', 0)))
        credit = (quantity(a.get('free_usd', 0)) - obs.credits - obs.pending_usd - usd
                  - quantity(a.get('reserve_usd', 0)))
        minutes = (quantity(a.get('free_minutes', 0)) - obs.minutes - obs.pending_minutes - m
                   - quantity(a.get('reserve_minutes', 0)))
        # Treat an entire forecast as paid if headroom cannot safely cover it. This avoids
        # relying on partial credits that may not apply to the next job or runner SKU.
        exposure = (ZERO, ZERO, ZERO)
        estimated = ZERO
        free = free_pool(p, a)
        if rate:
            if free and 'free_minutes' in a and units * mult <= minutes:
                exposure = (units * mult, ZERO, ZERO)
            elif free and 'free_usd' in a and units * rate * mult <= credit:
                exposure = (ZERO, units * rate * mult, ZERO)
            elif units * rate * mult <= paid_headroom:
                exposure = (ZERO, ZERO, units * rate * mult)
                estimated = billed(p, max(expected, forecast)) * rate * mult
            else:
                return 'budget-exhausted'
        return Candidate(name, aid, value_for(p), estimated, exposure)

    def decide(self, route):
        key = key_for(route)
        record = self.state.one('SELECT provider FROM overrides WHERE key=? AND until>?', (key, self.now))
        override = record[0] if record else route.get('override')
        names = route['providers']
        rejected, candidates = {}, []
        for name in names:
            if override is not None and name != override:
                continue
            result = self.candidate(route, name)
            if isinstance(result, Candidate):
                candidates.append(result)
            else:
                rejected[name] = result
        if not candidates:
            return None, rejected, None
        strategy = route.get('strategy', 'quota-first')

        def rank(c):
            p = self.config['providers'][c.name]
            a = self.config['accounts'][p['account']]
            if a['source'].startswith('github-') and c.exposure[1] > 0:
                return 0  # Included GitHub capacity first.
            return 1 if c.estimated == 0 else 2

        def score(c):
            p = self.config['providers'][c.name]
            reliability = min(Decimal(1), max(Decimal('0.05'), self.success.get((key, c.name), Decimal(1))))
            queue = Decimal(self.queue_times.get((key, c.name), 0))
            penalty = queue / 60 * quantity(p['rate']) * quantity(route.get('queue_penalty', '0.5'))
            return (c.estimated + penalty) / reliability

        if strategy == 'quota-first':
            candidates.sort(key=rank)
        elif strategy == 'lowest-cost':
            candidates.sort(key=lambda c: (c.estimated, rank(c)))
        elif strategy == 'performance':
            candidates.sort(key=lambda c: (score(c), c.estimated, rank(c)))
        choice = candidates[0]
        active = self.active(key)
        if active:
            try:
                active = (active[0], canonical(active[1]), active[2])
            except ValueError:
                active = None
        if active and active[0] != choice.name:
            old = next((c for c in candidates if c.name == active[0] and c.value == active[1]), None)
            if old:
                elapsed = self.now - active[2]
                recovered = (route.get('free_recovery', True) and choice.estimated == 0
                             and old.estimated > 0 and elapsed >= route.get('recovery_grace', 300))
                marginal = (strategy in ('lowest-cost', 'performance') and old.estimated > 0
                            and choice.estimated > 0 and old.estimated - choice.estimated <
                            old.estimated * quantity(route.get('hysteresis', '0.1')))
                if not recovered and (elapsed < route.get('cooldown', 900) or marginal):
                    choice = old
        self.allocated[choice.account] = tuple(a + b for a, b in zip(self.allocated[choice.account], choice.exposure))
        baseline = route.get('baseline')
        savings = None
        if baseline in self.config['providers']:
            p = self.config['providers'][baseline]
            expected = max(quantity(p.get('duration', 60)), self.stats.get((key, baseline), ZERO))
            per_job = billed(p, expected) * quantity(p['rate']) * quantity(p.get('multiplier', 1))
            savings = (per_job - choice.estimated) * route.get('demand_jobs', 1)
        return choice, rejected, savings
