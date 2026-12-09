"""Synthetic reception, lifecycle and state-write tests; no HA instance or radio."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / 'custom_components' / 'auto_i4dc_ble'
PACKAGE = 'arrival_test_auto_i4dc_ble'
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package


def module(name, **attributes):
    value = types.ModuleType(name)
    value.__dict__.update(attributes)
    return value


class TrackerBase:
    def async_write_ha_state(self):
        self.writes = getattr(self, 'writes', 0) + 1


bluetooth = module('homeassistant.components.bluetooth', MONOTONIC_TIME=lambda: 100.0)
stubs = {
    'homeassistant': module('homeassistant'),
    'homeassistant.components': module('homeassistant.components', bluetooth=bluetooth),
    'homeassistant.components.bluetooth': bluetooth,
    'homeassistant.components.device_tracker': module('homeassistant.components.device_tracker', BaseScannerEntity=TrackerBase, SourceType=types.SimpleNamespace(BLUETOOTH_LE='bluetooth_le')),
    'homeassistant.config_entries': module('homeassistant.config_entries', ConfigEntry=object),
    'homeassistant.core': module('homeassistant.core', HomeAssistant=object, callback=lambda fn: fn),
    'homeassistant.helpers': module('homeassistant.helpers'),
    'homeassistant.helpers.event': module('homeassistant.helpers.event', async_track_time_interval=lambda *args: lambda: None),
    'homeassistant.helpers.entity': module('homeassistant.helpers.entity', DeviceInfo=lambda **kwargs: kwargs),
    'homeassistant.helpers.entity_platform': module('homeassistant.helpers.entity_platform', AddEntitiesCallback=object),
}
with patch.dict(sys.modules, stubs):
    coordinator_module = importlib.import_module(PACKAGE + '.coordinator')
    tracker_module = importlib.import_module(PACKAGE + '.device_tracker')
settings = importlib.import_module(PACKAGE + '.settings')
arrival_module = importlib.import_module(PACKAGE + '.arrival_logging')
CONFIG = {'address': '02:00:00:00:00:01', 'auto_uuid': '00000000-0000-4000-8000-000000000001', 'auto_major': 1, 'auto_minor': 1,
          'kombi_uuid': '00000000-0000-4000-8000-000000000002', 'kombi_major': 1, 'kombi_minor': 2, 'absence_timeout': 30}


class ReceptionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.now = 100.0
        bluetooth.MONOTONIC_TIME = lambda: self.now
        bluetooth.async_current_scanners = lambda hass: [types.SimpleNamespace(source='source-A', name='Garden receiver'), types.SimpleNamespace(source='source-B', name='Garage receiver')]
        self.entry = types.SimpleNamespace(data=dict(CONFIG), options={}, entry_id='synthetic-entry')
        self.hass = types.SimpleNamespace(config=types.SimpleNamespace(path=lambda *parts: str(Path(self.temp.name).joinpath(*parts))))
        self.coordinator = coordinator_module.AutoI4DCBLECoordinator(self.hass, self.entry)
        self.trackers = [tracker_module.AutoI4DCBLETracker(self.coordinator, key) for key in ('auto', 'kombi')]
        for tracker in self.trackers:
            self.coordinator.async_add_listener(tracker._async_changed)

    def enable(self, enabled=True):
        self.entry.options['advanced_logging'] = enabled
        return self.coordinator.async_apply_logging_options()

    def packet(self, key='auto'):
        identity = self.coordinator.policy.identities[key]
        payload = b'\x02\x15' + identity.payload_identity + b'\xc5'
        return b'\x02\x01\x06' + bytes([len(payload)+3, 0xff, 0x4c, 0x00]) + payload

    def receive(self, at, source='source-A', key='auto', path='callback', stamp=None, raw=None):
        self.now = at
        self.coordinator._receive(address=CONFIG['address'], source=source, raw=self.packet(key) if raw is None else raw,
                                  stamp=at if stamp is None else stamp, rssi=-61, path=path)
        self.coordinator._async_publish_changes()

    def events(self):
        return self.coordinator.async_log(limit=1000)['events']

    def report_absent(self, at):
        self.now = at
        self.coordinator._async_publish_changes()

    def test_default_off_never_records_or_changes_presence(self):
        self.receive(101)
        self.receive(132)
        self.assertEqual(self.coordinator.policy.state('auto'), 'home')
        self.assertFalse(self.coordinator.arrival_log.enabled)
        self.assertEqual(self.coordinator.arrival_log.history(), [])
        self.assertEqual(self.events(), [])
        self.assertNotIn('last_arrival_source', self.trackers[0].extra_state_attributes)

    def test_toggle_only_preserves_policy_baseline_and_does_not_replay(self):
        self.receive(101)
        policy = self.coordinator.policy
        self.assertTrue(self.enable())
        self.assertIs(self.coordinator.policy, policy)
        self.assertEqual(policy.state('auto'), 'home')
        self.receive(102, stamp=101)
        self.assertEqual(self.coordinator.arrival_log.history(), [])
        self.assertFalse(any(row['event'] == 'reception' for row in self.events()))
        self.receive(103)
        self.assertTrue(any(row['event'] == 'reception' for row in self.events()))
        self.assertTrue(self.enable(False))
        stored_count = len(self.events())
        self.receive(104)
        self.assertEqual(len(self.events()), stored_count)
        self.assertIs(self.coordinator.policy, policy)
        self.assertEqual(policy.state('auto'), 'home')
        self.assertNotIn('advanced_logging', self.trackers[0].extra_state_attributes)
        self.entry.options['absence_timeout'] = 20
        self.assertFalse(self.coordinator.async_apply_logging_options(), 'real receiver changes must keep the existing reload path')

    def test_first_accepted_source_and_original_snapshot_time(self):
        self.enable()
        self.receive(101)
        self.assertEqual(self.coordinator.arrival_log.history(), [], 'unknown initialization is not an arrival')
        self.report_absent(140)
        self.receive(155, source='source-B', path='poll', stamp=151)
        arrival = self.coordinator.arrival_log.last('auto')
        self.assertEqual(arrival['source'], 'source-B')
        self.assertEqual(arrival['scanner_name'], 'Garage receiver')
        self.assertEqual(arrival['path'], 'poll')
        self.assertEqual(arrival['packet_time'], 151)
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(arrival['received_at'])).total_seconds()
        self.assertAlmostEqual(age, 4, delta=0.2)
        self.receive(156, source='source-A', stamp=150)
        self.assertEqual(self.coordinator.arrival_log.last('auto'), arrival, 'later accepted observations do not rewrite the first receiver')
        self.assertEqual(self.trackers[0].extra_state_attributes['last_arrival_source'], 'source-B')
        redacted = self.coordinator.async_status(redact=True)['advanced_logging']['arrivals']
        self.assertNotIn('source-B', str(redacted))
        self.assertNotIn('Garage receiver', str(redacted))

    def test_startup_stale_duplicate_and_invalid_raw_never_log_receptions(self):
        self.enable()
        self.receive(101, stamp=100)
        self.receive(140, stamp=101)
        self.receive(141, raw=b'not valid AD data')
        self.assertFalse(any(row['event'] == 'reception' for row in self.events()))
        self.receive(142)
        count = sum(row['event'] == 'reception' for row in self.events())
        self.receive(143, stamp=142)
        self.assertEqual(sum(row['event'] == 'reception' for row in self.events()), count)

    def test_source_absence_and_global_absence_are_explicit_timeout_derivations(self):
        self.enable()
        self.receive(101)
        self.receive(102, source='source-B')
        self.now = 132
        self.coordinator._debug_expire_sources(self.now)
        self.coordinator._async_publish_changes()
        away = [row for row in self.events() if row['event'] == 'source_presence' and row['state'] == 'not_home']
        self.assertEqual({row['source'] for row in away}, {'source-A', 'source-B'})
        self.assertTrue(all(row['reason'] == 'absence_timeout' and row['derived'] for row in away))
        global_away = [row for row in self.events() if row['event'] == 'presence' and row['state'] == 'not_home']
        self.assertEqual(len(global_away), 1)
        count = len(self.events())
        self.coordinator._debug_expire_sources(133)
        self.coordinator._async_publish_changes()
        self.assertEqual(len(self.events()), count, 'timeouts are logged once, not every poll')
        self.receive(134)
        self.assertEqual(self.coordinator.arrival_log.last('auto')['source'], 'source-A')

    def test_packets_do_not_write_entities_and_beacons_stay_independent(self):
        self.enable()
        self.receive(101)
        writes = [tracker.writes for tracker in self.trackers]
        for number in range(1, 21):
            self.receive(101 + number / 10)
        self.assertEqual([tracker.writes for tracker in self.trackers], writes)
        self.assertEqual(sum(row['event'] == 'reception' for row in self.events()), 21)
        self.assertEqual(self.coordinator.policy.state('kombi'), 'unknown')
        self.receive(104, key='kombi')
        self.assertEqual(self.coordinator.arrival_log.history(), [])
        self.report_absent(134)
        self.receive(134, key='auto')
        self.assertEqual(self.coordinator.arrival_log.last('auto')['source'], 'source-A')
        self.assertIsNone(self.coordinator.arrival_log.last('kombi'))

    def test_diagnostic_reads_are_copies_and_never_refresh_presence(self):
        self.enable()
        self.receive(101)
        self.now = 140
        before = self.coordinator.policy.accepted
        rows = self.events()
        rows[0]['event'] = 'tampered'
        self.assertNotEqual(self.events()[0]['event'], 'tampered')
        self.coordinator.async_status()
        self.assertEqual(self.coordinator.policy.accepted, before)
        self.assertEqual(self.coordinator.policy.state('auto'), 'not_home')

    def test_arrival_ring_is_bounded_and_disable_clears_arrival_attributes(self):
        self.enable()
        for index in range(25):
            self.report_absent(101 + index * 31)
            self.receive(101 + index * 31)
        self.assertEqual(len(self.coordinator.arrival_log.history()), 20)
        self.assertIn('last_arrival_source', self.trackers[0].extra_state_attributes)
        self.enable(False)
        self.assertEqual(self.coordinator.arrival_log.history(), [])
        self.assertNotIn('last_arrival_source', self.trackers[0].extra_state_attributes)

    def test_delayed_fresh_snapshot_does_not_invent_source_absence_or_arrival(self):
        self.enable()
        self.receive(101)
        self.receive(132, path='poll', stamp=126)
        self.coordinator._debug_expire_sources(self.now)
        away = [row for row in self.events() if row['event'] == 'source_presence' and row['state'] == 'not_home']
        self.assertEqual(away, [], 'a 25-second raw packet gap must not turn into a 31-second polling gap')
        self.assertEqual(self.coordinator.arrival_log.history(), [], 'an unreported logical timeout is not a reported HA return')

    def test_disabled_logging_adds_no_flush_tasks(self):
        self.coordinator._active = True
        bluetooth.async_scanner_devices_by_address = lambda *args, **kwargs: []
        bluetooth.async_current_scanners = lambda hass: []
        self.hass.async_create_task = lambda coroutine: self.fail('disabled diagnostics must not schedule writes')
        self.coordinator._async_tick(None)
        self.assertIsNone(self.coordinator._flush_task)

    def test_flush_is_single_and_unload_waits_without_resetting_presence(self):
        async def run():
            async def executor(function, *args):
                return await asyncio.to_thread(function, *args)
            self.hass.async_add_executor_job = executor
            self.hass.async_create_task = asyncio.create_task
            bluetooth.async_scanner_devices_by_address = lambda *args, **kwargs: []
            bluetooth.async_current_scanners = lambda hass: []
            self.enable()
            self.receive(101)
            self.coordinator._active = True
            self.coordinator._async_tick(None)
            task = self.coordinator._flush_task
            self.coordinator._async_tick(None)
            self.assertIs(self.coordinator._flush_task, task, 'only one pending writer task is allowed')
            await self.coordinator.async_close()
            self.assertFalse(self.coordinator._active)
            self.assertEqual(self.coordinator.debug_log.snapshot()['pending_events'], 0)
            self.assertGreater(self.coordinator.debug_log.snapshot()['written_events'], 0)
            self.assertEqual(self.coordinator.policy.state('auto'), 'home')
        asyncio.run(run())

    def test_failed_or_cancelled_flush_task_does_not_prevent_unload(self):
        async def run(cancelled):
            async def executor(function, *args):
                return function(*args)
            self.hass.async_add_executor_job = executor
            if cancelled:
                task = asyncio.create_task(asyncio.sleep(100))
                task.cancel()
            else:
                async def fail():
                    raise OSError('synthetic write task failure')
                task = asyncio.create_task(fail())
            self.coordinator._flush_task = task
            await self.coordinator.async_close()
            self.assertFalse(self.coordinator._active)
        asyncio.run(run(False))
        asyncio.run(run(True))


class MetadataTests(unittest.TestCase):
    def test_versions_and_translation_keys_are_consistent(self):
        constants = importlib.import_module(PACKAGE + '.const')
        self.assertEqual(json.loads((ROOT / 'manifest.json').read_text())['version'], constants.VERSION)
        english = json.loads((ROOT / 'strings.json').read_text())
        self.assertEqual(english, json.loads((ROOT / 'translations/en.json').read_text()))
        german = json.loads((ROOT / 'translations/de.json').read_text())
        def keys(value, prefix=''):
            result = set()
            if isinstance(value, dict):
                for key, child in value.items():
                    result.add(prefix + key)
                    result.update(keys(child, prefix + key + '.'))
            return result
        self.assertEqual(keys(english), keys(german))


if __name__ == '__main__':
    unittest.main()
