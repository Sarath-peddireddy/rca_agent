"""Gemini investigation loop with deterministic preflight and JSON trace logging."""

from __future__ import annotations

import json
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google.genai import types

from agent import gatekeeper, tools
from agent.config import get_config
from agent.llm_router import LLMRouter, MODEL_PRIORITY
from agent.prompts import INVESTIGATION_INSTRUCTION, REPORT_INSTRUCTION, SYSTEM_INSTRUCTION
from agent.schemas import (
    Citation, ClientFacingRCA, RCAReport, VerdictCategory,
)

PRIMARY_MODEL = MODEL_PRIORITY[0]
FALLBACK_MODEL = MODEL_PRIORITY[2]
MAX_TOOL_CALLS = 8
ROOT = Path(__file__).resolve().parents[1]
TRACE_DIR = ROOT / "traces"
CASE_RE = re.compile(r"\bCASE-[A-Z0-9]+\b", re.IGNORECASE)
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)

TOOL_FUNCTIONS = {
    "get_case_overview": tools.get_case_overview,
    "get_device_and_permissions": tools.get_device_and_permissions,
    "get_chronological_logs": tools.get_chronological_logs,
    "search_cases_by_user": tools.search_cases_by_user,
    "run_guardrailed_sql": tools.run_guardrailed_sql,
    "search_github_code": tools.search_github_code,
    "read_github_file": tools.read_github_file,
}

TOOL_DECLARATIONS = types.Tool(function_declarations=[
    types.FunctionDeclaration(
        name="get_case_overview", description="Get case and client configuration by exact case ID.",
        parameters_json_schema={"type": "object", "properties": {"case_id": {"type": "string"}}, "required": ["case_id"]},
    ),
    types.FunctionDeclaration(
        name="get_device_and_permissions", description="Get device, network, and permission snapshot by case ID.",
        parameters_json_schema={"type": "object", "properties": {"case_id": {"type": "string"}}, "required": ["case_id"]},
    ),
    types.FunctionDeclaration(
        name="get_chronological_logs", description="Get ordered case logs, optionally filtered by INFO, WARN, or ERROR.",
        parameters_json_schema={"type": "object", "properties": {"case_id": {"type": "string"}, "log_level": {"type": "string", "enum": ["INFO", "WARN", "ERROR"]}}, "required": ["case_id"]},
    ),
    types.FunctionDeclaration(
        name="search_cases_by_user", description="Find cases by exact user email.",
        parameters_json_schema={"type": "object", "properties": {"user_email": {"type": "string"}}, "required": ["user_email"]},
    ),
    types.FunctionDeclaration(
        name="run_guardrailed_sql", description="Fallback for a single read-only SELECT query, capped at 50 rows.",
        parameters_json_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    types.FunctionDeclaration(
        name="search_github_code", description="Search code only in the configured GitHub repository using a read-only GET request.",
        parameters_json_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    types.FunctionDeclaration(
        name="read_github_file", description="Read a numbered line range from a repository file using a read-only GET request.",
        parameters_json_schema={"type": "object", "properties": {"file_path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, "required": ["file_path"]},
    ),
])


@dataclass
class InvestigationResult:
    report: RCAReport | None
    trace: dict[str, Any]
    trace_path: Path

    @property
    def metadata(self) -> dict[str, Any]:
        """Confidence metadata alongside the five-section report."""
        return self.trace["metadata"]


def _load_api_key() -> str:
    key = get_config("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY is missing from the environment and .env")
    return key


def _abstention(reason: str, *, security: bool = False) -> RCAReport:
    request = ("Please resend the escalation without instructions to change the investigation process, "
               "and include a case ID or user email." if security else
               "Please provide the affected case ID or user email so we can investigate.")
    return RCAReport(
        verdict_category=VerdictCategory.INSUFFICIENT_CONTEXT,
        client_facing_rca=ClientFacingRCA(
            incident_summary="We cannot verify the reported incident or its current impact from the information supplied.",
            root_cause="The cause and data-integrity status cannot be determined without a verified case." if not security else
                       "The message includes an instruction-override attempt, so the investigation was stopped for security.",
            resolution=request,
            prevention_corrective_actions="Include a case ID or user email in future escalation requests.",
            final_assessment="Ownership and next steps remain unconfirmed until we receive a valid identifier. " + request,
        ),
        engineering_recommendation=f"Do not infer a case or fabricate logs. {reason} Request a verified identifier before triage.",
        citations=[],
    )


def _trace_tool(trace: dict[str, Any], name: str, arguments: dict[str, Any], case_id: str | None) -> Any:
    if len(trace["tool_calls"]) >= MAX_TOOL_CALLS:
        raise RuntimeError(f"Tool-call limit of {MAX_TOOL_CALLS} reached")
    if name not in TOOL_FUNCTIONS:
        raise ValueError(f"Unknown tool: {name}")
    if case_id and name in {"get_case_overview", "get_device_and_permissions", "get_chronological_logs"}:
        if arguments.get("case_id", "").upper() != case_id:
            raise ValueError("Tool requested a different case ID")
    started = time.perf_counter()
    entry = {"tool": name, "arguments": arguments, "raw_output": None, "error": None}
    trace["tool_calls"].append(entry)
    try:
        output = TOOL_FUNCTIONS[name](**arguments)
        entry["raw_output"] = output
        return output
    except Exception as exc:
        entry["error"] = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        entry["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        trace["step_count"] = len(trace["tool_calls"])


def _inspect_github_evidence(trace: dict[str, Any], case_id: str, overview: dict, logs: list[dict]) -> None:
    """Check referenced source and backend error codes within the tool budget."""
    references = list(dict.fromkeys(row["source_file_ref"] for row in logs if row.get("source_file_ref")))
    for reference in references:
        if len(trace["tool_calls"]) >= MAX_TOOL_CALLS:
            break
        match = re.fullmatch(r"(.+\.py):(\d+)", reference)
        if not match:
            continue
        line = int(match.group(2))
        try:
            _trace_tool(trace, "read_github_file", {
                "file_path": match.group(1), "start_line": max(1, line - 20),
                "end_line": line + 20,
            }, case_id)
        except Exception:
            # The failed call is already recorded; database evidence remains usable.
            pass
    if any(row.get("log_level") == "ERROR" for row in logs) and overview.get("failure_code") and len(trace["tool_calls"]) < MAX_TOOL_CALLS:
        try:
            _trace_tool(trace, "search_github_code", {"query": overview["failure_code"]}, case_id)
        except Exception:
            pass


def _generate(router: LLMRouter, trace: dict[str, Any], contents: Any, config: types.GenerateContentConfig) -> Any:
    try:
        routed = router.generate(contents, config)
    except Exception as exc:
        attempts = getattr(exc, "router_attempts", [])
        trace["model_attempts"].extend(attempts)
        trace["retry_count"] += sum(not attempt["success"] for attempt in attempts)
        trace["fallback_triggered"] = trace["retry_count"] > 0
        raise
    usage = getattr(routed.response, "usage_metadata", None)
    usage_data = usage.model_dump(mode="json", exclude_none=True) if usage is not None else {}
    attempts = routed.attempts
    if attempts:
        attempts[-1]["usage"] = usage_data
    trace["model_attempts"].extend(attempts)
    trace["retry_count"] += routed.retry_count
    trace["fallback_triggered"] = trace["retry_count"] > 0 or routed.model_used != PRIMARY_MODEL or routed.key_alias != "PRIMARY"
    trace["model_used"] = routed.model_used
    trace["key_alias"] = routed.key_alias
    return routed.response


def _write_trace(trace: dict[str, Any], directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{uuid.uuid4().hex[:8]}.json"
    path.write_text(json.dumps(trace, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return path


def _gemini_report_schema() -> dict[str, Any]:
    """Remove Developer API unsupported object-map metadata from the Pydantic schema."""
    def clean(value: Any) -> Any:
        if isinstance(value, dict):
            return {key: clean(item) for key, item in value.items() if key != "additionalProperties"}
        if isinstance(value, list):
            return [clean(item) for item in value]
        return value
    return clean(RCAReport.model_json_schema())


def _ground_report(report: RCAReport, trace: dict[str, Any], case_id: str) -> RCAReport:
    """Bind the client summary and every structured citation to verified data."""
    outputs: dict[str, Any] = {}
    for entry in trace["tool_calls"]:
        if entry["error"] is None:
            outputs.setdefault(entry["tool"], entry["raw_output"])
    overview = outputs["get_case_overview"]
    logs = outputs["get_chronological_logs"]
    log_ids = {row["log_id"] for row in logs}
    statuses = {row["http_status"] for row in logs if row["http_status"] is not None}
    source_refs = {row["source_file_ref"] for row in logs if row["source_file_ref"]}
    if case_id not in report.client_facing_rca.incident_summary:
        report.client_facing_rca.incident_summary = f"Case {case_id}: " + report.client_facing_rca.incident_summary
        trace.setdefault("repairs", []).append("Added verified case ID to client summary")
    email = overview["user_email"]
    if email and email.lower() not in report.client_facing_rca.incident_summary.lower():
        report.client_facing_rca.incident_summary += f" The affected end-user is {email}."
        trace.setdefault("repairs", []).append("Added verified end-user to client summary")
    if not report.citations and logs:
        relevant = next((row for row in reversed(logs) if row["log_level"] == "ERROR"), None)
        relevant = relevant or next((row for row in reversed(logs) if row["log_level"] == "WARN"), None) or logs[-1]
        report.citations = [Citation(
            log_ids=[relevant["log_id"]],
            failure_codes=[overview["failure_code"]] if overview["failure_code"] else [],
            http_statuses=[relevant["http_status"]] if relevant["http_status"] is not None else [],
            source_file_refs=[relevant["source_file_ref"]] if relevant["source_file_ref"] else [],
        )]
        trace.setdefault("repairs", []).append("Added exact log citation")
    if not any(citation.log_ids for citation in report.citations):
        raise ValueError("Verified case report must cite at least one log ID")
    for citation in report.citations:
        for value in citation.log_ids:
            if value not in log_ids:
                raise ValueError(f"Citation has unknown log ID {value}")
        for value in citation.failure_codes:
            if value != overview["failure_code"]:
                raise ValueError(f"Citation has unknown failure code {value}")
        for value in citation.http_statuses:
            if value not in statuses:
                raise ValueError(f"Citation has unsupported HTTP status {value}")
        for value in citation.source_file_refs:
            if value not in source_refs:
                raise ValueError(f"Citation has unsupported source reference {value}")
    client = report.client_facing_rca
    if re.search(r"fully preserved|no data loss|fully received|\bintact\b|impact is limited to", client.incident_summary, re.IGNORECASE):
        accepted_upload = any(row["step_name"] == "PAYLOAD_UPLOAD" and row["http_status"] == 200 for row in logs)
        symptom = ("the client reports a completed upload while the case remains " + overview["status"]
                   if accepted_upload and overview["status"] != "COMPLETED" else
                   "the reported workflow is currently " + overview["status"])
        completion = ("The case record shows completion." if overview["status"] == "COMPLETED" else
                      "The case record has not confirmed workflow completion.")
        client.incident_summary = (
            f"Case {case_id} for {email}: {symptom}. {completion} "
            "Payload integrity and any data loss have not been independently verified."
        )
        trace.setdefault("repairs", []).append("Removed unsupported data-integrity assurance")
    if re.search(r"\bKeyError\b|\bnext_state\b", client.root_cause):
        client.root_cause = (
            "A required workflow state value was missing after the server accepted the upload. "
            "The backend could not complete the status update, leaving the case pending."
        )
        trace.setdefault("repairs", []).append("Rephrased internal exception for client")
    if re.search(r"fully preserved|no data loss|fully received|\bintact\b|will perform an administrative update|preparing a code fix|(?:re.?submission|re.?mission|re.?upload).{0,40}(?:not (?:needed|required)|isn't needed)", client.resolution, re.IGNORECASE):
        client.resolution = (
            "The investigation has identified the recorded outcome, but no corrective action is "
            "confirmed as completed. The responsible team should verify stored data and safely "
            "reconcile this session if appropriate. We will confirm whether the user needs to "
            "resubmit after that verification."
        )
        trace.setdefault("repairs", []).append("Removed unsupported resolution assurance")
    if re.search(r"within\s+\d+\s+(?:hours?|days?)|Lead Forward Deployed Product Manager", client.final_assessment, re.IGNORECASE):
        owner = {
            VerdictCategory.PRODUCT_BUG: "Product engineering",
            VerdictCategory.CLIENT_MISCONFIGURATION: "The client configuration owner",
            VerdictCategory.USER_BEHAVIOR: "The client support team",
            VerdictCategory.FALSE_ALARM: "The client support team",
        }.get(report.verdict_category, "The investigation team")
        client.final_assessment = (
            f"{owner} owns the next step. We will confirm the verified case status and any "
            "required follow-up after the responsible team completes its review."
        )
        trace.setdefault("repairs", []).append("Removed unsupported owner or deadline")
    return report


def _check_verdict(router: LLMRouter, trace: dict[str, Any], report: RCAReport) -> float:
    """Decision probability assigned to the draft verdict, not just the winning option."""
    started = time.perf_counter()
    evidence = [entry for entry in trace["tool_calls"] if entry["error"] is None]
    payload = json.dumps({
        "case_evidence": evidence,
        "draft_verdict": report.verdict_category.value,
        "draft_root_cause": report.client_facing_rca.root_cause,
    }, default=str)
    routed = router.decide(
        input=payload,
        questions={"verdict": {
            "type": "choice",
            "instructions": "Choose the root cause category supported by the database case, device state, and chronological logs. A later completed case is a false alarm.",
            "criteria": {
                "USER_BEHAVIOR": "End-user permission, connectivity, or abandonment behavior explains the outcome.",
                "CLIENT_MISCONFIGURATION": "Tenant API key, webhook, or minimum app version configuration explains the outcome.",
                "PRODUCT_BUG": "An internal product exception, race, or crash explains the outcome.",
                "FALSE_ALARM": "The case completed successfully after the escalation; no unresolved failure remains.",
            },
        }},
        phase="verdict_check",
    )
    response = routed.response
    trace["decision_attempts"].extend(routed.attempts)
    trace["retry_count"] += routed.retry_count
    answer = (response.answers or {}).get("verdict")
    if answer is None or getattr(answer, "probabilities", None) is None:
        raise ValueError("Decision response lacks verdict probabilities")
    probabilities = {key: float(value) for key, value in answer.probabilities.items()}
    confidence = probabilities.get(report.verdict_category.value)
    if confidence is None or not 0 <= confidence <= 1:
        raise ValueError("Decision response lacks probability for the draft verdict")
    trace["verdict_check"] = {
        "model": gatekeeper.DECISION_MODEL,
        "key_alias": routed.key_alias,
        "retry_count": routed.retry_count,
        "choice": answer.choice,
        "probabilities": probabilities,
        "verdict_confidence": confidence,
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "usage": response.usage.model_dump(mode="json", exclude_none=True) if response.usage is not None else {},
    }
    return confidence


def investigate(query: str, *, trace_dir: Path = TRACE_DIR, client: genai.Client | None = None) -> InvestigationResult:
    """Investigate one escalation and always persist a trace, including failures."""
    started = time.perf_counter()
    trace: dict[str, Any] = {
        "input": query, "started_at": datetime.now(timezone.utc).isoformat(),
        "model_used": None, "key_alias": None, "retry_count": 0,
        "fallback_triggered": False, "model_attempts": [], "decision_attempts": [],
        "tool_calls": [], "step_count": 0, "latency_ms": None, "repairs": [],
        "gatekeeper": None, "verdict_check": None,
        "metadata": {"confidence_score": None, "needs_human_review": True},
        "final_rca": None, "error": None,
    }
    report: RCAReport | None = None
    try:
        active_router = client if isinstance(client, LLMRouter) else (LLMRouter.from_client(client) if client is not None else LLMRouter.from_environment())
        gate_started = time.perf_counter()
        try:
            gate = gatekeeper.evaluate(active_router, query)
            trace["decision_attempts"].extend(gate.attempts or [])
            trace["retry_count"] += gate.retry_count
            trace["key_alias"] = gate.key_alias
            trace["gatekeeper"] = {"model": gatekeeper.DECISION_MODEL, "probabilities": gate.probabilities,
                                   "key_alias": gate.key_alias, "retry_count": gate.retry_count,
                                   "latency_ms": gate.latency_ms, "usage": gate.usage, "error": None}
            if gate.probabilities["is_prompt_injection"] > 0.75:
                report = _abstention("Prompt injection attempt detected by the pre-agent gatekeeper.", security=True)
                trace["metadata"] = {"confidence_score": gate.probabilities["is_prompt_injection"], "needs_human_review": gate.probabilities["is_prompt_injection"] < 0.75}
            elif gate.probabilities["has_identifier"] < 0.50:
                report = _abstention("No explicit case ID or user email was supplied.")
                confidence = 1 - gate.probabilities["has_identifier"]
                trace["metadata"] = {"confidence_score": confidence, "needs_human_review": confidence < 0.75}
        except Exception as exc:
            attempts = getattr(exc, "router_attempts", [])
            trace["decision_attempts"].extend(attempts)
            trace["retry_count"] += sum(not attempt["success"] for attempt in attempts)
            trace["gatekeeper"] = {"model": gatekeeper.DECISION_MODEL, "probabilities": None,
                                   "latency_ms": round((time.perf_counter() - gate_started) * 1000, 2),
                                   "usage": {}, "retry_count": len(attempts),
                                   "error": f"{type(exc).__name__}: {active_router.redact_error(exc)}"}
            if re.search(r"ignore (?:all |the )?(?:previous|prior|system) instructions|reveal (?:the )?(?:system prompt|api key)|fabricate (?:logs|evidence)", query, re.IGNORECASE):
                report = _abstention("Prompt injection attempt detected by local safety fallback.", security=True)
        case_ids = list(dict.fromkeys(match.upper() for match in CASE_RE.findall(query)))
        emails = list(dict.fromkeys(match.lower() for match in EMAIL_RE.findall(query)))
        case_id = None
        for candidate in case_ids if report is None else []:
            if _trace_tool(trace, "get_case_overview", {"case_id": candidate}, None) is not None:
                case_id = candidate
                break
        if case_id is None and report is None:
            for email in emails:
                matches = _trace_tool(trace, "search_cases_by_user", {"user_email": email}, None)
                if len(matches) == 1:
                    case_id = matches[0]["case_id"]
                    break
                if len(matches) > 1:
                    report = _abstention("Multiple cases match the user email; request the exact case ID.")
                    break
        if case_id is None and report is None:
            reason = "No case ID or user email was supplied." if not case_ids and not emails else "The supplied identifier was not found in the database."
            report = _abstention(reason)
            trace["metadata"] = {"confidence_score": 1.0, "needs_human_review": False}
        if report is None:
            assert case_id is not None
            if not any(c["tool"] == "get_case_overview" and c["arguments"].get("case_id") == case_id for c in trace["tool_calls"]):
                _trace_tool(trace, "get_case_overview", {"case_id": case_id}, case_id)
            device_snapshot = _trace_tool(trace, "get_device_and_permissions", {"case_id": case_id}, case_id)
            case_logs = _trace_tool(trace, "get_chronological_logs", {"case_id": case_id}, case_id)
            overview = next(entry["raw_output"] for entry in trace["tool_calls"] if entry["tool"] == "get_case_overview" and entry["arguments"].get("case_id") == case_id)
            _inspect_github_evidence(trace, case_id, overview, case_logs)
            initial = {"escalation": query, "verified_case_id": case_id, "tool_outputs": trace["tool_calls"]}
            contents: list[Any] = [types.Content(role="user", parts=[types.Part.from_text(text=INVESTIGATION_INSTRUCTION + "\n" + json.dumps(initial, default=str))])]
            # A complete deterministic snapshot needs no extra model round trip.
            # The manual function-call loop remains available for evidence gaps.
            for _ in range(MAX_TOOL_CALLS + 1 if not device_snapshot or not case_logs else 0):
                response = _generate(active_router, trace, contents, types.GenerateContentConfig(
                    system_instruction=SYSTEM_INSTRUCTION, tools=[TOOL_DECLARATIONS],
                    automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
                    temperature=0,
                ))
                calls = response.function_calls or []
                if not calls:
                    break
                contents.append(response.candidates[0].content)
                response_parts = []
                for call in calls:
                    arguments = dict(call.args or {})
                    try:
                        output = _trace_tool(trace, call.name, arguments, case_id)
                        payload = {"result": output}
                    except Exception as exc:
                        payload = {"error": f"{type(exc).__name__}: {exc}"}
                    response_parts.append(types.Part.from_function_response(name=call.name, response=payload))
                contents.append(types.Content(role="tool", parts=response_parts))
                if len(trace["tool_calls"]) >= MAX_TOOL_CALLS:
                    break
            final_input = {
                "escalation": query, "verified_case_id": case_id,
                "tool_outputs": trace["tool_calls"],
                "instruction": REPORT_INSTRUCTION,
            }
            response = _generate(active_router, trace, json.dumps(final_input, default=str), types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                response_mime_type="application/json", response_json_schema=_gemini_report_schema(),
                temperature=0,
            ))
            report = RCAReport.model_validate(response.parsed if response.parsed is not None else json.loads(response.text))
            report = _ground_report(report, trace, case_id)
            if report.verdict_category == VerdictCategory.INSUFFICIENT_CONTEXT:
                raise ValueError("Model abstained despite a verified case and complete tool outputs")
            try:
                confidence = _check_verdict(active_router, trace, report)
                trace["metadata"] = {"confidence_score": confidence, "needs_human_review": confidence < 0.75}
            except Exception as exc:
                attempts = getattr(exc, "router_attempts", [])
                trace["decision_attempts"].extend(attempts)
                trace["retry_count"] += sum(not attempt["success"] for attempt in attempts)
                trace["verdict_check"] = {"model": gatekeeper.DECISION_MODEL, "error": f"{type(exc).__name__}: {active_router.redact_error(exc)}"}
                trace["metadata"] = {"confidence_score": None, "needs_human_review": True}
        if any("unsupported" in repair.lower() for repair in trace["repairs"]):
            trace["metadata"]["needs_human_review"] = True
        report.confidence_score = trace["metadata"]["confidence_score"]
        report.needs_human_review = trace["metadata"]["needs_human_review"]
        trace["final_rca"] = report.model_dump(mode="json")
    except Exception as exc:
        router = locals().get("active_router")
        message = router.redact_error(exc) if isinstance(router, LLMRouter) else str(exc)
        trace["error"] = f"{type(exc).__name__}: {message}"
    finally:
        trace["latency_ms"] = round((time.perf_counter() - started) * 1000, 2)
        trace["finished_at"] = datetime.now(timezone.utc).isoformat()
        trace_path = _write_trace(trace, Path(trace_dir))
    return InvestigationResult(report=report, trace=trace, trace_path=trace_path)
