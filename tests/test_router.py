import datetime as dt
import unittest
from runner_router import choose, billing_minutes, idle_count

NOW = dt.datetime(2026, 12, 8, tzinfo=dt.timezone.utc)
BASE = {"observed_at": NOW.isoformat(), "period": "2026-12", "available": True}
GH = {"name": "github", "type": "github-hosted", "labels": ["ubuntu-latest"],
      "architectures": ["amd64"], "max_minutes": 3000, "reserve_minutes": 300}
SELF = {"name": "local", "type": "self-hosted", "labels": ["self-hosted", "ci"],
        "architectures": ["amd64"]}
PAID = {"name": "paid", "type": "hosted", "labels": ["vendor"],
        "architectures": ["amd64"], "max_usd": 10, "reserve_usd": 1}


class RouterTests(unittest.TestCase):
    def select(self, snapshots, **kwargs):
        return choose([GH, SELF, PAID], snapshots, "amd64", NOW, **kwargs)["provider"]

    def test_priority(self):
        self.assertEqual(self.select({"github": dict(BASE, used_minutes=2699),
                                      "local": dict(BASE, idle=1)}), "github")

    def test_buffer(self):
        self.assertEqual(self.select({"github": dict(BASE, used_minutes=2700),
                                      "local": dict(BASE, idle=1)}), "local")

    def test_busy(self):
        self.assertEqual(self.select({"local": dict(BASE, idle=0),
                                      "paid": dict(BASE, used_usd=3)}), "paid")

    def test_budget(self):
        self.assertIsNone(self.select({"paid": dict(BASE, used_usd=9)}))

    def test_stale(self):
        self.assertIsNone(self.select({"github": dict(BASE, used_minutes=0,
                                                     period="2026-11")}))

    def test_missing(self):
        self.assertIsNone(self.select({"github": BASE}))

    def test_override_does_not_bypass(self):
        self.assertIsNone(self.select({"github": dict(BASE, used_minutes=3000)},
                                      override="github"))

    def test_architecture(self):
        self.assertIsNone(choose([GH], {"github": dict(BASE, used_minutes=0)},
                                 "arm64", NOW)["provider"])

    def test_nan(self):
        self.assertIsNone(self.select({"paid": dict(BASE, used_usd="NaN")}))

    def test_billing(self):
        row = {"product": "Actions", "unitType": "minutes", "sku": "Linux", "quantity": 12}
        self.assertEqual(billing_minutes([row], {"Linux": 2}), "24")
        with self.assertRaises(KeyError):
            billing_minutes([row], {})

    def test_runner_labels(self):
        row = {"status": "online", "busy": False, "labels": [{"name": "CI"}]}
        self.assertEqual(idle_count([row, dict(row, busy=True)], ["ci"]), 1)
        self.assertEqual(idle_count([row], ["other"]), 0)


if __name__ == "__main__":
    unittest.main()
