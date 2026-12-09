"""Synthetic coordinator and options tests for integration-local scanner exclusions."""
from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

import test_advanced_logging as baseline


class ScannerFilterTests(unittest.TestCase):
    def setUp(self):
        self.fixture = baseline.ReceptionTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.enable()
        self.coordinator = self.fixture.coordinator

    def exclude(self, *sources):
        self.fixture.entry.options['excluded_scanners'] = list(sources)
        self.assertTrue(self.coordinator.async_apply_logging_options())

    def test_excluded_callback_never_changes_presence_but_logs_ignored_once(self):
        f = self.fixture
        self.exclude('source-A')
        self.coordinator._active = True
        f.now = 101
        packet = types.SimpleNamespace(address=baseline.CONFIG['address'], source='source-A', raw=f.packet(), time=101, rssi=-61)
        self.coordinator._async_on_advertisement(packet)
        self.coordinator._async_on_advertisement(packet)
        self.assertEqual(self.coordinator.policy.state('auto'), 'unknown')
        self.assertEqual(self.coordinator.policy.accepted, 0)
        receptions = [row for row in f.events() if row['event'] == 'reception']
        self.assertEqual(len(receptions), 1)
        self.assertTrue(receptions[0]['ignored'])
        self.assertTrue(receptions[0]['excluded'])
        self.assertEqual(receptions[0]['path'], 'callback')
        self.assertFalse(any(row['event'] == 'source_presence' for row in f.events()))
        self.assertEqual(self.coordinator.arrival_log.history(), [])

    def test_excluded_raw_poll_and_bootstrap_target_paths_never_initialize(self):
        f = self.fixture
        self.exclude('source-A')
        snapshot = types.SimpleNamespace(discovered_device_advertisement_datas={}, discovered_device_timestamps={}, discovered_device_raw={})
        scanner = types.SimpleNamespace(source='source-A', name='Synthetic ignored receiver', serialize_discovered_devices=lambda: snapshot)
        device = types.SimpleNamespace(scanner=scanner, ble_device=types.SimpleNamespace(address=baseline.CONFIG['address']))
        baseline.bluetooth.async_current_scanners = lambda hass: [scanner]
        baseline.bluetooth.async_scanner_devices_by_address = lambda *args, **kwargs: [device]
        for now in range(101, 135):
            f.now = now
            snapshot.discovered_device_advertisement_datas = {baseline.CONFIG['address']: (None, types.SimpleNamespace(rssi=-61))}
            snapshot.discovered_device_timestamps = {baseline.CONFIG['address']: now}
            snapshot.discovered_device_raw = {baseline.CONFIG['address']: f.packet()}
            self.coordinator._async_poll_cache()
        self.assertEqual(self.coordinator.policy.state('auto'), 'unknown')
        self.assertEqual(self.coordinator.policy.state('kombi'), 'unknown')
        self.assertTrue(self.coordinator.policy.bootstrap_needed)
        self.assertTrue(any(row['event'] == 'reception' and row['path'] == 'poll' and row['ignored'] for row in f.events()))
        baseline.bluetooth.async_scanner_devices_by_address = lambda *args, **kwargs: []
        f.now = 135
        snapshot.discovered_device_timestamps[baseline.CONFIG['address']] = 135
        self.coordinator._async_poll_cache()
        self.assertTrue(any(row['event'] == 'reception' and row['path'] == 'bootstrap_target' and row['ignored'] for row in f.events()))
        self.assertEqual(self.coordinator.policy.state('auto'), 'unknown')

    def test_filter_change_keeps_allowed_observations_and_logging_without_reload(self):
        f = self.fixture
        f.receive(101)
        f.receive(102, source='source-B')
        policy = self.coordinator.policy
        f.now = 103
        self.exclude('source-A')
        self.assertIs(self.coordinator.policy, policy)
        self.assertTrue(self.coordinator.debug_log.enabled)
        self.assertEqual(policy.state('auto'), 'home')
        observed = policy.snapshot()['beacons']['auto']['sources']
        self.assertEqual(set(observed), {'source-B'})
        f.receive(104)
        self.assertEqual(policy.snapshot()['beacons']['auto']['last_seen'], 102)
        f.now = 132
        self.coordinator._async_publish_changes()
        self.assertEqual(policy.state('auto'), 'not_home', 'ignored fresh receptions cannot extend allowed presence')

    def test_removing_last_source_gives_unknown_and_clears_its_arrival(self):
        f = self.fixture
        f.receive(101)
        f.report_absent(132)
        f.receive(133)
        self.assertIsNotNone(self.coordinator.arrival_log.last('auto'))
        f.now = 134
        self.exclude('source-A')
        self.assertEqual(self.coordinator.policy.state('auto'), 'unknown')
        self.assertIsNone(self.coordinator.arrival_log.last('auto'))
        self.assertNotIn('last_arrival_source', f.trackers[0].extra_state_attributes)
        changes = [row for row in f.events() if row['event'] == 'presence' and row['reason'] == 'scanner_filter_changed']
        self.assertEqual(changes[-1]['state'], 'unknown')

    def test_reallow_requires_post_change_original_packet_time(self):
        f = self.fixture
        f.receive(101)
        f.now = 102
        self.exclude('source-A')
        f.receive(110)
        f.now = 111
        self.exclude()
        f.receive(112, path='poll', stamp=110)
        self.assertEqual(self.coordinator.policy.state('auto'), 'unknown')
        f.receive(113)
        self.assertEqual(self.coordinator.policy.state('auto'), 'home')
        self.assertEqual(self.coordinator.arrival_log.history(), [])

    def test_invalid_or_stale_excluded_packets_are_not_logged_as_receptions(self):
        f = self.fixture
        self.exclude('source-A')
        f.receive(101, raw=b'not an advertisement')
        f.receive(140, stamp=101)
        for invalid_source in ([], {}, None):
            self.coordinator._receive(address=baseline.CONFIG['address'], source=invalid_source, raw=f.packet(),
                                      stamp=140, rssi=-61, path='callback')
        self.assertFalse(any(row['event'] == 'reception' for row in f.events()))
        status = self.coordinator.async_status(redact=True)
        self.assertNotIn('source-A', str(status))
        self.assertEqual(status['scanner_filter']['scope'], 'this_integration_only')


class Marker:
    def __init__(self, key, **options):
        self.key = key
        self.default = options.get('default')


class FakeSelector:
    def __init__(self, config):
        self.config = config


class FakeFlow:
    def __init_subclass__(cls, **kwargs):
        pass

    def async_show_form(self, **kwargs):
        return {'type': 'form', **kwargs}

    def async_create_entry(self, **kwargs):
        return {'type': 'create_entry', **kwargs}


probatio = baseline.module('probatio', Required=Marker, All=lambda *args: args, Coerce=lambda value: value,
                            Range=lambda **kwargs: kwargs, Schema=lambda value: value)
flow_stubs = {**baseline.stubs,
    'probatio': probatio,
    'homeassistant.config_entries': baseline.module('homeassistant.config_entries', ConfigFlow=FakeFlow, OptionsFlow=FakeFlow),
    'homeassistant.helpers': baseline.module('homeassistant.helpers', selector=types.SimpleNamespace(SelectSelector=FakeSelector)),
}
with patch.dict(sys.modules, flow_stubs):
    flow_module = importlib.import_module(baseline.PACKAGE + '.config_flow')


class ScannerOptionsTests(unittest.TestCase):
    def test_dynamic_selector_keeps_names_sources_and_offline_exclusions(self):
        baseline.bluetooth.async_current_scanners = lambda hass: [types.SimpleNamespace(source='source-A', name='Synthetic room receiver')]
        choices = flow_module._scanner_options(object(), ['source-offline'])
        self.assertEqual({row['value'] for row in choices}, {'source-A', 'source-offline'})
        self.assertIn('Synthetic room receiver', next(row['label'] for row in choices if row['value'] == 'source-A'))
        schema = flow_module._schema({**baseline.CONFIG, 'excluded_scanners': ['source-offline']}, include_logging=True, scanner_options=choices)
        marker, picker = next((marker, value) for marker, value in schema.items() if marker.key == 'excluded_scanners')
        self.assertEqual(marker.default, ['source-offline'])
        self.assertTrue(picker.config['multiple'])
        self.assertFalse(picker.config['custom_value'])

    def test_invalid_exclusion_shows_form_error_without_crashing(self):
        async def run():
            flow = flow_module.AutoI4DCBLEOptionsFlow()
            flow.config_entry = types.SimpleNamespace(data=dict(baseline.CONFIG), options={'excluded_scanners': ['source-offline']})
            flow.hass = object()
            response = await flow.async_step_init({'excluded_scanners': 'invalid-not-a-list'})
            self.assertEqual(response['type'], 'form')
            self.assertEqual(response['errors']['base'], 'invalid_configuration')
        asyncio.run(run())

    def test_saving_filter_preserves_logging_and_existing_private_options(self):
        async def run():
            flow = flow_module.AutoI4DCBLEOptionsFlow()
            flow.config_entry = types.SimpleNamespace(data=dict(baseline.CONFIG), options={'advanced_logging': True, 'excluded_scanners': ['source-offline']})
            flow.hass = object()
            response = await flow.async_step_init({'excluded_scanners': ['source-A']})
            self.assertEqual(response['type'], 'create_entry')
            self.assertTrue(response['data']['advanced_logging'])
            self.assertEqual(response['data']['excluded_scanners'], ['source-A'])
        asyncio.run(run())

    def test_source_configuration_validation_is_bounded_and_private(self):
        validate = importlib.import_module(baseline.PACKAGE + '.settings').read_excluded_scanners
        self.assertEqual(validate({}), frozenset())
        for invalid in ('not-a-list', [None], [''], ['bad\nsource'], ['x' * 129], [str(index) for index in range(65)]):
            with self.subTest(value=invalid), self.assertRaises(ValueError):
                validate({'excluded_scanners': invalid})


if __name__ == '__main__':
    unittest.main()
