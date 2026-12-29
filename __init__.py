"""Hermes terminal backend that runs the agent's commands in microVMs on a remote smolvm server.

Adapted from https://github.com/smol-machines/hermes-smolmachines (MIT), which only
runs microVMs on the same computer as Hermes.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Callable, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from .approvals import Answers, SiteApprovals
from .client import SmolvmClient
from .credentials import Credentials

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
        self, get_config: Any, request_approval: Optional[Callable[..., bool]] = None, answers: Optional[Answers] = None,
    ) -> None:
        self._get_config, self._request_approval, self._answers = get_config, request_approval, answers or Answers()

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
        client = SmolvmClient(self._get_config("url", ""), self._get_config("certificates", ""))
        settings = self._get_config("credentials", None)
        credentials = Credentials(settings) if settings else None
        return SmolvmEnvironment(
            client,
            approvals=SiteApprovals(
                client, str(self._get_config("allowed_sites", "") or "").split(), self._request_approval, self._answers,
            ) if self._get_config("site_approvals", False) else None,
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


def register(ctx) -> None:
    answers = Answers()
    ctx.register_hook("post_approval_response", answers.heard)
    ctx.register_terminal_environment_provider(
        # Hermes 1.1.2 and older can't ask while a command runs
        SmolvmRemoteProvider(ctx.get_config, getattr(ctx, "request_approval", None), answers))
