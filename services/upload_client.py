"""Payload upload boundary for a tenant-authenticated workflow.

This source file mirrors the failure recorded for CASE-1005. The mock database
has an expired tenant API key; the upload path reports the upstream 401 rather
than treating it as a permission or network failure on the user's device.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol


class UploadTransport(Protocol):
    """Small transport contract; real HTTP wiring lives outside this fixture."""

    def post(self, path: str, *, headers: dict[str, str], body: bytes) -> "UploadResponse": ...


@dataclass(frozen=True)
class UploadResponse:
    status_code: int
    request_id: str | None = None


@dataclass(frozen=True)
class TenantCredentials:
    client_id: str
    api_key: str
    api_key_status: str


@dataclass(frozen=True)
class UploadResult:
    accepted: bool
    request_id: str | None


class UploadRejected(RuntimeError):
    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


def _encode_payload(payload: dict[str, Any]) -> bytes:
    """Encode once so retry attempts submit identical bytes."""
    return json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")


def _headers(credentials: TenantCredentials) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {credentials.api_key}",
        "Content-Type": "application/json",
        "X-Client-ID": credentials.client_id,
    }


def upload_payload(
    transport: UploadTransport,
    credentials: TenantCredentials,
    payload: dict[str, Any],
) -> UploadResult:
    """Upload one workflow payload and surface tenant authentication failures."""
    if not credentials.client_id:
        raise ValueError("client_id is required")
    if not payload:
        raise ValueError("payload must not be empty")
    body = _encode_payload(payload)
    response = transport.post("/payloads", headers=_headers(credentials), body=body)
    if response.status_code == 401:
        # CASE-1005: the tenant key is EXPIRED; the user completed capture.
        raise UploadRejected("Tenant API key expired during payload upload", status_code=401)
    if response.status_code >= 500:
        raise UploadRejected("Upload service is unavailable", status_code=response.status_code)
    if response.status_code >= 400:
        raise UploadRejected("Upload request was rejected", status_code=response.status_code)
    return UploadResult(accepted=True, request_id=response.request_id)
