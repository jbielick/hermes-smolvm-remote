"""Which microVM belongs to a chat. Its name comes from the Hermes profile's home and the chat's key.

Both contain the profile's name, so renaming a profile changes the names of its chats' microVMs. Hermes keeps
a list of a profile's earlier names, which leads back to the microVMs from before.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
from pathlib import Path

from hermes_cli.profiles import read_profile_meta

logger = logging.getLogger(__name__)


def machine_name(task_id: str, key: str) -> str:
    """The first part is for people. The hash of the key keeps chats apart."""
    slug = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-")[:24].strip("-") or "default"
    return f"hermes-{slug}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"


def chat_machines(home: Path, task_id: str) -> list[str]:
    """The name of a chat's microVM, then the names it had before the profile was renamed, latest first."""
    names = [machine_name(task_id, f"{home}\0{task_id}")]
    for old in reversed(_earlier_names(home)):
        task = _task_before(task_id, home, old)
        names.append(machine_name(task, f"{home.with_name(old)}\0{task}"))
    return names


def _earlier_names(home: Path) -> list[str]:
    """Without the names that another profile has or had too, because the microVMs could be that profile's.
    `hermes profile create --clone-all` copies the list, for example."""
    earlier = [name for name in read_profile_meta(home)["previous_names"] if name != home.name]
    if not earlier:
        return []
    taken = set()
    for other in home.parent.iterdir():
        if other != home and other.is_dir():
            taken.update([other.name, *read_profile_meta(other)["previous_names"]])
    if shared := taken.intersection(earlier):
        logger.warning("Not looking for microVMs from when profile %s was called %s, because another profile has or had "
                       "that name too", home.name, ", ".join(sorted(shared)))
    return [name for name in earlier if name not in taken]


def _task_before(task_id: str, home: Path, old: str) -> str:
    """The key that Hermes gave this chat then: `profile:<name>:session:agent:<name>:<chat>`, where the first
    part is only there if one Hermes serves several profiles, or `home:<path>` for work without a chat."""
    path = Path(os.path.realpath(home))
    if task_id == f"home:{path}":
        return f"home:{path.with_name(old)}"
    start = ""
    if task_id.startswith(f"profile:{home.name}:"):
        start, task_id = f"profile:{old}:", task_id.removeprefix(f"profile:{home.name}:")
    session = f"session:{_namespace(home.name)}:"
    if task_id.startswith(session):
        task_id = f"session:{_namespace(old)}:{task_id.removeprefix(session)}"
    return start + task_id


def _namespace(profile: str) -> str:
    return "agent:main~" if profile == "main" else f"agent:{profile}"  # agent:main is the default profile
