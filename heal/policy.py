"""
The guard between the model and the platforms. The model PROPOSES; this code DECIDES:

  allow-list     only actions in runbook.yaml exist
  params         every required parameter must be present
  attempt limit  per incident, from durable memory AND the platform's own counters
  preconditions  live checks against the real systems (never the model's word)
  approval       medium-risk actions always wait for a human

The runbook itself is validated when this module loads (see load_runbook): a malformed runbook
stops the agent before it can act, instead of silently weakening a precondition.
"""
from __future__ import annotations

import hashlib
import inspect
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import yaml

RUNBOOK_PATH = Path(os.getenv("HEAL_RUNBOOK", "").strip() or Path(__file__).parent / "runbook.yaml")

CODE_EXT = (".py", ".js", ".ts", ".go", ".java", ".kt", ".rb", ".rs", ".cs", ".groovy", ".scala", ".sh")
CODE_FILES = ("Jenkinsfile", "Dockerfile", "requirements.txt", "package.json", "go.mod", "pom.xml")


@dataclass
class Decision:
    verdict: str      # auto | approval | deny
    reason: str


Check = Callable[..., "tuple[bool, str]"]
CHECKS: dict[str, Check] = {}


def check(name: str):
    def register(fn: Check) -> Check:
        CHECKS[name] = fn
        return fn
    return register


def _need(adapter, name: str):
    if adapter is None:
        raise LookupError(f"{name} is not configured/reachable, so this cannot be verified")
    return adapter


def is_code_change(files: list[str]) -> list[str]:
    return [f for f in files if f.endswith(CODE_EXT) or f.rsplit("/", 1)[-1] in CODE_FILES]


# ---------------------------------------------------------------- checks (live state)
@check("gha_first_attempt")
def _gha_first_attempt(ctx, p, signature, **_):
    run = _need(ctx.github, "GitHub").run(p["run_id"])
    return run["run_attempt"] == 1, f"run {p['run_id']} is on attempt {run['run_attempt']} (GitHub's own counter)"


@check("gha_commit_safe_or_known_flaky")
def _gha_commit_safe(ctx, p, signature, min_resolved_reruns=2, **_):
    gh = _need(ctx.github, "GitHub")
    commit = gh.commit(gh.run(p["run_id"])["sha"])
    code = is_code_change(commit["files"])
    if not code:
        return True, f"commit {commit['sha']} changed no code ({', '.join(commit['files'][:4]) or 'no files'})"
    proven = ctx.memory.resolved_count(signature, "gha_rerun_failed_jobs")
    if proven >= min_resolved_reruns:
        return True, f"commit changed code, but memory shows a re-run fixed '{signature}' {proven}x"
    return False, f"commit {commit['sha']} changed code ({', '.join(code[:4])}); a re-run could hide a real bug"


@check("jenkins_not_agent_rebuild")
def _jenkins_not_agent(ctx, p, signature, **_):
    b = _need(ctx.jenkins, "Jenkins").build(p["build_number"])
    by = b["params"].get("TRIGGERED_BY", "user")
    return by != "heal-agent", f"build #{p['build_number']} was started by {by}"


@check("service_healthy")
def _service_healthy(ctx, p, signature, **_):
    pr = _need(ctx.service, "the service probe").probe()
    return pr["healthy"], _probe_text(pr)


@check("service_unhealthy")
def _service_unhealthy(ctx, p, signature, **_):
    pr = _need(ctx.service, "the service probe").probe()
    return not pr["healthy"], _probe_text(pr)


@check("argocd_target_is_previous")
def _argocd_previous(ctx, p, signature, **_):
    app = _need(ctx.argocd, "Argo CD").app()
    h = app["history"]
    if len(h) < 2:
        return False, "no earlier Argo CD history entry to roll back to"
    prev = h[-2]
    ok = p["history_id"] == prev["id"] and prev["revision"] != app["revision"]
    return ok, f"target history id {p['history_id']} vs previous good id {prev['id']} (rev {prev['revision']}); current rev {app['revision']}"


@check("argocd_recent_deploy")
def _argocd_recent(ctx, p, signature, max_age_minutes=240, **_):
    app = _need(ctx.argocd, "Argo CD").app()
    age = ctx.argocd.minutes_since(app["history"][-1]["deployed_at"]) if app["history"] else 1e9
    return age <= max_age_minutes, f"last sync {age:.0f} min ago (limit {max_age_minutes})"


@check("airflow_run_failed")
def _airflow_failed(ctx, p, signature, **_):
    state = _need(ctx.airflow, "Airflow").run_state(p["dag_run_id"])
    return state == "failed", f"DAG run {p['dag_run_id']} is {state}"


def _probe_text(pr: dict) -> str:
    if not pr.get("reachable", True):
        return pr["detail"]
    return f"service {pr['version']}: errors {pr['error_rate_pct']}%, p95 {pr['p95_ms']} ms ({pr['budget']})"


# ---------------------------------------------------------------- the runbook (validated config)
class RunbookError(ValueError):
    """The runbook is malformed. The agent refuses to start rather than run with a weakened policy."""


SYSTEMS = {"github", "jenkins", "argocd", "airflow"}
RISKS = {"low", "medium", "high"}
MODES = {"auto", "approval"}
ACTION_KEYS = {"id", "system", "risk", "mode", "max_attempts", "params", "when", "preconditions"}
TOP_KEYS = {"version", "owner", "changelog", "actions"}
# Types the guard accepts for each parameter. The model's tool schema already asks for these, but the
# guard does not trust the model: a run id like "1; rm -rf /" or a dag_run_id with "/" is refused.
PARAM_TYPES: dict[str, type] = {"run_id": int, "build_number": int, "history_id": int, "dag_run_id": str}
SAFE_ID = re.compile(r"^[A-Za-z0-9_:+.\-]{1,250}$")


def _check_args(fn: Check) -> set[str]:
    """Keyword arguments a check accepts from the runbook (everything except ctx, p, signature, **_)."""
    return {n for n, prm in inspect.signature(fn).parameters.items()
            if n not in ("ctx", "p", "signature") and prm.kind is not inspect.Parameter.VAR_KEYWORD}


def validate_runbook(doc: object) -> list[str]:
    """Every problem in a parsed runbook, as readable lines. An empty list means it is valid."""
    from heal.actions import SUPPORTED                 # actions that have an executor AND a validator

    if not isinstance(doc, dict):
        return ["the runbook must be a YAML mapping with 'version' and 'actions'"]
    errs = [f"unknown top-level key '{k}' (allowed: {', '.join(sorted(TOP_KEYS))})" for k in doc if k not in TOP_KEYS]
    if not str(doc.get("version", "")).strip():
        errs.append("missing 'version': every runbook change must be versioned")
    actions = doc.get("actions")
    if not isinstance(actions, dict) or not actions:
        return errs + ["'actions' must be a non-empty mapping"]
    seen_ids: dict[str, str] = {}
    for name, rule in actions.items():
        where = f"action '{name}'"
        if not isinstance(rule, dict):
            errs.append(f"{where}: must be a mapping")
            continue
        errs += [f"{where}: unknown key '{k}' (typo?)" for k in rule if k not in ACTION_KEYS]
        errs += [f"{where}: missing '{k}'" for k in sorted(ACTION_KEYS - {"preconditions"}) if k not in rule]
        if name not in SUPPORTED:
            errs.append(f"{where}: no executor/validator in heal/actions.py")
        rid = rule.get("id")
        if rid in seen_ids:
            errs.append(f"{where}: id {rid} is already used by '{seen_ids[rid]}'")
        seen_ids[rid] = name
        if rule.get("system") not in SYSTEMS:
            errs.append(f"{where}: system must be one of {sorted(SYSTEMS)}")
        risk, mode = rule.get("risk"), rule.get("mode")
        if risk not in RISKS:
            errs.append(f"{where}: risk must be one of {sorted(RISKS)}")
        if mode not in MODES:
            errs.append(f"{where}: mode must be one of {sorted(MODES)}")
        if risk in ("medium", "high") and mode != "approval":
            errs.append(f"{where}: {risk}-risk actions must use mode 'approval' (a human must approve them)")
        ma = rule.get("max_attempts")
        if not isinstance(ma, int) or isinstance(ma, bool) or not 1 <= ma <= 3:
            errs.append(f"{where}: max_attempts must be an integer from 1 to 3")
        params = rule.get("params")
        if not isinstance(params, list) or not all(p in PARAM_TYPES for p in params):
            errs.append(f"{where}: params must be a list drawn from {sorted(PARAM_TYPES)}")
        pres = rule.get("preconditions") or []
        if not pres:
            errs.append(f"{where}: needs at least one live precondition (no unconditional actions)")
        for i, pre in enumerate(pres, 1):
            if not isinstance(pre, dict) or "check" not in pre:
                errs.append(f"{where}: precondition {i} must be a mapping with a 'check'")
                continue
            fn = CHECKS.get(pre["check"])
            if fn is None:
                errs.append(f"{where}: precondition {i} names unknown check '{pre['check']}' "
                            f"(known: {', '.join(sorted(CHECKS))})")
                continue
            bad = [k for k in pre if k != "check" and k not in _check_args(fn)]
            if bad:
                errs.append(f"{where}: check '{pre['check']}' has no argument(s) {', '.join(bad)} "
                            f"(accepted: {', '.join(sorted(_check_args(fn))) or 'none'})")
    return errs


def load_runbook(path: Path) -> tuple[dict, str, str]:
    """Parse and validate the runbook. Returns (actions, version, sha256[:12]); raises RunbookError."""
    try:
        raw = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
    except (OSError, yaml.YAMLError) as e:
        raise RunbookError(f"cannot read runbook {path}: {e}") from e
    errs = validate_runbook(doc)
    if errs:
        raise RunbookError(f"runbook {path} is invalid; the agent will not start:\n  - " + "\n  - ".join(errs))
    return doc["actions"], str(doc["version"]), hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


RUNBOOK, RUNBOOK_VERSION, RUNBOOK_SHA = load_runbook(RUNBOOK_PATH)
RUNBOOK_REF = f"{RUNBOOK_VERSION}@{RUNBOOK_SHA}"     # recorded with every guard decision in the audit trail


def _bad_param(name: str, value: object) -> str:
    want = PARAM_TYPES.get(name)
    if want is int and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
        return f"{name}={value!r} is not a non-negative integer"
    if want is str and not (isinstance(value, str) and SAFE_ID.match(value)):
        return f"{name}={value!r} is not a safe identifier"
    return ""


# ---------------------------------------------------------------- the guard
def guard(action: str, params: dict, ctx, incident_key: str, signature: str) -> Decision:
    if action not in RUNBOOK:
        return Decision("deny", f"'{action}' is not in the runbook allow-list")
    rule = RUNBOOK[action]
    missing = [k for k in rule["params"] if params.get(k) in (None, "")]
    if missing:
        return Decision("deny", f"{rule['id']} missing parameter(s): {', '.join(missing)}")
    bad = [b for k in rule["params"] if (b := _bad_param(k, params[k]))]
    if bad:
        return Decision("deny", f"{rule['id']} invalid parameter(s): {'; '.join(bad)}")
    tried = ctx.memory.attempts(incident_key, action)
    if tried >= rule["max_attempts"]:
        return Decision("deny", f"{rule['id']} already tried {tried}x for this incident (limit {rule['max_attempts']})")
    reasons = []
    for pre in rule.get("preconditions", []):
        args = {k: v for k, v in pre.items() if k != "check"}
        try:
            ok, why = CHECKS[pre["check"]](ctx, params, signature, **args)
        except Exception as e:                      # cannot verify = not allowed
            return Decision("deny", f"{rule['id']} precondition {pre['check']} could not be checked: {e}")
        if not ok:
            return Decision("deny", f"{rule['id']} precondition failed: {why}")
        reasons.append(why)
    facts = "; ".join(reasons)
    if rule["mode"] == "approval":
        return Decision("approval", f"{rule['id']} is {rule['risk']} risk, needs a human ({facts})")
    return Decision("auto", f"{rule['id']} low risk, preconditions met ({facts})")


def runbook_text() -> str:
    return "\n".join(f"- {name} [{r['id']}, {r['risk']} risk, {r['mode']}, params: {', '.join(r['params'])}]: {r['when']}"
                     for name, r in RUNBOOK.items())
