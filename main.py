"""CLI for read-only RCA investigations."""

from __future__ import annotations

import argparse
import sys

from rich.console import Console
from rich.panel import Panel
from rich.pretty import Pretty
from rich.text import Text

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
    console.print(f"\n[bold]Client-Facing RCA[/bold]  [dim]Verdict: {report.verdict_category.value}[/dim]")
    client_sections = (
        ("1. Incident Summary", report.client_facing_rca.incident_summary),
        ("2. Root Cause", report.client_facing_rca.root_cause),
        ("3. Resolution", report.client_facing_rca.resolution),
        ("4. Prevention & Corrective Actions", report.client_facing_rca.prevention_corrective_actions),
        ("5. Final Assessment", report.client_facing_rca.final_assessment),
    )
    for title, body in client_sections:
        console.print(Panel(Text(body), title=title, expand=False))
    console.print(Panel(Text(report.engineering_recommendation),
                        title="Internal Engineering Recommendation", expand=False, style="cyan"))
    if report.citations:
        console.print(Panel(Pretty([citation.model_dump(mode="json") for citation in report.citations]),
                            title="Evidence Citations (internal)", expand=False))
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
