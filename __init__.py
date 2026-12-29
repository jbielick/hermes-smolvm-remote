"""Hermes terminal backend that runs the agent's commands in microVMs on a remote smolvm server.

Adapted from https://github.com/smol-machines/hermes-smolmachines (MIT), which only
runs microVMs on the same computer as Hermes.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Optional

from agent.terminal_env_provider import TerminalEnvironmentProvider

from .approvals import Answers, SiteApprovals
from .client import SmolvmClient
from .credentials import Credentials

DEFAULT_IMAGE = "python:3.12-slim"


def git_identity(name: Any, email: Any) -> dict[str, str]:
    """The variables that git prefers over its own configuration, for the settings that aren't empty."""
    settings = {"NAME": str(name or "").strip(), "EMAIL": str(email or "").strip()}
    return {f"GIT_{person}_{setting}": value
            for person in ("AUTHOR", "COMMITTER") for setting, value in settings.items() if value}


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

        cc = container_config or {}
        client = SmolvmClient(self._get_config("url", ""), self._get_config("certificates", ""))
        credentials = self._get_config("credentials", None)
        return SmolvmEnvironment(
            client,
            approvals=SiteApprovals(
                client, str(self._get_config("allowed_sites", "") or "").split(), self._request_approval, self._answers,
            ) if self._get_config("site_approvals", False) else None,
            credentials=Credentials(credentials) if credentials else None,
            variables=git_identity(self._get_config("git_name", ""), self._get_config("git_email", "")),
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
