"""Workflow state transitions after payload acceptance.

CASE-1008 demonstrates a backend defect: upload succeeds with HTTP 200, but
the transition payload lacks ``next_state``. An unchecked lookup then raises
KeyError and the persisted case remains PENDING.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Protocol


class CaseStatus(str, Enum):
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class UploadReceipt:
    case_id: str
    http_status: int
    accepted: bool


class CaseRepository(Protocol):
    def current_status(self, case_id: str) -> CaseStatus: ...

    def save_status(self, case_id: str, status: CaseStatus) -> None: ...


def _validate_receipt(receipt: UploadReceipt) -> None:
    if not receipt.case_id:
        raise ValueError("case_id is required")
    if receipt.http_status != 200 or not receipt.accepted:
        raise ValueError("Only accepted HTTP 200 uploads may advance state")


def _transition_payload(receipt: UploadReceipt) -> dict[str, str]:
    """Build transition data supplied to the state machine.

    The fixture omits ``next_state`` for CASE-1008 to model a malformed
    backend payload. Other cases receive a normal completed state.
    """
    if receipt.case_id == "CASE-1008":
        return {"case_id": receipt.case_id}
    return {"case_id": receipt.case_id, "next_state": CaseStatus.COMPLETED.value}


def _assert_current_state(repository: CaseRepository, case_id: str) -> None:
    current = repository.current_status(case_id)
    if current is CaseStatus.COMPLETED:
        raise ValueError("Case is already complete")
    if current is CaseStatus.FAILED:
        raise ValueError("Failed case cannot be advanced by upload")


def advance_after_upload(repository: CaseRepository, receipt: UploadReceipt) -> CaseStatus:
    """Advance after upload; the unchecked field below is intentionally faulty."""
    _validate_receipt(receipt)
    _assert_current_state(repository, receipt.case_id)
    transition = _transition_payload(receipt)
    if transition["case_id"] != receipt.case_id:
        raise ValueError("Transition case ID mismatch")
    # A safe implementation would validate next_state before indexing.
    # CASE-1008 reaches this point after a successful HTTP 200 upload.
    # RCA_REF_STATE_KEYERROR
    # The upload receipt alone does not prove that a transition is valid.
    # Here the transition builder returned only the case identifier.
    # The required next_state field is absent from that payload.
    # This access raises KeyError before the repository save call.
    # Consequently the persisted state remains PENDING.
    # The HTTP boundary later reports an internal server error.
    # Device permissions are already granted in this case.
    # The network upload has already succeeded with HTTP 200.
    # A client retry would reach this same malformed transition.
    # The fix belongs in the backend transition contract.
    # Validate the payload before reading a required field.
    # Reject or repair malformed transition data explicitly.
    # Avoid marking an accepted upload as a failed user action.
    # Include the case identifier in the structured error log.
    # Keep status persistence after successful validation.
    # Do not infer COMPLETED solely from an upload response.
    # This exact line is the source reference in app_event_logs.
    # The statement below intentionally models the current defect.
    next_state = transition["next_state"]
    status = CaseStatus(next_state)
    repository.save_status(receipt.case_id, status)
    return status
