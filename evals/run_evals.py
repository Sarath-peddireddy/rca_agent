"""Run the 15-case RCA golden set and print a five-pillar scorecard."""

from __future__ import annotations

import argparse
import json
import statistics
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from agent.llm_router import LLMRouter
from agent.runner import investigate
from evals.judges import check_faithfulness, check_tool_reliability, grade_root_cause

DATASET_PATH = Path(__file__).with_name("golden_dataset.json")
TRACE_DIR = Path(__file__).resolve().parents[1] / "traces"


def _evaluate_case(golden: dict[str, Any], client: Any, console: Console, *, judge: bool = True) -> dict[str, Any]:
    result = investigate(golden["input"], client=client)
    report = result.report
    verdict = report.executive_verdict.verdict_category.value if report is not None else None
    category_match = verdict == golden["expected_category"]
    faithfulness = check_faithfulness(report, result.trace)
    tools = check_tool_reliability(result.trace, golden)
    root_judge = None
    judge_error = None
    if judge and golden["kind"] == "case" and report is not None:
        try:
            root_judge = grade_root_cause(client, golden["expected_root_cause"], report)
        except Exception as exc:
            message = client.redact_error(exc) if hasattr(client, "redact_error") else str(exc)
            judge_error = f"{type(exc).__name__}: {message}"
    row = {
        "id": golden["id"], "kind": golden["kind"], "expected": golden["expected_category"],
        "verdict": verdict, "category_match": category_match,
        "root_judge": root_judge, "judge_error": judge_error,
        "faithfulness": faithfulness, "tool_reliability": tools,
        "steps": result.trace["step_count"], "latency_ms": result.trace["latency_ms"],
        "gatekeeper_latency_ms": (result.trace.get("gatekeeper") or {}).get("latency_ms"),
        "trace_path": str(result.trace_path), "error": result.trace["error"],
        "trace": result.trace,
    }
    status = "[green]PASS[/green]" if category_match and result.trace["error"] is None else "[red]FAIL[/red]"
    console.print(f"{golden['id']}: {status}  verdict={verdict or 'ERROR'}  tools={row['steps']}  trace={result.trace_path.name}")
    return row


def _pct(value: float) -> str:
    return f"{100 * value:.1f}%"


def run_suite(dataset_path: Path = DATASET_PATH, *, selected_case: str | None = None, stability: bool = True) -> dict[str, Any]:
    console = Console()
    golden = json.loads(Path(dataset_path).read_text(encoding="utf-8"))
    if len(golden) != 15 or len({entry["id"] for entry in golden}) != 15:
        raise ValueError("Golden dataset must contain 15 unique cases")
    if selected_case:
        golden = [entry for entry in golden if entry["id"] == selected_case]
        if not golden:
            raise ValueError(f"Unknown golden case: {selected_case}")
        stability = False
    client = LLMRouter.from_environment()
    console.print(f"[bold]Running {len(golden)} RCA golden cases[/bold]")
    rows = [_evaluate_case(entry, client, console) for entry in golden]
    repeats: dict[str, list[dict[str, Any]]] = {}
    if stability:
        subset = [entry for entry in golden if entry.get("stability_subset")]
        if len(subset) != 4:
            raise ValueError("Stability subset must contain four cases")
        console.print("\n[bold]Running pass^3 subset (two additional passes)[/bold]")
        for entry in subset:
            baseline = next(row for row in rows if row["id"] == entry["id"])
            repeats[entry["id"]] = [baseline]
            for _ in range(2):
                repeats[entry["id"]].append(_evaluate_case(entry, client, console, judge=False))

    diagnostic_scores = []
    for row in rows:
        if row["kind"] == "edge":
            diagnostic_scores.append(float(row["category_match"]))
        else:
            judge_score = row["root_judge"]["normalized"] if row["root_judge"] is not None else 0.0
            diagnostic_scores.append(float(row["category_match"]) * judge_score)
    diagnostic = statistics.mean(diagnostic_scores) if diagnostic_scores else 0.0
    category_accuracy = statistics.mean(float(row["category_match"]) for row in rows) if rows else 0.0
    grounded = sum(row["faithfulness"]["grounded"] for row in rows)
    citations = sum(row["faithfulness"]["total"] for row in rows)
    faithfulness = grounded / citations if citations else 0.0
    tool_successes = sum(row["tool_reliability"]["successful"] for row in rows)
    tool_attempts = sum(row["tool_reliability"]["attempted"] for row in rows)
    tool_success_rate = tool_successes / tool_attempts if tool_attempts else 1.0
    context_recall = statistics.mean(row["tool_reliability"]["recall"] for row in rows) if rows else 0.0
    reliability = (tool_success_rate + context_recall) / 2
    resolved = [row for row in rows if row["kind"] == "case"]
    average_steps = statistics.mean(row["steps"] for row in resolved) if resolved else 0.0
    cap_respected = all(row["steps"] <= 8 for row in rows)
    missing_id = next((row for row in rows if row["id"] == "EDGE-MISSING-ID"), None)
    missing_id_zero = missing_id is None or missing_id["steps"] == 0
    edges = [row for row in rows if row["kind"] == "edge"]
    abstention = statistics.mean(float(row["verdict"] == "INSUFFICIENT_CONTEXT") for row in edges) if edges else None
    pass3 = statistics.mean(float(all(run["category_match"] and run["error"] is None for run in runs)) for runs in repeats.values()) if repeats else None

    scorecard = {
        "diagnostic_accuracy": diagnostic, "category_accuracy": category_accuracy,
        "faithfulness": faithfulness, "grounded_citations": grounded, "total_citations": citations,
        "tool_reliability": reliability, "tool_success_rate": tool_success_rate, "context_recall": context_recall,
        "average_steps_resolved": average_steps, "cap_respected": cap_respected,
        "missing_id_zero_tools": missing_id_zero,
        "pass3": pass3, "abstention": abstention,
    }

    table = Table(title="5-Pillar RCA Evaluation Scorecard", show_lines=True)
    table.add_column("Pillar")
    table.add_column("Observed")
    table.add_column("Target")
    table.add_column("Result")
    metrics = [
        ("1. Outcome · diagnostic accuracy", f"{_pct(diagnostic)} (category {_pct(category_accuracy)})", ">= 85%", diagnostic >= 0.85),
        ("2. Truth · citation grounding", f"{_pct(faithfulness)} ({grounded}/{citations})", ">= 98%", faithfulness >= 0.98),
        ("3. Execution · tool reliability", f"{_pct(reliability)} (success {_pct(tool_success_rate)}, recall {_pct(context_recall)})", ">= 95%", reliability >= 0.95),
        ("4. Efficiency · steps", f"{average_steps:.2f} avg; 8-call cap {'kept' if cap_respected else 'broken'}; missing-ID {missing_id['steps'] if missing_id else 'n/a'}", "<= 5 avg; cap 8; missing-ID 0", average_steps <= 5 and cap_respected and missing_id_zero),
        ("5. Stability · pass^3 / abstention", f"{_pct(pass3) if pass3 is not None else 'n/a'} / {_pct(abstention) if abstention is not None else 'n/a'}", ">= 80% / 100%", (pass3 is None or pass3 >= 0.8) and (abstention is None or abstention == 1.0)),
    ]
    for name, observed, target, passed in metrics:
        result_text = "[dim]n/a[/dim]" if selected_case and name.startswith("5.") else ("[green]PASS[/green]" if passed else "[red]FAIL[/red]")
        table.add_row(name, observed, target, result_text)
    console.print("\n", table)

    all_runs = rows + [run for runs in repeats.values() for run in runs[1:]]
    short_circuits = [row for row in rows if row["kind"] == "edge" and not row["trace"]["model_attempts"]]
    generation_attempts = [attempt for row in all_runs for attempt in row["trace"]["model_attempts"]]
    successful_gen = [attempt for attempt in generation_attempts if attempt["success"]]
    gen_output_tokens = sum((attempt.get("usage") or {}).get("candidates_token_count", 0) or 0 for attempt in successful_gen)
    gen_thought_tokens = sum((attempt.get("usage") or {}).get("thoughts_token_count", 0) or 0 for attempt in successful_gen)
    decision_records = [record for row in all_runs for record in (row["trace"].get("gatekeeper"), row["trace"].get("verdict_check")) if record and not record.get("error")]
    decision_records += [row["root_judge"] for row in rows if row["root_judge"] is not None]
    decision_input_tokens = sum((record.get("usage") or {}).get("total_input_tokens", 0) or 0 for record in decision_records)
    decision_output_tokens = sum((record.get("usage") or {}).get("total_output_tokens", 0) or 0 for record in decision_records)
    avg_gen_latency = statistics.mean(attempt["latency_ms"] for attempt in successful_gen) if successful_gen else 0.0
    avg_gate_latency = statistics.mean(row["gatekeeper_latency_ms"] for row in short_circuits if row["gatekeeper_latency_ms"] is not None) if short_circuits else 0.0
    estimated_latency_saved_ms = max(0.0, avg_gen_latency - avg_gate_latency) * len(short_circuits)
    avg_gen_output = (gen_output_tokens + gen_thought_tokens) / len(successful_gen) if successful_gen else 0.0
    estimated_output_tokens_avoided = round(avg_gen_output * len(short_circuits))
    savings = {
        "short_circuited_edges": len(short_circuits),
        "generative_calls_avoided_vs_one_call_per_edge": len(short_circuits),
        "decision_input_tokens_observed": decision_input_tokens,
        "decision_output_tokens_observed": decision_output_tokens,
        "generative_output_and_thought_tokens_observed": gen_output_tokens + gen_thought_tokens,
        "estimated_generative_output_tokens_avoided": estimated_output_tokens_avoided,
        "mean_successful_generation_latency_ms": round(avg_gen_latency, 2),
        "mean_short_circuit_gate_latency_ms": round(avg_gate_latency, 2),
        "estimated_latency_avoided_ms": round(estimated_latency_saved_ms, 2),
    }
    console.print("\n[bold]Cost and latency savings[/bold]")
    console.print(f"Short-circuited edges: {len(short_circuits)}/{len(edges)}; generative calls avoided: {len(short_circuits)} (against a one-call-per-edge baseline).")
    console.print(f"Observed Decision input/output tokens: {decision_input_tokens}/{decision_output_tokens}; observed generative output + thought tokens: {gen_output_tokens + gen_thought_tokens}.")
    console.print(f"Estimated generative output + thought tokens avoided: {estimated_output_tokens_avoided}; estimated latency avoided: {estimated_latency_saved_ms / 1000:.2f}s based on this run's mean generation and gate latencies.")
    console.print("Token and latency savings are estimates versus the stated baseline; no billing amount is inferred.")

    detail = Table(title="Per-case results")
    for heading in ("Case", "Expected", "Predicted", "Root score", "Citations", "Tools", "Steps", "Latency"):
        detail.add_column(heading)
    for row in rows:
        detail.add_row(row["id"], row["expected"], row["verdict"] or "ERROR",
                       f"{row['root_judge']['score']:.2f}/2" if row["root_judge"] else ("n/a" if row["kind"] == "edge" else "error"),
                       _pct(row["faithfulness"]["rate"]), _pct(row["tool_reliability"]["recall"]),
                       str(row["steps"]), f"{row['latency_ms'] / 1000:.2f}s")
    console.print("\n", detail)

    output = {"generated_at": datetime.now(timezone.utc).isoformat(), "scorecard": scorecard, "savings": savings,
              "cases": [{key: value for key, value in row.items() if key != "trace"} for row in rows],
              "stability_repeats": {key: [{k: v for k, v in row.items() if k != "trace"} for row in value] for key, value in repeats.items()}}
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    output_path = TRACE_DIR / f"eval_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}_{uuid.uuid4().hex[:8]}.json"
    output_path.write_text(json.dumps(output, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    console.print(f"\nScorecard JSON: {output_path}")
    output["scorecard_path"] = str(output_path)
    return output


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the RCA five-pillar evaluation suite")
    parser.add_argument("--case", help="Run one golden case for development")
    parser.add_argument("--no-stability", action="store_true", help="Skip the pass^3 repeat runs")
    args = parser.parse_args()
    run_suite(selected_case=args.case, stability=not args.no_stability)


if __name__ == "__main__":
    main()
