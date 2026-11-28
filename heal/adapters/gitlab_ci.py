"""GitLab CI, through the GitLab REST API v4: the same CIProvider port as GitHub Actions (heal/ports.py).

Select it with CI_PROVIDER=gitlab. It then fills the agent's CI slot, so the detector, the read-only tools,
the guard checks (first attempt, "did the commit change code?") and the re-run action all work unchanged:
that is the point of the ports-and-adapters design. Nothing in policy.py or workflow.py knows which CI it is.

  port method          GitLab API v4
  failed_runs          GET  /projects/:id/pipelines?status=failed&updated_after=...
  run                  GET  /projects/:id/pipelines/:pid  (+ jobs, to derive the attempt number)
  failed_jobs          GET  /projects/:id/pipelines/:pid/jobs?scope[]=failed
  job_log              GET  /projects/:id/jobs/:job_id/trace
  commit               GET  /projects/:id/repository/commits/:sha (+ /diff for the changed files)
  rerun_failed_jobs    POST /projects/:id/pipelines/:pid/retry  (retries failed and canceled jobs)
  wait_for_run         polls run()
  open_issue           GET/POST /projects/:id/issues, POST .../issues/:iid/notes

Attempt number: GitLab has no pipeline-level `run_attempt` like GitHub. Each retry creates a new job and
keeps the old one as "retried", so attempt = the highest number of instances of any one job name
(include_retried=true). That is GitLab's own record, never the model's word, which is what the
`gha_first_attempt` precondition needs.

Token: a project access token or PAT with the `api` scope (read_api is enough for a dry run).
Tested offline against recorded API shapes (tests/test_gitlab_adapter.py), not against a live GitLab.
"""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import requests

FINISHED = {"success", "failed", "canceled", "skipped"}
CONCLUSION = {"success": "success", "failed": "failure", "canceled": "cancelled", "skipped": "skipped"}


class GitLabCI:
    name = "gitlab"
    label = "GitLab CI"

    def __init__(self, project: str, token: str, url: str = "https://gitlab.com", http=None):
        self.repo, self.workflow = project, ".gitlab-ci.yml"
        self.base = f"{url.rstrip('/')}/api/v4/projects/{quote(project, safe='')}"
        self.http = http or requests.Session()
        self.http.headers.update({"PRIVATE-TOKEN": token})

    def _req(self, method: str, path: str, **kw) -> requests.Response:
        r = self.http.request(method, self.base + path, timeout=30, **kw)
        r.raise_for_status()
        return r

    # ---------------- read ----------------
    def failed_runs(self, since_hours: int = 24) -> list[dict]:
        since = (datetime.now(timezone.utc) - timedelta(hours=since_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        pipes = self._req("GET", "/pipelines", params={"status": "failed", "updated_after": since, "per_page": 20,
                                                        "order_by": "id", "sort": "desc"}).json()
        return [self._summary(p, self._attempt(p["id"])) for p in pipes]

    def run(self, run_id: int) -> dict:
        return self._summary(self._req("GET", f"/pipelines/{run_id}").json(), self._attempt(run_id))

    def _attempt(self, run_id: int) -> int:
        jobs = self._req("GET", f"/pipelines/{run_id}/jobs", params={"include_retried": "true", "per_page": 100}).json()
        counts = Counter(j["name"] for j in jobs)
        return max(counts.values(), default=1)

    def _summary(self, p: dict, attempt: int) -> dict:
        status = p.get("status", "")
        return {"run_id": p["id"], "workflow": "gitlab-ci", "status": "completed" if status in FINISHED else status,
                "conclusion": CONCLUSION.get(status), "run_attempt": attempt, "branch": p.get("ref", ""),
                "sha": p.get("sha", ""), "event": p.get("source", ""), "title": p.get("name") or "",
                "created_at": p.get("created_at", ""), "url": p.get("web_url", ""),
                "actor": (p.get("user") or {}).get("username", "")}

    def failed_jobs(self, run_id: int) -> list[dict]:
        jobs = self._req("GET", f"/pipelines/{run_id}/jobs", params={"scope[]": "failed", "per_page": 100}).json()
        return [{"job_id": j["id"], "name": j["name"], "conclusion": "failure",
                 "failed_steps": [f"stage {j.get('stage', '?')}" + (f" ({j['failure_reason']})" if j.get("failure_reason") else "")]}
                for j in jobs]

    def job_log(self, job_id: int) -> str:
        return self._req("GET", f"/jobs/{job_id}/trace").text

    def commit(self, sha: str) -> dict:
        c = self._req("GET", f"/repository/commits/{sha}").json()
        diff = self._req("GET", f"/repository/commits/{sha}/diff", params={"per_page": 100}).json()
        return {"sha": sha[:7], "message": (c.get("title") or c.get("message", "")).splitlines()[0] if (c.get("title") or c.get("message")) else "",
                "author": c.get("author_name", ""), "author_login": "",  # GitLab commits carry no username
                "files": [d.get("new_path") or d.get("old_path") for d in diff][:50]}

    # ---------------- actions ----------------
    def rerun_failed_jobs(self, run_id: int) -> str:
        self._req("POST", f"/pipelines/{run_id}/retry")
        return f"retry of failed jobs requested for pipeline {run_id}"

    def wait_for_run(self, run_id: int, min_attempt: int, timeout: int = 900) -> dict:
        deadline = time.time() + timeout
        while time.time() < deadline:
            r = self.run(run_id)
            if r["run_attempt"] >= min_attempt and r["status"] == "completed":
                return r
            time.sleep(10)
        return {**self.run(run_id), "conclusion": "timed_out_waiting"}

    # ---------------- escalation ----------------
    def open_issue(self, title: str, body: str, labels: list[str], assignees: list[str] | None = None) -> str:
        # assignees: not used yet. commit() cannot name a GitLab user (no username in the commits API), so the
        # workflow never passes one here; mapping author e-mails to users is the next step (see docs/DESIGN.md).
        existing = self._req("GET", "/issues", params={"state": "opened", "labels": ",".join(labels), "search": title,
                                                        "in": "title", "per_page": 50}).json()
        for i in existing:
            if i["title"] == title:
                self._req("POST", f"/issues/{i['iid']}/notes", json={"body": body})
                return f"commented on existing issue #{i['iid']}: {i['web_url']}"
        i = self._req("POST", "/issues", json={"title": title, "description": body, "labels": ",".join(labels)}).json()
        return f"opened issue #{i['iid']}: {i['web_url']}"
