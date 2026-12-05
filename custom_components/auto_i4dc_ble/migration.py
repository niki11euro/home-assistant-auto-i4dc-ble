"""One-time native config migration, never a project update service.

A local administrator may prepare one private handoff immediately before
upgrading the former hardcoded installation. The handoff is never published
or automatically removed: the administrator removes it only after verifying
that Home Assistant persisted and loaded the migrated entry.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat

MAX_HANDOFF = 4096


def read_handoff(path, *, domain, entry_id, fields):
    path = Path(path)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("Invalid private migration handoff")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, "rb") as handle:
        meta = os.fstat(handle.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_size > MAX_HANDOFF or meta.st_mode & 0o077:
            raise ValueError("Invalid private migration handoff")
        raw = handle.read(MAX_HANDOFF + 1)
    if len(raw) > MAX_HANDOFF:
        raise ValueError("Invalid private migration handoff")
    payload = json.loads(raw)
    if (not isinstance(payload, dict) or set(payload) != {"domain", "entry_id", "settings"}
            or payload["domain"] != domain or payload["entry_id"] != entry_id
            or not isinstance(payload["settings"], dict)
            or not set(payload["settings"]).issubset(fields)):
        raise ValueError("Invalid private migration handoff")
    return payload["settings"]


async def migrate_entry(hass, entry, *, domain, fields, validator, error_factory):
    if entry.version == 2:
        return True
    if entry.version != 1:
        raise error_factory("Unsupported configuration version")
    data = {**entry.data, **entry.options}
    try:
        normalized = validator(data)
    except (ValueError, TypeError, KeyError):
        path = Path(hass.config.path(".own_integration_migration", domain + ".json"))
        try:
            def read():
                return read_handoff(path, domain=domain, entry_id=entry.entry_id, fields=fields)
            settings = await hass.async_add_executor_job(read)
            normalized = validator({**data, **settings})
        except (OSError, ValueError, TypeError, KeyError):
            raise error_factory("Private device parameters must be prepared before this one-time upgrade; no device operation was started") from None
    address = normalized["address"]
    if not isinstance(entry.unique_id, str) or address.casefold() != entry.unique_id.casefold():
        raise error_factory("Private migration identity does not match the existing entry")
    # Native API only. Do not edit .storage, registry IDs, title or unique_id.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, **normalized},
        options={key: value for key, value in entry.options.items() if key not in fields},
        version=2, minor_version=1,
    )
    # async_update_entry schedules a delayed durable save. Deliberately retain
    # a used handoff until the administrator verifies persistence and removes it.
    return True
