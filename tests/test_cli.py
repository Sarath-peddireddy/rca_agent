"""The terminal report keeps client and engineering deliverables separate."""

from io import StringIO
from pathlib import Path
from types import SimpleNamespace

from rich.console import Console

from agent.schemas import Citation, ClientFacingRCA, RCAReport, VerdictCategory
from main import _display_report


def test_cli_renders_five_client_sections_and_internal_handoff():
    report = RCAReport(
        verdict_category=VerdictCategory.PRODUCT_BUG,
        client_facing_rca=ClientFacingRCA(
            incident_summary="Case CASE-1008 is pending.",
            root_cause="The backend transition failed.",
            resolution="Engineering will review the session.",
            prevention_corrective_actions="Validate transition data.",
            final_assessment="Product engineering owns follow-up.",
        ),
        engineering_recommendation="Guard next_state at services/state_machine.py:88.",
        citations=[Citation(log_ids=[28], source_file_refs=["services/state_machine.py:88"])],
    )
    trace = {
        "model_used": "test", "key_alias": "PRIMARY", "retry_count": 0,
        "fallback_triggered": False, "step_count": 0, "latency_ms": 1,
        "gatekeeper": {}, "metadata": {"confidence_score": 0.9, "needs_human_review": False},
        "tool_calls": [],
    }
    stream = StringIO()
    _display_report(Console(file=stream, width=120, force_terminal=False),
                    SimpleNamespace(report=report, trace=trace, trace_path=Path("test-trace.json")))
    output = stream.getvalue()
    for heading in ("Incident Summary", "Root Cause", "Resolution", "Prevention & Corrective Actions", "Final Assessment", "Internal Engineering Recommendation"):
        assert heading in output
    assert "Guard next_state" in output
