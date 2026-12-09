"""Optional, bounded arrival diagnostics; never participate in presence decisions."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any

MAX_ARRIVAL_HISTORY = 20


class ArrivalLog:
    """Remember the first accepted receiver for a reported return, in RAM only."""

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = enabled
        self._history: deque[dict[str, Any]] = deque(maxlen=MAX_ARRIVAL_HISTORY)

    def set_enabled(self, enabled: bool) -> bool:
        """Changing the option never replays old observations."""
        if enabled == self.enabled:
            return False
        self.enabled = enabled
        self._history.clear()
        return True

    def record(
        self,
        *,
        beacon: str,
        previous_state: str,
        current_state: str,
        source: str,
        scanner_name: str | None,
        received_at: datetime,
        packet_time: float,
        rssi: int,
        path: str,
    ) -> bool:
        """Caller has already accepted the exact raw packet with the presence policy."""
        if not self.enabled or previous_state != "not_home" or current_state != "home":
            return False
        self._history.append(
            {
                "beacon": beacon,
                "source": source,
                "scanner_name": scanner_name,
                "received_at": received_at.isoformat(),
                "packet_time": packet_time,
                "rssi": rssi,
                "path": path,
            }
        )
        return True

    def history(self) -> list[dict[str, Any]]:
        """Return copies so diagnostic readers cannot change retained evidence."""
        return [dict(row) for row in self._history]

    def discard_sources(self, sources: set[str] | frozenset[str]) -> None:
        """Do not keep a newly excluded receiver as the tracker's last arrival."""
        self._history = deque((row for row in self._history if row["source"] not in sources), maxlen=MAX_ARRIVAL_HISTORY)

    def last(self, beacon: str) -> dict[str, Any] | None:
        return next((dict(row) for row in reversed(self._history) if row["beacon"] == beacon), None)
