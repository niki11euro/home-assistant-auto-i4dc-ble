"""Synthetic device settings and one-time migration tests; no Home Assistant or hardware."""
import asyncio
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

DOMAIN = "auto_i4dc_ble"
ROOT = Path(__file__).resolve().parents[1] / "custom_components" / DOMAIN
package_name = "synthetic_" + DOMAIN
package = types.ModuleType(package_name)
package.__path__ = [str(ROOT)]
sys.modules[package_name] = package
settings = importlib.import_module(package_name + ".settings")
migration = importlib.import_module(package_name + ".migration")
ADDRESS = "02:00:00:00:00:01"
CONFIG = {"address": ADDRESS, "auto_uuid": "00000000-0000-4000-8000-000000000001", "auto_major": 1, "auto_minor": 1,
          "kombi_uuid": "00000000-0000-4000-8000-000000000002", "kombi_major": 1, "kombi_minor": 2, "absence_timeout": 30}


class SettingsTests(unittest.TestCase):
    def test_explicit_private_parameters_required(self):
        with self.assertRaises((ValueError, KeyError)):
            settings.read_settings({})

    def test_only_synthetic_config_normalizes(self):
        normalized = settings.validated_data(CONFIG)
        self.assertEqual(normalized["address"], ADDRESS)
        self.assertEqual(set(normalized), set(CONFIG))

    def test_invalid_or_partial_configuration_rejected(self):
        for field in settings.FIELDS:
            partial = dict(CONFIG)
            partial.pop(field)
            with self.subTest(field=field), self.assertRaises((ValueError, KeyError)):
                settings.read_settings(partial)


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.folder = self.root / ".own_integration_migration"
        self.folder.mkdir(mode=0o700)
        self.file = self.folder / (DOMAIN + ".json")
        self.entry = types.SimpleNamespace(entry_id="synthetic-entry-0001", unique_id=ADDRESS,
                                           version=1, minor_version=1, data={}, options={}, title="Preserve title")
        self.updates = []
        def update(entry, **kwargs):
            self.updates.append(kwargs)
            for key, value in kwargs.items():
                setattr(entry, key, value)
        async def executor(function):
            return function()
        self.hass = types.SimpleNamespace(
            config=types.SimpleNamespace(path=lambda *args: str(self.root.joinpath(*args))),
            config_entries=types.SimpleNamespace(async_update_entry=update),
            async_add_executor_job=executor)

    def handoff(self, **overrides):
        payload = {"domain": DOMAIN, "entry_id": self.entry.entry_id, "settings": dict(CONFIG), **overrides}
        self.file.write_text(json.dumps(payload))
        self.file.chmod(0o600)

    async def migrate(self):
        return await migration.migrate_entry(self.hass, self.entry, domain=DOMAIN,
            fields=settings.MIGRATION_FIELDS, validator=settings.validated_data, error_factory=RuntimeError)

    async def test_missing_handoff_does_not_change_entry(self):
        with self.assertRaisesRegex(RuntimeError, "must be prepared"):
            await self.migrate()
        self.assertEqual(self.updates, [])
        self.assertEqual(self.entry.version, 1)

    async def test_wrong_entry_or_domain_rejected_without_values_in_error(self):
        for override in ({"entry_id": "some-other-entry"}, {"domain": "other_domain"}):
            self.handoff(**override)
            with self.assertRaisesRegex(RuntimeError, "must be prepared") as result:
                await self.migrate()
            self.assertNotIn(ADDRESS, str(result.exception))
            self.assertEqual(self.updates, [])

    async def test_matching_handoff_uses_native_api_and_preserves_identity(self):
        self.handoff()
        unique_id, title = self.entry.unique_id, self.entry.title
        self.assertTrue(await self.migrate())
        self.assertEqual(self.entry.version, 2)
        self.assertEqual(self.entry.data, CONFIG)
        self.assertEqual(self.entry.unique_id, unique_id)
        self.assertEqual(self.entry.title, title)
        self.assertNotIn("unique_id", self.updates[0])
        self.assertTrue(self.file.exists(), "handoff stays until administrator confirms durable storage")

    async def test_existing_complete_data_migrates_without_reading_file(self):
        self.entry.data = dict(CONFIG)
        with patch.object(migration, "read_handoff", side_effect=AssertionError("must not read")):
            self.assertTrue(await self.migrate())
        self.assertEqual(self.entry.version, 2)

    async def test_different_device_identity_cannot_replace_existing_one(self):
        self.handoff()
        self.entry.unique_id = "02:00:00:00:00:02"
        with self.assertRaisesRegex(RuntimeError, "identity does not match"):
            await self.migrate()
        self.assertEqual(self.updates, [])

    async def test_existing_timeout_option_is_preserved_when_handoff_only_has_identities(self):
        hardware = {key: value for key, value in CONFIG.items() if key != "absence_timeout"}
        self.entry.options = {"absence_timeout": 20}
        self.handoff(settings=hardware)
        self.assertTrue(await self.migrate())
        self.assertEqual(self.entry.data["absence_timeout"], 20)
        self.assertEqual(self.entry.options, {})

    async def test_completed_version_does_not_replay_handoff(self):
        self.entry.version = 2
        self.handoff(entry_id="wrong-entry")
        with patch.object(migration, "read_handoff", side_effect=AssertionError("must not replay")):
            self.assertTrue(await self.migrate())
        self.assertEqual(self.updates, [])

    async def test_unknown_fields_permissions_and_symlinks_rejected(self):
        self.handoff(settings={**CONFIG, "unexpected_password": "synthetic-do-not-import"})
        with self.assertRaises(RuntimeError):
            await self.migrate()
        self.handoff()
        self.file.chmod(0o644)
        with self.assertRaises(RuntimeError):
            await self.migrate()
        self.file.unlink()
        target = self.root / "target.json"
        target.write_text("{}")
        target.chmod(0o600)
        self.file.symlink_to(target)
        with self.assertRaises(RuntimeError):
            await self.migrate()
        self.assertEqual(self.updates, [])


class PacketEvidenceTests(unittest.TestCase):
    def test_real_packet_policy_remains_independent_and_rejects_replayed_cache(self):
        policy_module = importlib.import_module(package_name + ".policy")
        now = [100.0]
        address, identities = settings.read_settings(CONFIG)
        policy = policy_module.BeaconPresencePolicy(address=address, identities=identities, clock=lambda: now[0])
        self.assertEqual(policy.state("auto"), "unknown")
        payload = b"\x02\x15" + identities["auto"].payload_identity + b"\xc5"
        args = dict(address=address, source="synthetic-proxy", manufacturer_data={0x004C: payload}, rssi=-50, packet_specific=True)
        self.assertFalse(policy.receive_packet(**args, received_at=100.0))
        now[0] = 101.0
        self.assertTrue(policy.receive_packet(**args, received_at=101.0))
        self.assertEqual(policy.state("auto"), "home")
        self.assertEqual(policy.state("kombi"), "unknown")
        self.assertFalse(policy.receive_packet(**args, received_at=101.0))
        now[0] = 132.0
        self.assertEqual(policy.state("auto"), "not_home")
        self.assertEqual(policy.state("kombi"), "unknown")


if __name__ == "__main__":
    unittest.main()
