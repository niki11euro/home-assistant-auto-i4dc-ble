"""Validate private per-installation beacon parameters; no device defaults."""
from __future__ import annotations

import re
from uuid import UUID

from .policy import BeaconIdentity

FIELDS = ("address", "auto_uuid", "auto_major", "auto_minor", "kombi_uuid", "kombi_major", "kombi_minor")
MAC = re.compile(r"^(?:[0-9A-F]{2}:){5}[0-9A-F]{2}$")


def normalize_address(value):
    if not isinstance(value, str) or not MAC.fullmatch(value.upper()):
        raise ValueError("A Bluetooth address is required")
    return value.upper()


def read_settings(data):
    address = normalize_address(data.get("address"))
    identities = {}
    for key in ("auto", "kombi"):
        value = data.get(key + "_uuid")
        if not isinstance(value, str):
            raise ValueError("Both beacon identities are required")
        identifier = str(UUID(value))
        numbers = []
        for suffix in ("_major", "_minor"):
            number = data.get(key + suffix)
            if type(number) is not int or not 0 <= number <= 65535:
                raise ValueError("Beacon major/minor must be integers between 0 and 65535")
            numbers.append(number)
        identities[key] = BeaconIdentity(identifier, *numbers)
    if identities["auto"] == identities["kombi"]:
        raise ValueError("The two complete beacon identities must differ")
    return address, identities


MIGRATION_FIELDS = frozenset((*FIELDS, "absence_timeout"))


def validated_data(data):
    address, identities = read_settings(data)
    timeout = data.get("absence_timeout", 30)
    if type(timeout) is not int or not 10 <= timeout <= 30:
        raise ValueError("Invalid absence timeout")
    result = {"address": address, "absence_timeout": timeout}
    for key, identity in identities.items():
        result.update({key + "_uuid": identity.uuid, key + "_major": identity.major, key + "_minor": identity.minor})
    return result
