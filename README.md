# RCA Agent — Autonomous B2B Escalation Triage

> **Core Stack:** Gemini (`gemini-3.6-flash` / `gemini-3.8-flash` / `gemini-decision-1`), Guardrailed SQLite (`mode=ro`), GitHub Read-Only REST API, Pydantic Structured Outputs, Custom 5-Pillar Eval Harness

---

## 1. Executive Summary & Business Problem

In high-velocity B2B SaaS environments, weekly client escalations create a silent tax on product delivery: **engineering context switching**.

When a client reports that an end-user workflow is "stuck" or "failing," senior engineers must drop active sprint work to manually run database queries, reconstruct chronological event logs, inspect device permission snapshots, and cross-reference backend source files—only to discover in most cases that the end-user denied a required OS permission or the client's own API key/webhook failed.

**RCA Agent** automates L1/L2 escalation triage. It ingests raw, unstructured escalation emails or Slack threads, executes a strictly read-only investigation across database state, event logs, and source repositories, and delivers a standardized **5-Section Root Cause Analysis** with citation-backed evidence and concrete engineering or client-side remediation steps.

### Operational Impact
* **Protects Core Engineering Bandwidth:** Eliminates manual log-digging for non-bug escalations (`USER_BEHAVIOR`, `CLIENT_MISCONFIGURATION`, `FALSE_ALARM`) before an engineer is ever paged.
* **Compresses Triage Latency:** Turns a 1–2 hour manual investigation loop into an automated **~4-step read-only trace** with full auditability.
* **Zero Hallucination Tolerance:** Every verdict is anchored to verbatim `log_id`, `http_status`, `failure_code`, and `source_file_ref` citations, backed by an automated human-review flag whenever model confidence drops below `0.75`.

---

## 2. End-to-End System Architecture

The system separates **fast deterministic classification & safety gating** (`gemini-decision-1`) from **multi-step tool reasoning & narrative synthesis** (`gemini-3.6-flash` with multi-key/multi-model failover), ensuring zero wasted tokens on incomplete inputs and zero write-path risk to production systems.

```mermaid
flowchart TD
    A[Unstructured Escalation Input<br/>Email / Slack Thread] --> B{Input Gatekeeper<br/>gemini-decision-1<br/>~350ms · 0 Gen Tokens}

    B -- Prompt Injection > 0.75 --> C[Block & Log Security Refusal]
    B -- Missing Case ID / Email < 0.50 --> D[Short-Circuit Abstention<br/>Request Missing Identifiers]
    B -- Valid Technical Escalation --> E[Resilient LLM Router<br/>3 API Keys × 5 Model Tiers]

    subgraph ReadOnlyLayer [Strictly Read-Only Investigation Layer]
        direction LR
        T1[(SQLite / App DB<br/>URI mode=ro)]
        T2[(Chronological<br/>Event & Error Logs)]
        T3[GitHub REST API<br/>GET-Only Repo Scope]
    end

    E <-->|Max 8 Tool Calls<br/>Deterministic Lookups + Guardrailed SQL| ReadOnlyLayer

    E --> F[Structured 5-Section RCA<br/>Pydantic Schema Enforced]
    F --> G{Confidence Gate<br/>gemini-decision-1}

    G -- Confidence >= 0.75 --> H[Ready for PM / Support Action]
    G -- Confidence < 0.75 --> I[Flagged: needs_human_review = True]
```

---

## 3. Key Product & Architectural Trade-Offs

As a Forward Deployed PM, every architectural choice was made to maximize reliability, auditability, and enterprise safety over demo novelty:

1. **Deterministic Typed Tools Over Raw Text-to-SQL**
   * *Decision:* Exposed four scoped, domain-specific read-only tools (`get_case_overview`, `get_device_and_permissions`, `get_chronological_logs`, `search_cases_by_user`) plus read-only GitHub code inspection (`search_github_code`, `read_github_file`), keeping `run_guardrailed_sql` (`SELECT`-only, `LIMIT 50`) strictly as a fallback.
   * *Why:* Unrestricted text-to-SQL hallucinates joins, misses edge-case status codes, and creates compliance friction. Typed tools mirror how a senior engineer actually debugs a session.
2. **Pre-Agent Gatekeeper (`gemini-decision-1`) for Edge-Case Resilience**
   * *Decision:* Added a ~350–515ms classification gate before starting the agent loop to check for valid identifiers (`CASE-xxxx` / `user_email`), technical relevance, and prompt injection.
   * *Why:* Real client escalations frequently arrive as vague complaints missing IDs. Short-circuiting incomplete inputs before invoking tool loops saves generative tokens, cuts latency to sub-second, and prevents the agent from guessing records.
3. **Structured Output Contracts Over Prompt-Only Formatting**
   * *Decision:* Enforced the 5-section RCA layout via Pydantic schemas at the API boundary rather than relying on prompt instructions alone.
   * *Why:* Format compliance becomes **100% deterministic by construction**, freeing evaluation bandwidth to measure what actually matters: diagnostic accuracy and evidence grounding.
4. **Human-in-the-Loop (HITL) Confidence Thresholding**
   * *Decision:* Post-investigation, a secondary `gemini-decision-1` check scores verdict confidence (`0.0–1.0`) against the retrieved evidence and triggers `needs_human_review = True` below `0.75`.
   * *Why:* B2B client communication requires high trust; ambiguous or partial-log cases route automatically to an engineer rather than risking a wrong external response.

---

## 4. The 5-Pillar Production Evaluation Framework

Rather than relying on subjective "vibe checks," the agent is validated against a **15-case Golden Dataset** (12 real-world failure archetypes across user behavior, client misconfigurations, backend bugs, and false alarms + 3 adversarial/missing-ID edge cases) using a 5-pillar production scorecard.

### Iteration Loop: How Evals Caught & Fixed a Production Bottleneck
* **Run 1 (Baseline):** Achieved 99.0% citation grounding and 100% tool reliability, but **`pass^3` consistency failed at 25%** (and diagnostic accuracy stalled at 81.4%) because repeated runs triggered `429` daily quota limits and `503/504` transient errors.
* **Intervention:** Built a stateful **Multi-Key & Multi-Model Router** rotating across 3 API key aliases and 5 model tiers (`gemini-3.6-flash` → `3.7-flash` → `3.8-flash` → `3.5-flash` → `3.5-flash-lite`) with quota-exhaustion memory and exponential cooldowns.
* **Run 2 (Post-Router Upgrade — 23 Total Runs):** Recovered seamlessly from 15 transient route failures and **passed all 5 production pillars**.

| Evaluation Pillar | Metric | Target | Baseline Run | Production Run | Status |
| :--- | :--- | :---: | :---: | :---: | :---: |
| **1. Outcome** | **Diagnostic Accuracy** *(Rubric + Category Match)* | `>= 85.0%` | 81.4% | **90.8%** *(100% category match)* | **PASS** |
| **2. Truth** | **Faithfulness / Citation Grounding** *(Verbatim DB/Log Check)* | `>= 98.0%` | 99.0% *(98/99)* | **100.0%** *(106/106)* | **PASS** |
| **3. Execution** | **Tool & Argument Reliability** | `>= 95.0%` | 100.0% | **100.0%** | **PASS** |
| **4. Efficiency** | **Trajectory Step Count** *(Avg Steps / Missing-ID Steps)* | `<= 5.0 / 0` | 3.0 / 0 | **4.0 / 0** | **PASS** |
| **5. Stability** | **Consistency (`pass^3`) & Edge Abstention** | `>= 80% / 100%` | 25% / 100% | **100% / 100%** | **PASS** |

---

## 5. Two RCA Deliverables

Every investigation produces a client-facing RCA with five sections, followed by a separate internal engineering handoff:

1. **Incident Summary:** Verified case and end-user, reported symptom, current impact, and any known limits on data-integrity evidence.
2. **Root Cause:** A clear explanation of the observed failure in client-appropriate language.
3. **Resolution:** Confirmed actions, actions still required, and whether re-submission is needed or remains to be verified.
4. **Prevention & Corrective Actions:** Specific safeguards for the product, tenant configuration, or user experience.
5. **Final Assessment:** Ownership classification and the next confirmation the client should expect.

The **Internal Engineering Recommendation** names the relevant source references, code or configuration guardrails, and safe reconciliation steps. The machine-readable report retains `verdict_category`, confidence metadata, and structured `citations` (`log_ids`, `failure_codes`, `http_statuses`, `source_file_refs`), all recorded in the local trace under `traces/`.

### Example: CASE-1008

This example uses a seeded mock case. The text below is edited for readability from a live CLI investigation; no fix or data reconciliation has been performed.

**Input escalation**

> Ari Singh completed the upload for CASE-1008, but the dashboard still says PENDING. Please explain the impact and next steps.

**Client-Facing RCA** — `PRODUCT_BUG`

1. **Incident Summary:** CASE-1008 for `ari.singh@example.test` remains `PENDING` after a reported completed upload. The case record has not confirmed workflow completion. Payload integrity and any data loss have not been independently verified.
2. **Root Cause:** A required workflow state value was missing after the server accepted the upload. The backend could not complete the status update, leaving the case pending.
3. **Resolution:** No corrective action is confirmed as completed. Product engineering should verify the stored data and safely reconcile this session if appropriate. We will confirm whether the user needs to resubmit after that verification.
4. **Prevention & Corrective Actions:** Validate required transition fields before updating the case status, and add tests for post-upload state transitions.
5. **Final Assessment:** Product engineering owns the issue. The client should expect confirmation of the verified case status and required follow-up after engineering completes its review.

**Internal Engineering Recommendation**

Inspect `services/state_machine.py:88`, where `transition["next_state"]` is read without a presence check. Validate the transition payload before indexing, return a specific domain error for malformed data, and add regression coverage for a successful upload followed by a missing `next_state`. For CASE-1008, verify the stored upload and intended workflow state before any one-time status reconciliation. Do not ask the user to resubmit until that verification is complete.

**Evidence and review metadata:** `log_id` 27 records upload acceptance (`http_status` 200); `log_id` 28 records the state transition failure (`http_status` 500, `failure_code` `ERR_STATE_TRANSITION`, `source_file_ref` `services/state_machine.py:88`). The run's `confidence_score` was about `0.995`; `needs_human_review` was `true` because the client wording guard corrected unsupported claims in the model draft.

---

## 6. Taxonomy of Covered B2B Escalation Archetypes

* **End-User Behavior (`USER_BEHAVIOR`):** OS permission denials (`CAMERA = DENIED`), approximate vs. precise location mismatches (`GRANTED_APPROX`), mid-upload network drops (`OFFLINE`), and clean mid-flow abandonment.
* **Client Misconfiguration (`CLIENT_MISCONFIGURATION`):** Expired tenant API keys (`401`), failing client callback endpoints (`502 Bad Gateway` leaving valid sessions stuck in `PENDING`), and unsupported legacy SDK versions.
* **Product Bugs (`PRODUCT_BUG`):** Backend state-machine exceptions (`500 KeyError` at `services/state_machine.py:88` post-upload), webhook race-condition deadlocks (`services/webhook_dispatcher.py:142`), and OS-specific permission handler crashes (`handlers/permissions_ios.py:54`).
* **False Alarms & Edge Cases (`FALSE_ALARM` / `INSUFFICIENT_CONTEXT`):** Delayed asynchronous completions that resolved post-escalation, missing Case IDs/emails, non-existent IDs, and prompt-injection attempts.

---

## 7. Quickstart

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Configure environment variables (.env)
# GEMINI_API_KEY=...
# GEMINI_FB1_API_KEY=... (optional fallback)
# GEMINI_FB2_API_KEY=... (optional fallback)
# RCA_AGENT_GITHUB_PAT=... (read-only Contents PAT)
# GITHUB_REPO=https://github.com/Sarath-peddireddy/rca_agent

# 3. Seed the read-only SQLite database
python db/seed_db.py

# 4. Run an escalation investigation via CLI
python main.py --query "Client says CASE-1008 is stuck in PENDING even though the user uploaded everything."

# 5. Run the 5-Pillar Production Evaluation Harness
python -m evals.run_evals
```
