"""Receive actual iBeacon packets from Home Assistant's existing scanners."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import logging
import math
from typing import Any

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from .arrival_logging import ArrivalLog, MAX_ARRIVAL_HISTORY
from .const import CONF_ADVANCED_LOGGING, CONF_TIMEOUT, DEFAULT_TIMEOUT, IMPLEMENTATION_ID, POLL_INTERVAL, VERSION
from .debug_storage import DebugLogStorage
from .policy import BeaconPresencePolicy, parse_raw_advertisement
from .settings import read_excluded_scanners, read_settings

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
        values = {**entry.data, **entry.options}
        address, identities = read_settings(values)
        self.policy = BeaconPresencePolicy(
            address=address, identities=identities,
            timeout=entry.options.get(CONF_TIMEOUT, entry.data.get(CONF_TIMEOUT, DEFAULT_TIMEOUT)),
            clock=bluetooth.MONOTONIC_TIME,
            excluded_sources=read_excluded_scanners(values),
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
        self.arrival_log = ArrivalLog(enabled=values.get(CONF_ADVANCED_LOGGING, False) is True)
        self.debug_log = DebugLogStorage(hass, entry.entry_id)
        self.debug_log.set_enabled(self.arrival_log.enabled)
        self._debug_sources: dict[tuple[str, str], dict[str, Any]] = {}
        self._scanner_names: dict[str, str | None] = {}
        self._flush_task = None
        self._ignored_stamps: dict[tuple[str, str], float] = {}
        self._ignored_source_stamps: dict[str, float] = {}
        self._ignored_paths: Counter[str] = Counter()

    @callback
    def async_apply_logging_options(self) -> bool:
        """Apply logging/filter options in place; identity/timeout changes reload."""
        values = {**self.entry.data, **self.entry.options}
        address, identities = read_settings(values)
        if (
            address != self.policy.address
            or identities != self.policy.identities
            or values.get(CONF_TIMEOUT, DEFAULT_TIMEOUT) != self.policy.timeout
        ):
            return False
        logging_changed = self.arrival_log.set_enabled(values.get(CONF_ADVANCED_LOGGING, False) is True)
        if logging_changed:
            enabled = self.arrival_log.enabled
            if not enabled:
                self._debug_event("logging_disabled")
            self.debug_log.set_enabled(enabled)
            self._debug_sources.clear()
            if enabled:
                self._debug_event("logging_enabled", states=dict(self._published_states))
        filter_changed = self.policy.set_excluded_sources(read_excluded_scanners(values))
        if filter_changed:
            self.arrival_log.discard_sources(self.policy.excluded_sources)
            self._debug_sources = {
                identity: observation for identity, observation in self._debug_sources.items()
                if identity[1] not in self.policy.excluded_sources
            }
            self._debug_event("scanner_filter_changed", excluded_sources=sorted(self.policy.excluded_sources))
            old_states = dict(self._published_states)
            self._async_publish_changes(reason="scanner_filter_changed")
            if old_states != self._published_states:
                return True  # State notification already includes any new attributes.
        if logging_changed or filter_changed:
            for listener in tuple(self._listeners):
                listener()
        return True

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
            self._debug_event("logging_started", states=dict(self._published_states))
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

    async def async_close(self) -> None:
        """Stop observations before flushing the bounded queue on unload."""
        self.async_stop()
        self._debug_event("logging_stopped")
        self.debug_log.set_enabled(False)
        if self._flush_task is not None:
            # A previously failed/cancelled flush must not block unloading.
            # Do not cancel an executor write that may already be in progress.
            await asyncio.gather(self._flush_task, return_exceptions=True)
        await self.debug_log.async_close()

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
        previous = (
            {key: self.policy.state(key) for key in self.policy.identities}
            if self.arrival_log.enabled else {}
        )
        counts = dict(self.policy.accepted_by_beacon) if self.arrival_log.enabled else {}
        if self.policy.receive_raw(address=address, source=source, raw=raw, received_at=stamp, rssi=rssi):
            self._paths[path] += 1
            if self.arrival_log.enabled:
                key = next(key for key in self.policy.identities if self.policy.accepted_by_beacon[key] > counts.get(key, 0))
                self._debug_receive(key, source, stamp, rssi, path)
            for key, state in previous.items():
                current = self.policy.state(key)
                if state != "not_home" or current != "home" or self._published_states[key] != "not_home":
                    continue
                # Preserve the packet's original reception time, including for
                # a fresh raw scanner snapshot, rather than inventing poll time.
                received_at = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, self.policy.clock() - stamp))
                self.arrival_log.record(
                    beacon=key, previous_state=state, current_state=current,
                    source=source, scanner_name=self._scanner_name(source),
                    received_at=received_at, packet_time=float(stamp), rssi=rssi, path=path,
                )
        elif self.debug_log.enabled and isinstance(source, str) and source in self.policy.excluded_sources:
            self._debug_ignored_receive(address=address, source=source, raw=raw, stamp=stamp, rssi=rssi, path=path)

    def _debug_ignored_receive(self, *, address: Any, source: str, raw: Any, stamp: Any, rssi: Any, path: str) -> None:
        """Keep valid excluded reception evidence without feeding any presence path."""
        key = self.policy.inspect_raw(address=address, source=source, raw=raw, received_at=stamp, rssi=rssi)
        if key is None:
            return
        identity = (key, source)
        if stamp <= self._ignored_stamps.get(identity, -1) or stamp < self._ignored_source_stamps.get(source, stamp):
            return
        if source not in self._ignored_source_stamps and len(self._ignored_source_stamps) >= self.policy.max_sources:
            oldest = min(self._ignored_source_stamps, key=self._ignored_source_stamps.__getitem__)
            self._ignored_source_stamps.pop(oldest)
            self._ignored_stamps = {item: value for item, value in self._ignored_stamps.items() if item[1] != oldest}
        self._ignored_stamps[identity] = float(stamp)
        self._ignored_source_stamps[source] = float(stamp)
        self._ignored_paths[path] += 1
        self._debug_event(
            "reception", timestamp=stamp, beacon=key, source=source, scanner_name=self._scanner_name(source),
            packet_time=stamp, rssi=rssi, path=path, ignored=True, excluded=True, reason="excluded_scanner",
        )

    def _scanner_name(self, source: str) -> str | None:
        """Use only HA's explicit source mapping; never infer a device from a MAC."""
        if source in self._scanner_names:
            return self._scanner_names[source]
        name = None
        try:
            for scanner in bluetooth.async_current_scanners(self.hass):
                if scanner.source == source:
                    value = getattr(scanner, "name", None)
                    name = value.strip() if isinstance(value, str) and value.strip() and value != source else None
                    break
        except (AttributeError, KeyError, TypeError, ValueError):
            pass
        if len(self._scanner_names) >= self.policy.max_sources:
            self._scanner_names.pop(next(iter(self._scanner_names)))
        self._scanner_names[source] = name
        return name

    def _debug_event(self, event: str, *, timestamp: float | None = None, **data: Any) -> None:
        """Queue local diagnostics only; never perform file I/O in BLE callbacks."""
        if not self.debug_log.enabled:
            return
        now = self.policy.clock()
        stamp = now if timestamp is None else timestamp
        utc = datetime.now(timezone.utc) - timedelta(seconds=max(0.0, now - stamp))
        self.debug_log.append({"event": event, "timestamp": utc.isoformat(), **data})

    def _debug_receive(self, key: str, source: str, stamp: float, rssi: int, path: str) -> None:
        # A snapshot can arrive later than its original reception. Compare the
        # incoming packet time first, or delayed polling could invent a gap.
        self._debug_expire_sources(stamp)
        identity = (key, source)
        previous = self._debug_sources.get(identity)
        name = self._scanner_name(source)
        if previous is None or not previous["home"]:
            self._debug_event(
                "source_presence", timestamp=stamp, beacon=key, source=source, scanner_name=name,
                previous="unobserved" if previous is None else "not_home", state="home",
                reason="accepted_raw_packet", packet_time=stamp, rssi=rssi,
            )
        if previous is None and len(self._debug_sources) >= self.policy.max_sources * len(self.policy.identities):
            oldest = min(self._debug_sources, key=lambda item: self._debug_sources[item]["last_seen"])
            self._debug_sources.pop(oldest)
        self._debug_sources[identity] = {"last_seen": stamp, "home": True, "scanner_name": name, "rssi": rssi}
        self._debug_event(
            "reception", timestamp=stamp, beacon=key, source=source, scanner_name=name,
            packet_time=stamp, rssi=rssi, path=path,
        )

    def _debug_expire_sources(self, now: float) -> None:
        if not self.debug_log.enabled:
            return
        for (key, source), observation in self._debug_sources.items():
            if observation["home"] and now - observation["last_seen"] >= self.policy.timeout:
                observation["home"] = False
                self._debug_event(
                    "source_presence", timestamp=observation["last_seen"] + self.policy.timeout,
                    beacon=key, source=source, scanner_name=observation["scanner_name"],
                    previous="home", state="not_home", reason="absence_timeout",
                    derived=True, last_packet_time=observation["last_seen"], timeout=self.policy.timeout,
                    rssi=observation["rssi"],
                )

    @callback
    def _async_tick(self, _now: datetime) -> None:
        if not self._active:
            return
        self._async_poll_cache()
        self._debug_expire_sources(self.policy.clock())
        self._async_publish_changes()
        if self.debug_log.has_pending and (self._flush_task is None or self._flush_task.done()):
            self._flush_task = self.hass.async_create_task(self.debug_log.async_flush())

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
    def _async_publish_changes(self, *, reason: str | None = None) -> None:
        """Write only actual presence changes, never every 50-ms packet."""
        states = {key: self.policy.state(key) for key in self.policy.identities}
        if states == self._published_states:
            return
        if self.debug_log.enabled:
            for key, state in states.items():
                if state != self._published_states[key]:
                    state_reason = reason or ("accepted_raw_packet" if state == "home" else "absence_timeout")
                    if reason is None and state == "not_home" and not self.policy.snapshot()["beacons"][key]["ever_seen"]:
                        state_reason = "receiver_activity_absence_baseline"
                    self._debug_event(
                        "presence", beacon=key, previous=self._published_states[key], state=state,
                        reason=state_reason, derived=state == "not_home",
                    )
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
        arrivals = self.arrival_log.history()
        debug_status = self.debug_log.snapshot(limit=0)
        sources = sorted(set(self._source_status) | bootstrap_sources | {row["source"] for row in arrivals} | self.policy.excluded_sources)
        aliases = {source: f"scanner_{index}" for index, source in enumerate(sources, 1)}

        def source_name(source: str) -> str:
            return aliases.get(source, "scanner") if redact else source

        if redact:
            debug_status["files"] = ["**REDACTED**"] * len(debug_status["files"])
            for row in arrivals:
                row["source"] = source_name(row["source"])
                row["scanner_name"] = "**REDACTED**" if row["scanner_name"] else None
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
            "ignored_paths": dict(self._ignored_paths),
            "scanner_filter": {
                "excluded_sources": [source_name(source) for source in sorted(self.policy.excluded_sources)],
                "scope": "this_integration_only",
            },
            "poll_errors": self._poll_errors,
            "last_poll_time": self._last_poll,
            "advanced_logging": {
                "enabled": self.arrival_log.enabled,
                "history_limit": MAX_ARRIVAL_HISTORY,
                "retention": "memory_only_until_disabled_or_integration_reload",
                "meaning": "first_accepted_raw_receiver_for_not_home_to_home",
                "arrivals": arrivals,
                "debug_log": debug_status,
            },
            "policy": policy,
        }

    @callback
    def async_log(self, *, limit: int = 100) -> dict[str, Any]:
        """Return bounded in-memory debug events, without reading files or refreshing BLE."""
        return self.debug_log.snapshot(limit=limit)
