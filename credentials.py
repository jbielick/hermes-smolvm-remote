"""Credentials that smolvm adds to a microVM's HTTPS requests, so that nothing in the microVM holds them.

The plugin's settings say which of Hermes' secrets go to which hosts. The secrets themselves come from Hermes, which
knows them by name and keeps each profile's apart. smolvm gets them over its API, keeps them in memory, and
only sends each one to the hosts listed for it.
"""

from __future__ import annotations

import base64
import re
from typing import Any, Optional

from agent.secret_scope import get_secret

KEYS = {"hosts", "secret", "env", "basic_user", "methods"}


class Credentials:
    def __init__(self, settings: Any) -> None:
        if not isinstance(settings, dict):
            raise ValueError(
                "The credentials setting of the smolvm_remote plugin holds the credentials themselves since version 0.5, "
                "and not the path of a file. The plugin's README says how to move them")
        self._entries = {str(name): self._entry(name, entry) for name, entry in settings.items()}

    @staticmethod
    def _entry(name: Any, entry: Any) -> dict[str, Any]:
        if not isinstance(entry, dict):
            raise ValueError(f"The credential {name} needs settings of its own, such as secret and hosts")
        if unknown := entry.keys() - KEYS:
            raise ValueError(f"The credential {name} has an unknown setting: {', '.join(sorted(map(str, unknown)))}")
        # `hermes config set` makes a single host a string
        entry = {key: value.split() if key in ("hosts", "methods") and isinstance(value, str) else value
                 for key, value in entry.items()}
        if missing := [key for key in ("secret", "hosts") if not entry.get(key)]:
            raise ValueError(f"The credential {name} needs {' and '.join(missing)}")
        if not re.fullmatch(r"[A-Z_][A-Z0-9_]*", str(entry["secret"])):  # perhaps the token itself, so don't repeat it
            raise ValueError(
                f"The secret of the credential {name} must be a name in capitals, digits and underscores. Save the token "
                "in Hermes under that name with `hermes config set`")
        if "env" in entry and "basic_user" in entry:
            raise ValueError(f"The credential {name} can have env or basic_user, not both")
        return entry

    @property
    def hosts(self) -> list[str]:
        return [host for entry in self._entries.values() for host in entry["hosts"]]

    @property
    def variables(self) -> set[str]:
        return {entry["env"] for entry in self._entries.values() if "env" in entry}

    def bindings(self) -> list[dict[str, Any]]:
        """What smolvm needs to know about each credential. Tokens aren't part of it."""
        return [{
            "name": name, "allowed_hosts": entry["hosts"],
            # With env, programs send a stand-in from that variable. Otherwise smolvm adds the header to every request.
            **({"environment_variable": entry["env"]} if "env" in entry else {"set_header": "authorization"}),
            **({"methods": entry["methods"]} if "methods" in entry else {}),
        } for name, entry in self._entries.items()]

    def values(self) -> dict[str, str]:
        return {name: self._value(name, entry) for name, entry in self._entries.items()}

    def _value(self, name: str, entry: dict[str, Any]) -> str:
        token = (get_secret(entry["secret"]) or "").strip()
        if not token:
            raise ValueError(
                f"The credential {name} needs the secret {entry['secret']}, which isn't set in this Hermes profile")
        if "env" in entry:
            return token
        user: Optional[str] = entry.get("basic_user")
        return f"Bearer {token}" if user is None else f"Basic {base64.b64encode(f'{user}:{token}'.encode()).decode()}"
