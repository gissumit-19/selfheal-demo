"""
python -m heal doctor                         check every configured system is reachable
python -m heal scan   [--execute]             find failures in all systems and handle each one
python -m heal watch  [--execute] [--every N] scan forever (a poller / daemon)
python -m heal handle --source S --ref R [--execute]
                                              one incident, e.g. from a pipeline's on-failure step
python -m heal runbook                        validate the runbook and list the allowed actions (offline)
python -m heal report [--out FILE] [--json]   success measures from the audit trail and memory (offline)

Without --execute nothing is changed: the agent investigates and shows what the guard would allow.
An invalid runbook stops every command except `report`: the agent never runs with a weakened policy.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

from heal.config import SETTINGS
from heal.context import build_context


import os as _os
UPSTREAM = _os.getenv("HEAL_UPSTREAM", "https://github.com/pravinmenghani1/selfheal-demo.git")


def update_notice() -> str:
    """One quick check: is there a newer version of the lab? Never fails the run."""
    import subprocess
    from heal.config import ROOT
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True, timeout=5).stdout.strip()
        latest = subprocess.run(["git", "ls-remote", UPSTREAM, "refs/heads/main"], cwd=ROOT, capture_output=True,
                                text=True, timeout=8).stdout.split()[:1]
        known = subprocess.run(["git", "cat-file", "-e", f"{latest[0]}^{{commit}}"], cwd=ROOT, capture_output=True,
                               timeout=5).returncode == 0 if latest else True
        behind = latest and latest[0] != head and not (known and subprocess.run(
            ["git", "merge-base", "--is-ancestor", latest[0], head], cwd=ROOT, capture_output=True, timeout=5).returncode == 0)
        return "  ** A newer version of the lab is available: run  python infra/update.py **" if behind else ""
    except Exception:
        return ""


def banner(ctx, execute: bool) -> None:
    up = [n for n in ("github", "jenkins", "argocd", "airflow", "service") if getattr(ctx, n)]
    print("=" * 78)
    model = SETTINGS.model if SETTINGS.provider == "anthropic" else SETTINGS.openai_model
    print(f"self-healing agent  model={SETTINGS.provider}:{model}  mode={'EXECUTE' if execute else 'DRY RUN'}")
    print(f"connected: {', '.join(up) or 'nothing'}")
    for n, why in ctx.errors.items():
        print(f"  not connected: {n} ({why})")
    if notice := update_notice():
        print(notice)
    print("=" * 78)


def load_policy():
    """Import the guard, which validates the runbook. A malformed runbook stops the agent here."""
    try:
        from heal import policy
    except ValueError as e:
        if type(e).__name__ == "RunbookError":
            raise SystemExit(f"STOPPED: {e}") from None
        raise
    return policy


def runbook_cmd() -> int:
    p = load_policy()
    print(f"runbook {p.RUNBOOK_PATH}\n  version {p.RUNBOOK_VERSION}  sha256 {p.RUNBOOK_SHA}  status VALID\n")
    print(f"  {'id':<11}{'action':<24}{'system':<9}{'risk':<8}{'mode':<10}{'max':<5}preconditions")
    for name, r in p.RUNBOOK.items():
        pres = ", ".join(pre["check"] + "".join(f"({k}={v})" for k, v in pre.items() if k != "check")
                         for pre in r["preconditions"])
        print(f"  {r['id']:<11}{name:<24}{r['system']:<9}{r['risk']:<8}{r['mode']:<10}{r['max_attempts']:<5}{pres}")
    print("\n  Anything not listed here is denied. Medium/high risk always waits for a human.")
    return 0


def report_cmd(out: str | None, as_json: bool) -> int:
    import json
    from pathlib import Path

    from heal.report import build_report, render_markdown

    r = build_report(SETTINGS.runtime_dir / "audit.jsonl", SETTINGS.runtime_dir / "heal.db")
    text = json.dumps(r, indent=2, default=str) if as_json else render_markdown(r)
    if out:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(text, encoding="utf-8")
        print(f"report written to {out}")
    else:
        print(text)
    return 1 if r["metrics"]["unauthorized_actions"] else 0


def doctor() -> int:
    p = load_policy()
    print(f"  {'runbook':<8} OK   version {p.RUNBOOK_VERSION} ({len(p.RUNBOOK)} actions, sha256 {p.RUNBOOK_SHA})")
    ctx = build_context(SETTINGS)
    checks = {
        "github": lambda: f"{len(ctx.github.failed_runs(SETTINGS.lookback_hours))} failed run(s) of {getattr(ctx.github, 'workflow', SETTINGS.github_workflow)} in {getattr(ctx.github, 'repo', SETTINGS.github_repo)} ({getattr(ctx.github, 'label', 'GitHub Actions')})",
        "jenkins": lambda: f"{len(ctx.jenkins.failed_builds(SETTINGS.lookback_hours))} failed build(s) of {SETTINGS.jenkins_job}",
        "argocd": lambda: (lambda a: f"{a['app']}: {a['health']}/{a['sync']} rev {a['revision']}, auto-sync {'ON (rollback will be refused)' if a['auto_sync'] else 'off'}")(ctx.argocd.app()),
        "airflow": lambda: f"{len(ctx.airflow.failed_runs(SETTINGS.lookback_hours))} failed run(s) of {SETTINGS.airflow_dag}",
        "service": lambda: (lambda p: f"{'HEALTHY' if p['healthy'] else 'UNHEALTHY'} {p}")(ctx.service.probe()),
    }
    bad = 0
    for name, fn in checks.items():
        if getattr(ctx, name) is None:
            print(f"  {name:<8} --   {ctx.errors.get(name, 'not requested in HEAL_SOURCES')}")
            continue
        try:
            print(f"  {name:<8} OK   {fn()}")
        except Exception as e:
            bad += 1
            print(f"  {name:<8} FAIL {type(e).__name__}: {e}")
    if SETTINGS.provider == "anthropic":
        has_key = bool(os.getenv("ANTHROPIC_API_KEY") or os.getenv("ANTHROPIC_AUTH_TOKEN"))
        print(f"  {'model':<8} {'OK  ' if has_key else '??  '} anthropic:{SETTINGS.model} "
              f"({'API key set' if has_key else 'no ANTHROPIC_API_KEY; relying on an `ant auth login` profile if any'})")
    elif SETTINGS.provider == "openai":
        print(f"  {'model':<8} OK   openai:{SETTINGS.openai_model}" + (f" via {SETTINGS.openai_base_url}" if SETTINGS.openai_base_url else ""))
    else:
        bad += 1
        print(f"  {'model':<8} FAIL no ANTHROPIC_API_KEY or OPENAI_API_KEY set")
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(prog="python -m heal", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["doctor", "scan", "watch", "handle", "runbook", "report"])
    ap.add_argument("--execute", action="store_true", help="actually run approved actions and open tickets")
    ap.add_argument("--source", choices=["deploy", "github", "jenkins", "airflow"])
    ap.add_argument("--ref", help="run id / build number / dag_run_id")
    ap.add_argument("--sources", help="comma list, overrides HEAL_SOURCES")
    ap.add_argument("--every", type=int, default=60, help="watch interval, seconds")
    ap.add_argument("--out", help="report: write to this file instead of the screen")
    ap.add_argument("--json", action="store_true", help="report: JSON instead of Markdown")
    a = ap.parse_args()
    if a.sources:
        SETTINGS.sources = [s.strip() for s in a.sources.split(",")]
    if a.command == "report":
        return report_cmd(a.out, a.json)
    if a.command == "runbook":
        return runbook_cmd()
    if a.command == "doctor":
        return doctor()

    load_policy()
    from heal.agent import LLM
    from heal.detect import detect_all, incident_for
    from heal.workflow import handle

    ctx = build_context(SETTINGS)
    banner(ctx, a.execute)
    llm = LLM(SETTINGS)

    if a.command == "handle":
        if not (a.source and a.ref) and a.source != "deploy":
            ap.error("handle needs --source and --ref")
        inc = incident_for(ctx, a.source, a.ref or "")
        if a.execute and ctx.memory.is_processed(inc.key):
            print(f"{inc.key} was already handled")
            return 0
        outcome = handle(ctx, llm, inc, a.execute)
        return 0 if outcome in ("resolved", "dry_run") else 2

    while True:
        incidents = detect_all(ctx, SETTINGS.sources)
        print(f"\n{len(incidents)} new incident(s)")
        results = [(i.key, handle(ctx, llm, i, a.execute)) for i in incidents]
        if results:
            print("\nSUMMARY")
            for key, outcome in results:
                print(f"  {outcome.upper():<10} {key}")
            print(f"  audit trail: {ctx.memory.audit_path}")
        if a.command == "scan":
            return 0
        time.sleep(a.every)


if __name__ == "__main__":
    sys.exit(main())
