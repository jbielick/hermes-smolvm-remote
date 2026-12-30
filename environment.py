"""The Hermes terminal environment: every command runs as `bash -c` in this chat's microVM.

With site approvals on, smolvm refuses new sites and logs them. A question can only be put to the
user from the thread that waits for the command, so `_RemoteProcess.poll`, which Hermes calls a few
times a second, is where the log is read and the user asked.
"""

from __future__ import annotations

import base64
import logging
import os
import shlex
import threading
import time
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional

from hermes_constants import get_hermes_home
from tools.environments.base import BaseEnvironment, EnvironmentConnectionError, FileFetchError

from .approvals import NOWHERE, PRIVATE, CommandWatch, SiteApprovals
from .client import SmolvmClient, SmolvmError, SmolvmUnreachable
from .credentials import Credentials
from .names import chat_machines, installation, machine_name

logger = logging.getLogger(__name__)

# Keeps the microVM's container alive between commands, and lets it stop without a delay
KEEP_ALIVE = ["sh", "-c", "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"]
# The first boot of an image includes its download
BOOT_TIMEOUT = 600
# Hermes counts a command's time while its question is open, so with approvals the plugin keeps the time itself
NO_TIMEOUT = 24 * 3600
# Hermes gives this exit code to a command that the user stopped
INTERRUPTED = 130
# A microVM whose name doesn't say which Hermes home it belongs to has a label with that home's ID
OWNER = "hermes-installation"

# The command that this thread, or the one waiting for it, runs
_watch: ContextVar[Optional[CommandWatch]] = ContextVar("smolvm_remote_watch", default=None)
# Whether Hermes runs its own housekeeping, such as reading a background process's log. It does that in a thread
# that still has the secrets from when the process started, which must not replace newer ones.
_housekeeping: ContextVar[bool] = ContextVar("smolvm_remote_housekeeping", default=False)


class _RemoteProcess:
    """A process handle over a smolvm exec session: Hermes drains `stdout` and polls `poll()`.

    The server keeps the command and its output, so a dropped connection is resumed
    from the last byte received.
    """

    def __init__(self, client: SmolvmClient, machine: str, argv: list[str], variables: dict[str, str]) -> None:
        self._client = client
        exec_id = uuid.uuid4().hex
        self._path = f"/{machine}/execs/{exec_id}"
        self._done = threading.Event()
        self.returncode: Optional[int] = None
        self._watch: Optional[CommandWatch] = None
        self._waiter: Optional[int] = None
        self._deadline = 0.0
        self.timed_out = False
        # Repeating this can't run the command twice, because the server knows its execId
        client.call("POST", f"/{machine}/execs", {"command": argv, "execId": exec_id, "env": variables},
                    timeout=BOOT_TIMEOUT, retry_for=10)
        read_fd, write_fd = os.pipe()
        self.stdout = os.fdopen(read_fd, "r", encoding="utf-8", errors="replace")
        threading.Thread(target=self._pump, args=(os.fdopen(write_fd, "wb"),), daemon=True).start()

    def _pump(self, out) -> None:
        code, offset = 1, 0
        try:
            while True:
                answer = self._client.call("GET", self._path, timeout=20, retry_for=60, after=offset, wait=10)
                if answer.get("lost"):
                    out.write(b"\n[smolvm server: some output was lost]\n")
                for chunk in answer["output"]:
                    out.write(base64.b64decode(chunk["data"]))
                out.flush()
                offset = answer["next"]
                if answer["done"]:
                    if answer.get("exitCode") is not None:
                        code = answer["exitCode"]
                    elif answer.get("error"):
                        out.write(f"[smolvm server: {answer['error']}]\n".encode())
                    break
        except BrokenPipeError:  # Hermes stopped reading
            self.kill()
        except Exception as exc:  # the reason belongs in the command's output, not in a thread traceback
            try:
                out.write(f"[{exc}]\n".encode("utf-8", "replace"))
            except OSError:
                pass
        finally:
            try:
                out.close()
            except OSError:
                pass
            self.returncode = code
            self._done.set()

    def attend(self, watch: CommandWatch, timeout: float) -> None:
        """From now on, `poll()` in this thread asks the user about sites and ends the command when its time is up."""
        self._watch, self._waiter, self._deadline = watch, threading.get_ident(), time.monotonic() + timeout

    def leave(self) -> None:
        """Hermes may keep the process running in the background, where nobody can be asked."""
        self._watch = self._waiter = None

    def poll(self) -> Optional[int]:
        # Hermes' output reader polls from its own thread, also while a question is open
        if self._watch is not None and self._waiter == threading.get_ident() and not self._done.is_set():
            self._deadline += self._watch.look()
            if not self.timed_out and time.monotonic() > self._deadline:
                self.timed_out = True
                self.kill()
        return self.returncode if self._done.is_set() else None

    def kill(self) -> None:
        try:
            self._client.call("DELETE", self._path, timeout=10)
        except (SmolvmError, SmolvmUnreachable):
            pass  # it already ended, or the reader reports the connection

    def wait(self, timeout: Optional[float] = None) -> Optional[int]:
        self._done.wait(timeout)
        return self.returncode


class SmolvmEnvironment(BaseEnvironment):
    """Persistent: one microVM per Hermes profile and chat, stopped when idle with its files kept. Otherwise: deleted."""

    def __init__(
        self, client: SmolvmClient, *, cwd: str, timeout: int, task_id: str, image: str, cpus: int, memory_mb: int,
        persistent: bool, directory: Path, approvals: Callable[[Optional[SiteApprovals]], Optional[SiteApprovals]],
        credentials: Optional[Credentials] = None, variables: Optional[dict[str, str]] = None,
    ) -> None:
        """`directory` is where the plugin keeps its files. `approvals` gets the site approvals in use, and returns
        them if they still match the settings, or else the new ones."""
        self._client, self._persistent, self._created = client, persistent, False
        self._wanted_approvals, self._approvals, self._credentials = approvals, approvals(None), credentials
        self._home, self._following = get_hermes_home(), threading.Lock()
        self._variables = variables or {}  # sent with each command, so that existing microVMs get them too
        self._supplied: dict[str, str] = {}
        own = installation(directory) if persistent else ""
        names = chat_machines(self._home, task_id, own) if persistent else [(machine_name(task_id, uuid.uuid4().hex), False)]
        self._name = names[0][0]
        try:
            if not self._find(names, own):
                self._create(image, cpus, memory_mb)
            self._created = True
            self._boot()
            super().__init__(cwd=cwd, timeout=timeout)
            self.init_session()
        except SmolvmUnreachable as exc:
            raise EnvironmentConnectionError(str(exc)) from exc
        except Exception:
            if not persistent:  # nothing would find this microVM again
                self.cleanup()
            raise

    def _find(self, names: list[tuple[str, bool]], own: str) -> bool:
        """Settle on the first of these microVMs that exists and isn't another Hermes home's."""
        found = []
        for name, ambiguous in names:
            if not (info := self._info(name)):
                continue
            owner = (info.get("labels") or {}).get(OWNER)
            if ambiguous and owner not in (None, own):
                logger.info("Not using microVM %s, because another Hermes installation does", name)
                continue
            found.append((name, ambiguous and owner is None))
        if not found:
            return False
        if len(found) > 1:
            logger.warning("Using microVM %s. This chat also has %s, from before the profile was renamed or the plugin was "
                           "updated. Its files are kept, and the chat goes back to it if you delete the first one.",
                           found[0][0], ", ".join(name for name, _ in found[1:]))
        self._name, unclaimed = found[0]
        if unclaimed:
            self._client.call("PATCH", f"/{self._name}/labels", {"labels": {OWNER: own}})
        return True

    def _info(self, name: str = "") -> dict:
        """Empty if there is no such microVM."""
        try:
            return self._client.call("GET", f"/{name or self._name}", retry_for=5)
        except SmolvmError as exc:
            if exc.status == 404:
                return {}
            raise

    def _state(self) -> Optional[str]:
        return self._info().get("state")

    def _create(self, image: str, cpus: int, memory_mb: int) -> None:
        try:
            self._client.call("POST", "", {
                "name": self._name, "image": image, "cpus": cpus, "memoryMb": memory_mb,
                "network": True, "entrypoint": KEEP_ALIVE,
                "egressRules": [{"cidr": cidr, "action": "deny"} for cidr in PRIVATE],
                # Closed until `_configure_network`. smolvm then also downloads the image itself.
                **({"allowedHosts": [NOWHERE]} if self._approvals else {}),
            }, timeout=BOOT_TIMEOUT)
        except SmolvmError as exc:
            if exc.status != 409:  # another Hermes process created it first
                raise

    def _boot(self) -> bool:
        """Returns whether it wasn't running with the right network, so that it had to be started."""
        if self._configure_network(self._info()):
            return False
        try:
            self._client.call("POST", f"/{self._name}/start", {}, timeout=BOOT_TIMEOUT)
        except SmolvmError as exc:
            if exc.status == 409 and self._state() == "running":  # another Hermes process started it first
                return True
            if exc.status == 400 and "egressInterceptor" in str(exc):
                raise RuntimeError(
                    "This chat's microVM was last started with an egress interceptor, which version 0.2 of the smolvm_remote "
                    "plugin used, and smolvm won't start it without one. To change that and keep its files, run this on the "
                    f"smolvm server: smolvm machine update --name {self._name} --no-egress-interceptor") from exc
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
            self._client.call("POST", f"/{self._name}/egress", {"allowHostPatterns": hosts})
        running = self._bind_credentials() and running
        if self._approvals:
            self._approvals.reset(self._name, hosts)
        elif limited:
            self._client.call("POST", f"/{self._name}/egress", {"resetAllowList": True, "allowAll": True})
        self._supplied = {}
        self._supply_credentials()
        return running

    def _bind_credentials(self) -> bool:
        """Returns whether a running microVM uses them already. If not, it's stopped now."""
        bindings = {"credentials": self._credentials.bindings() if self._credentials else []}
        path = f"/{self._name}/credential-bindings"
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
            self._client.call("PUT", f"/{self._name}/credential-values", {"values": values}, retry_for=5)
            self._supplied = values

    def _stop(self) -> None:
        self._client.call("POST", f"/{self._name}/stop", {}, timeout=60)

    def _follow_settings(self) -> None:
        """Site approvals that are turned on have to protect open chats too, and not only once they were idle."""
        if get_hermes_home() != self._home:  # a thread without the chat's profile would read another one's settings
            return
        with self._following:
            before, wanted = self._approvals, self._wanted_approvals(self._approvals)
            if wanted is before:
                return
            try:
                if self._state() is None:
                    raise self._deleted()
                self._approvals = wanted
                restarted = self._boot()
            except SmolvmUnreachable as exc:
                self._approvals = before  # so that the next command tries again
                raise EnvironmentConnectionError(str(exc)) from exc
            except Exception:
                self._approvals = before
                raise
            if restarted:
                self._begin_again()

    def _deleted(self) -> EnvironmentConnectionError:
        return EnvironmentConnectionError(f"The microVM {self._name} was deleted from the smolvm server")

    def _begin_again(self) -> None:
        """The microVM was stopped in between. Its files are kept, its processes are gone."""
        self._snapshot_ready = False
        self.init_session()
        self._mark_recreated()

    def _before_execute(self) -> None:
        try:
            state = self._state()
            if state == "running":
                if not _housekeeping.get():
                    self._refresh_credentials()
                return
            if state is None:
                raise self._deleted()
            self._boot()
        except SmolvmUnreachable as exc:
            raise EnvironmentConnectionError(str(exc)) from exc
        self._begin_again()

    def _refresh_credentials(self) -> None:
        try:
            self._supply_credentials()
        except (ValueError, SmolvmError) as exc:  # the command may not need them
            logger.warning("%s keeps the credentials it has: %s", self._name, exc)

    def execute(self, command: str, cwd: str = "", **kwargs) -> dict:
        shown = bool(kwargs.get("bounded_capture"))  # only the terminal tool sets it, for output the agent reads
        if cwd == "/" and not shown:  # only Hermes' housekeeping does that
            housekeeping = _housekeeping.set(True)
            try:
                return super().execute(command, cwd, **kwargs)
            finally:
                _housekeeping.reset(housekeeping)
        self._follow_settings()
        if self._approvals is None:
            return super().execute(command, cwd, **kwargs)
        watch = CommandWatch(self._approvals)
        token = _watch.set(watch)
        try:
            result = super().execute(command, cwd, **kwargs)
        finally:
            _watch.reset(token)
        if shown and (note := watch.note()):
            result["output"] = "\n".join(filter(None, [(result.get("output") or "").rstrip("\n"), note]))
        return result

    def _wait_for_process(self, proc, timeout: int = 120, **kwargs) -> dict:
        watch = _watch.get()
        if watch is None or not isinstance(proc, _RemoteProcess):
            return super()._wait_for_process(proc, timeout, **kwargs)
        proc.attend(watch, timeout)
        try:
            result = super()._wait_for_process(proc, NO_TIMEOUT, **kwargs)
        finally:
            proc.leave()
        if proc.timed_out:
            output = (result.get("output") or "") + f"\n[Command timed out after {timeout}s]"
            result.update(output=output.lstrip("\n"), returncode=124, hermes_timed_out=True)
        # A command can end before anyone looked. This has to happen here, in the thread that Hermes waits in: the
        # one that called `execute` may run an event loop, and Hermes refuses to ask from there.
        if result.get("returncode") != INTERRUPTED:
            watch.look(now=True)
        return result

    def _run_bash(self, cmd_string: str, *, login: bool = False, timeout: int = 120, stdin_data: Optional[str] = None):
        try:
            if stdin_data:  # JSON can't carry every byte, so send it as a file
                staged = self._staged_stdin_path()
                self._client.write_file(self._name, staged, stdin_data.encode("utf-8", "surrogateescape"))
                cmd_string = self._redirect_stdin_from_file(cmd_string, staged)
            argv = ["bash", "-l", "-c", cmd_string] if login else ["bash", "-c", cmd_string]
            return _RemoteProcess(self._client, self._name, argv, self._variables)
        except SmolvmUnreachable as exc:
            raise EnvironmentConnectionError(str(exc)) from exc

    def fetch_file(self, remote_path: str, local_dest: Path, *, max_bytes: int) -> None:
        quoted = shlex.quote(remote_path)
        found = self.execute(f"[ -f {quoted} ] && [ -r {quoted} ] && readlink -f {quoted}", rewrite_compound_background=False)
        path = (found.get("output") or "").strip().splitlines()
        if found.get("returncode") != 0 or not path:
            raise FileFetchError(f"could not read {remote_path!r} in the sandbox (missing, not a regular file, or unreadable)")
        try:
            data = self._client.read_file(self._name, path[-1], max_bytes + 1)
        except (SmolvmError, SmolvmUnreachable) as exc:
            raise FileFetchError(f"could not read {remote_path!r} in the sandbox: {exc}") from exc
        if len(data) > max_bytes:
            raise FileFetchError(f"{remote_path!r} exceeds the {max_bytes // (1024 * 1024)} MB delivery limit")
        Path(local_dest).write_bytes(data)

    def cleanup(self, *, force_remove: bool = False) -> None:
        """Hermes calls this when a chat has been idle for a while and has no background processes."""
        if not self._created:
            return
        self._created = False
        try:
            if force_remove or not self._persistent:
                self._client.call("DELETE", f"/{self._name}", timeout=60, force="true")
                if self._approvals:
                    self._approvals.forget()
                return
            if self._approvals:
                self._approvals.close()
            # Commands without a chat, such as from two terminals, share one microVM
            running = self._client.call("GET", f"/{self._name}/execs")["execs"]
            if not any(session.get("state") != "exited" for session in running):
                self._stop()
        except SmolvmError as exc:
            if exc.status != 404:
                raise
