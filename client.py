"""The few smolvm API calls the plugin needs, over HTTPS with a client certificate."""

from __future__ import annotations

import http.client
import json
import ssl
import time
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode, urlsplit

MACHINES = "/api/v1/machines"


class SmolvmError(RuntimeError):
    """The server answered with an error."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"smolvm server: {message} (HTTP {status})")
        self.status = status


class SmolvmUnreachable(RuntimeError):
    """The server didn't answer."""


class SmolvmClient:
    def __init__(self, url: str, certificates: str) -> None:
        parts = urlsplit(url)
        if parts.scheme != "https" or not parts.hostname:
            raise ValueError(f"The smolvm server address must start with https://, not {url!r}")
        self._url, self._address = url, (parts.hostname, parts.port or 443)
        directory = Path(certificates)
        self._tls = ssl.create_default_context(cafile=str(directory / "ca.crt"))
        self._tls.load_cert_chain(directory / "client.crt", directory / "client.key")

    def _send(self, method: str, path: str, body: Optional[bytes], content_type: str, timeout: float, limit: int) -> bytes:
        connection = http.client.HTTPSConnection(*self._address, timeout=timeout, context=self._tls)
        try:
            connection.request(method, MACHINES + path, body, {"Content-Type": content_type} if body is not None else {})
            response = connection.getresponse()
            data = response.read(limit) if limit >= 0 else response.read()
        except (OSError, http.client.HTTPException) as exc:
            raise SmolvmUnreachable(f"No answer from the smolvm server at {self._url}: {exc or type(exc).__name__}") from exc
        finally:
            connection.close()
        if response.status >= 400:
            try:
                message = json.loads(data)["error"]
            except (ValueError, KeyError, TypeError):
                message = data[:300].decode("utf-8", "replace") or response.reason
            raise SmolvmError(response.status, str(message))
        return data

    def call(
        self, method: str, path: str, body: Any = None, *, timeout: float = 30, retry_for: float = 0, **query: Any
    ) -> Any:
        """Send JSON, return JSON. `retry_for` is only for calls that are safe to repeat."""
        path += f"?{urlencode(query)}" if query else ""
        payload = None if body is None else json.dumps(body).encode()
        give_up = time.monotonic() + retry_for
        while True:
            try:
                data = self._send(method, path, payload, "application/json", timeout, -1)
                return json.loads(data) if data.strip() else None
            except SmolvmUnreachable:
                if time.monotonic() >= give_up:
                    raise
                time.sleep(1)

    def socket(self, path: str, **query: Any) -> Any:
        """A WebSocket. Raises what the `websockets` library raises, which Hermes brings along."""
        from websockets.sync.client import connect

        host, port = self._address
        host = f"[{host}]" if ":" in host else host
        return connect(f"wss://{host}:{port}{MACHINES}{path}?{urlencode(query)}", ssl=self._tls, proxy=None,
                       compression=None, max_size=None, open_timeout=15, close_timeout=2)

    def write_file(self, machine: str, path: str, data: bytes) -> None:
        self._send("PUT", f"/{machine}/files/{quote(path, safe='')}?mode=600", data, "application/octet-stream", 300, -1)

    def read_file(self, machine: str, path: str, limit: int) -> bytes:
        return self._send("GET", f"/{machine}/files/{quote(path, safe='')}", None, "", 300, limit)
