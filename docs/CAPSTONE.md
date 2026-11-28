# Capstone additions to the reference agent

The reference agent (`heal/`) already runs the full loop: detect, recall, investigate, guard, approve, execute,
validate, learn or escalate. This branch adds what the capstone brief asks for but the reference leaves open, and
hardens the guard where a mistake would weaken safety without anyone noticing.

| # | Addition | Capstone requirement it serves | Files |
|---|---|---|---|
| 1 | Versioned runbook, validated at start-up | §8 "allow-list only", "versioned runbook"; platform teams edit config, not code | `heal/runbook.yaml`, `heal/policy.py` |
| 2 | Parameter type and format checks in the guard | §8 live preconditions; §3.5 injected or invented actions | `heal/policy.py` |
| 3 | Slack approval with a default of "no" | §8 "approvals can be connected to Slack or Microsoft Teams" | `heal/approval.py` |
| 4 | Escalations and approver identity in the audit trail; issues assigned to the commit author | §6 objectives 6–7, §7 code defect, §9 "time to owner" | `heal/workflow.py`, `heal/adapters/github_actions.py` |
| 5 | Success-criteria report | §9 success criteria, D5 audit evidence | `heal/report.py` |
| 6 | GitLab CI adapter | §6 objective 8 (pluggable adapters), D6 "how a new tool would be added" | `heal/adapters/gitlab_ci.py` |
| 7 | Redaction of newer secret formats | §8 data protection | `heal/redact.py` |
| 8 | 65 new offline tests (82 in total) | D4 | `tests/test_capstone_safety.py`, `tests/test_gitlab_adapter.py` |

## 1. Versioned runbook, validated at start-up

`runbook.yaml` now carries `version`, `owner` and a `changelog`. When `heal.policy` loads, `load_runbook()`
validates the file and **the agent refuses to start** if anything is wrong:

- unknown top-level or action keys (a typo such as `preconditons` would otherwise silently drop every precondition)
- a precondition that names an unknown check, or passes an argument the check does not accept
  (`max_age_minute: 240` would otherwise be swallowed by `**_` and the default used instead)
- a medium- or high-risk action with `mode: auto` (only low risk may run without a human)
- an action with no preconditions, or with no executor/validator in `heal/actions.py`
- duplicate ids, unknown systems, risks or parameters, `max_attempts` outside 1 to 3, and a missing `version`

Every `detect` and `decide` record in `runtime/audit.jsonl` carries `runbook: "<version>@<sha256[:12]>"`, so an
auditor can tell exactly which policy allowed an action. `HEAL_RUNBOOK=<path>` loads a runbook kept outside the
code (for example in a platform team's config repo). Check one without touching any system: `python -m heal runbook`.

**Trade-off:** strict validation means a harmless new key needs a code change to `ACTION_KEYS`. That is
deliberate: for a safety policy, failing loudly is cheaper than failing open.

## 2. Parameter checks

The model's tool schema asks for integer ids, but the guard no longer trusts that. `run_id`, `build_number` and
`history_id` must be non-negative integers (booleans refused), and `dag_run_id` must match
`^[A-Za-z0-9_:+.\-]{1,250}$`, which accepts real Airflow ids such as `manual__2026-11-28T10:15:00+00:00` and refuses
`../`, spaces and shell characters.

## 3. Slack approval

`APPROVAL_CHANNEL=slack` posts the request to a channel and polls for reactions:

- ✅ / 👍 approves, ❌ / 👎 declines; skin-tone variants count
- any "no" from an allowed approver wins over any "yes"; the bot's own reactions are ignored
- `SLACK_APPROVERS` (user IDs) limits who may answer; empty means anyone in the channel
- no answer within `APPROVAL_TIMEOUT`, Slack unreachable, or a misconfiguration all mean **no**
- the request text is redacted and escaped (`<!channel>` from a log cannot ping everyone)
- the decision and who made it go to the thread and to the audit trail (`by`, `channel`)

**Why reactions, not buttons:** interactive buttons need Slack to call back a public HTTPS endpoint, which a laptop
or a kind cluster does not have. Reactions need outbound calls only (bot scopes `chat:write`, `reactions:read`).
In production, buttons behind an approval service would be nicer; the `ask()` contract stays the same.
**Microsoft Teams:** the same shape through a Power Automate "post adaptive card and wait for a response" flow,
one more class with an `ask()` method. Not built here.

Set-up (a personal or free Slack workspace): create an app at api.slack.com/apps, add the bot scopes `chat:write`
and `reactions:read`, install it, copy the `xoxb-` token into `SLACK_BOT_TOKEN`, invite the bot to the channel
(`/invite @yourbot`) and put the channel ID in `SLACK_APPROVAL_CHANNEL`. `AUTO_APPROVE`, if set, still wins.

## 4. Audit trail completeness

The reference recorded the decision and action but not the escalation itself. The workflow now writes an
`escalate` event (owner, assignee, reason, the issue link, and whether it is the post-rollback follow-up), and
`approval` events include the action, who answered and through which channel.

**Issues go to the commit author.** The reference only named a "suggested owner" in the issue text, and that name
is written by the model, so a log or commit message could steer it. The workflow now reads the commit behind the
incident from GitHub itself (the run's commit for a CI failure, the deployed revision for a bad deploy and its
follow-up) and assigns the issue to that commit's GitHub account. The adapter only assigns a well-formed login
that GitHub confirms as assignable (`GET /repos/:repo/assignees/:login` = 204), and a failed assignment never stops
the escalation. Jenkins and Airflow victims have no commit of their own, so their issues are not assigned. GitLab
issues are not assigned yet, because GitLab's commits API returns no username. The §9 report shows how many owner
issues were assigned.

## 5. Success-criteria report

`python -m heal report [--out runtime/report.md] [--json]` reads only `runtime/audit.jsonl` and `runtime/heal.db`.
It re-derives compliance from the raw events rather than trusting the agent: an executed action is compliant only
if, in the same run and before it, the guard allowed that action, and, for approval-mode actions, a human approved
it after that verdict. Anything else is counted as an **unauthorized action** and the command exits 1, so it can
gate a pipeline. It reports MTTR (agent detection to validated green), auto-resolution rate, policy compliance,
time to owner, re-runs the agent did instead of a human, whether every human "no" was respected, guard denials,
and the memory table of which fix resolved which signature.

**Limit:** MTTR starts when the agent detects a failure, not when the failure happened. In a real rollout, use the
CI run's own `created_at` to include detection latency.

## 6. GitLab CI adapter

`heal/adapters/gitlab_ci.py` implements the `CIProvider` port against GitLab REST API v4. With `CI_PROVIDER=gitlab`
it fills the agent's CI slot, so the detector, the read tools, the guard checks and the re-run action are reused
unchanged; the parity tests prove the guard reaches the same verdicts. GitLab has no `run_attempt`, so the adapter
derives it from GitLab's own record of retried jobs (`include_retried=true`), never from the model.

Steps taken, which are the recipe for any new tool: (1) write the adapter against the port, (2) build it in
`heal/context.py`, (3) reuse or add read tools, a detector, runbook actions, preconditions and executors,
(4) add offline fakes and tests.

**Limits:** tested offline against GitLab's documented response shapes, not a live GitLab. The CI slot keeps its
historical names (`github` source, `gha_*` tool and action names), which is a naming wart, not a behavior one.

## Running it

```
pytest tests                      82 offline tests, no network
python -m heal runbook            validate the runbook and print the allow-list
python -m heal doctor             now also shows the runbook version
python -m heal report --out runtime/report.md
```

**Do not run `python infra/update.py` on this branch.** It resets files to the trainer's `main` and would discard
these changes (it asks before discarding edits; answer no). Pull trainer updates with a normal `git merge` instead.
