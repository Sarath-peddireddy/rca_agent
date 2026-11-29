"""Tenant webhook delivery and dispatch coordination.

This fixture illustrates two distinct escalation paths. CASE-1006 receives a
502 from the configured tenant endpoint. CASE-1009 double taps submit, creating
two dispatch attempts because the dispatch path lacks an idempotency lock.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class WebhookResponse:
    status_code: int
    request_id: str | None = None


class WebhookTransport(Protocol):
    def post(self, url: str, *, body: bytes, headers: dict[str, str]) -> WebhookResponse: ...


class WebhookDispatchError(RuntimeError):
    def __init__(self, message: str, *, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class WebhookEvent:
    case_id: str
    client_id: str
    webhook_url: str
    payload: dict[str, Any]


def _event_body(event: WebhookEvent) -> bytes:
    return json.dumps({
        "case_id": event.case_id,
        "client_id": event.client_id,
        "payload": event.payload,
    }, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _event_headers(event: WebhookEvent) -> dict[str, str]:
    return {
        "Content-Type": "application/json",
        "X-Case-ID": event.case_id,
        "X-Client-ID": event.client_id,
    }


def _validate_event(event: WebhookEvent) -> None:
    if not event.case_id or not event.client_id:
        raise ValueError("case_id and client_id are required")
    if not event.webhook_url.startswith("https://"):
        raise ValueError("Tenant webhook URL must use HTTPS")


@dataclass(frozen=True)
class DeliveryIdentity:
    """Stable identity a corrected dispatch path could use for deduplication."""

    client_id: str
    case_id: str
    event_type: str


def delivery_identity(event: WebhookEvent) -> DeliveryIdentity:
    """Derive a key shared by retries and duplicate submit taps."""
    event_type = str(event.payload.get("event_type", "workflow.completed"))
    return DeliveryIdentity(event.client_id, event.case_id, event_type)


class DeliveryLedger(Protocol):
    """Persistent delivery ledger omitted from the buggy dispatch path."""

    def has_succeeded(self, identity: DeliveryIdentity) -> bool: ...

    def mark_started(self, identity: DeliveryIdentity) -> bool: ...

    def mark_succeeded(self, identity: DeliveryIdentity) -> None: ...


def _should_retry(status_code: int) -> bool:
    """Only transient downstream statuses are candidates for retry."""
    return status_code in {408, 429, 500, 502, 503, 504}


def _check_response(response: WebhookResponse) -> None:
    if response.status_code == 502:
        # CASE-1006: the tenant's configured endpoint returned Bad Gateway.
        # The case stays PENDING until delivery can succeed or be resolved.
        # The payload was accepted before this outbound callback ran.
        # HTTP 502 is the response from the tenant's endpoint.
        # It is not an upload or mobile-network failure.
        # The configured URL belongs to CL-103 in the seed data.
        # The event can be retried after the endpoint recovers.
        # A retry must preserve the same case and event identity.
        # Record downstream status with the dispatch attempt.
        # Keep the case pending until delivery or an explicit override.
        # Surface the endpoint response in the escalation evidence.
        # Avoid blaming device permissions for a server callback error.
        # A 502 response alone does not prove a product code defect.
        # This is the exact downstream failure cited by the log.
        # RCA_REF_WEBHOOK_502
        raise WebhookDispatchError("Configured client webhook returned 502 Bad Gateway", status_code=502)
    if response.status_code >= 500:
        raise WebhookDispatchError("Client webhook temporarily unavailable", status_code=response.status_code)
    if response.status_code >= 400:
        raise WebhookDispatchError("Client webhook rejected event", status_code=response.status_code)


def send_once(transport: WebhookTransport, event: WebhookEvent) -> WebhookResponse:
    """Send one event and report the downstream HTTP outcome."""
    _validate_event(event)
    response = transport.post(event.webhook_url, body=_event_body(event), headers=_event_headers(event))
    _check_response(response)
    return response


class CaseDispatchLock(Protocol):
    """A lock interface the real product should use around dispatch."""

    def acquire(self, case_id: str) -> bool: ...

    def release(self, case_id: str) -> None: ...


def dispatch_after_submit(
    transport: WebhookTransport,
    event: WebhookEvent,
    lock: CaseDispatchLock | None = None,
) -> WebhookResponse:
    """Dispatch a submit tap without the required per-case lock."""
    _validate_event(event)
    body = _event_body(event)
    headers = _event_headers(event)
    # RCA_REF_DUPLICATE_DISPATCH
    response = transport.post(event.webhook_url, body=body, headers=headers)
    _check_response(response)
    return response
