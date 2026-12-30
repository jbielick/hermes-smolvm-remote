"""One microVM on the smolvm server: finding it, and starting it with the right sites and credentials."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from .approvals import SiteApprovals
from .client import SmolvmClient, SmolvmError
from .credentials import Credentials

logger = logging.getLogger(__name__)

BOOT_TIMEOUT = 600
# The label with the ID of the Hermes home that a microVM belongs to
OWNER = "hermes-installation"


class Machine:
    def __init__(
        self, client: SmolvmClient, name: str, directory: Path, approvals: Optional[SiteApprovals],
        credentials: Optional[Credentials],
    ) -> None:
        """`directory` is where the plugin keeps its files."""
        self._client, self.name, self._approvals, self._credentials = client, name, approvals, credentials
        self._supplied: dict[str, str] = {}
        # Exists while no chat uses the microVM, although it runs. Whoever leaves it last then stops it.
        self._unattended = directory / "unattended" / name

    def _use(self, name: str) -> None:
        self.name, self._unattended = name, self._unattended.with_name(name)

    def _leave_running(self) -> None:
        try:
            self._unattended.parent.mkdir(parents=True, exist_ok=True)
            self._unattended.touch()
        except OSError as exc:  # the profile was deleted, for example
            logger.info("A shell in %s won't stop it: %s", self.name, exc)

    def _in_use(self) -> bool:
        """Whether a command or a shell runs in it."""
        sessions = self._client.call("GET", f"/{self.name}/execs")["execs"]
        return any(session.get("state") != "exited" for session in sessions)

    def find(self, names: list[tuple[str, bool]], own: str) -> bool:
        """Settle on the first of these microVMs that exists and isn't another Hermes home's."""
        found = []
        for name, ambiguous in names:
            if not (info := self._info(name)):
                continue
            owner = (info.get("labels") or {}).get(OWNER)
            if ambiguous and owner not in (None, own):
                logger.info("Not using microVM %s, because another Hermes installation does", name)
                continue
            found.append((name, owner is None))
        if not found:
            return False
        if len(found) > 1:
            logger.warning("Using microVM %s. This chat also has %s, from before the profile was renamed or the plugin was "
                           "updated. Its files are kept, and the chat goes back to it if you delete the first one.",
                           found[0][0], ", ".join(name for name, _ in found[1:]))
        name, unclaimed = found[0]
        self._use(name)
        if unclaimed:
            self._client.call("PATCH", f"/{self.name}/labels", {"labels": {OWNER: own}})
        return True

    def _info(self, name: str = "") -> dict:
        """Empty if there is no such microVM."""
        try:
            return self._client.call("GET", f"/{name or self.name}", retry_for=5)
        except SmolvmError as exc:
            if exc.status == 404:
                return {}
            raise

    def _state(self) -> Optional[str]:
        return self._info().get("state")

    def _boot(self) -> bool:
        """Returns whether it wasn't running with the right network, so that it had to be started."""
        if self._configure_network(self._info()):
            return False
        try:
            self._client.call("POST", f"/{self.name}/start", {}, timeout=BOOT_TIMEOUT)
        except SmolvmError as exc:
            if exc.status == 409 and self._state() == "running":  # another Hermes process started it first
                return True
            if exc.status == 400 and "egressInterceptor" in str(exc):
                raise RuntimeError(
                    "This chat's microVM was last started with an egress interceptor, which version 0.2 of the smolvm_remote "
                    "plugin used, and smolvm won't start it without one. To change that and keep its files, run this on the "
                    f"smolvm server: smolvm machine update --name {self.name} --no-egress-interceptor") from exc
            raise
        return True

    def _configure_network(self, info: dict) -> bool:
        """Give the microVM its sites and credentials. Returns whether it runs with them already."""
        running, limited = info.get("state") == "running", bool(info.get("allowedHosts"))
        if running and limited != bool(self._approvals):  # smolvm can only change a list that it started with
            self._stop()
            running = False
        hosts = self._credentials.hosts if self._credentials else []
        if self._approvals and hosts:  # smolvm insists that each credential's hosts are on the list
            self._client.call("POST", f"/{self.name}/egress", {"allowHostPatterns": hosts})
        running = self._bind_credentials() and running
        if self._approvals:
            self._approvals.reset(self.name, hosts)
        elif limited:
            self._client.call("POST", f"/{self.name}/egress", {"resetAllowList": True, "allowAll": True})
        self._supplied = {}
        self._supply_credentials()
        return running

    def _bind_credentials(self) -> bool:
        """Returns whether a running microVM uses them already. If not, it's stopped now."""
        bindings = {"credentials": self._credentials.bindings() if self._credentials else []}
        path = f"/{self.name}/credential-bindings"
        try:
            bound = self._client.call("PUT", path, bindings)
            # Without any bindings, a restart would change nothing
            if not bindings["credentials"] or not (bound["atNextStart"] or bound.get("deferred")):
                return True
        except SmolvmError as exc:
            if exc.status != 409:  # the running microVM couldn't take them
                raise
        self._stop()
        self._client.call("PUT", path, bindings)
        return False

    def _supply_credentials(self) -> None:
        """smolvm forgets the tokens when its server restarts, and a secret can change at any time."""
        if self._credentials is None:
            return
        values = self._credentials.values()
        if values != self._supplied:
            self._client.call("PUT", f"/{self.name}/credential-values", {"values": values}, retry_for=5)
            self._supplied = values

    def _stop(self) -> None:
        self._client.call("POST", f"/{self.name}/stop", {}, timeout=60)
