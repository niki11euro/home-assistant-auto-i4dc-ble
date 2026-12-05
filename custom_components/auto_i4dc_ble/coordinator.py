"""Receive actual iBeacon packets from Home Assistant's existing scanners."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .const import CONF_TIMEOUT, DEFAULT_TIMEOUT, IMPLEMENTATION_ID, POLL_INTERVAL, VERSION
from .policy import BeaconPresencePolicy, parse_raw_advertisement
from .settings import read_settings

_LOGGER = logging.getLogger(__name__)


class AutoI4DCBLECoordinator:
    """Own two independent identities, without changing any shared BLE cache.

    The every-advertisement callback is the fast path. Polling reads paired raw
    bytes and original timestamps from public scanner snapshots, so identical
    parking advertisements also remain fresh. Merged AdvertisementData is
    deliberately never used as packet evidence. No references to scanners are
    retained and no Bluetooth connections or active scans are requested.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        address, identities = read_settings({**entry.data, **entry.options})
        self.policy = BeaconPresencePolicy(
            address=address, identities=identities,
            timeout=entry.options.get(CONF_TIMEOUT, entry.data.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)),
            clock=bluetooth.MONOTONIC_TIME,
        )
        self._active = False
        self._unsubscribers: list[Callable[[], None]] = []
        self._listeners: set[Callable[[], None]] = set()
        self._published_states = {key: "unknown" for key in self.policy.identities}
        self._source_status: dict[str, dict[str, Any]] = {}
        self._cache: list[dict[str, Any]] = []
        self._paths: Counter[str] = Counter()
        self._poll_errors = 0
        self._last_poll: float | None = None

    @callback
    def async_start(self) -> None:
        """Register once; the raw callback has no cached advertisement replay."""
        if self._active:
            return
        self._active = True
        try:
            self._unsubscribers.append(
                bluetooth.async_register_advertisement_callback(
                    self.hass, self._async_on_advertisement, self.policy.address
                )
            )
            self._unsubscribers.append(
                async_track_time_interval(
                    self.hass, self._async_tick, timedelta(seconds=POLL_INTERVAL)
                )
            )
            self._async_poll_cache()
        except Exception:
            self.async_stop()
            raise

    @callback
    def async_stop(self) -> None:
        """Cancel every subscription, including callbacks queued after unload."""
        self._active = False
        while self._unsubscribers:
            self._unsubscribers.pop()()
        self._listeners.clear()

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)

        @callback
        def unsubscribe() -> None:
            self._listeners.discard(listener)

        return unsubscribe

    @callback
    def _async_on_advertisement(self, service_info: bluetooth.BluetoothServiceInfoBleak) -> None:
        if not self._active:
            return
        self._receive(
            address=service_info.address,
            source=service_info.source,
            raw=service_info.raw,
            stamp=service_info.time,
            rssi=service_info.rssi,
            path="callback",
        )
        self._async_publish_changes()

    @callback
    def _receive(self, *, address: Any, source: Any, raw: Any, stamp: Any, rssi: Any, path: str) -> None:
        """Keep small capability diagnostics; policy alone decides freshness."""
        if isinstance(address, str) and address.upper() == self.policy.address and isinstance(source, str):
            if source not in self._source_status and len(self._source_status) >= self.policy.max_sources:
                self._source_status.pop(next(iter(self._source_status)))
            status = self._source_status.setdefault(source, {"raw_packets": 0, "without_raw": 0})
            if isinstance(raw, bytes):
                status["raw_packets"] += 1
                status["raw_capable"] = True
            else:
                status["without_raw"] += 1
            status["last_packet_time"] = (
                stamp if isinstance(stamp, (float, int)) and not isinstance(stamp, bool) and math.isfinite(stamp) else None
            )
        if self.policy.receive_raw(address=address, source=source, raw=raw, received_at=stamp, rssi=rssi):
            self._paths[path] += 1

    @callback
    def _async_tick(self, _now: datetime) -> None:
        if not self._active:
            return
        self._async_poll_cache()
        self._async_publish_changes()

    @callback
    def _async_poll_cache(self) -> None:
        """Read original raw packet/time pairs, never assign poll time to data."""
        rows: list[dict[str, Any]] = []
        try:
            devices = bluetooth.async_scanner_devices_by_address(
                self.hass, self.policy.address, connectable=False
            )
            for device in devices:
                scanner = device.scanner
                # These public snapshot fields are supplied by habluetooth 7.1.2
                # (HA 2026.11). They belong to one synchronous event-loop read.
                snapshot = scanner.serialize_discovered_devices()
                address = device.ble_device.address
                advertisement = snapshot.discovered_device_advertisement_datas.get(address)
                stamp = snapshot.discovered_device_timestamps.get(address)
                raw = snapshot.discovered_device_raw.get(address)
                if advertisement is None:
                    continue
                self._receive(
                    address=address,
                    source=scanner.source,
                    raw=raw,
                    stamp=stamp,
                    rssi=advertisement[1].rssi,
                    path="poll",
                )
                safe_stamp = stamp if isinstance(stamp, (float, int)) and not isinstance(stamp, bool) and math.isfinite(stamp) else None
                rows.append({"source": scanner.source, "packet_time": safe_stamp, "raw_available": isinstance(raw, bytes)})
        except (AttributeError, KeyError, TypeError, ValueError):
            self._poll_errors += 1
            if self._poll_errors == 1:
                _LOGGER.warning("Bluetooth scanner snapshot unavailable; raw callbacks remain active", exc_info=True)
        self._cache = rows[: self.policy.max_sources]
        self._last_poll = self.policy.clock()
        if self.policy.bootstrap_needed:
            self._async_poll_bootstrap()

    @callback
    def _async_poll_bootstrap(self) -> None:
        """Observe receiver health only until each tracker has a safe baseline."""
        observations: list[dict[str, Any]] = []
        now = self.policy.clock()
        try:
            scanners = bluetooth.async_current_scanners(self.hass)
        except (AttributeError, KeyError, TypeError, ValueError):
            self._poll_errors += 1
            self.policy.bootstrap_tick([])
            return
        for scanner in scanners[: self.policy.max_sources]:
            try:
                snapshot = scanner.serialize_discovered_devices()
                newest: dict[str, Any] | None = None
                for address, raw in snapshot.discovered_device_raw.items():
                    stamp = snapshot.discovered_device_timestamps.get(address)
                    advertisement = snapshot.discovered_device_advertisement_datas.get(address)
                    if advertisement is None:
                        continue
                    rssi = advertisement[1].rssi
                    if (
                        not isinstance(stamp, (float, int))
                        or isinstance(stamp, bool)
                        or not math.isfinite(stamp)
                        or not self.policy.started_at < stamp <= now
                        or not isinstance(rssi, int)
                        or isinstance(rssi, bool)
                        or not -126 <= rssi <= 20
                        or parse_raw_advertisement(raw) is None
                    ):
                        continue
                    # A target packet always wins over an absence baseline,
                    # even if the separate target-address query failed above.
                    if isinstance(address, str) and address.upper() == self.policy.address:
                        self._receive(
                            address=address,
                            source=scanner.source,
                            raw=raw,
                            stamp=stamp,
                            rssi=rssi,
                            path="bootstrap_target",
                        )
                    if newest is None or stamp > newest["received_at"]:
                        newest = {"source": scanner.source, "received_at": stamp, "rssi": rssi, "raw": raw}
                if newest is not None:
                    observations.append(newest)
            except (AttributeError, KeyError, TypeError, ValueError):
                self._poll_errors += 1
        self.policy.bootstrap_tick(observations)

    @callback
    def _async_publish_changes(self) -> None:
        """Write only actual presence changes, never every 50-ms packet."""
        states = {key: self.policy.state(key) for key in self.policy.identities}
        if states == self._published_states:
            return
        self._published_states = states
        for listener in tuple(self._listeners):
            listener()

    @callback
    def async_status(self, *, redact: bool = False) -> dict[str, Any]:
        """Read-only proof of the running implementation, cache and readiness."""
        policy = self.policy.snapshot()
        bootstrap_sources = set(policy["bootstrap"]["windows"])
        bootstrap_sources.update(
            beacon["absence_proof"]["source"]
            for beacon in policy["beacons"].values()
            if beacon["absence_proof"] is not None
        )
        sources = sorted(set(self._source_status) | bootstrap_sources)
        aliases = {source: f"scanner_{index}" for index, source in enumerate(sources, 1)}

        def source_name(source: str) -> str:
            return aliases.get(source, "scanner") if redact else source

        if redact:
            for beacon in policy["beacons"].values():
                beacon["sources"] = {source_name(source): value for source, value in beacon["sources"].items()}
                if beacon["absence_proof"] is not None:
                    beacon["absence_proof"]["source"] = source_name(beacon["absence_proof"]["source"])
            policy["bootstrap"]["windows"] = {
                source_name(source): window for source, window in policy["bootstrap"]["windows"].items()
            }
        now = policy["now"]
        return {
            "version": VERSION,
            "implementation": IMPLEMENTATION_ID,
            "active": self._active,
            "entry_id": "**REDACTED**" if redact else self.entry.entry_id,
            "address": "**REDACTED**" if redact else self.policy.address,
            "packet_evidence": "raw_only",
            "startup_behavior": "unknown_until_new_packet_or_30s_proven_raw_receiver_activity",
            "ready": all(beacon["initialized"] for beacon in policy["beacons"].values()),
            "fresh_packet_counts": policy["accepted_by_beacon"],
            "raw_capable_sources": [
                source_name(source) for source in sources
                if self._source_status.get(source, {}).get("raw_capable") or source in bootstrap_sources
            ],
            "sources": {source_name(source): dict(value) for source, value in self._source_status.items()},
            "cache": [
                {
                    **row,
                    "source": source_name(row["source"]),
                    "packet_age": max(0.0, now - row["packet_time"]) if isinstance(row["packet_time"], (int, float)) else None,
                }
                for row in self._cache
            ],
            "accepted_paths": dict(self._paths),
            "poll_errors": self._poll_errors,
            "last_poll_time": self._last_poll,
            "policy": policy,
        }
