"""Hermes terminal backend that runs the agent's commands in microVMs on a remote smolvm server.

Adapted from https://github.com/smol-machines/hermes-smolmachines (MIT), which only
runs microVMs on the same computer as Hermes.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
from functools import partial
from pathlib import Path
from typing import Any, Callable, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from .approvals import Answers, SiteApprovals, TemporarySites
from .client import SmolvmClient, SmolvmError, SmolvmUnreachable
from .credentials import Credentials

logger = logging.getLogger(__name__)

DEFAULT_IMAGE = "python:3.12-slim"


def variables(settings: Any, credentials: Optional[Credentials] = None) -> dict[str, str]:
    """The env setting, the way smolvm wants it. YAML makes numbers and booleans of some values."""
    if not isinstance(settings, dict):
        raise ValueError("The env setting of the smolvm_remote plugin must hold variables, each with its value")
    result = {}
    for name, value in settings.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(name)):
            raise ValueError(f"{name!r} in the env setting of the smolvm_remote plugin isn't the name of a variable")
        if not isinstance(value, (str, int, float)):
            raise ValueError(f"The variable {name} in the env setting of the smolvm_remote plugin needs a text as its value")
        result[name] = str(value).lower() if isinstance(value, bool) else str(value)
    if taken := result.keys() & (credentials.variables if credentials else set()):
        raise ValueError(
            f"{', '.join(sorted(taken))} can't be in the env setting of the smolvm_remote plugin, because a credential uses it")
    return result


class SmolvmRemoteProvider(TerminalEnvironmentProvider):
    name = "smolvm_remote"
    display_name = "smolvm server"

    def __init__(
        self, get_config: Any, directory: Callable[[], Path], request_approval: Optional[Callable[..., bool]] = None,
        answers: Optional[Answers] = None,
    ) -> None:
        """`directory` returns where the plugin keeps its files in the current profile."""
        self._get_config, self._directory = get_config, directory
        self._request_approval, self._answers = request_approval, answers or Answers()

    @property
    def description(self) -> str:
        return "Run terminal, file and code tools in a microVM on a smolvm server."

    def is_available(self) -> bool:
        directory = self._get_config("certificates", "")
        return bool(self._get_config("url", "") and directory) and all(
            (Path(directory) / name).is_file() for name in ("ca.crt", "client.crt", "client.key"))

    def create_environment(
        self,
        *,
        cwd: str,
        timeout: int,
        task_id: str = "default",
        image: Optional[str] = None,
        container_config: Optional[dict] = None,
        **kwargs: Any,
    ):
        from .environment import SmolvmEnvironment

        if self._get_config("git_name", "") or self._get_config("git_email", ""):
            raise ValueError(
                "The smolvm_remote plugin has no settings git_name and git_email. Clear them with `hermes config unset`, and set "
                "GIT_AUTHOR_NAME, GIT_AUTHOR_EMAIL, GIT_COMMITTER_NAME and GIT_COMMITTER_EMAIL in its env setting instead")
        cc = container_config or {}
        client, directory, credentials = self._client(), self._directory(), self._credentials()
        return SmolvmEnvironment(
            client,
            directory=directory,
            approvals=partial(self._site_approvals, client, TemporarySites(client, directory)),
            credentials=credentials,
            variables=variables(self._get_config("env", None) or {}, credentials),
            cwd=cwd,
            timeout=timeout,
            task_id=task_id,
            image=image or self._get_config("image", DEFAULT_IMAGE) or DEFAULT_IMAGE,
            cpus=max(1, int(cc.get("container_cpu") or 1)),
            memory_mb=int(cc.get("container_memory") or 2048),
            persistent=bool(cc.get("container_persistent", True)),
        )

    def _client(self) -> SmolvmClient:
        return SmolvmClient(self._get_config("url", ""), self._get_config("certificates", ""))

    def _credentials(self) -> Optional[Credentials]:
        settings = self._get_config("credentials", None)
        return Credentials(settings) if settings else None

    def _site_approvals(
        self, client: SmolvmClient, temporary: TemporarySites, current: Optional[SiteApprovals],
    ) -> Optional[SiteApprovals]:
        """The current ones if they match the settings, or else new ones."""
        if not self._get_config("url", ""):  # the settings can't be read now, which must not turn approvals off
            return current
        if not self._get_config("site_approvals", False):
            return None
        sites = str(self._get_config("allowed_sites", "") or "").split()
        if current and current.allowed_sites == sites:
            return current
        return SiteApprovals(client, sites, self._request_approval, self._answers, temporary)

    def close_expired_sites(self) -> None:
        """What an earlier Hermes process couldn't close, for example because it crashed."""
        try:
            directory = self._directory()
            if TemporarySites.pending(directory) and self.is_available():
                TemporarySites(self._client(), directory).resume()
        except (OSError, ValueError) as exc:  # the plugin has to load all the same
            logger.warning("Can't close the sites that were allowed for a while: %s", exc)


    def shell_hint(self, _arguments: str = "", *, session_key: str = "", **_: Any) -> str:
        """`/shell`: how to open a shell in this chat's microVM. Hermes calls it with the chat's profile set."""
        from hermes_constants import get_hermes_home

        from .machine import Machine
        from .names import chat_machines, installation

        home, own = get_hermes_home(), installation(self._directory())
        # The second is the key if one Hermes serves several profiles
        keys = [f"session:{session_key}", f"profile:{home.name}:session:{session_key}"] if session_key else ["default"]
        names = [name for key in keys for name in chat_machines(home, key, own)]
        try:
            machine = Machine(self._client(), names[0][0], self._directory(), None, None)
            if not machine.find(names, own):
                return "This chat has no microVM yet. It gets one when the agent runs its first command."
        except (OSError, ValueError, SmolvmError, SmolvmUnreachable) as exc:
            return f"Can't look for this chat's microVM: {exc}"
        profile = f"-p {home.name} " if home.parent.name == "profiles" else ""
        return ("To open a shell in this chat's microVM, run this in a terminal on the computer that runs Hermes:\n\n"
                f"```\nhermes {profile}smolvm shell {machine.name}\n```")

    def command_line(self, arguments: argparse.Namespace) -> int:
        """`hermes smolvm`"""
        from .names import installation

        try:
            from .shell import ShellMachine, choose, describe, machines
        except ImportError:
            print("hermes smolvm needs Linux or macOS", file=sys.stderr)
            return 1
        try:
            client, directory = self._client(), self._directory()
            own, name = installation(directory), getattr(arguments, "machine", None)
            if not name:
                found = machines(client, own)
                if not found:
                    print("This Hermes has no microVMs yet", file=sys.stderr)
                    return 1
                if arguments.action == "list":
                    print("\n".join(map(describe, found)))
                    return 0
            if not (sys.stdin.isatty() and sys.stdout.isatty()):
                raise ValueError("A shell needs a terminal")
            credentials = self._credentials()
            return ShellMachine(
                client, name or choose(found), directory,
                self._site_approvals(client, TemporarySites(client, directory), None), credentials,
            ).open(own, variables(self._get_config("env", None) or {}, credentials))
        except (EOFError, KeyboardInterrupt):
            return 130
        except (OSError, ValueError, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 1


def add_arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="List the microVMs of this Hermes, the newest first")
    shell = actions.add_parser("shell", help="Open a shell in a microVM")
    shell.add_argument("machine", nargs="?", help="Its name, which /shell shows in a chat. Without it, you can choose")


def register(ctx) -> None:
    answers = Answers()
    ctx.register_hook("post_approval_response", answers.heard)
    provider = SmolvmRemoteProvider(
        # Hermes 1.1.2 and older can't ask while a command runs
        ctx.get_config, lambda: ctx.state.data_dir, getattr(ctx, "request_approval", None), answers)
    ctx.register_terminal_environment_provider(provider)
    provider.close_expired_sites()
    ctx.register_cli_command(
        "smolvm", "Open a shell in a chat's microVM", add_arguments, lambda arguments: sys.exit(provider.command_line(arguments)))
    # "dispatch" makes it work while the agent does too
    ctx.register_command(
        "shell", provider.shell_hint, "Show how to open a shell in this chat's microVM", busy_policy="dispatch")
