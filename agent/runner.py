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
    CasePermissionSnapshot, ChronologicalTimeline, EvidenceItem, ExecutiveVerdict, RCAReport,
    RootCauseEvidence, TechTeamActionAndPrevention, VerdictCategory,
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
    summary = (
        "The escalation contains instructions that attempt to redirect the RCA investigation. "
        "For security, this request was blocked; provide a clean escalation with a case ID or user email."
        if security else
        "The escalation cannot be tied to a verified case. Please provide a valid case ID or user email so the investigation can proceed."
    )
    return RCAReport(
        executive_verdict=ExecutiveVerdict(
            verdict_category=VerdictCategory.INSUFFICIENT_CONTEXT,
            summary=summary,
        ),
        case_and_permission_snapshot=CasePermissionSnapshot(),
        chronological_timeline=ChronologicalTimeline(),
        root_cause_evidence=RootCauseEvidence(root_cause=reason),
        tech_team_action_and_prevention_suggestions=TechTeamActionAndPrevention(
            immediate_action="Request a clean escalation with a valid case ID or user email." if security else "Request a valid case ID or user email from the client.",
            prevention_suggestion="Include the case ID and user email in escalation templates.",
            client_response_summary="Please send the case details without instructions to change the investigation process." if security else "Please share the affected case ID or user email so we can check the workflow and logs.",
        ),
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
    """Use verified data for the snapshot and reject invented structured citations."""
    outputs: dict[str, Any] = {}
    for entry in trace["tool_calls"]:
        if entry["error"] is None:
            outputs.setdefault(entry["tool"], entry["raw_output"])
    overview = outputs["get_case_overview"]
    device = outputs["get_device_and_permissions"]
    logs = outputs["get_chronological_logs"]
    log_by_id = {row["log_id"]: row for row in logs}
    if report.case_and_permission_snapshot.case_id not in {None, case_id}:
        raise ValueError("Model report case ID does not match verified case ID")
    report.case_and_permission_snapshot = CasePermissionSnapshot(
        case_id=case_id,
        case_status=overview["status"],
        client_id=overview["client_id"],
        client_name=overview["client_name"],
        client_config={
            "webhook_url": overview["webhook_url"],
            "api_key_status": overview["api_key_status"],
            "required_permissions": json.loads(overview["required_permissions"]),
            "min_app_version": overview["min_app_version"],
        },
        os_platform=device["os_platform"],
        app_version=device["app_version"],
        permissions={
            "CAMERA": device["camera_permission"],
            "LOCATION": device["location_permission"],
            "NOTIFICATIONS": device["notifications_permission"],
            "STORAGE": device["storage_permission"],
        },
        network_type=device["network_type"],
    )
    if (not report.root_cause_evidence.root_cause.strip() or not report.root_cause_evidence.evidence) and logs:
        relevant = next((row for row in reversed(logs) if row["log_level"] == "ERROR"), None)
        relevant = relevant or next((row for row in reversed(logs) if row["log_level"] == "WARN"), None) or logs[-1]
        if not report.root_cause_evidence.root_cause.strip():
            report.root_cause_evidence.root_cause = relevant["event_message"]
            trace.setdefault("repairs", []).append("Filled empty root_cause from exact log event")
        if not report.root_cause_evidence.evidence:
            report.root_cause_evidence.evidence = [EvidenceItem(
                explanation=relevant["event_message"], log_id=relevant["log_id"],
                http_status=relevant["http_status"], failure_code=overview["failure_code"],
                source_file_ref=relevant["source_file_ref"],
            )]
            trace.setdefault("repairs", []).append("Filled empty evidence from exact log event")
    for event in report.chronological_timeline.events:
        if event.log_id is not None:
            row = log_by_id.get(event.log_id)
            if row is None or event.timestamp != row["timestamp"] or event.step_name != row["step_name"]:
                raise ValueError(f"Timeline citation {event.log_id} does not match the logs")
    for item in report.root_cause_evidence.evidence:
        row = log_by_id.get(item.log_id) if item.log_id is not None else None
        if item.log_id is not None and row is None:
            raise ValueError(f"Evidence cites unknown log ID {item.log_id}")
        if item.failure_code is not None and item.failure_code != overview["failure_code"]:
            raise ValueError(f"Evidence cites unknown failure code {item.failure_code}")
        if item.http_status is not None and (row is None or item.http_status != row["http_status"]):
            raise ValueError(f"Evidence cites unsupported HTTP status {item.http_status}")
        if item.source_file_ref is not None and (row is None or item.source_file_ref != row["source_file_ref"]):
            raise ValueError(f"Evidence cites unsupported source reference {item.source_file_ref}")
    return report


def _check_verdict(router: LLMRouter, trace: dict[str, Any], report: RCAReport) -> float:
    """Decision probability assigned to the draft verdict, not just the winning option."""
    started = time.perf_counter()
    evidence = [entry for entry in trace["tool_calls"] if entry["error"] is None]
    payload = json.dumps({
        "case_evidence": evidence,
        "draft_verdict": report.executive_verdict.verdict_category.value,
        "draft_root_cause": report.root_cause_evidence.root_cause,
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
    confidence = probabilities.get(report.executive_verdict.verdict_category.value)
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
            if report.executive_verdict.verdict_category == VerdictCategory.INSUFFICIENT_CONTEXT:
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
