"""Small, Home-Assistant-independent presence policy for two configured iBeacons.

Only packet-specific data is evidence. In particular, an updated timestamp on a
Bluetooth address with merged manufacturer data is NOT a new iBeacon packet.
All timestamps use the same monotonic clock as Home Assistant Bluetooth.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import math
import time
from typing import Any
from uuid import UUID

APPLE_MANUFACTURER_ID = 0x004C
MAX_TIMEOUT = 30.0
BOOTSTRAP_DURATION = 30.0
BOOTSTRAP_MAX_PACKET_GAP = 5.0
BOOTSTRAP_MAX_POLL_GAP = 2.5


@dataclass(frozen=True, slots=True)
class BeaconIdentity:
    """The complete iBeacon identity, including major and minor."""

    uuid: str
    major: int
    minor: int

    @property
    def payload_identity(self) -> bytes:
        return UUID(self.uuid).bytes + self.major.to_bytes(2, "big") + self.minor.to_bytes(2, "big")



def parse_raw_advertisement(raw: Any) -> dict[int, bytes] | None:
    """Parse BLE AD structures, never fall back to merged/cached fields.

    Return None for malformed or ambiguous AD data. A valid scan response with
    no manufacturer field returns an empty dict and cannot refresh a beacon.
    """
    if not isinstance(raw, bytes) or not raw or len(raw) > 1650:
        return None
    manufacturers: dict[int, bytes] = {}
    offset = 0
    while offset < len(raw):
        length = raw[offset]
        offset += 1
        if length == 0:
            return manufacturers if not any(raw[offset:]) else None
        end = offset + length
        if end > len(raw):
            return None
        ad_type = raw[offset]
        data = raw[offset + 1 : end]
        if ad_type == 0xFF:
            if len(data) < 2:
                return None
            company = int.from_bytes(data[:2], "little")
            if company in manufacturers:
                return None
            manufacturers[company] = data[2:]
        offset = end
    return manufacturers


def _finite_number(value: Any) -> bool:
    return isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value)


class BeaconPresencePolicy:
    """Track bounded, independent (iBeacon identity, scanner) observations."""

    def __init__(
        self,
        *,
        address: str,
        identities: Mapping[str, BeaconIdentity],
        timeout: float = MAX_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
        max_sources: int = 64,
        excluded_sources: set[str] | frozenset[str] | None = None,
    ) -> None:
        if not _finite_number(timeout) or not 1 <= timeout <= MAX_TIMEOUT:
            raise ValueError("timeout must be between 1 and 30 seconds")
        if not isinstance(max_sources, int) or isinstance(max_sources, bool) or max_sources < 1:
            raise ValueError("max_sources must be a positive integer")
        self.address = address.upper()
        self.identities = dict(identities)
        if not self.identities:
            raise ValueError("at least one identity is required")
        self._payload_keys = {identity.payload_identity: key for key, identity in self.identities.items()}
        if len(self._payload_keys) != len(self.identities):
            raise ValueError("beacon identities must be distinct")
        self.timeout = float(timeout)
        self.clock = clock
        self.started_at = clock()
        if not _finite_number(self.started_at) or self.started_at < 0:
            raise ValueError("clock must return a finite monotonic time")
        self.max_sources = max_sources
        self._excluded_sources = self._validated_sources(excluded_sources if excluded_sources is not None else set())
        self._source_accept_epochs: dict[str, float] = {
            source: self.started_at for source in self._excluded_sources
        }
        self._source_epoch_floor = self.started_at
        self._observations: dict[str, dict[str, tuple[float, int]]] = {
            key: {} for key in self.identities
        }
        self._source_stamps: dict[str, float] = {}
        self._last_seen: dict[str, float | None] = {key: None for key in self.identities}
        self._absence_proofs: dict[str, dict[str, Any] | None] = {key: None for key in self.identities}
        self._bootstrap_windows: dict[str, dict[str, float]] = {}
        self._bootstrap_last_poll: float | None = None
        self._bootstrap_epoch = self.started_at
        self._bootstrap_largest_poll_gap = 0.0
        self._bootstrap_poll_resets = 0
        self._bootstrap_rejected: Counter[str] = Counter()
        self.accepted = 0
        self.accepted_by_beacon: Counter[str] = Counter()
        self.rejected: Counter[str] = Counter()

    def _validated_sources(self, sources: set[str] | frozenset[str]) -> frozenset[str]:
        if (
            not isinstance(sources, (set, frozenset))
            or len(sources) > self.max_sources
            or any(not isinstance(source, str) or not source or len(source) > 128 for source in sources)
        ):
            raise ValueError("Excluded scanner sources must be a bounded set of source IDs")
        return frozenset(sources)

    @property
    def excluded_sources(self) -> frozenset[str]:
        return self._excluded_sources

    def _accept_epoch(self, source: str) -> float:
        return max(self._source_epoch_floor, self._source_accept_epochs.get(source, self.started_at))

    def set_excluded_sources(self, sources: set[str]) -> bool:
        """Apply a filter in place, removing every influence of excluded scanners.

        Re-allowing a scanner requires a genuinely newer packet. Epochs remain
        bounded; compacted epochs become a conservative common time floor, so
        dropping an old per-source entry can never make an old cache valid.
        """
        excluded = self._validated_sources(sources)
        if excluded == self._excluded_sources:
            return False
        now = self.clock()
        if not _finite_number(now) or now < self.started_at:
            raise ValueError("clock must return a valid scanner-filter change time")
        for source in excluded ^ self._excluded_sources:
            self._source_accept_epochs[source] = now
            self._bootstrap_windows.pop(source, None)
        self._excluded_sources = excluded
        while len(self._source_accept_epochs) > self.max_sources + len(excluded):
            oldest = min(self._source_accept_epochs, key=self._source_accept_epochs.__getitem__)
            self._source_epoch_floor = max(self._source_epoch_floor, self._source_accept_epochs.pop(oldest))
        for source in excluded:
            self._source_stamps.pop(source, None)
            self._bootstrap_windows.pop(source, None)
        for key, observations in self._observations.items():
            previous = self._last_seen[key]
            for source in excluded:
                observations.pop(source, None)
            self._last_seen[key] = max((value[0] for value in observations.values()), default=None)
            proof = self._absence_proofs[key]
            if (previous is not None and self._last_seen[key] is None) or (
                proof is not None and proof["source"] in excluded
            ):
                self._absence_proofs[key] = None
        return True

    def _reject(self, reason: str) -> bool:
        self.rejected[reason] += 1
        return False

    def receive_raw(
        self, *, address: Any, source: Any, raw: Any, received_at: Any, rssi: Any
    ) -> bool:
        """Accept only the identity contained in these exact raw packet bytes."""
        if raw is None:
            return self._reject("raw_unavailable")
        manufacturers = parse_raw_advertisement(raw)
        if manufacturers is None:
            return self._reject("invalid_raw")
        return self.receive_packet(
            address=address,
            source=source,
            manufacturer_data=manufacturers,
            received_at=received_at,
            rssi=rssi,
            packet_specific=True,
        )

    def receive_packet(
        self,
        *,
        address: Any,
        source: Any,
        manufacturer_data: Any,
        received_at: Any,
        rssi: Any,
        packet_specific: bool,
    ) -> bool:
        """Receive proven packet data; return whether a timestamp advanced.

        Startup cache is excluded even when still fresh. The first newly
        received packet initializes only its own tracker, without restoring a
        synthetic not_home -> home transition from a previous HA process.
        """
        key, error = self._inspect_packet(
            address=address, source=source, manufacturer_data=manufacturer_data,
            received_at=received_at, rssi=rssi, packet_specific=packet_specific,
        )
        if error is not None:
            return self._reject(error)
        if source in self._excluded_sources:
            return self._reject("excluded_source")
        previous = self._observations[key].get(source)
        if previous is not None and received_at <= previous[0]:
            return self._reject("duplicate_or_old")
        if received_at < self._source_stamps.get(source, received_at):
            return self._reject("out_of_order")
        if source not in self._source_stamps and len(self._source_stamps) >= self.max_sources:
            oldest = min(self._source_stamps, key=self._source_stamps.__getitem__)
            self._source_stamps.pop(oldest)
            for observations in self._observations.values():
                observations.pop(oldest, None)
        self._source_stamps[source] = float(received_at)
        self._observations[key][source] = (float(received_at), rssi)
        self._last_seen[key] = max(received_at, self._last_seen[key] or received_at)
        self.accepted += 1
        self.accepted_by_beacon[key] += 1
        return True

    def _inspect_packet(
        self, *, address: Any, source: Any, manufacturer_data: Any,
        received_at: Any, rssi: Any, packet_specific: bool,
    ) -> tuple[str | None, str | None]:
        """Shared, side-effect-free packet validation; exclusion is separate."""
        if packet_specific is not True:
            return None, "merged_data"
        if not isinstance(address, str) or address.upper() != self.address:
            return None, "wrong_address"
        if not isinstance(source, str) or not source or len(source) > 128:
            return None, "invalid_source"
        if not isinstance(rssi, int) or isinstance(rssi, bool) or not -126 <= rssi <= 20:
            return None, "invalid_rssi"
        if not _finite_number(received_at) or received_at <= 0:
            return None, "invalid_time"
        now = self.clock()
        if not _finite_number(now) or received_at > now:
            return None, "future_time"
        if received_at <= self.started_at:
            return None, "startup_cache"
        if now - received_at >= self.timeout:
            return None, "stale_time"
        if not isinstance(manufacturer_data, Mapping):
            return None, "invalid_manufacturer_data"
        payload = manufacturer_data.get(APPLE_MANUFACTURER_ID)
        if not isinstance(payload, bytes) or len(payload) != 23 or payload[:2] != b"\x02\x15":
            return None, "not_ibeacon"
        key = self._payload_keys.get(payload[2:22])
        if key is None:
            return None, "wrong_identity"
        if received_at <= self._accept_epoch(source):
            return None, "source_reconfigured_cache"
        return key, None

    def inspect_raw(
        self, *, address: Any, source: Any, raw: Any, received_at: Any, rssi: Any,
    ) -> str | None:
        """Identify a fresh valid raw packet, even from an excluded scanner.

        This never changes counters, packet history, bootstrap or presence. It
        does not deduplicate diagnostic reads: the caller must use the original
        (source, beacon, packet time) to avoid logging the same cache twice.
        """
        manufacturers = parse_raw_advertisement(raw)
        if manufacturers is None:
            return None
        key, error = self._inspect_packet(
            address=address, source=source, manufacturer_data=manufacturers,
            received_at=received_at, rssi=rssi, packet_specific=True,
        )
        return key if error is None else None

    @property
    def bootstrap_needed(self) -> bool:
        """Whether an identity still lacks either real sighting or absence proof."""
        return any(self._last_seen[key] is None and self._absence_proofs[key] is None for key in self.identities)

    def bootstrap_tick(self, observations: Any) -> bool:
        """Initialize unknown identities only after 30 s of witnessed reception.

        The adapter supplies at most the newest real raw packet of any
        address per scanner, with its original monotonic timestamp. Repeated
        cache reads cannot advance a window. One individual scanner must show
        continuous reception; alternating scanners cannot join their windows.
        No invented beacon timestamp or beacon packet count is ever produced.
        """
        if not self.bootstrap_needed:
            return False
        now = self.clock()
        if not _finite_number(now):
            self._bootstrap_windows.clear()
            self._bootstrap_last_poll = None
            return False
        if self._bootstrap_last_poll is not None and (
            now < self._bootstrap_last_poll or now - self._bootstrap_last_poll > BOOTSTRAP_MAX_POLL_GAP
        ):
            self._bootstrap_windows.clear()
            self._bootstrap_poll_resets += 1
            self._bootstrap_epoch = now
            self._bootstrap_largest_poll_gap = 0.0
        elif self._bootstrap_last_poll is not None:
            self._bootstrap_largest_poll_gap = max(self._bootstrap_largest_poll_gap, now - self._bootstrap_last_poll)
        self._bootstrap_last_poll = now
        # A cache entry no longer being updated cannot keep radio health alive.
        for source in list(self._bootstrap_windows):
            if now - self._bootstrap_windows[source]["last_packet_at"] > BOOTSTRAP_MAX_PACKET_GAP:
                self._bootstrap_windows.pop(source)
        if not isinstance(observations, (list, tuple)):
            observations = ()
        for observation in observations[: self.max_sources]:
            if not isinstance(observation, Mapping):
                self._bootstrap_rejected["invalid_observation"] += 1
                continue
            source = observation.get("source")
            stamp = observation.get("received_at")
            rssi = observation.get("rssi")
            raw = observation.get("raw")
            if not isinstance(source, str) or not source or len(source) > 128:
                self._bootstrap_rejected["invalid_source"] += 1
                continue
            if source in self._excluded_sources:
                self._bootstrap_rejected["excluded_source"] += 1
                continue
            if not isinstance(rssi, int) or isinstance(rssi, bool) or not -126 <= rssi <= 20:
                self._bootstrap_rejected["invalid_rssi"] += 1
                continue
            if not _finite_number(stamp) or not self.started_at < stamp <= now or stamp < self._bootstrap_epoch:
                self._bootstrap_rejected["invalid_time"] += 1
                continue
            if stamp <= self._accept_epoch(source):
                self._bootstrap_rejected["source_reconfigured_cache"] += 1
                continue
            if now - stamp > BOOTSTRAP_MAX_PACKET_GAP:
                self._bootstrap_rejected["stale_time"] += 1
                continue
            if parse_raw_advertisement(raw) is None:
                self._bootstrap_rejected["invalid_raw"] += 1
                continue
            window = self._bootstrap_windows.get(source)
            if window is not None and stamp <= window["last_packet_at"]:
                self._bootstrap_rejected["duplicate_or_old"] += 1
                continue
            if window is None or stamp - window["last_packet_at"] > BOOTSTRAP_MAX_PACKET_GAP:
                if window is None and len(self._bootstrap_windows) >= self.max_sources:
                    oldest = min(self._bootstrap_windows, key=lambda key: self._bootstrap_windows[key]["last_packet_at"])
                    self._bootstrap_windows.pop(oldest)
                window = {"started_at": float(stamp), "last_packet_at": float(stamp)}
                self._bootstrap_windows[source] = window
            else:
                window["last_packet_at"] = float(stamp)
            if window["last_packet_at"] - window["started_at"] < BOOTSTRAP_DURATION:
                continue
            proof = {
                "source": source,
                "started_at": window["started_at"],
                "last_packet_at": window["last_packet_at"],
                "confirmed_at": now,
                "duration": window["last_packet_at"] - window["started_at"],
                "poll_gap_safe": True,
                "maximum_observed_poll_gap": self._bootstrap_largest_poll_gap,
            }
            changed = False
            for key in self.identities:
                if self._last_seen[key] is None and self._absence_proofs[key] is None:
                    self._absence_proofs[key] = dict(proof)
                    changed = True
            return changed
        return False

    def state(self, key: str, now: float | None = None) -> str:
        """An unseen identity stays unknown; a witnessed identity expires."""
        stamp = self._last_seen[key]
        if stamp is None:
            return "not_home" if self._absence_proofs[key] is not None else "unknown"
        if now is None:
            now = self.clock()
        return "home" if 0 <= now - stamp < self.timeout else "not_home"

    def snapshot(self, now: float | None = None) -> dict[str, Any]:
        """Return copies; calling diagnostics must never refresh presence."""
        if now is None:
            now = self.clock()
        return {
            "started_at": self.started_at,
            "now": now,
            "timeout": self.timeout,
            "accepted": self.accepted,
            "accepted_by_beacon": {key: self.accepted_by_beacon[key] for key in self.identities},
            "rejected": dict(self.rejected),
            "source_count": len(self._source_stamps),
            "bootstrap": {
                "needed": self.bootstrap_needed,
                "duration_required": BOOTSTRAP_DURATION,
                "maximum_packet_gap": BOOTSTRAP_MAX_PACKET_GAP,
                "maximum_poll_gap": BOOTSTRAP_MAX_POLL_GAP,
                "last_poll_at": self._bootstrap_last_poll,
                "epoch": self._bootstrap_epoch,
                "maximum_observed_poll_gap": self._bootstrap_largest_poll_gap,
                "poll_gap_resets": self._bootstrap_poll_resets,
                "rejected": dict(self._bootstrap_rejected),
                "windows": {source: dict(window) for source, window in self._bootstrap_windows.items()},
            },
            "beacons": {
                key: {
                    "state": self.state(key, now),
                    "last_seen": self._last_seen[key],
                    "age": None if self._last_seen[key] is None else max(0.0, now - self._last_seen[key]),
                    "initialized": self._last_seen[key] is not None or self._absence_proofs[key] is not None,
                    "ever_seen": self._last_seen[key] is not None,
                    "absence_proof": None if self._absence_proofs[key] is None else dict(self._absence_proofs[key]),
                    "sources": {
                        source: {"last_seen": stamp, "age": max(0.0, now - stamp), "rssi": rssi}
                        for source, (stamp, rssi) in self._observations[key].items()
                    },
                }
                for key in self.identities
            },
        }
