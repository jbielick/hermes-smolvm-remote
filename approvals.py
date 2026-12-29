"""Asks the user about sites that a microVM was refused, and opens the ones they allow.

smolvm does the enforcing. It gives the microVM an allow list, refuses to look up any other name,
and keeps a log of what it refused. This side reads the log while a command runs, puts new sites to
the user with Hermes' own approval prompt, and adds the allowed ones to the list, which the running
microVM follows at once. The attempt that was refused has already failed by then, so the command's
output tells the agent what changed. It decides what to run again.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import threading
import time
from typing import Any, Callable, Optional

from .client import SmolvmClient, SmolvmError, SmolvmUnreachable

logger = logging.getLogger(__name__)

# So that a command that tries many sites can't wear the user down into saying yes
MAX_QUESTIONS = 10
# How long "once" lasts, because the agent has to run something again to use it
ONCE = 600
# Seconds between looks at the log while a command runs
INTERVAL = 2
# Always on the list, because smolvm takes an empty one for no limit. This name can't exist.
NOWHERE = "nowhere.invalid"
# smolvm refuses these even when an allowed name leads there. They include the server's loopback address,
# where smolvm has an API that needs no certificate.
PRIVATE = (
    "0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16",
    "::/127", "fc00::/7", "fe80::/10",
)

_HOST = re.compile(r"(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_NOT_PUBLIC = (".arpa", ".internal", ".invalid", ".local", ".localhost")

# By the answer that Hermes announced. Only the first one is the user's.
NOT_ALLOWED = {
    "deny": "the user said no",
    "timeout": "the user was asked and didn't answer in time",
    "cancelled": "the question was withdrawn before the user answered",
    "notify_failed": "Hermes couldn't show the question to the user",
}
NOT_ASKED = (
    "Hermes didn't ask the user. It never does while its approvals are off or when nobody can answer. "
    "Otherwise, its log may say why")
CANT_ASK = "it needs approval, and this version of Hermes can't ask while a command runs"
TOO_MANY = f"more than {MAX_QUESTIONS} new sites in one command"
IS_PRIVATE = "microVMs can't reach private addresses"


def allow_list(sites: list[str]) -> dict[str, list[str]]:
    """Sites the way smolvm's API wants them: names apart from addresses."""
    hosts, cidrs = [], []
    for site in sites:
        try:
            cidrs.append(str(ipaddress.ip_network(site)))
        except ValueError:
            if not _HOST.fullmatch(site.lower().removeprefix("*.")):
                raise ValueError(
                    f"{site!r} isn't a site. Use a name such as pypi.org or *.github.com, or an address such as "
                    "192.0.2.0/24. To allow every site, turn site_approvals off.") from None
            hosts.append(site.lower())
    return {"allowHostPatterns": hosts, "allowCidrs": cidrs}


def refused_site(event: dict[str, str]) -> Optional[str]:
    """The name or address in a line of smolvm's log, or None if it isn't something to ask about."""
    if event["operation"] == "resolve":
        name = event["dest"].lower().rstrip(".")
        return name if _HOST.fullmatch(name) and not name.endswith(_NOT_PUBLIC) else None
    if event["operation"] == "connect":
        try:
            return str(ipaddress.ip_address(event["dest"].split(" ")[0].rpartition(":")[0].strip("[]")))
        except ValueError:
            pass
    return None


def is_private(site: str) -> bool:
    try:
        return not ipaddress.ip_address(site).is_global
    except ValueError:
        return False


class Answers:
    """Which answer the user gave. A plugin only gets yes or no, but Hermes announces the answer to its hooks."""

    def __init__(self) -> None:
        self._choices: dict[str, str] = {}

    def heard(self, *, pattern_key: str = "", choice: str = "", **_: Any) -> None:
        kind, _, site = str(pattern_key).partition(":site:")
        if site and kind.startswith("plugin_approval:"):
            self._choices[site] = choice

    def last(self, site: str) -> Optional[str]:
        """None if Hermes decided without asking."""
        return self._choices.pop(site, None)


class SiteApprovals:
    """One microVM's allow list. Lives as long as its Hermes environment."""

    def __init__(
        self, client: SmolvmClient, allowed_sites: list[str], request_approval: Optional[Callable[..., bool]], answers: Answers,
    ) -> None:
        allow_list(allowed_sites)  # a mistake in the setting should show before anything is created
        self.client, self.allowed_sites, self.request_approval, self.answers = client, allowed_sites, request_approval, answers
        self.machine = ""
        self._seen: list[dict[str, str]] = []
        self._timers: dict[str, threading.Timer] = {}
        self._lock = threading.Lock()

    def reset(self, machine: str, also: list[str]) -> None:
        """Back to the sites from the settings. Hermes still knows what else was approved for longer than once."""
        self.close()
        self.machine = machine
        self.client.call("POST", f"/{machine}/egress", {
            "resetAllowList": True, **allow_list([NOWHERE, *self.allowed_sites, *also])})
        with self._lock:
            self._seen = self._log()

    def close(self) -> None:
        with self._lock:
            for timer in self._timers.values():
                timer.cancel()
            self._timers.clear()

    def allow(self, site: str, lasting: bool) -> None:
        self.client.call("POST", f"/{self.machine}/egress", allow_list([site]), timeout=15)
        with self._lock:
            if timer := self._timers.pop(site, None):
                timer.cancel()
            if not lasting:
                timer = self._timers[site] = threading.Timer(ONCE, self._expire, (site,))
                timer.daemon = True
                timer.start()

    def _expire(self, site: str) -> None:
        sites = allow_list([site])
        try:
            self.client.call("POST", f"/{self.machine}/egress", {
                "removeAllowHosts": sites["allowHostPatterns"], "removeAllowCidrs": sites["allowCidrs"]}, retry_for=60)
        except SmolvmError as exc:
            logger.info("%s", exc)  # the list was reset, or the microVM is gone
        except SmolvmUnreachable as exc:
            logger.warning("%s stays allowed until %s starts again: %s", site, self.machine, exc)

    def _log(self) -> list[dict[str, str]]:
        return self.client.call("GET", f"/{self.machine}/egress-events", timeout=5, limit=1000)["events"]

    def news(self) -> list[str]:
        """Sites that were refused since the last look, each once."""
        with self._lock:
            before, self._seen = self._seen, self._log()
            # The log is a window on the newest lines, so its start may have moved past some that were seen
            overlap = next(n for n in range(len(before), -1, -1) if before[len(before) - n:] == self._seen[:n])
            sites = dict.fromkeys(filter(None, map(refused_site, self._seen[overlap:])))
        # A resolver with a search domain also tries pypi.org.example.com after pypi.org was refused
        return [site for site in sites if not any(site.startswith(f"{other}.") for other in sites)]


class CommandWatch:
    """Asks on behalf of one command. If the log can't be read, the command still runs and new sites stay closed."""

    def __init__(self, approvals: SiteApprovals) -> None:
        self._approvals = approvals
        self._next = 0.0
        self._asked = 0
        self._allowed: list[str] = []
        self._refused: dict[str, str] = {}
        self._problem = ""

    def look(self, now: bool = False) -> float:
        """Put new sites to the user. Returns the seconds it took, which aren't the command's."""
        started = time.monotonic()
        if started < self._next and not now:
            return 0
        try:
            sites, self._problem = self._approvals.news(), ""
        except (SmolvmError, SmolvmUnreachable) as exc:
            sites, self._problem = [], str(exc)
        for site in sites:
            if site not in self._allowed and site not in self._refused:
                self._settle(site)
        self._next = time.monotonic() + INTERVAL
        return time.monotonic() - started

    def _settle(self, site: str) -> None:
        approvals, request = self._approvals, self._approvals.request_approval
        if is_private(site):
            self._refused[site] = IS_PRIVATE
            return
        self._asked += 1
        if request is None or self._asked > MAX_QUESTIONS:
            self._refused[site] = CANT_ASK if request is None else TOO_MANY
            return
        approvals.answers.last(site)  # an older one would be mistaken for the answer to this question
        try:
            allowed = request("network", f"connect to {site}", rule_key=f"site:{site}") is True
        except Exception:
            logger.exception("couldn't ask about %s", site)
            allowed = False
        answer = approvals.answers.last(site)
        if not allowed:
            self._refused[site] = NOT_ASKED if answer is None else NOT_ALLOWED.get(answer, f"the answer was {answer!r}")
            if answer != "deny":
                logger.warning("%s stays blocked: %s", site, self._refused[site])
            return
        try:
            # Without an answer, an earlier "session" or "always" let Hermes say yes by itself
            approvals.allow(site, lasting=answer in (None, "session", "always"))
            self._allowed.append(site)
        except (SmolvmError, SmolvmUnreachable) as exc:
            self._refused[site] = f"it was approved, but opening it failed: {exc}"

    def note(self) -> str:
        """What the agent should know about the command's network, for the end of its output."""
        lines = [f"[network: {site} is blocked: {reason}]" for site, reason in self._refused.items()]
        if self._allowed:
            lines.append(
                f"[network: {', '.join(self._allowed)} was blocked at first, and the user has now allowed it. "
                "If the command failed because of that, check what it already did, then run what is missing again.]")
        if self._problem:
            lines.append(f"[network: new sites are blocked, and nobody can be asked: {self._problem}]")
        return "\n".join(lines)
