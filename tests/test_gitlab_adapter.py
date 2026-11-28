"""GitLab CI adapter (objective 8: pluggable adapters), offline.

A fake GitLab REST API v4 answers with the response shapes GitLab documents. The point of the parity tests:
the guard, the detector and the workflow run UNCHANGED against GitLab, because the adapter implements the
same CIProvider port as GitHub Actions. Not a substitute for a live GitLab run (none is part of the capstone)."""
from __future__ import annotations

import copy
from dataclasses import replace
from urllib.parse import unquote

import pytest

from heal import workflow
from heal.adapters.github_actions import GitHubActions
from heal.adapters.gitlab_ci import GitLabCI
from heal.config import Settings
from heal.context import Context, build_context
from heal.detect import detect_all
from heal.memory import Memory
from heal.policy import guard

BASE = "https://gitlab.example.com/api/v4/projects/grp%2Fselfheal-demo"


class _Resp:
    def __init__(self, body=None, text="", status=200):
        self.body, self.text, self.status_code = body, text, status

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self.body


class FakeGitLab:
    """Just enough of GitLab API v4 for the CIProvider port, with state that changes on retry."""

    def __init__(self, files=("README.md",), retry_outcome="success"):
        self.headers: dict = {}
        self.calls: list[tuple] = []
        self.retry_outcome = retry_outcome
        self.pipeline = {"id": 201, "iid": 7, "status": "failed", "ref": "main", "sha": "abc1234def", "source": "push",
                         "created_at": "2026-11-28T10:00:00Z", "web_url": "https://gitlab.example.com/grp/selfheal-demo/-/pipelines/201",
                         "user": {"username": "dev"}}
        self.jobs = [{"id": 9001, "name": "test", "stage": "test", "status": "failed", "failure_reason": "script_failure", "retried": False},
                     {"id": 9002, "name": "lint", "stage": "test", "status": "success", "retried": False}]
        self.files = list(files)
        self.issues: list[dict] = []
        self.notes: list[tuple] = []

    def request(self, method, url, timeout=None, params=None, json=None):
        assert url.startswith(BASE), url
        path = url[len(BASE):]
        self.calls.append((method, path, params, json))
        p, pid = params or {}, self.pipeline["id"]
        if method == "GET" and path == "/pipelines":
            assert p["status"] == "failed" and "updated_after" in p
            return _Resp([self.pipeline] if self.pipeline["status"] == "failed" else [])
        if method == "GET" and path == f"/pipelines/{pid}":
            return _Resp(copy.deepcopy(self.pipeline))
        if method == "GET" and path == f"/pipelines/{pid}/jobs":
            if p.get("include_retried") == "true":
                return _Resp(copy.deepcopy(self.jobs))
            latest = [j for j in self.jobs if not j["retried"]]
            if p.get("scope[]") == "failed":
                latest = [j for j in latest if j["status"] == "failed"]
            return _Resp(copy.deepcopy(latest))
        if method == "GET" and path == "/jobs/9001/trace":
            return _Resp(text="E   TimeoutError: ETA cache refresh took 31.2s (limit 30s)\nERROR: Job failed: exit code 1")
        if method == "GET" and path == "/repository/commits/abc1234def":
            return _Resp({"id": "abc1234def", "title": "docs: clarify the probe schedule", "message": "docs: clarify...",
                          "author_name": "Dev"})
        if method == "GET" and path == "/repository/commits/abc1234def/diff":
            return _Resp([{"old_path": f, "new_path": f} for f in self.files])
        if method == "POST" and path == f"/pipelines/{pid}/retry":
            for j in [j for j in self.jobs if j["status"] == "failed" and not j["retried"]]:
                j["retried"] = True
                self.jobs.append({**j, "id": j["id"] + 1000, "status": self.retry_outcome, "retried": False})
            self.pipeline["status"] = "success" if self.retry_outcome == "success" else "failed"
            return _Resp(copy.deepcopy(self.pipeline), status=201)
        if method == "GET" and path == "/issues":
            return _Resp([i for i in self.issues if p["search"] in i["title"]])
        if method == "POST" and path == "/issues":
            issue = {"iid": len(self.issues) + 1, "title": json["title"], "labels": json["labels"],
                     "web_url": f"https://gitlab.example.com/grp/selfheal-demo/-/issues/{len(self.issues) + 1}"}
            self.issues.append(issue)
            return _Resp(issue, status=201)
        if method == "POST" and path.startswith("/issues/") and path.endswith("/notes"):
            self.notes.append((path, json["body"]))
            return _Resp({"id": 1}, status=201)
        return _Resp({"message": "404 Not found"}, status=404)


def _gitlab(**kw) -> GitLabCI:
    return GitLabCI("grp/selfheal-demo", "glpat-test", "https://gitlab.example.com", http=FakeGitLab(**kw))


@pytest.fixture
def ctx(tmp_path):
    s = replace(Settings(), runtime_dir=tmp_path, escalation="github_issue", wait_timeout=1, sources=["github"])
    return Context(settings=s, memory=Memory(tmp_path), github=_gitlab())


# ----------------------------------------------------------------------------- the adapter maps onto the port
def test_project_is_url_encoded_and_token_sent():
    gl = _gitlab()
    assert gl.base == BASE and unquote(gl.base.rsplit("/", 1)[-1]) == "grp/selfheal-demo"
    assert gl.http.headers["PRIVATE-TOKEN"] == "glpat-test"


def test_run_summary_has_the_same_shape_as_github():
    github_keys = set(GitHubActions._summary({"id": 1, "name": "ci", "status": "completed", "conclusion": "failure",
                                              "head_branch": "main", "head_sha": "s", "event": "push",
                                              "created_at": "t", "html_url": "u"}))
    runs = _gitlab().failed_runs(24)
    assert len(runs) == 1 and set(runs[0]) == github_keys
    assert runs[0] | {"created_at": None} == {**runs[0], "run_id": 201, "status": "completed", "conclusion": "failure",
                                              "run_attempt": 1, "branch": "main", "actor": "dev", "created_at": None}


def test_failed_jobs_log_and_commit():
    gl = _gitlab(files=["docs/CHANGELOG.md", "README.md"])
    assert gl.failed_jobs(201) == [{"job_id": 9001, "name": "test", "conclusion": "failure",
                                    "failed_steps": ["stage test (script_failure)"]}]
    assert "TimeoutError" in gl.job_log(9001)
    assert gl.commit("abc1234def") == {"sha": "abc1234", "message": "docs: clarify the probe schedule", "author": "Dev",
                                       "author_login": "", "files": ["docs/CHANGELOG.md", "README.md"]}


def test_retry_uses_gitlabs_own_counter():
    gl = _gitlab()
    assert gl.run(201)["run_attempt"] == 1
    assert "retry" in gl.rerun_failed_jobs(201)
    assert ("POST", "/pipelines/201/retry", None, None) in gl.http.calls
    after = gl.wait_for_run(201, min_attempt=2, timeout=5)
    assert after["run_attempt"] == 2 and after["conclusion"] == "success"


def test_issue_is_opened_once_then_commented():
    gl = _gitlab()
    first = gl.open_issue("[heal-agent] AssertionError in test_to_mps", "body 1", ["heal-agent"])
    again = gl.open_issue("[heal-agent] AssertionError in test_to_mps", "body 2", ["heal-agent"])
    assert first.startswith("opened issue #1") and again.startswith("commented on existing issue #1")
    assert len(gl.http.issues) == 1 and gl.http.notes == [("/issues/1/notes", "body 2")]


# ----------------------------------------------------------------------------- parity: the guard is unchanged
def test_guard_allows_rerun_for_docs_only_first_attempt(ctx):
    assert guard("gha_rerun_failed_jobs", {"run_id": 201}, ctx, "k", "TimeoutError in test_eta_cache_refresh").verdict == "auto"


def test_guard_denies_rerun_when_commit_changed_code(ctx):
    ctx.github = _gitlab(files=["service/app.py"])
    d = guard("gha_rerun_failed_jobs", {"run_id": 201}, ctx, "k", "AssertionError in test_to_mps")
    assert d.verdict == "deny" and "changed code" in d.reason


def test_guard_denies_a_second_retry(ctx):
    ctx.github.rerun_failed_jobs(201)                 # someone already retried it in GitLab
    d = guard("gha_rerun_failed_jobs", {"run_id": 201}, ctx, "k", "s")
    assert d.verdict == "deny" and "attempt 2" in d.reason


def test_detect_and_workflow_resolve_a_gitlab_flake(ctx, monkeypatch):
    incidents = detect_all(ctx, ["github"])
    assert [i.key for i in incidents] == ["github:201:1"] and incidents[0].title.startswith("GitLab CI")
    rca = {"category": "flaky_test", "signature": "TimeoutError in test_eta_cache_refresh", "root_cause": "rc",
           "evidence": "ev", "proposed_action": "gha_rerun_failed_jobs",
           "params": {"run_id": 201, "build_number": None, "history_id": None, "dag_run_id": None},
           "why": "w", "owner": "o", "confidence": "high"}
    monkeypatch.setattr(workflow, "investigate", lambda *a, **k: rca)
    assert workflow.handle(ctx, None, incidents[0], execute=True) == "resolved"
    assert detect_all(ctx, ["github"]) == []         # green now, and already processed


def test_ci_provider_setting_selects_gitlab(tmp_path):
    s = replace(Settings(), runtime_dir=tmp_path, sources=["github"], escalation="stdout", ci_provider="gitlab",
                gitlab_project="grp/selfheal-demo", gitlab_token="glpat-test", gitlab_url="https://gitlab.example.com")
    ctx = build_context(s)
    assert isinstance(ctx.github, GitLabCI) and ctx.github.repo == "grp/selfheal-demo"
    ctx.memory.db.close()
