"""Select runners using explicit, fresh usage snapshots and GitHub APIs."""
import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.request
from decimal import Decimal
from pathlib import Path

UTC = dt.timezone.utc


def number(value):
    if isinstance(value, bool):
        raise ValueError("Boolean is not a quantity")
    n = Decimal(str(value))
    if not n.is_finite() or n < 0:
        raise ValueError("Invalid quantity")
    return n


def timestamp(value):
    t = dt.datetime.fromisoformat(value)
    if t.tzinfo is None:
        raise ValueError("Timezone required")
    return t


def fresh(snapshot, now, max_age):
    age = (now - timestamp(snapshot["observed_at"])).total_seconds()
    return 0 <= age <= max_age and snapshot["period"] == now.strftime("%Y-%m")


def labels_for(provider):
    labels = provider["labels"]
    if not isinstance(labels, list) or not labels or not all(
        isinstance(x, str) and x.strip() for x in labels
    ):
        raise ValueError("Expected nonempty runner labels")
    return labels


def choose(providers, snapshots, architecture, now, max_age=900, override=None):
    """Return selected labels and explanations; never select unknown usage."""
    reasons = []
    names = [p["name"] for p in providers]
    if len(set(names)) != len(names):
        raise ValueError("Duplicate provider names")
    for p in providers:
        name = p["name"]
        labels = labels_for(p)
        if not p.get("enabled", True) or architecture not in p["architectures"]:
            continue
        if override is not None and name != override:
            continue
        s = snapshots.get(name)
        try:
            if not s or not fresh(s, now, max_age):
                raise ValueError("missing or stale observation")
            if s.get("available") is not True:
                raise ValueError("unavailable")
            for unit in ("minutes", "usd"):
                limit = p.get("max_" + unit)
                if limit is not None:
                    used = number(s["used_" + unit])
                    reserve = number(p.get("reserve_" + unit, 0))
                    if used + reserve >= number(limit):
                        raise ValueError(unit + " allowance exhausted")
            if p["type"] == "self-hosted":
                if number(s["idle"]) < number(p.get("min_idle", 1)):
                    raise ValueError("insufficient idle capacity")
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            reasons.append({"provider": name, "reason": str(exc)})
            continue
        return {"provider": name, "labels": labels, "rejected": reasons}
    return {"provider": None, "labels": None, "rejected": reasons}


class GitHub:
    def __init__(self, token):
        if not token:
            raise ValueError("GitHub token is required")
        self.token = token

    def request(self, path, method="GET", payload=None):
        req = urllib.request.Request(
            "https://api.github.com" + path,
            data=None if payload is None else json.dumps(payload).encode(),
            headers={"Authorization": "Bearer " + self.token,
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28",
                     "Content-Type": "application/json",
                     "User-Agent": "github-actions-router"},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=30) as response:
            body = response.read()
            return json.loads(body) if body else None

    def runners(self, org):
        all_runners = []
        for page in range(1, 101):
            data = self.request(f"/orgs/{org}/actions/runners?per_page=100&page={page}")
            rows = data["runners"]
            all_runners.extend(rows)
            if len(rows) < 100:
                return all_runners
        raise ValueError("Runner pagination limit reached")

    def billing(self, org, now):
        return self.request(
            f"/organizations/{org}/settings/billing/usage?year={now.year}&month={now.month}"
        )["usageItems"]

    def publish(self, org, variable, labels):
        path = f"/orgs/{org}/actions/variables/{variable}"
        existing = self.request(path)
        if existing["visibility"] != "selected":
            raise ValueError("Refusing to update a variable not scoped to selected repositories")
        value = json.dumps(labels, separators=(",", ":"))
        if existing["value"] != value:
            self.request(path, "PATCH", {"name": variable, "value": value})


def billing_minutes(rows, multipliers):
    total = Decimal(0)
    for row in rows:
        if row["product"].lower() != "actions" or row["unitType"].lower() != "minutes":
            continue
        # Unknown SKUs must be explicitly classified (including zero-weight SKUs).
        sku = row["sku"]
        total += number(row["quantity"]) * number(multipliers[sku])
    return str(total)


def idle_count(rows, labels):
    wanted = {x.lower() for x in labels}
    return sum(
        r["status"] == "online" and r["busy"] is False
        and wanted <= {x["name"].lower() for x in r["labels"]}
        for r in rows
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True)
    parser.add_argument("--snapshots")
    parser.add_argument("--architecture", choices=["amd64", "arm64"], default="amd64")
    parser.add_argument("--override")
    parser.add_argument("--refresh-github", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        config = json.loads(Path(args.config).read_text())
        snapshots = json.loads(Path(args.snapshots).read_text()) if args.snapshots else {}
        now = dt.datetime.now(UTC)
        org = config["organization"]
        variable = config["variables"][args.architecture]
        if not re.fullmatch(r"[A-Za-z0-9-]+", org) or not re.fullmatch(r"[A-Z][A-Z0-9_]*", variable):
            raise ValueError("Invalid organization or variable")
        if args.refresh_github:
            api = GitHub(os.environ.get("ROUTER_READ_TOKEN"))
            for p in config["providers"]:
                if not p.get("enabled", True) or args.architecture not in p["architectures"]:
                    continue
                if p["type"] not in ("github-hosted", "self-hosted"):
                    continue
                s = {"observed_at": now.isoformat(), "period": now.strftime("%Y-%m"),
                     "available": True}
                try:
                    if p["type"] == "github-hosted":
                        s["used_minutes"] = billing_minutes(api.billing(org, now), config["sku_multipliers"])
                    else:
                        s["idle"] = idle_count(api.runners(org), labels_for(p))
                    snapshots[p["name"]] = s
                except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
                    snapshots.pop(p["name"], None)
                    print("Observation failed for " + p["name"], file=sys.stderr)
        decision = choose(config["providers"], snapshots, args.architecture, now,
                          config.get("max_age_seconds", 900), args.override)
        print(json.dumps(decision, indent=2))
        if decision["labels"] is None:
            return 2
        if args.apply:
            GitHub(os.environ.get("ROUTER_WRITE_TOKEN")).publish(org, variable, decision["labels"])
        return 0
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        print("Router failed: " + type(exc).__name__, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
