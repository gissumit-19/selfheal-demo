# Self-Healing CI/CD Agent: Design Write-up (D6)

| | |
|---|---|
| Capstone | Self-Healing CI/CD Operations (problem statement v1.0, 12 November 2026) |
| Version | 1.0, 28 November 2026 |
| Author | _[your name]_ |
| Repository | `gissumit-19/selfheal-demo`, branch `capstone-enhancements` |
| Related | [README](../README.md) · [CAPSTONE.md](CAPSTONE.md) (what was added and why) · [LEARNER_GUIDE.md](LEARNER_GUIDE.md) (how to run) |

## 1. Summary

The agent watches GitHub Actions, Jenkins, Argo CD, Airflow and the live `traffic-api` service through their REST
APIs. For each failure it asks a model to investigate with **read-only** tools and propose **one** action. A
deterministic guard then decides: the action must be in a versioned runbook, its parameters must be well formed,
its attempt limit must not be used up, and every precondition must hold **against the live system**. Medium-risk
actions wait for a human, and the default answer is no. After acting, the agent polls the real system and counts
only a confirmed green result as fixed. Everything else becomes an issue with the diagnosis attached, assigned
to the author of the commit behind the failure. Every step goes to an audit trail, and memory records which fix resolved which failure signature.

> **Design rule:** the model proposes; deterministic code decides. A model that is wrong, or even compromised by
> instructions injected through a log, can at most propose. It can never act outside the runbook, the live
> preconditions or a human's "no".

This builds on the trainer's reference agent. The capstone work added runbook versioning and start-up validation,
parameter checks in the guard, Slack approvals, a complete audit of escalations and approvers, issue assignment to
the commit author, a success-criteria report, a GitLab CI adapter, stronger secret redaction and 65 more offline
tests (82 in total). See
[CAPSTONE.md](CAPSTONE.md).

## 2. Architecture

### 2.1 The operating loop

```mermaid
flowchart LR
    D[Detect<br/>all systems] --> R[Recall<br/>memory]
    R --> I[Investigate<br/>read-only tools]
    I --> P[Propose<br/>ONE action]
    P --> G{Policy guard}
    G -- deny --> E[Escalate<br/>issue + diagnosis]
    G -- "approval<br/>(medium risk)" --> H{Human<br/>approval}
    G -- "auto<br/>(low risk)" --> X[Execute<br/>one API call]
    H -- yes --> X
    H -- "no / timeout" --> E
    X --> V{Validate<br/>poll real system}
    V -- green --> L[Learn<br/>memory + audit]
    V -- still failing --> G
    E --> L
    classDef model fill:#e8f0fe,stroke:#4a6fd1
    classDef code fill:#fff4e5,stroke:#d18b2c
    classDef human fill:#e9f7ef,stroke:#2e8b57
    class I,P model
    class G,X,V,E,L,D,R code
    class H human
```

Blue steps involve the model; orange steps are deterministic code; green is a human. A fix that does not validate
loops back to the guard, where the attempt limit (normally 1) turns a second try into an escalation.

| Stage | Code | What happens | Who decides |
|---|---|---|---|
| Detect | `heal/detect.py` | Turns failed runs/builds/DAG runs and a failing smoke probe into incidents with stable keys | code |
| Recall | `heal/memory.py` | Finds past incidents with a similar signature and what resolved them | code |
| Investigate | `heal/agent.py`, `heal/tools.py` | Tool-use loop (max 16 turns) over logs, commits, deploy history, live probe | model |
| Propose | `submit_rca` tool | Category, signature, root cause, evidence, ONE action + params, owner, confidence | model |
| Guard | `heal/policy.py` | Allow-list, params, attempt limit, live preconditions, risk mode | code |
| Approve | `heal/approval.py` | Terminal or Slack; default no | human |
| Execute | `heal/actions.py` | Exactly one API call per action | code |
| Validate | `heal/actions.py` | Polls GitHub/Jenkins/Airflow, or Argo CD + live probe, until a verdict | code |
| Escalate | `heal/workflow.py` | Opens (or comments on) an issue for the owner, with the diagnosis and actions taken | code |
| Learn | `heal/memory.py` | Signature → action → outcome; incident marked processed; audit line | code |

### 2.2 Ports and adapters

```mermaid
flowchart TB
    subgraph core["Agent core: knows no vendor"]
        W[workflow.py] --- PG[policy.py guard]
        W --- A[agent.py model loop]
        W --- M[memory.py SQLite + audit JSONL]
    end
    subgraph ports["Ports: heal/ports.py"]
        CI[CIProvider]
        BS[BuildServer]
        DP[Deployer]
        OR[Orchestrator]
        SP[Service probe]
    end
    subgraph adapters["Adapters: heal/adapters/"]
        GH[github_actions.py]
        GL[gitlab_ci.py]
        JK[jenkins.py]
        AR[argocd.py]
        AF[airflow.py Airflow 3 API v2]
        PR[service_probe.py]
    end
    core --> ports
    CI --> GH & GL
    BS --> JK
    DP --> AR
    OR --> AF
    SP --> PR
```

The core talks only to ports. An adapter is built only when its settings exist; a missing or unreachable system is
simply absent, so the model gets no tools for it and the guard denies any action that needs it. The model backend
is a port too: Anthropic Messages API, OpenAI Responses API, or Chat Completions for Azure OpenAI and other
OpenAI-compatible servers. With no model configured the agent stops; it never falls back to scripted guesses.

### 2.3 Cross-system root cause first

One bad deploy produces several incidents: a failing smoke probe, a red Jenkins smoke stage and a failed Airflow
task. Detectors run in priority order (`deploy` 0, `github` 1, `jenkins` 2, `airflow` 3), so the cause is handled
before its victims. The rollback goes first; when the Jenkins and Airflow incidents reach the guard, their
`service_healthy` precondition is now true, so a rebuild and a task clear are allowed. The guard enforces this even
if the order were different: while the dependency is broken, those actions are denied. The model also sees the
agent's recent actions, which helps it label Jenkins and Airflow as victims rather than causes.

### 2.4 Where it runs

| Mode | Command | Typical use |
|---|---|---|
| One scan | `python -m heal scan [--execute]` | Laptop, cron job, the demo |
| Poller | `python -m heal watch --execute --every 60` | Small service next to Jenkins or any CI |
| One incident | `python -m heal handle --source S --ref R --execute` | A pipeline's on-failure step or a webhook |
| Inside GitHub Actions | `.github/workflows/heal.yml` | Only GitHub reachable, `AUTO_APPROVE=no`: low-risk re-runs only, everything else becomes an issue |
| Offline | `python -m heal runbook` / `report` | Policy check and evidence, no systems or model |

Dry run is the default; nothing changes without `--execute`.

### 2.5 How the training concepts are applied

| Training module | Concept | Where it shows up |
|---|---|---|
| M2 Architectures and patterns | Hybrid architecture: a central agent with modular services | One investigating agent; vendor work delegated to adapters behind ports |
| M2 | Perception / cognitive / action / learning / collaboration / security modules | Detectors / model RCA / executors / memory / escalation and approval / guard, redaction, audit |
| M2 | ReAct and tool use | Read-only tool loop, then `submit_rca` |
| M2 | Reflection | Memory recall plus the validate loop: an unvalidated fix returns to the guard |
| M3 and M5 | Chains, retrieval over past cases | Memory recall (keyword signatures; see trade-offs for vector stores) |
| M4 | LangGraph state machine, human-in-the-loop flag, short- and long-term memory | `workflow.py` state machine, approval gate, SQLite history |
| M5 and M6 | Agents for data pipelines | Airflow adapter, `traffic_probe_daily` DAG as a victim of a bad deploy |
| M7 | Productionizing | CLI modes, GitHub Actions integration, preflight and doctor checks |
| M8 | Human approve/revise loop | Approval with explicit yes/no and an audit of who answered |
| M9 | Observability (LangSmith, AgentOps, Langfuse) | Audit trail plus success-criteria report; tracing is a next step (§8) |

## 3. Guardrail decisions

Each decision names where it is enforced and the offline test that proves it (`pytest tests`).

| # | Decision | Why | Enforced in | Proven by |
|---|---|---|---|---|
| 1 | The model only proposes; its tools are read-only | Invented or injected actions must not reach a system | `tools.py`, `workflow.py` | `test_injected_out_of_policy_action_is_denied_and_escalated` |
| 2 | Allow-list: only runbook actions exist | §8 "allow-list only" | `policy.guard` | `test_unknown_action_denied` |
| 3 | Preconditions read the **live** system, never the model's text: GitHub `run_attempt`, the commit's files, the probe, Argo CD history, Airflow run state | The model's description can be wrong or manipulated | `policy.py` checks | `test_gha_rerun_denied_on_second_attempt`, `test_gha_rerun_denied_when_commit_changed_code`, `test_rollback_denied_to_wrong_revision_or_when_healthy` |
| 4 | Fail closed: cannot verify means not allowed | §8 "fail closed" | `policy.guard` (exceptions become deny) | `test_unreachable_system_denies_every_action`, `test_probe_error_denies_dependent_actions` |
| 5 | Attempt limits from durable memory **and** the platform's own counters | A restart must not cause a retry loop | `policy.guard`, `memory.attempts` | `test_attempt_limit_from_memory`, `test_workflow_failed_fix_escalates_after_one_attempt` |
| 6 | A re-run never hides a code change; the only exception is a signature memory has seen resolved by a re-run at least twice | Retrying a real bug buries it (§3.3) | `gha_commit_safe_or_known_flaky` | `test_gha_rerun_denied_when_commit_changed_code`, `test_gha_rerun_allowed_for_code_change_when_memory_proves_flake` |
| 7 | Medium risk always waits for a human; unattended, misconfigured, timed out or unreachable means **no** | §8 human in the loop | `runbook.yaml` mode, `approval.py` | `test_rollback_needs_approval_when_unhealthy_and_target_is_previous`, `test_terminal_without_keyboard_declines`, `test_approval_settings`, `test_slack_*` |
| 8 | A human "no" is never worked around: victims cannot be "fixed" while the cause is live | §7 declined-rollback scenario | `service_healthy` precondition | `test_declined_approval_escalates`, `test_airflow_clear_denied_while_dependency_unhealthy` |
| 9 | Rollback only to the previous good revision, only after a recent deploy, with a follow-up issue to revert git | GitOps: git still points at the bad commit | `argocd_*` checks, `workflow.py` | `test_rollback_to_the_bad_revision_is_denied` |
| 10 | No rebuild loops | The agent must not rebuild its own rebuild | `jenkins_not_agent_rebuild` | `test_jenkins_does_not_rebuild_its_own_rebuild` |
| 11 | Dry run by default; a dry run asks no one and opens nothing | §8 dry run by default | `workflow.py` | `test_dry_run_changes_nothing`, `test_dry_run_never_asks_for_approval` |
| 12 | Secrets redacted and logs cut to the tail (8,000 chars) before the model sees them; logs are untrusted data; Slack text escaped | §8 data protection, prompt injection | `redact.py`, `agent.SYSTEM`, `approval.py` | `test_redaction`, `test_redaction_covers_modern_secret_formats`, `test_system_prompt_marks_logs_as_untrusted`, `test_slack_message_is_escaped_and_redacted` |
| 13 | Parameters are type- and format-checked by the guard | Injected ids or paths must not reach an API | `policy._bad_param` | `test_malformed_parameters_are_denied`, `test_real_airflow_run_id_is_accepted` |
| 14 | The runbook is versioned and validated at start-up; its version is recorded with every decision | A typo must not silently weaken a precondition | `policy.load_runbook` | `test_invalid_runbook_is_rejected`, `test_load_runbook_refuses_to_start`, `test_every_guard_decision_records_the_runbook_version` |
| 15 | Each incident is handled once | §8 idempotent | `memory.processed`, `detect_all` | `test_incident_is_handled_once` |
| 16 | Compliance is re-derived from raw audit events, not trusted from the agent | §9 "100% compliance, zero unauthorized" must be checkable | `report.py` | `test_report_flags_actions_that_bypassed_the_guard`, `test_report_measures_a_full_scenario_set` |
| 17 | No model configured means stop; a model refusal becomes a low-confidence escalation | §8 never fall back to scripted guesses | `agent.LLM`, `agent._fallback_rca` | manual: run `scan` with no key |
| 18 | Issues are assigned to the commit author read from the CI system (the run's commit, or the deployed revision), never to the owner the model names, and only to a login GitHub confirms as assignable | §7 "escalated to the commit author", §9 time to owner; the model's text can be steered by a log | `workflow.commit_author`, `GitHubActions.open_issue` | `test_code_defect_issue_is_assigned_to_the_commit_author_read_from_github`, `test_rollback_follow_up_is_assigned_to_the_author_of_the_bad_revision`, `test_malformed_login_never_reaches_the_github_url` |

**Prompt injection, defense in depth.** (1) The system prompt marks logs, commit messages and API responses as
untrusted data. (2) The model's tools cannot change anything. (3) Whatever it proposes, the guard applies the
allow-list, parameter checks and live preconditions. So even a model that fully obeys an injected instruction can
only produce an escalation, or a low-risk action whose live preconditions really hold.

## 4. Scenario outcomes and the facts that decide them

| Scenario (§7) | Facts the guard reads | Expected outcome |
|---|---|---|
| Flaky test | GitHub `run_attempt` = 1; the commit changed only docs; Jenkins build not started by the agent; service healthy | Auto re-run (RB-GHA-01) and auto rebuild (RB-JEN-01), validated green by polling |
| Code defect | The commit changed `service/app.py`; the commit's GitHub author | Re-run denied; issue with the diagnosis, assigned to the commit author |
| Bad deploy cascade | Probe unhealthy; Argo CD target = previous history entry; last sync recent | 1) Rollback after approval (RB-ARGO-01), validated by the probe, plus a follow-up issue to revert. 2) Jenkins rebuild and 3) Airflow clear, both allowed only because the service is now healthy |
| Human declines | Approval = no; probe still unhealthy | Everything escalates; rebuild and clear denied by `service_healthy` |
| Repeat run | Incident keys already processed | `0 new incident(s)`; memory shows which fix worked |

## 5. Trade-offs

| Choice | Alternative | Why this choice | Cost and mitigation |
|---|---|---|---|
| One investigating agent plus a code-driven state machine | Multi-agent crew (M7) | Every transition is deterministic, testable and auditable; only the diagnosis is probabilistic | Less parallelism; incidents are handled one at a time, in root-cause order, which is what correctness needs here |
| Hand-written loop | LangGraph (M4, M7) | No framework between the guard and the APIs; easy to read and test with fakes | No built-in checkpoint/resume or graph view. The stages map one-to-one onto LangGraph nodes, with `interrupt()` for approval, if those are needed |
| One action per incident, attempt limit 1 | Let the model plan several steps | Bounded blast radius; each action is guarded and validated on its own | A genuine second flake escalates instead of retrying. That is acceptable: a human sees it |
| Memory can unlock a re-run for a code change after 2 proven flake fixes | Never re-run when code changed | Learns that some flakes recur on code commits | Could mask a real bug that looks like a known flake; the threshold and the signature match keep it narrow |
| SQLite memory with keyword-overlap signatures | Vector store (Chroma, Pinecone in M3/M6) | Local, deterministic, explainable, no extra service | Weaker fuzzy matching; mitigated by asking the model for a short reusable signature |
| Polling detection | Webhooks from each system | Works on a laptop without inbound connectivity; `handle` already accepts webhook calls | Detection latency up to the poll interval |
| Rollback through Argo CD history | Automatic `git revert` | Fast and reversible; reverting git is out of scope (§8) | Git and cluster drift until a human reverts; a follow-up issue makes this explicit, and auto-sync must be off |
| Slack reactions | Interactive buttons | Outbound calls only; no public endpoint needed | Weaker UX; buttons behind an approval service in production, same `ask()` contract |
| Strict runbook schema | Accept unknown keys | Fails loudly on typos that would weaken safety | A harmless new key needs a code change |
| Logs cut to the last 8,000 chars | Send full logs | Cost, privacy, and errors sit at the end of a log | A root cause early in a long log can be missed; the model can fetch other logs with tools |
| Local JSONL audit file | Append-only store or SIEM | Simple, readable evidence for the demo | Not tamper-evident; in production ship it to WORM storage |
| MTTR measured from agent detection | From the failure's own timestamp | Uses only the agent's own records | Excludes detection latency; use the run's `created_at` in a rollout |

## 6. Adding a new tool: GitLab CI (implemented)

The recipe, which `heal/adapters/gitlab_ci.py` follows:

1. **Adapter on an existing port.** GitLab CI implements `CIProvider` against the GitLab REST API v4.
2. **Wire it in.** `CI_PROVIDER=gitlab` in `heal/context.py` puts it into the CI slot.
3. **Reuse or add tools, detector, runbook actions, preconditions and executors.** For GitLab nothing new was
   needed: the detector, the read tools, `gha_first_attempt`, `gha_commit_safe_or_known_flaky` and the re-run
   action work unchanged. The runbook validator guarantees any new action also gets an executor and a validator.
4. **Offline fakes and tests.** `tests/test_gitlab_adapter.py` fakes the API and proves parity.

| Port method | GitLab API v4 |
|---|---|
| `failed_runs` | `GET /projects/:id/pipelines?status=failed&updated_after=…` |
| `run` | `GET /projects/:id/pipelines/:pid` (+ jobs, for the attempt number) |
| `failed_jobs` | `GET /projects/:id/pipelines/:pid/jobs?scope[]=failed` |
| `job_log` | `GET /projects/:id/jobs/:job_id/trace` |
| `commit` | `GET /projects/:id/repository/commits/:sha` and `…/diff` |
| `rerun_failed_jobs` | `POST /projects/:id/pipelines/:pid/retry` |
| `open_issue` | `GET/POST /projects/:id/issues`, `POST …/issues/:iid/notes` |

The one real design question was the attempt counter: GitLab has no `run_attempt`. Each retry creates a new job and
keeps the old one as retried, so the adapter takes the highest number of instances of any job name
(`include_retried=true`). That comes from GitLab's own records, never from the model, which is what the
first-attempt precondition requires. Parity tests show the unchanged guard allows a docs-only first attempt, denies
a code change, and denies a second retry, exactly as on GitHub.

**A different kind of tool** follows the same steps on another port. Two examples, as designs only (not built):

- **Flux** (`Deployer`): Flux has no history-based rollback API like Argo CD, so `flux_rollback` would suspend the
  Kustomization and pin the previous source revision, with its own precondition that the target is the last good
  revision. The policy differs because the platform differs; the runbook makes that explicit.
- **Dagster** (`Orchestrator`): re-execute a failed run from the failed step, guarded by the same `service_healthy`
  dependency check as the Airflow clear.

## 7. Evidence and observability

| Audit event | Recorded fields |
|---|---|
| `detect` | source, title, mode (dry run or execute), runbook version@hash |
| `analyze` | the full RCA: category, signature, root cause, evidence, proposed action, params, owner, confidence |
| `decide` | action, params, verdict, reason with the live facts checked, runbook version@hash |
| `approval` | action, approved, by whom, channel |
| `remediate` / `validate` | the API call's result; validated health and detail |
| `escalate` | suggested owner, assignee (from the commit), reason, issue link, whether it is the post-rollback follow-up |
| `learn` | outcome and signature |

`python -m heal report --out runtime/report.md` turns these, plus the memory table, into the §9 measures: MTTR,
auto-resolution rate, policy compliance, unauthorized actions (exits 1 if any), time to owner, re-runs avoided,
human "no" respected, and guard denials. In GitHub Actions, `heal.yml` uploads the audit file as a build artifact.

## 8. Limitations and next steps

- **Live validation (28 November 2026, GPT-5.5, Windows 11 + Docker Desktop + kind).** Every §7 scenario ended
  as expected against the live systems: 12 executed incidents, 7 resolved and validated (6 without a human), 5
  escalated with an issue; policy compliance 7/7, zero unauthorized actions, all 3 human "no" answers respected;
  MTTR median 28 s, time to owner median 17 s (n=5). Read-only live guard checks denied a re-run on a code change, an
  out-of-policy action, a rollback on a healthy service, an injected run id, an unreachable Jenkins, and the
  victims' rebuild/clear after the decline. The lab approvals were given through `AUTO_APPROVE` (yes for the
  approved rollback, no for the declined one), so the audit names `AUTO_APPROVE` as the approver. Issue
  assignment was added after the first runs, so the code-defect lab was run again: issue #12 was assigned to the
  commit author 19 s after detection, while issues #8–#11 predate the change. The bad-deploy dry run serves both
  the approved and the declined case, because a dry run never asks for approval. The GitLab adapter is tested
  offline only.
- **Recall uses the incident title.** Recall runs before the investigation and matches the incident title, not
  the failure signature, so in the repeat flake the Jenkins incident recalled the earlier fix but the GitHub one
  matched nothing. Safe (the model can search memory by signature, and the guard's memory rule uses signatures),
  but recall should run again by signature after the analysis.
- **Microsoft Teams** approval is designed (Power Automate adaptive card) but not built.
- **Assignment gaps.** Jenkins and Airflow victims have no commit of their own, so their issues name a suggested
  owner but are not assigned. GitLab issues are not assigned yet: the commits API returns no username, so author
  e-mails would have to be mapped to users first.
- **Shared state.** SQLite memory and the JSONL audit file are per machine; a team rollout needs a shared database
  and tamper-evident audit storage.
- **Model variance.** In the cascade, a model sometimes escalates the Jenkins victim instead of rebuilding it. That
  is safe but conservative; the guard's verdicts are deterministic for the same live state.
- **Tracing.** Add OpenTelemetry or Langfuse spans per model turn and tool call (M9) to see cost and latency per
  incident.
- **Naming.** The CI slot keeps historical `github`/`gha_*` names even when GitLab fills it.

## 9. Deliverables map

| Deliverable | Where |
|---|---|
| D1 Working agent | `heal/` (live adapters in `heal/adapters/`) |
| D2 Runbook | `heal/runbook.yaml`, validated by `python -m heal runbook` |
| D3 Scenario demo | Live run of Labs A, B, C, C2 and D, dry run then `--execute` ([LEARNER_GUIDE.md](LEARNER_GUIDE.md)) |
| D4 Automated tests | `tests/` (82 offline tests) |
| D5 Audit evidence | `runtime/audit.jsonl`, `runtime/heal.db`, `python -m heal report --out runtime/report.md` |
| D6 Design write-up | this document |
