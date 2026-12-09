"""Synthetic local debug-file tests; no HA instance or hardware is contacted."""

import asyncio
import importlib
import json
from pathlib import Path
import stat
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1] / "custom_components" / "auto_i4dc_ble"
PACKAGE = "synthetic_auto_i4dc_debug_storage"
package = types.ModuleType(PACKAGE)
package.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = package
storage_module = importlib.import_module(PACKAGE + ".debug_storage")


class DebugStorageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.executor_calls = 0

        async def executor(function, *args):
            self.executor_calls += 1
            return await asyncio.to_thread(function, *args)

        self.hass = types.SimpleNamespace(
            config=types.SimpleNamespace(path=lambda *args: str(self.root.joinpath(*args))),
            async_add_executor_job=executor,
        )

    def storage(self, **kwargs):
        return storage_module.DebugLogStorage(self.hass, "../../synthetic-entry-0001", **kwargs)

    async def test_default_off_and_append_never_performs_file_io(self):
        log = self.storage()
        self.assertFalse(log.append({"event": "packet"}))
        self.assertFalse((self.root / storage_module.DEBUG_DIRECTORY).exists())
        log.set_enabled(True)
        event = {"event": "packet", "source": "synthetic-proxy", "extra": {"state": "home"}}
        self.assertTrue(log.append(event))
        event["extra"]["state"] = "changed by caller"
        self.assertEqual(self.executor_calls, 0)
        self.assertFalse((self.root / storage_module.DEBUG_DIRECTORY).exists())
        self.assertEqual(log.snapshot()["events"][0]["extra"]["state"], "home")
        await log.async_flush()
        self.assertEqual(self.executor_calls, 1)
        status = log.snapshot(limit=0)
        self.assertEqual(status["events"], [])
        self.assertEqual(status["written_events"], 1)
        directory = self.root / storage_module.DEBUG_DIRECTORY
        files = list(directory.iterdir())
        self.assertEqual(len(files), 1)
        self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(files[0].stat().st_mode), 0o600)
        self.assertNotIn("synthetic-entry", files[0].name)
        self.assertEqual(json.loads(files[0].read_text())["event"], "packet")

    async def test_rotates_to_three_bounded_files_and_keeps_complete_json_lines(self):
        log = self.storage(max_file_bytes=180)
        log.set_enabled(True)
        for number in range(20):
            log.append({"event": "packet", "number": number, "source": "synthetic-proxy"})
        await log.async_flush()
        files = list((self.root / storage_module.DEBUG_DIRECTORY).iterdir())
        self.assertEqual(len(files), 3)
        self.assertTrue(all(path.stat().st_size <= 180 for path in files))
        rows = [json.loads(line) for path in files for line in path.read_text().splitlines()]
        self.assertTrue(rows)
        self.assertIn(19, [row["number"] for row in rows])
        status = log.snapshot()
        self.assertEqual(status["written_events"], 20)
        self.assertEqual(status["dropped_events"], 0)
        self.assertEqual(status["maximum_disk_bytes"], 540)

    async def test_queue_and_ram_ring_are_bounded_and_drops_are_visible(self):
        log = self.storage(queue_limit=2, history_limit=3)
        log.set_enabled(True)
        for number in range(5):
            log.append({"number": number})
        status = log.snapshot()
        self.assertEqual(status["pending_events"], 2)
        self.assertEqual(status["dropped_events"], 3)
        self.assertEqual([row["number"] for row in status["events"]], [2, 3, 4])
        status["events"][0]["number"] = 999
        self.assertEqual(log.snapshot()["events"][0]["number"], 2)
        await log.async_flush()
        self.assertEqual(log.snapshot()["written_events"], 2)

    async def test_disabling_preserves_pending_and_existing_files(self):
        log = self.storage()
        log.set_enabled(True)
        log.append({"event": "before_disable"})
        log.set_enabled(False)
        self.assertFalse(log.append({"event": "after_disable"}))
        await log.async_flush()
        self.assertEqual(log.snapshot()["written_events"], 1)
        self.assertEqual(log.snapshot()["received_events"], 1)
        self.assertEqual(len(list((self.root / storage_module.DEBUG_DIRECTORY).iterdir())), 1)
        await log.async_close()
        self.assertFalse(log.set_enabled(True))
        self.assertFalse(log.append({"event": "after_close"}))

    async def test_oversized_and_invalid_json_events_are_dropped(self):
        log = self.storage(max_file_bytes=100)
        log.set_enabled(True)
        log.append({"value": "synthetic" * 100})
        log.append({"value": float("nan")})
        log.append({"value": "valid"})
        await log.async_flush()
        status = log.snapshot()
        self.assertEqual(status["written_events"], 1)
        self.assertEqual(status["dropped_events"], 2)

    async def test_write_failures_do_not_expose_paths_or_raise_into_ble_callbacks(self):
        log = self.storage()
        log.set_enabled(True)
        log.append({"event": "packet"})
        (self.root / storage_module.DEBUG_DIRECTORY).write_text("synthetic obstacle")
        await log.async_flush()
        status = log.snapshot()
        self.assertEqual(status["write_errors"], 1)
        self.assertEqual(status["dropped_events"], 1)
        self.assertEqual(status["last_error"], "FileExistsError")
        self.assertNotIn(str(self.root), json.dumps(status))

    async def test_symlink_directory_is_rejected_without_writing_target(self):
        target = self.root / "synthetic-target"
        target.mkdir()
        (self.root / storage_module.DEBUG_DIRECTORY).symlink_to(target, target_is_directory=True)
        log = self.storage()
        log.set_enabled(True)
        log.append({"event": "packet"})
        await log.async_flush()
        self.assertEqual(log.snapshot()["write_errors"], 1)
        self.assertEqual(list(target.iterdir()), [])

    async def test_parallel_flushes_do_not_duplicate_events(self):
        log = self.storage()
        log.set_enabled(True)
        for number in range(10):
            log.append({"number": number})
        await asyncio.gather(log.async_flush(), log.async_flush())
        self.assertEqual(log.snapshot()["written_events"], 10)
        rows = [json.loads(line) for path in (self.root / storage_module.DEBUG_DIRECTORY).iterdir()
                for line in path.read_text().splitlines()]
        self.assertEqual([row["number"] for row in rows], list(range(10)))

    async def test_partial_writes_complete_each_json_line_before_counting_it(self):
        original_fdopen = storage_module.os.fdopen

        class PartialWriter:
            def __init__(self, handle):
                self.handle = handle

            def write(self, data):
                return self.handle.write(data[:5])

            def close(self):
                self.handle.close()

            def truncate(self, size):
                self.handle.truncate(size)

        log = self.storage()
        log.set_enabled(True)
        log.append({"event": "complete despite partial writes"})
        with patch.object(storage_module.os, "fdopen", side_effect=lambda *args, **kwargs: PartialWriter(original_fdopen(*args, **kwargs))):
            await log.async_flush()
        self.assertEqual(log.snapshot()["written_events"], 1)
        rows = [json.loads(line) for path in (self.root / storage_module.DEBUG_DIRECTORY).iterdir()
                for line in path.read_text().splitlines()]
        self.assertEqual(rows[0]["event"], "complete despite partial writes")

    async def test_zero_progress_after_partial_write_rolls_back_incomplete_json_line(self):
        original_fdopen = storage_module.os.fdopen

        class StalledWriter:
            def __init__(self, handle):
                self.handle = handle
                self.calls = 0

            def write(self, data):
                self.calls += 1
                return self.handle.write(data[:5]) if self.calls == 1 else 0

            def close(self):
                self.handle.close()

            def truncate(self, size):
                self.handle.truncate(size)

        log = self.storage()
        log.set_enabled(True)
        log.append({"event": "must not leave an incomplete line"})
        with patch.object(storage_module.os, "fdopen", side_effect=lambda *args, **kwargs: StalledWriter(original_fdopen(*args, **kwargs))):
            await log.async_flush()
        status = log.snapshot()
        self.assertEqual(status["written_events"], 0)
        self.assertEqual(status["dropped_events"], 1)
        self.assertEqual(status["last_error"], "OSError")
        self.assertTrue(all(path.read_bytes() == b"" for path in (self.root / storage_module.DEBUG_DIRECTORY).iterdir()))


if __name__ == "__main__":
    unittest.main()
