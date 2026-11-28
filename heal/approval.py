"""Human approval for medium-risk actions. The default answer is always NO.

Order of precedence:
  1. AUTO_APPROVE=yes|no answers unattended runs (CI jobs, demos).
  2. APPROVAL_CHANNEL=slack posts the request to a Slack channel and waits for a reaction:
     :white_check_mark: / :+1: approves, :x: / :-1: declines. Any "no" from an allowed approver wins over
     any "yes". No answer within APPROVAL_TIMEOUT seconds = declined. Slack unreachable = declined.
  3. APPROVAL_CHANNEL=terminal (default) asks at the keyboard. No keyboard (piped/cron) = declined.

Why reactions and not Slack buttons: interactive buttons need a public HTTPS endpoint that Slack calls
back, which a laptop or a kind cluster does not have. Reactions need outbound calls only (chat:write and
reactions:read bot scopes). Microsoft Teams works the same way through a Power Automate "post adaptive
card and wait for a response" flow; it would be one more class with the same ask() method.

Every answer is an Approval that records WHO decided and through WHICH channel; the workflow writes both
to the audit trail."""
from __future__ import annotations

import getpass
import os
import sys
import time
from dataclasses import dataclass

import requests

from heal.redact import redact

APPROVE = {"white_check_mark", "heavy_check_mark", "+1", "thumbsup"}
DECLINE = {"x", "no_entry", "no_entry_sign", "-1", "thumbsdown"}


@dataclass
class Approval:
    approved: bool
    by: str            # Slack user id(s), "terminal:<os user>", "AUTO_APPROVE", or "nobody (...)"
    channel: str       # auto | terminal | slack
    detail: str = ""

    def __bool__(self) -> bool:
        return self.approved


def ask(summary: str) -> Approval:
    print(f"\n    >>> APPROVAL NEEDED: {summary}")
    auto = os.getenv("AUTO_APPROVE", "").strip().lower()
    if auto in ("yes", "no"):
        print(f"    >>> (AUTO_APPROVE={auto})")
        return Approval(auto == "yes", "AUTO_APPROVE", "auto", f"AUTO_APPROVE={auto}")

    channel = os.getenv("APPROVAL_CHANNEL", "terminal").strip().lower() or "terminal"
    if channel == "slack":
        try:
            approver = SlackApprover.from_env()
        except ValueError as e:
            print(f"    >>> Slack approval is not configured ({e}) -> denied")
            return Approval(False, "nobody (misconfigured)", "slack", str(e))
        return approver.ask(summary)
    if channel != "terminal":
        print(f"    >>> unknown APPROVAL_CHANNEL={channel!r} -> denied")
        return Approval(False, "nobody (misconfigured)", channel, "unknown approval channel")

    if not sys.stdin.isatty():
        print("    >>> no one at the keyboard -> denied")
        return Approval(False, "nobody (no terminal)", "terminal", "stdin is not a terminal")
    answer = input("    >>> approve? [y/N] ").strip().lower()
    return Approval(answer == "y", f"terminal:{_os_user()}", "terminal", f"answered {answer or '(empty)'}")


def _os_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


def slack_escape(text: str) -> str:
    """Model text (built from untrusted logs) must not ping @channel or inject links: escape &, < and >."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


class SlackApprover:
    API = "https://slack.com/api"

    def __init__(self, token: str, channel: str, approvers: set[str] | None = None, timeout: int = 900,
                 poll: float = 5.0, http=None, sleep=time.sleep, clock=time.monotonic):
        self.token, self.channel, self.approvers = token, channel, set(approvers or ())
        self.timeout, self.poll = timeout, poll
        self.http = http or requests.Session()      # GitHub/model-style traffic: keeps proxy settings
        self.sleep, self.clock = sleep, clock

    @classmethod
    def from_env(cls) -> "SlackApprover":
        token = os.getenv("SLACK_BOT_TOKEN", "").strip()
        channel = os.getenv("SLACK_APPROVAL_CHANNEL", "").strip()
        if not token or not channel:
            raise ValueError("set SLACK_BOT_TOKEN and SLACK_APPROVAL_CHANNEL")
        approvers = {u.strip() for u in os.getenv("SLACK_APPROVERS", "").split(",") if u.strip()}
        try:
            timeout = int(os.getenv("APPROVAL_TIMEOUT", "900"))
        except ValueError as e:
            raise ValueError("APPROVAL_TIMEOUT must be a number of seconds") from e
        return cls(token, channel, approvers, timeout)

    def _api(self, method: str, **data) -> dict:
        r = self.http.post(f"{self.API}/{method}", data=data, timeout=15,
                           headers={"Authorization": f"Bearer {self.token}"})
        r.raise_for_status()
        body = r.json()
        if not body.get("ok"):
            raise RuntimeError(f"Slack {method}: {body.get('error', 'unknown error')}")
        return body

    def ask(self, summary: str) -> Approval:
        who = ("Approvers: " + ", ".join(f"<@{u}>" for u in sorted(self.approvers))) if self.approvers \
            else "Anyone in this channel can answer."
        text = (f":rotating_light: *Self-healing agent needs approval*\n>{slack_escape(redact(summary))}\n"
                f"React :white_check_mark: to approve or :x: to decline within {max(1, self.timeout // 60)} min. "
                f"No answer = declined. {who}")
        try:
            bot = self._api("auth.test").get("user_id", "")
            msg = self._api("chat.postMessage", channel=self.channel, text=text, unfurl_links="false")
            chan, ts = msg.get("channel", self.channel), msg["ts"]
        except Exception as e:                       # cannot ask = cannot approve
            print(f"    >>> could not post the Slack request ({e}) -> denied")
            return Approval(False, "nobody (slack unreachable)", "slack", f"could not post request: {e}")
        print(f"    >>> waiting up to {self.timeout}s for a reaction in Slack channel {chan} ...")

        deadline, last_error = self.clock() + self.timeout, ""
        while True:
            try:
                decision = self._decision(chan, ts, bot)
                last_error = ""
            except Exception as e:                   # keep polling; persistent errors end in the timeout = no
                decision, last_error = None, str(e)
            if decision is not None:
                verb = "approved" if decision.approved else "declined"
                self._reply(chan, ts, f"*{verb}* by {', '.join(f'<@{u}>' for u in decision.by.split(','))}")
                print(f"    >>> {verb} in Slack by {decision.by}")
                return decision
            if self.clock() >= deadline:
                break
            self.sleep(self.poll)
        self._reply(chan, ts, f"No answer within {self.timeout}s: *declined* (the default is no).")
        print("    >>> no answer in Slack -> denied")
        return Approval(False, "nobody (timeout)", "slack",
                        f"no reaction within {self.timeout}s" + (f"; last error: {last_error}" if last_error else ""))

    def _decision(self, chan: str, ts: str, bot: str) -> Approval | None:
        msg = self._api("reactions.get", channel=chan, timestamp=ts, full="true").get("message", {})
        yes: set[str] = set()
        no: set[str] = set()
        for reaction in msg.get("reactions", []):
            name = reaction.get("name", "").split("::")[0]          # "+1::skin-tone-3" -> "+1"
            users = {u for u in reaction.get("users", [])
                     if u != bot and (not self.approvers or u in self.approvers)}
            if name in APPROVE:
                yes |= users
            elif name in DECLINE:
                no |= users
        if no:                                      # a human "no" always wins and is never worked around
            return Approval(False, ",".join(sorted(no)), "slack", "declined with a reaction")
        if yes:
            return Approval(True, ",".join(sorted(yes)), "slack", "approved with a reaction")
        return None

    def _reply(self, chan: str, ts: str, text: str) -> None:
        try:
            self._api("chat.postMessage", channel=chan, thread_ts=ts, text=text)
        except Exception:
            pass                                    # the decision stands even if the thread note fails
