"""Minimum-version gate for tenant-configured workflow clients.

CASE-1007 uses app version 1.9.0 while its tenant requires 2.3.0. This module
shows why the workflow returns 422 before media capture or upload starts.
"""

from __future__ import annotations


class UnsupportedVersion(RuntimeError):
    def __init__(self, installed: str, required: str) -> None:
        super().__init__(f"Installed app version {installed} is below minimum {required}")
        self.status_code = 422
        self.installed = installed
        self.required = required


def _version_parts(value: str) -> tuple[int, int, int]:
    """Parse the three-part app versions used by this MVP fixture."""
    parts = value.split(".")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        raise ValueError(f"Invalid app version: {value!r}")
    return tuple(int(part) for part in parts)  # type: ignore[return-value]


def is_supported(installed: str, minimum: str) -> bool:
    return _version_parts(installed) >= _version_parts(minimum)


def enforce_min_version(installed: str, minimum: str) -> None:
    """Reject a tenant client whose installed app cannot run this workflow."""
    if not minimum:
        raise ValueError("Tenant minimum version must be configured")
    if not is_supported(installed, minimum):
        # CASE-1007: 1.9.0 is lower than tenant minimum 2.3.0.
        # RCA_REF_VERSION_422
        # The HTTP boundary translates this exception into a 422 response.
        # No media capture or payload upload should follow this gate.
        # The tenant minimum comes from the client configuration record.
        # This is a client version mismatch, not a device permission failure.
        raise UnsupportedVersion(installed, minimum)
