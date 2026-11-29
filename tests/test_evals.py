"""Golden-set integrity and deterministic evaluator checks."""

import json
from pathlib import Path

from agent import runner
from agent.schemas import (
    CasePermissionSnapshot, ChronologicalTimeline, EvidenceItem,
    ExecutiveVerdict, RCAReport, RootCauseEvidence,
    TechTeamActionAndPrevention, TimelineEvent, VerdictCategory,
)
from db.seed_db import CASES
from evals.judges import check_faithfulness, check_tool_reliability


def test_golden_dataset_matches_seeded_cases():
    data = json.loads((Path(__file__).resolve().parents[1] / "evals" / "golden_dataset.json").read_text(encoding="utf-8"))
    expected_cases = {row[1] for row in CASES}
    assert len(data) == 15
    assert {row["id"] for row in data if row["kind"] == "case"} == expected_cases
    assert len([row for row in data if row["kind"] == "edge"]) == 3
    assert len([row for row in data if row.get("stability_subset")]) == 4
    for row in data:
        trace = {"tool_calls": [], "step_count": 0}
        if row["kind"] == "case":
            runner._trace_tool(trace, "get_chronological_logs", {"case_id": row["id"]}, row["id"])
            observed = {log["log_id"] for log in trace["tool_calls"][0]["raw_output"]}
            assert set(row["required_log_ids"]) <= observed


def test_faithfulness_flags_unsupported_citation():
    trace = {"tool_calls": [], "step_count": 0}
    for name in ("get_case_overview", "get_device_and_permissions", "get_chronological_logs"):
        runner._trace_tool(trace, name, {"case_id": "CASE-1008"}, "CASE-1008")
    report = RCAReport(
        executive_verdict=ExecutiveVerdict(verdict_category=VerdictCategory.PRODUCT_BUG, summary="Upload succeeded. Transition failed."),
        case_and_permission_snapshot=CasePermissionSnapshot(case_id="CASE-1008"),
        chronological_timeline=ChronologicalTimeline(events=[TimelineEvent(
            timestamp="2026-11-10T16:23:00.000+00:00", step_name="STATE_TRANSITION", description="KeyError", log_id=28
        )]),
        root_cause_evidence=RootCauseEvidence(root_cause="KeyError at services/state_machine.py:88", evidence=[EvidenceItem(
            explanation="Invalid status citation", log_id=28, http_status=404, failure_code="ERR_STATE_TRANSITION"
        )]),
        tech_team_action_and_prevention_suggestions=TechTeamActionAndPrevention(
            immediate_action="Patch", prevention_suggestion="Test", client_response_summary="Fixing"
        ),
    )
    check = check_faithfulness(report, trace)
    assert check["rate"] < 1
    assert any("HTTP status 404" in issue for issue in check["issues"])
    reliability = check_tool_reliability(trace, {"required_tools": ["get_case_overview", "get_device_and_permissions", "get_chronological_logs"], "required_log_ids": [27, 28]})
    assert reliability["success_rate"] == reliability["recall"] == 1
