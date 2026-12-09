"""Synthetic scanner-filter scenarios without Home Assistant or Bluetooth hardware."""

import importlib
from pathlib import Path
import sys
import types
import unittest

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "auto_i4dc_ble"
PACKAGE = "synthetic_auto_i4dc_scanner_policy"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
policy_module = importlib.import_module(PACKAGE + ".policy")
ADDRESS = "02:00:00:00:00:01"
IDENTITIES = {
    "auto": policy_module.BeaconIdentity("00000000-0000-4000-8000-000000000001", 1, 1),
    "kombi": policy_module.BeaconIdentity("00000000-0000-4000-8000-000000000002", 1, 2),
}


def manufacturer(key="auto"):
    return {0x004C: b"\x02\x15" + IDENTITIES[key].payload_identity + b"\xc5"}


def raw_packet(key="auto"):
    payload = b"\x4c\x00" + manufacturer(key)[0x004C]
    return bytes([len(payload) + 1, 0xFF]) + payload


class ScannerPolicyTests(unittest.TestCase):
    def setUp(self):
        self.now = 100.0
        self.policy = self.make_policy()

    def make_policy(self, **kwargs):
        return policy_module.BeaconPresencePolicy(
            address=ADDRESS, identities=IDENTITIES, clock=lambda: self.now, **kwargs
        )

    def receive(self, source="synthetic-proxy-a", key="auto", stamp=None, policy=None, **changes):
        target = self.policy if policy is None else policy
        return target.receive_raw(**{
            "address": ADDRESS, "source": source, "raw": raw_packet(key),
            "received_at": self.now if stamp is None else stamp, "rssi": -55, **changes,
        })

    def inspect(self, source="synthetic-proxy-a", key="auto", stamp=None, **changes):
        return self.policy.inspect_raw(**{
            "address": ADDRESS, "source": source, "raw": raw_packet(key),
            "received_at": self.now if stamp is None else stamp, "rssi": -55, **changes,
        })

    def healthy_tick(self, source, policy=None):
        target = self.policy if policy is None else policy
        return target.bootstrap_tick([{
            "source": source, "received_at": self.now, "rssi": -60,
            "raw": b"\x02\x01\x06",  # Valid unrelated BLE flags, no beacon identity.
        }])

    def test_default_policy_preserves_independent_packet_evidence_and_expiration(self):
        self.assertEqual(self.policy.excluded_sources, frozenset())
        self.assertFalse(self.receive())
        self.now = 101.0
        self.assertTrue(self.receive())
        self.assertFalse(self.receive())
        self.assertEqual(self.policy.state("auto"), "home")
        self.assertEqual(self.policy.state("kombi"), "unknown")
        self.now = 131.0
        self.assertEqual(self.policy.state("auto"), "not_home")
        self.assertEqual(self.policy.accepted, 1)
        self.assertEqual(self.policy.rejected, {"startup_cache": 1, "duplicate_or_old": 1})

    def test_excluded_packets_are_valid_for_diagnostics_but_never_presence(self):
        self.policy = self.make_policy(excluded_sources={"synthetic-proxy-a"})
        self.now = 101.0
        before = self.policy.snapshot()
        self.assertEqual(self.inspect(), "auto")
        self.assertEqual(self.policy.snapshot(), before, "inspection must be pure")
        self.assertFalse(self.receive())
        self.assertEqual(self.policy.rejected["excluded_source"], 1)
        self.assertEqual(self.policy.accepted, 0)
        self.assertEqual(self.policy.state("auto"), "unknown")
        self.assertEqual(self.policy.snapshot()["source_count"], 0)
        self.assertEqual(self.policy.snapshot()["beacons"]["auto"]["sources"], {})

    def test_direct_manufacturer_packet_path_applies_same_exclusion(self):
        self.policy = self.make_policy(excluded_sources={"synthetic-proxy-a"})
        self.now = 101.0
        self.assertFalse(self.policy.receive_packet(
            address=ADDRESS, source="synthetic-proxy-a", manufacturer_data=manufacturer(),
            received_at=self.now, rssi=-55, packet_specific=True,
        ))
        self.assertEqual(self.policy.rejected, {"excluded_source": 1})

    def test_exclusion_removes_only_that_sources_packet_evidence(self):
        self.now = 101.0
        self.receive(source="synthetic-proxy-b")
        self.now = 102.0
        self.receive()
        self.now = 103.0
        self.receive(key="kombi")
        self.now = 104.0
        self.assertTrue(self.policy.set_excluded_sources({"synthetic-proxy-a"}))
        snapshot = self.policy.snapshot()
        self.assertEqual(self.policy.state("auto"), "home")
        self.assertEqual(snapshot["beacons"]["auto"]["last_seen"], 101.0)
        self.assertEqual(set(snapshot["beacons"]["auto"]["sources"]), {"synthetic-proxy-b"})
        self.assertEqual(self.policy.state("kombi"), "unknown")
        self.assertIsNone(snapshot["beacons"]["kombi"]["absence_proof"])
        self.assertNotIn("synthetic-proxy-a", self.policy._source_stamps)

    def test_removing_last_expired_source_returns_unknown_not_an_invented_absence(self):
        self.now = 101.0
        self.receive()
        self.now = 140.0
        self.assertEqual(self.policy.state("auto"), "not_home")
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        self.assertEqual(self.policy.state("auto"), "unknown")

    def test_reallowing_requires_newer_packet_than_option_change(self):
        self.now = 101.0
        self.receive()
        self.now = 102.0
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        self.now = 103.0
        self.policy.set_excluded_sources(set())
        for stamp in (101.0, 102.0, 103.0):
            with self.subTest(stamp=stamp):
                self.assertIsNone(self.inspect(stamp=stamp))
                self.assertFalse(self.receive(stamp=stamp))
        self.assertEqual(self.policy.state("auto"), "unknown")
        self.now = 103.001
        self.assertEqual(self.inspect(), "auto")
        self.assertTrue(self.receive())
        self.assertEqual(self.policy.state("auto"), "home")

    def test_unchanged_filter_does_not_move_packet_cutoff(self):
        self.now = 101.0
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        self.now = 102.0
        self.assertFalse(self.policy.set_excluded_sources({"synthetic-proxy-a"}))
        self.assertEqual(self.inspect(stamp=101.5), "auto")

    def test_unchanged_allowed_source_keeps_its_evidence_and_fresh_snapshot(self):
        self.now = 101.0
        self.receive(source="synthetic-proxy-b")
        self.now = 102.0
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        self.assertEqual(self.policy.state("auto"), "home")
        self.assertTrue(self.receive(source="synthetic-proxy-c", key="kombi", stamp=101.5))
        self.assertEqual(self.policy.state("kombi"), "home")

    def test_excluded_scanner_cannot_establish_bootstrap_absence_from_other_devices(self):
        self.policy = self.make_policy(excluded_sources={"synthetic-proxy-a"})
        for self.now in range(101, 135):
            self.healthy_tick("synthetic-proxy-a")
        self.assertEqual(self.policy.state("auto"), "unknown")
        self.assertEqual(self.policy.state("kombi"), "unknown")
        self.assertEqual(self.policy.snapshot()["bootstrap"]["windows"], {})
        self.assertEqual(self.policy.snapshot()["bootstrap"]["rejected"]["excluded_source"], 34)

    def test_excluding_bootstrap_proof_source_clears_proofs_and_windows(self):
        for self.now in range(101, 132):
            self.healthy_tick("synthetic-proxy-a")
        self.assertEqual(self.policy.state("auto"), "not_home")
        self.now = 132.0
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        snapshot = self.policy.snapshot()
        self.assertEqual(self.policy.state("auto"), "unknown")
        self.assertEqual(self.policy.state("kombi"), "unknown")
        self.assertEqual(snapshot["bootstrap"]["windows"], {})
        self.assertTrue(all(beacon["absence_proof"] is None for beacon in snapshot["beacons"].values()))
        for self.now in range(133, 164):
            self.healthy_tick("synthetic-proxy-b")
        self.assertEqual(self.policy.state("auto"), "not_home")
        self.assertEqual(self.policy.snapshot()["beacons"]["auto"]["absence_proof"]["source"], "synthetic-proxy-b")

    def test_reallowed_bootstrap_scanner_cannot_replay_prechange_health_packet(self):
        self.now = 101.0
        self.healthy_tick("synthetic-proxy-a")
        self.now = 102.0
        self.policy.set_excluded_sources({"synthetic-proxy-a"})
        self.now = 103.0
        self.policy.set_excluded_sources(set())
        self.policy.bootstrap_tick([{"source": "synthetic-proxy-a", "received_at": 102.5,
                                     "rssi": -60, "raw": b"\x02\x01\x06"}])
        self.assertEqual(self.policy.snapshot()["bootstrap"]["windows"], {})
        self.assertEqual(self.policy.snapshot()["bootstrap"]["rejected"]["source_reconfigured_cache"], 1)

    def test_inspection_rejects_bad_raw_identity_time_rssi_and_address_without_counters(self):
        self.now = 105.0
        cases = (
            {"raw": None}, {"raw": b"\x1aff"}, {"raw": b"\x02\x01\x06"},
            {"address": "02:00:00:00:00:02"}, {"source": ""}, {"source": None},
            {"rssi": True}, {"rssi": -127}, {"received_at": 100.0},
            {"received_at": 106.0}, {"received_at": float("nan")},
        )
        before = self.policy.snapshot()
        for changes in cases:
            with self.subTest(changes=changes):
                self.assertIsNone(self.inspect(**changes))
        self.assertEqual(self.policy.snapshot(), before)
        self.now = 140.0
        self.assertIsNone(self.inspect(stamp=101.0))

    def test_source_epoch_storage_stays_bounded_without_reopening_old_cache(self):
        self.policy = self.make_policy(max_sources=2)
        self.now = 101.0
        self.policy.set_excluded_sources({"synthetic-proxy-old"})
        self.now = 102.0
        self.policy.set_excluded_sources(set())
        for index in range(20):
            self.now += 0.1
            self.policy.set_excluded_sources({f"synthetic-proxy-{index}"})
            self.assertLessEqual(len(self.policy._source_accept_epochs), 2 + len(self.policy.excluded_sources))
        self.assertIsNone(self.inspect(source="synthetic-proxy-old", stamp=101.5))
        self.now += 0.1
        self.assertTrue(self.receive(source="synthetic-proxy-old"))

    def test_invalid_filter_input_does_not_change_live_policy(self):
        self.now = 101.0
        self.receive()
        before = self.policy.snapshot()
        for sources in (["synthetic-proxy-a"], {""}, {None}, {"x" * 129}, {str(i) for i in range(65)}):
            with self.subTest(sources=sources), self.assertRaises(ValueError):
                self.policy.set_excluded_sources(sources)
        self.assertEqual(self.policy.snapshot(), before)
        self.assertEqual(self.policy.excluded_sources, frozenset())


if __name__ == "__main__":
    unittest.main()
