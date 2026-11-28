"""
python -m heal report [--out runtime/report.md] [--json]

Turns the audit trail (runtime/audit.jsonl) and memory (runtime/heal.db) into the success measures of the
capstone (Section 9): MTTR, auto-resolution rate, policy compliance, unauthorized actions, time to owner and
manual re-runs avoided. Read-only: it never contacts a system or a model.

Each call of the workflow for an incident is one "session" in the audit trail; it starts at a `detect`
event. Policy compliance is re-derived from the raw events, not trusted from the agent: an executed action
counts as compliant only if, in the same session and before it, the guard allowed that same action, and,
when the guard required approval, a human approved it after that verdict.
"""
from __future__ import annotations

import json
import sqlite3
import statistics
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

RERUN_ACTIONS = {"gha_rerun_failed_jobs", "jenkins_rebuild", "airflow_clear_failed"}


def _ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def read_audit(path: Path) -> list[dict]:
    if not path.exists():
        return []
    events = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                events.append({"step": "corrupt", "line": n, "incident": "?", "ts": ""})
    return events


def sessions(events: list[dict]) -> list[dict]:
    """Group events per incident, split at each `detect` (one workflow run each)."""
    per_incident: dict[str, list[dict]] = defaultdict(list)
    for e in events:
        if e.get("step") == "corrupt":
            continue
        per_incident[e.get("incident", "?")].append(e)
    out = []
    for key, evs in per_incident.items():
        current: list[dict] = []
        for e in evs:
            if e["step"] == "detect" and current:
                out.append(_session(key, current))
                current = []
            current.append(e)
        if current:
            out.append(_session(key, current))
    return sorted(out, key=lambda s: s["started"] or "")


def _session(key: str, evs: list[dict]) -> dict:
    first = {}
    for e in evs:
        first.setdefault(e["step"], e)
    detect, learn, analyze = first.get("detect", {}), next((e for e in reversed(evs) if e["step"] == "learn"), {}), \
        first.get("analyze", {})
    outcome = learn.get("outcome", "incomplete")
    mode = detect.get("mode") or ("dry_run" if outcome == "dry_run" else "execute")
    t0 = _ts(detect["ts"]) if detect.get("ts") else None

    def secs(e: dict | None) -> float | None:
        return (_ts(e["ts"]) - t0).total_seconds() if (e and t0) else None

    green = next((e for e in evs if e["step"] == "validate" and e.get("healthy")), None)
    owner_issue = next((e for e in evs if e["step"] == "escalate" and not e.get("follow_up")
                        and "issue" in str(e.get("result", ""))), None)
    approvals = [e for e in evs if e["step"] == "approval"]
    decides = [e for e in evs if e["step"] == "decide"]
    remediations, violations = [], []
    for i, e in enumerate(evs):
        if e["step"] != "remediate":
            continue
        ok, why = _compliant(evs[:i], e.get("action"))
        remediations.append({"action": e.get("action"), "result": e.get("result"), "compliant": ok, "why": why})
        if not ok:
            violations.append({"incident": key, "action": e.get("action"), "ts": e.get("ts"), "why": why})
    validated_reruns = sum(1 for r in remediations if r["action"] in RERUN_ACTIONS) if green else 0
    return {
        "incident": key, "source": detect.get("source", key.split(":")[0]), "title": detect.get("title", ""),
        "started": detect.get("ts", evs[0].get("ts", "")), "mode": mode, "outcome": outcome,
        "category": analyze.get("category", ""), "signature": analyze.get("signature", learn.get("signature", "")),
        "proposed": analyze.get("proposed_action", ""), "confidence": analyze.get("confidence", ""),
        "verdicts": [f"{d.get('action')}:{d.get('verdict')}" for d in decides],
        "denials": [d.get("action") for d in decides if d.get("verdict") == "deny"],
        "approvals": [{"approved": bool(a.get("approved")), "by": a.get("by", "unknown"),
                       "channel": a.get("channel", "unknown"), "action": a.get("action")} for a in approvals],
        "remediations": remediations, "violations": violations, "validated_reruns": validated_reruns,
        "seconds_to_green": secs(green) if outcome == "resolved" else None,
        "seconds_to_owner": secs(owner_issue), "issue": (owner_issue or {}).get("result", ""),
        "assignee": (owner_issue or {}).get("assignee", ""),
        "runbook": detect.get("runbook", ""),
        "declines_respected": _declines_respected(evs),
    }


def _compliant(before: list[dict], action: str | None) -> tuple[bool, str]:
    verdict = next((e for e in reversed(before) if e["step"] == "decide" and e.get("action") == action), None)
    if verdict is None:
        return False, "no guard decision for this action before it ran"
    if verdict.get("verdict") == "auto":
        return True, "guard: auto"
    if verdict.get("verdict") == "approval":
        idx = before.index(verdict)
        approved = any(e["step"] == "approval" and e.get("approved") for e in before[idx + 1:])
        return (True, "guard: approval, human approved") if approved else (False, "approval required but not given")
    return False, f"guard verdict was {verdict.get('verdict')}"


def _declines_respected(evs: list[dict]) -> list[bool]:
    """For each 'no' from a human: True if the declined action was never executed afterwards in the session."""
    out = []
    for i, e in enumerate(evs):
        if e["step"] == "approval" and not e.get("approved"):
            declined = e.get("action") or next((d.get("action") for d in reversed(evs[:i]) if d["step"] == "decide"), None)
            out.append(not any(x["step"] == "remediate" and x.get("action") == declined for x in evs[i + 1:]))
    return out


def memory_rows(db_path: Path) -> list[dict]:
    if not db_path.exists():
        return []
    db = sqlite3.connect(db_path)
    try:
        rows = db.execute("SELECT signature, action, outcome, COUNT(*), MAX(ts) FROM history "
                          "GROUP BY signature, action, outcome ORDER BY MAX(ts) DESC").fetchall()
    finally:
        db.close()
    return [dict(zip(("signature", "action", "outcome", "count", "last"), r)) for r in rows]


def build_report(audit_path: Path, db_path: Path) -> dict:
    events = read_audit(audit_path)
    ss = sessions(events)
    ex = [s for s in ss if s["mode"] == "execute" and s["outcome"] != "incomplete"]
    resolved = [s for s in ex if s["outcome"] == "resolved"]
    auto_resolved = [s for s in resolved if not s["approvals"]]
    rems = [r for s in ex for r in s["remediations"]]
    compliant = [r for r in rems if r["compliant"]]
    ttg = [s["seconds_to_green"] for s in resolved if s["seconds_to_green"] is not None]
    tto = [s["seconds_to_owner"] for s in ex if s["seconds_to_owner"] is not None]
    declines = [d for s in ex for d in s["declines_respected"]]
    return {
        "audit_path": str(audit_path), "events": len(events), "corrupt_lines": sum(e["step"] == "corrupt" for e in events),
        "incidents": len({s["incident"] for s in ss}), "sessions": len(ss),
        "dry_run_sessions": sum(s["mode"] == "dry_run" for s in ss), "executed_sessions": len(ex),
        "runbook_versions": sorted({s["runbook"] for s in ss if s["runbook"]}),
        "metrics": {
            "mttr_seconds": _stats(ttg),
            "resolved": len(resolved), "auto_resolved": len(auto_resolved),
            "escalated": sum(s["outcome"] == "escalated" for s in ex),
            "auto_resolution_rate": _rate(len(auto_resolved), len(ex)),
            "resolution_rate": _rate(len(resolved), len(ex)),
            "executed_actions": len(rems), "compliant_actions": len(compliant),
            "policy_compliance": _rate(len(compliant), len(rems)),
            "unauthorized_actions": len(rems) - len(compliant),
            "time_to_owner_seconds": _stats(tto),
            "owner_issues": len(tto),
            "assigned_to_commit_author": sum(1 for s in ex if s["seconds_to_owner"] is not None and s["assignee"]),
            "manual_reruns_avoided": sum(s["validated_reruns"] for s in ex),
            "human_declines": len(declines), "declines_respected": sum(declines),
            "guard_denials": dict(Counter(a for s in ss for a in s["denials"])),
        },
        "violations": [v for s in ex for v in s["violations"]],
        "sessions_detail": ss, "memory": memory_rows(db_path),
    }


def _rate(n: int, d: int) -> dict:
    return {"n": n, "of": d, "pct": round(100 * n / d, 1) if d else None}


def _stats(xs: list[float]) -> dict:
    if not xs:
        return {"n": 0}
    return {"n": len(xs), "median": round(statistics.median(xs), 1), "mean": round(statistics.fmean(xs), 1),
            "max": round(max(xs), 1)}


def _dur(s: float | None) -> str:
    if s is None:
        return "-"
    s = int(round(s))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def _fmt_rate(r: dict) -> str:
    return "n/a (none)" if r["pct"] is None else f"{r['n']}/{r['of']} ({r['pct']}%)"


def _fmt_stats(st: dict) -> str:
    if not st["n"]:
        return "n/a (none yet)"
    return f"median {_dur(st['median'])}, mean {_dur(st['mean'])}, max {_dur(st['max'])} (n={st['n']})"


def render_markdown(r: dict) -> str:
    m = r["metrics"]
    denials = ", ".join(f"{a} {n}" for a, n in sorted(m["guard_denials"].items())) or "none"
    lines = [
        "# Self-healing agent: evidence report", "",
        f"- Audit trail: `{r['audit_path']}`: {r['events']} events, {r['incidents']} incident(s), {r['sessions']} "
        f"run(s) ({r['dry_run_sessions']} dry run, {r['executed_sessions']} executed)"
        + (f", **{r['corrupt_lines']} unreadable line(s)**" if r["corrupt_lines"] else ""),
        f"- Runbook version(s) in force: {', '.join(r['runbook_versions']) or ('no runs yet' if not r['sessions'] else 'not recorded (older audit format)')}", "",
        "## Success criteria (capstone Section 9)", "",
        "| Measure | Result | How it is measured |", "|---|---|---|",
        f"| MTTR for routine failures | {_fmt_stats(m['mttr_seconds'])} | agent detection to a validated green result |",
        f"| Auto-resolution rate | {_fmt_rate(m['auto_resolution_rate'])} | executed incidents resolved and validated with no human step |",
        f"| Resolved incl. approved actions | {_fmt_rate(m['resolution_rate'])} | adds medium-risk fixes a human approved |",
        f"| Policy compliance | {_fmt_rate(m['policy_compliance'])} | executed actions preceded by an allowing guard verdict (+ approval when required) |",
        f"| Unauthorized actions | **{m['unauthorized_actions']}** | executed actions that fail the check above (target: zero) |",
        f"| Time to owner | {_fmt_stats(m['time_to_owner_seconds'])}; {m['assigned_to_commit_author']}/{m['owner_issues']} "
        f"assigned to the commit author | detection to an issue with the diagnosis; assigned when the failure has a "
        f"commit whose author GitHub can assign |",
        f"| Manual re-runs avoided | {m['manual_reruns_avoided']} | validated re-runs, rebuilds and task clears the agent did |",
        f"| Human \"no\" respected | {m['declines_respected']}/{m['human_declines']} | declined action never executed afterwards |",
        f"| Guard denials | {sum(m['guard_denials'].values())} ({denials}) | proposals the guard refused |", "",
    ]
    if r["violations"]:
        lines += ["## Policy violations", "", *(f"- `{v['incident']}` {v['action']} at {v['ts']}: {v['why']}"
                                                 for v in r["violations"]), ""]
    lines += ["## Incidents", "", "| Started (UTC) | Incident | Mode | Category | Proposed | Guard | Approval | Outcome | Time |",
              "|---|---|---|---|---|---|---|---|---|"]
    for s in r["sessions_detail"]:
        appr = "; ".join(f"{'yes' if a['approved'] else 'no'} by {a['by']} ({a['channel']})" for a in s["approvals"]) or "-"
        t = s["seconds_to_green"] if s["outcome"] == "resolved" else s["seconds_to_owner"]
        lines.append(f"| {s['started'][:19].replace('T', ' ')} | `{s['incident']}` | {s['mode']} | {s['category'] or '-'} | "
                     f"{s['proposed'] or '-'} | {', '.join(s['verdicts']) or '-'} | {appr} | **{s['outcome']}** | {_dur(t)} |")
    lines += ["", "## Memory: which fix resolved which failure signature", ""]
    if r["memory"]:
        lines += ["| Signature | Action | Outcome | Times | Last |", "|---|---|---|---|---|",
                  *(f"| {x['signature']} | {x['action']} | {x['outcome']} | {x['count']} | {x['last'][:19].replace('T', ' ')} |"
                    for x in r["memory"])]
    else:
        lines.append("No memory records yet (memory is only written by `--execute` runs).")
    return "\n".join(lines) + "\n"
