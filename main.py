"""CLI for read-only RCA investigations."""

from __future__ import annotations

import argparse
import sys

from rich.console import Console
from rich.panel import Panel
from rich.pretty import Pretty
from rich.table import Table

from agent.runner import investigate


def _read_query() -> str:
    print("Paste the escalation text. Submit an empty line to investigate:")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip() and lines:
            break
        if line.strip():
            lines.append(line)
    return "\n".join(lines).strip()


def _display_report(console: Console, result) -> None:
    trace = result.trace
    console.print(f"\n[bold]Model:[/bold] {trace['model_used'] or 'none'}  "
                  f"[bold]Key alias:[/bold] {trace.get('key_alias') or 'none'}  "
                  f"[bold]Retries:[/bold] {trace.get('retry_count', 0)}  "
                  f"[bold]Fallback:[/bold] {'yes' if trace['fallback_triggered'] else 'no'}  "
                  f"[bold]Tool calls:[/bold] {trace['step_count']}  "
                  f"[bold]Latency:[/bold] {trace['latency_ms']} ms")
    gate = trace.get("gatekeeper") or {}
    if gate.get("probabilities"):
        console.print(f"[bold]Gatekeeper:[/bold] {gate['probabilities']}  "
                      f"[bold]Decision latency:[/bold] {gate['latency_ms']} ms")
    elif gate.get("error"):
        console.print(f"[yellow]Gatekeeper unavailable:[/yellow] {gate['error']}")
    metadata = trace.get("metadata") or {}
    console.print(f"[bold]Confidence:[/bold] {metadata.get('confidence_score')}  "
                  f"[bold]Needs human review:[/bold] {metadata.get('needs_human_review')}")
    console.print("\n[bold]Investigation steps[/bold]")
    if not trace["tool_calls"]:
        console.print("No database lookup was possible from the supplied identifiers.")
    for index, call in enumerate(trace["tool_calls"], 1):
        console.print(Panel(
            Pretty({"arguments": call["arguments"], "raw_output": call["raw_output"], "error": call["error"]}),
            title=f"{index}. {call['tool']}", expand=False,
        ))
    if result.report is None:
        console.print(Panel(trace["error"] or "Investigation failed.", title="Error", style="red"))
        console.print(f"Trace: {result.trace_path}")
        return

    report = result.report
    verdict = report.executive_verdict
    console.print(Panel(
        f"[bold]{verdict.verdict_category.value}[/bold]\n{verdict.summary}",
        title="1. Executive Verdict", expand=False,
    ))
    snapshot = report.case_and_permission_snapshot
    console.print(Panel(Pretty(snapshot.model_dump(mode="json")), title="2. Case & Permission Snapshot", expand=False))
    timeline = Table(title="3. Chronological Timeline", show_lines=True)
    timeline.add_column("Time")
    timeline.add_column("Log ID")
    timeline.add_column("Step")
    timeline.add_column("Event")
    for event in report.chronological_timeline.events:
        timeline.add_row(event.timestamp, str(event.log_id or ""), event.step_name, event.description)
    console.print(timeline)
    evidence = report.root_cause_evidence
    console.print(Panel(
        Pretty({"root_cause": evidence.root_cause, "evidence": [item.model_dump(mode="json", exclude_none=True) for item in evidence.evidence]}),
        title="4. Root Cause Evidence", expand=False,
    ))
    actions = report.tech_team_action_and_prevention_suggestions
    console.print(Panel(
        f"[bold]Immediate action:[/bold] {actions.immediate_action}\n"
        f"[bold]Prevention:[/bold] {actions.prevention_suggestion}\n"
        f"[bold]Client response:[/bold] {actions.client_response_summary}",
        title="5. Tech Team Action & Prevention Suggestions", expand=False,
    ))
    console.print(f"Trace: {result.trace_path}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Investigate a B2B workflow escalation.")
    parser.add_argument("--query", help="Escalation text; omit to paste interactively.")
    arguments = parser.parse_args()
    query = arguments.query if arguments.query is not None else _read_query()
    if not query.strip():
        parser.error("Provide an escalation with --query or interactive paste")
    console = Console()
    result = investigate(query)
    _display_report(console, result)
    return 0 if result.report is not None else 1


if __name__ == "__main__":
    sys.exit(main())
