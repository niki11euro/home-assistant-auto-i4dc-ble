"""Bounded local debug files, written in batches outside HA's event loop."""

from __future__ import annotations

import asyncio
from collections import deque
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
from typing import Any

MAX_FILE_BYTES = 5 * 1024 * 1024
FILE_COUNT = 3
QUEUE_LIMIT = 2000
HISTORY_LIMIT = 1000
DEBUG_DIRECTORY = "auto_i4dc_ble_debug"


class DebugLogStorage:
    """Append only queues data; callers schedule async_flush about once a second.

    Files remain local when recording is disabled. Counters and the latest-event
    ring describe this process only; they are not reconstructed from old files.
    """

    def __init__(
        self,
        hass: Any,
        config_entry_id: str,
        *,
        max_file_bytes: int = MAX_FILE_BYTES,
        queue_limit: int = QUEUE_LIMIT,
        history_limit: int = HISTORY_LIMIT,
    ) -> None:
        for value in (max_file_bytes, queue_limit, history_limit):
            if type(value) is not int or value < 1:
                raise ValueError("Debug log limits must be positive integers")
        self.hass = hass
        self.enabled = False
        self._closed = False
        self._max_file_bytes = max_file_bytes
        self._queue_limit = queue_limit
        self._history_limit = history_limit
        # Never turn an entry ID, device name or other private identifier into a
        # path. Each installation gets a stable, traversal-safe opaque filename.
        digest = sha256(config_entry_id.encode("utf-8")).hexdigest()[:16]
        self._directory = Path(hass.config.path(DEBUG_DIRECTORY))
        self._path = self._directory / f"receiver_{digest}.jsonl"
        self._queue: deque[dict[str, Any]] = deque()
        self._history: deque[dict[str, Any]] = deque(maxlen=history_limit)
        self._flush_lock = asyncio.Lock()
        self._received = 0
        self._written = 0
        self._dropped = 0
        self._write_errors = 0
        self._last_error: str | None = None

    @property
    def has_pending(self) -> bool:
        return bool(self._queue)

    def set_enabled(self, enabled: bool) -> bool:
        """Toggle new recording without file access or deleting retained data."""
        enabled = enabled is True and not self._closed
        changed = enabled != self.enabled
        self.enabled = enabled
        return changed

    def append(self, record: dict[str, Any]) -> bool:
        """Queue one event without blocking I/O; report drops transparently."""
        if not self.enabled or self._closed:
            return False
        self._received += 1
        event = deepcopy(record)
        event["log_sequence"] = self._received
        self._history.append(event)
        if len(self._queue) >= self._queue_limit:
            self._dropped += 1
            return False
        self._queue.append(event)
        return True

    async def async_flush(self) -> None:
        """Write a snapshot of pending events in the executor, never in callbacks."""
        async with self._flush_lock:
            if not self._queue:
                return
            batch = list(self._queue)
            self._queue.clear()
            try:
                written, dropped, error = await self.hass.async_add_executor_job(self._write_batch, batch)
            except Exception as exc:  # Executor failure must not stop BLE reception.
                written, dropped, error = 0, len(batch), type(exc).__name__
            self._written += written
            self._dropped += dropped
            if error is not None:
                self._write_errors += 1
                # Exception messages can contain private paths or event data.
                self._last_error = error

    async def async_close(self) -> None:
        """Stop new events, then finish a pending or already running batch."""
        self.enabled = False
        self._closed = True
        await self.async_flush()

    def snapshot(self, limit: int = HISTORY_LIMIT) -> dict[str, Any]:
        """Return bounded in-memory data without reading or creating any files."""
        limit = max(0, min(limit, self._history_limit)) if type(limit) is int else 0
        events = list(self._history)[-limit:] if limit else []
        return {
            "enabled": self.enabled,
            "directory": DEBUG_DIRECTORY,
            "files": [self._path.name, self._archive(1).name, self._archive(2).name],
            "file_count_limit": FILE_COUNT,
            "file_size_limit": self._max_file_bytes,
            "maximum_disk_bytes": FILE_COUNT * self._max_file_bytes,
            "queue_limit": self._queue_limit,
            "pending_events": len(self._queue),
            "history_limit": self._history_limit,
            "received_events": self._received,
            "written_events": self._written,
            "dropped_events": self._dropped,
            "write_errors": self._write_errors,
            "last_error": self._last_error,
            "retention": "rotating_local_files_until_explicitly_removed",
            "events": deepcopy(events),
        }

    def _archive(self, number: int) -> Path:
        return self._path.with_suffix(f".{number}.jsonl")

    @staticmethod
    def _regular_size(path: Path) -> int:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return 0
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Debug log target must be a regular file")
        return info.st_size

    def _rotate(self) -> None:
        oldest = self._archive(2)
        if oldest.exists() or oldest.is_symlink():
            oldest.unlink()
        previous = self._archive(1)
        if previous.exists() or previous.is_symlink():
            os.replace(previous, oldest)
        if self._path.exists():
            os.replace(self._path, previous)

    def _write_batch(self, batch: list[dict[str, Any]]) -> tuple[int, int, str | None]:
        """Executor-only file handling; preserve each valid event as one JSON line."""
        written = dropped = 0
        handle = None
        try:
            self._directory.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(self._directory.lstat().st_mode):
                raise ValueError("Debug log directory must not be a symlink")
            self._directory.chmod(0o700)
            size = self._regular_size(self._path)
            for event in batch:
                try:
                    line = (json.dumps(event, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode("utf-8")
                except (TypeError, ValueError):
                    dropped += 1
                    continue
                if len(line) > self._max_file_bytes:
                    dropped += 1
                    continue
                if size + len(line) > self._max_file_bytes:
                    if handle is not None:
                        handle.close()
                        handle = None
                    self._rotate()
                    size = 0
                if handle is None:
                    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
                    fd = os.open(self._path, flags, 0o600)
                    os.fchmod(fd, 0o600)
                    handle = os.fdopen(fd, "ab", buffering=0)
                # FileIO is unbuffered: one write can make only partial
                # progress. Count a record only after the complete JSON line.
                remaining = memoryview(line)
                try:
                    while remaining:
                        count = handle.write(remaining)
                        if count is None or count <= 0:
                            raise OSError("Debug log write made no progress")
                        remaining = remaining[count:]
                except OSError:
                    # Preserve valid JSONL if the current record failed after
                    # a partial write; earlier complete lines remain intact.
                    handle.truncate(size)
                    raise
                size += len(line)
                written += 1
        except (OSError, ValueError) as exc:
            return written, len(batch) - written, type(exc).__name__
        finally:
            if handle is not None:
                handle.close()
        return written, dropped, None
