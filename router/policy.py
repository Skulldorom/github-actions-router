"""Policy evaluation and account-wide provisional allocation per cycle."""
import json
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from .config import quantity
from .providers import DATA_ERRORS, Observation

BLOCKED = '["router-blocked"]'
ZERO = Decimal(0)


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
    return json.dumps(runs_on, separators=(',', ':'))


@dataclass(frozen=True)
class Candidate:
    name: str
    account: str
    value: str
    estimated: Decimal
    exposure: tuple


class Router:
    def __init__(self, config, state, collectors, observations, now, stats=None, congestion=None):
        self.config, self.state, self.collectors = config, state, collectors
        self.observations, self.now = observations, now
        self.stats, self.congestion = stats or {}, congestion or {}
        self.allocated = defaultdict(lambda: (ZERO, ZERO, ZERO))

    def reserve_live(self, route, name, sign=1):
        p = self.config['providers'][name]
        aid = p['account']
        a = self.config['accounts'][aid]
        forecast = max(quantity(p.get('duration', 60)), self.stats.get((key_for(route), name), ZERO))
        units = billed(p, forecast) * route.get('demand_jobs', 1) * quantity(p.get('multiplier', 1))
        price = units * quantity(p['rate'])
        free = (a['sku_classes'][p['sku']] == 'included' if a['source'].startswith('github-')
                else p.get('free_eligible', True))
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
        free = (a['sku_classes'][p['sku']] == 'included' if a['source'].startswith('github-')
                else p.get('free_eligible', True))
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
        if strategy == 'quota-first':
            candidates.sort(key=lambda c: (c.estimated > 0, not any(c.exposure[:2])))
        elif strategy == 'lowest-cost':
            candidates.sort(key=lambda c: c.estimated)
        choice = candidates[0]
        active = self.state.active(key)
        if active and active[0] != choice.name:
            old = next((c for c in candidates if c.name == active[0] and c.value == active[1]), None)
            if old and (self.now - active[2] < route.get('cooldown', 900) or
                        (strategy == 'lowest-cost' and old.estimated > 0 and
                         choice.estimated > 0 and old.estimated - choice.estimated <
                         old.estimated * quantity(route.get('hysteresis', '0.1')))):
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
