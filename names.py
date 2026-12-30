"""Which microVM belongs to a chat. Its name comes from an ID for this Hermes home, the home's path and the chat's key.

The ID is there because the path and the key can be the same on two computers that use one smolvm server. MicroVMs
from version 0.6 and older have a name without it.

The path and the key contain the profile's name, so renaming a profile changes the names of its chats' microVMs.
Hermes keeps a list of a profile's earlier names, which leads back to the microVMs from before.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
from pathlib import Path

from hermes_cli.profiles import read_profile_meta

logger = logging.getLogger(__name__)


def machine_name(task_id: str, key: str) -> str:
    """The first part is for people. The hash of the key keeps chats apart."""
    slug = re.sub(r"[^a-z0-9]+", "-", task_id.lower()).strip("-")[:24].strip("-") or "default"
    return f"hermes-{slug}-{hashlib.sha256(key.encode()).hexdigest()[:12]}"


def installation(directory: Path) -> str:
    """The ID for this Hermes home, which is made on first use."""
    path = directory / "installation"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        draft = directory / f".installation-{uuid.uuid4().hex}"
        draft.write_text(uuid.uuid4().hex)
        try:
            os.link(draft, path)  # never replaces the ID that another process made in the meantime
        except FileExistsError:
            pass
        finally:
            draft.unlink()
    return path.read_text().strip()


def chat_machines(home: Path, task_id: str, own: str) -> list[tuple[str, bool]]:
    """The names a chat's microVM can have, best first: from now, then from before the profile was renamed, latest
    first. With each, whether it's without the ID `own`, so that another Hermes home could mean the same microVM."""
    names = []
    before = [(home.with_name(old), _task_before(task_id, home, old)) for old in reversed(_earlier_names(home))]
    for path, task in [(home, task_id), *before]:
        key = f"{path}\0{task}"
        names += [(machine_name(task, f"{own}\0{key}"), False), (machine_name(task, key), True)]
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
