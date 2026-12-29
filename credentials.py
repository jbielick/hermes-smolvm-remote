"""Credentials that smolvm adds to a microVM's HTTPS requests, so that nothing in the microVM holds them.

A JSON file says which of Hermes' secrets go to which hosts. The secrets themselves come from Hermes, which
knows them by name and keeps each profile's apart. smolvm gets them over its API, keeps them in memory, and
only sends each one to the hosts listed for it.
"""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any, Optional

from agent.secret_scope import get_secret

KEYS = {"name", "hosts", "secret", "env", "basic_user", "methods"}


class Credentials:
    def __init__(self, path: str) -> None:
        self._entries: list[dict[str, Any]] = json.loads(Path(path).expanduser().read_text("utf-8"))
        for entry in self._entries:
            if "token_file" in entry:
                raise ValueError(
                    f"{path}: token_file was replaced in version 0.4 of the smolvm_remote plugin. Save the token in Hermes with "
                    "`hermes config set EXAMPLE_TOKEN <token>`, and replace token_file with \"secret\": \"EXAMPLE_TOKEN\"")
            if unknown := entry.keys() - KEYS:
                raise ValueError(f"{path}: unknown setting {', '.join(sorted(unknown))}")
            if missing := {"name", "hosts", "secret"} - entry.keys():
                raise ValueError(f"{path}: a credential needs {', '.join(sorted(missing))}")
            if "env" in entry and "basic_user" in entry:
                raise ValueError(f"{path}: {entry['name']} can have env or basic_user, not both")

    @property
    def hosts(self) -> list[str]:
        return [host for entry in self._entries for host in entry["hosts"]]

    def bindings(self) -> list[dict[str, Any]]:
        """What smolvm needs to know about each credential. Tokens aren't part of it."""
        return [{
            "name": entry["name"], "allowed_hosts": entry["hosts"],
            # With env, programs send a stand-in from that variable. Otherwise smolvm adds the header to every request.
            **({"environment_variable": entry["env"]} if "env" in entry else {"set_header": "authorization"}),
            **({"methods": entry["methods"]} if "methods" in entry else {}),
        } for entry in self._entries]

    def values(self) -> dict[str, str]:
        return {entry["name"]: self._value(entry) for entry in self._entries}

    def _value(self, entry: dict[str, Any]) -> str:
        token = (get_secret(entry["secret"]) or "").strip()
        if not token:
            raise ValueError(
                f"The credential {entry['name']} needs the secret {entry['secret']}, which isn't set in this Hermes profile")
        if "env" in entry:
            return token
        user: Optional[str] = entry.get("basic_user")
        return f"Bearer {token}" if user is None else f"Basic {base64.b64encode(f'{user}:{token}'.encode()).decode()}"
