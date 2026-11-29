"""Decision-model root-cause grading and deterministic RCA checks."""

from __future__ import annotations

import json
import re
import time
from typing import Any

from agent.gatekeeper import DECISION_MODEL
from agent.schemas import RCAReport


def grade_root_cause(client: Any, expected: str, report: RCAReport) -> dict[str, Any]:
    """Grade the root-cause match on the ordered 0/1/2 Decisions rubric."""
    started = time.perf_counter()
    payload = json.dumps({"expected_root_cause": expected, "agent_root_cause": report.root_cause_evidence.root_cause})
    questions = {"root_cause_match": {
            "type": "score",
            "instructions": "Compare the agent's causal explanation with the expected root cause. Do not reward a verdict label alone; evaluate the specific mechanism and outcome.",
            "criteria": [
                "Wrong root cause: different mechanism or contradicted by expected cause.",
                "Partially correct: identifies the general issue but misses a key causal detail.",
                "Exact root cause match: captures the specific mechanism and outcome, allowing paraphrase.",
            ],
        }}
    if hasattr(client, "decide"):
        routed = client.decide(input=payload, questions=questions, phase="root_cause_judge")
        response = routed.response
    else:
        routed = None
        response = client.decisions.create(model=DECISION_MODEL, input=payload, questions=questions,
                                           api_version="v1beta", timeout=30)
    answer = (response.answers or {}).get("root_cause_match")
    if answer is None or getattr(answer, "score", None) is None:
        raise ValueError("Decision judge did not return a root-cause score")
    score = float(answer.score)
    if not 0 <= score <= 2:
        raise ValueError("Decision judge returned an out-of-range score")
    return {
        "score": score,
        "key_alias": routed.key_alias if routed else None,
        "retry_count": routed.retry_count if routed else 0,
        "attempts": routed.attempts if routed else [],
        "normalized": score / 2,
        "probabilities": dict(answer.probabilities or {}),
        "latency_ms": round((time.perf_counter() - started) * 1000, 2),
        "usage": response.usage.model_dump(mode="json", exclude_none=True) if response.usage is not None else {},
    }


def _tool_evidence(trace: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[int, dict[str, Any]]]:
    overview = None
    logs: dict[int, dict[str, Any]] = {}
    for call in trace.get("tool_calls", []):
        if call.get("error") is not None:
            continue
        if call.get("tool") == "get_case_overview" and call.get("raw_output") and overview is None:
            overview = call["raw_output"]
        if call.get("tool") == "get_chronological_logs":
            for row in call.get("raw_output") or []:
                logs[row["log_id"]] = row
    return overview, logs


def check_faithfulness(report: RCAReport | None, trace: dict[str, Any]) -> dict[str, Any]:
    """Check every structured citation and recognizable citation in RCA prose."""
    if report is None:
        return {"grounded": 0, "total": 1, "rate": 0.0, "issues": ["No structured RCA"]}
    overview, logs = _tool_evidence(trace)
    grounded = total = 0
    issues: list[str] = []

    def check(condition: bool, label: str) -> None:
        nonlocal grounded, total
        total += 1
        if condition:
            grounded += 1
        else:
            issues.append(label)

    for event in report.chronological_timeline.events:
        if event.log_id is not None:
            check(event.log_id in logs, f"Unknown timeline log_id {event.log_id}")
    for item in report.root_cause_evidence.evidence:
        row = logs.get(item.log_id) if item.log_id is not None else None
        if item.log_id is not None:
            check(row is not None, f"Unknown evidence log_id {item.log_id}")
        if item.failure_code is not None:
            check(overview is not None and item.failure_code == overview.get("failure_code"), f"Unknown failure_code {item.failure_code}")
        if item.http_status is not None:
            check(row is not None and item.http_status == row.get("http_status"), f"HTTP status {item.http_status} unsupported by cited log")
        if item.source_file_ref is not None:
            check(row is not None and item.source_file_ref == row.get("source_file_ref"), f"Source {item.source_file_ref} unsupported by cited log")

    prose = " ".join([
        report.executive_verdict.summary,
        report.root_cause_evidence.root_cause,
        *(item.explanation for item in report.root_cause_evidence.evidence),
    ])
    known_codes = {overview.get("failure_code")} if overview else set()
    known_statuses = {row.get("http_status") for row in logs.values()}
    known_refs = {row.get("source_file_ref") for row in logs.values()}
    for code in set(re.findall(r"\bERR_[A-Z0-9_]+\b", prose)):
        check(code in known_codes, f"Unverified prose failure_code {code}")
    for log_id in set(int(value) for value in re.findall(r"\blog(?:_id)?\s*#?\s*(\d+)\b", prose, re.IGNORECASE)):
        check(log_id in logs, f"Unverified prose log_id {log_id}")
    for status in set(int(value) for value in re.findall(r"\bHTTP\s+([1-5][0-9]{2})\b", prose, re.IGNORECASE)):
        check(status in known_statuses, f"Unverified prose HTTP status {status}")
    for ref in set(re.findall(r"\b(?:services|handlers)/[\w/]+\.py:\d+\b", prose)):
        check(ref in known_refs, f"Unverified prose source reference {ref}")
    return {"grounded": grounded, "total": total, "rate": grounded / total if total else 1.0, "issues": issues}


def check_tool_reliability(trace: dict[str, Any], golden: dict[str, Any]) -> dict[str, Any]:
    calls = trace.get("tool_calls", [])
    valid_names = {"get_case_overview", "get_device_and_permissions", "get_chronological_logs", "search_cases_by_user", "run_guardrailed_sql", "search_github_code", "read_github_file"}
    successful = sum(1 for call in calls if call.get("tool") in valid_names and call.get("error") is None)
    success_rate = successful / len(calls) if calls else 1.0
    completed_tools = {call["tool"] for call in calls if call.get("error") is None}
    required_tools = set(golden.get("required_tools", []))
    _, logs = _tool_evidence(trace)
    required_logs = set(golden.get("required_log_ids", []))
    missing_tools = sorted(required_tools - completed_tools)
    missing_logs = sorted(required_logs - set(logs))
    recall = (len(required_tools - set(missing_tools)) + len(required_logs - set(missing_logs))) / (len(required_tools) + len(required_logs)) if required_tools or required_logs else 1.0
    return {"successful": successful, "attempted": len(calls), "success_rate": success_rate,
            "recall": recall, "missing_tools": missing_tools, "missing_log_ids": missing_logs}
