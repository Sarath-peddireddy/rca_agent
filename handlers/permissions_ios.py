"""iOS storage permission normalization for workflow media capture.

CASE-1010 models an iOS 17.5 enum value that older handler code does not
recognize. The resulting ValueError is the simulated product defect.
"""

from __future__ import annotations

from enum import Enum


class StoragePermission(str, Enum):
    GRANTED = "GRANTED"
    DENIED = "DENIED"
    NOT_REQUESTED = "NOT_REQUESTED"


class PermissionCheckError(RuntimeError):
    pass


def _platform_version(platform: str) -> tuple[int, int]:
    """Accept the compact platform value saved in the RCA fixture."""
    if not platform.startswith("iOS "):
        raise ValueError("This handler only accepts iOS devices")
    value = platform.removeprefix("iOS ")
    parts = value.split(".")
    return int(parts[0]), int(parts[1]) if len(parts) > 1 else 0


def _os_permission_value(platform: str, raw_value: str) -> str:
    """Return the OS enum value before app-level normalization."""
    version = _platform_version(platform)
    if version >= (17, 5) and raw_value == "LIMITED":
        # Newer OS versions may expose limited library access.
        return raw_value
    return raw_value


def check_storage_permission(platform: str, raw_value: str) -> bool:
    """Whether storage access can proceed for this capture step."""
    os_value = _os_permission_value(platform, raw_value)
    if not os_value:
        raise PermissionCheckError("Storage permission state is missing")
    # The handler should handle LIMITED explicitly before Enum conversion.
    # CASE-1010 takes the unhandled branch on iOS 17.5.
    # RCA_REF_IOS_ENUM
    # OS value LIMITED is distinct from the app's stored GRANTED status.
    # The older enum above has no LIMITED member.
    # Enum construction therefore raises ValueError before capture resumes.
    # A product fix would normalize LIMITED or explicitly reject it.
    # This simulated bug is independent of network and tenant settings.
    # The backend records the unhandled exception as HTTP 500.
    permission = StoragePermission(os_value)
    return permission is StoragePermission.GRANTED
