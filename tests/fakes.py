"""A smolvm server that runs commands on this computer and answers the way smolvm 1.46.3 does. Needs `openssl`."""

from __future__ import annotations

import base64
import json
import os
import re
import signal
import ssl
import subprocess
import tempfile
import threading
import time
from fnmatch import fnmatch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl

# Tells the server which site it wants, as a program in a microVM does with a DNS question
GUEST = """
import os, sys, time, urllib.request
site, patience = sys.argv[1], float(sys.argv[2])
give_up = time.monotonic() + patience
while True:
    with urllib.request.urlopen(f"{os.environ['GATEWAY']}/{site}") as answer:
        said = answer.read().decode()
    if said == "connected" or time.monotonic() > give_up:
        break
    time.sleep(0.2)
print(site, said)
"""


def visit(site: str, patience: float = 0) -> str:
    """A command that connects to a site, and tries again for as long as it has patience."""
    return f"python3 -c '{GUEST.replace(chr(39), chr(39) + chr(92) + chr(39) * 2)}' {site} {patience}"


class Exec:
    """A command whose output is kept, as smolvm keeps it, so that reading it never blocks the command."""

    def __init__(self, command: list[str], environment: dict[str, str]) -> None:
        self._output = tempfile.TemporaryFile()
        self._process = subprocess.Popen(
            command, stdout=self._output, stderr=subprocess.STDOUT, start_new_session=True, env=environment)

    def kill(self) -> None:
        if self._process.poll() is None:
            os.killpg(self._process.pid, signal.SIGKILL)

    def read(self, after: int, wait: float) -> dict[str, Any]:
        give_up = time.monotonic() + wait
        while True:
            code = self._process.poll()
            data = os.pread(self._output.fileno(), 1 << 20, after)
            if data or code is not None or time.monotonic() > give_up:
                return {"output": [{"data": base64.b64encode(data).decode()}] if data else [],
                        "next": after + len(data), "done": code is not None and not data, "exitCode": code}
            time.sleep(0.02)


class FakeSmolvm:
    def __init__(self, certificates: Path) -> None:
        self.machines: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.execs: dict[str, Exec] = {}
        self.broken: Optional[str] = None  # an action that fails
        self.busy = False  # whether something else runs in the microVMs, such as another terminal's command
        fake = self

        class Api(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                pass

            def answer(self) -> None:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.loads(raw) if raw else None
                path, _, query = self.path.removeprefix("/api/v1/machines").partition("?")
                fake.requests.append((self.command, path, body))
                status, result = fake.route(self.command, path, body, dict(parse_qsl(query)))
                self.reply(status, json.dumps(result).encode())

            def reply(self, status: int, data: bytes) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = answer

        class Gateway(Api):
            def do_GET(self) -> None:
                _, machine, site = self.path.split("/")
                self.reply(200, b"connected" if fake.connect(fake.machines[machine], site) else b"refused")

        tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        tls.load_cert_chain(certificates / "server.crt", certificates / "server.key")
        api, gateway = (ThreadingHTTPServer(("127.0.0.1", 0), handler) for handler in (Api, Gateway))
        api.socket = tls.wrap_socket(api.socket, server_side=True, do_handshake_on_connect=False)
        for server in (api, gateway):
            server.daemon_threads = True
            threading.Thread(target=server.serve_forever, daemon=True).start()
        self.url, self._gateway = f"https://127.0.0.1:{api.server_port}", f"http://127.0.0.1:{gateway.server_port}"

    @staticmethod
    def allows(allowed: Optional[list[str]], site: str) -> bool:
        return allowed is None or any(fnmatch(site, pattern) for pattern in allowed)

    def connect(self, machine: dict[str, Any], site: str) -> bool:
        if self.allows(machine["allowed"], site):
            return True
        is_address = site[0].isdigit()
        machine["log"].append({"timestamp": "2026-08-13T02:31:05Z", "operation": "connect" if is_address else "resolve",
                               "dest": f"{site}:443" if is_address else site})
        return False

    def route(self, method: str, path: str, body: Any, query: dict[str, str]) -> tuple[int, Any]:
        name, _, action = path.lstrip("/").partition("/")
        if action and action == self.broken:
            return 500, {"error": "broken"}
        if method == "POST" and not name:
            self.machines[body["name"]] = {
                "state": "created", "allowed": body.get("allowedHosts"), "rules": body.get("egressRules"), "log": [], "labels": {},
                "bindings": [], "started_with_bindings": False, "values": {}, "interceptor": False}
            return 200, {}
        machine = self.machines.get(name)
        if machine is None:
            return 404, {"error": "not found"}
        running = machine["state"] == "running"
        if method == "GET" and not action:
            return 200, {"state": machine["state"], "labels": machine["labels"]} | (
                {} if machine["allowed"] is None else {"allowedHosts": machine["allowed"]})
        if method == "PATCH" and action == "labels":
            machine["labels"].update(body["labels"])
            return 200, {}
        if action == "start":
            if machine["interceptor"]:
                return 400, {"error": "this machine requires egressInterceptor.address and egressInterceptor.token on every start"}
            machine.update(state="running", started_with_bindings=bool(machine["bindings"]))
            return 200, {}
        if action == "stop":
            machine["state"] = "stopped"
            return 200, {}
        if action == "egress":
            return self.egress(machine, running, body)
        if action == "egress-events":
            return 200, {"events": machine["log"][-int(query["limit"]):]}
        if action == "credential-bindings":
            if any(not self.allows(machine["allowed"], host) for binding in body["credentials"] for host in binding["allowed_hosts"]):
                return 400, {"error": "host is not reachable under the machine's network allow_hosts"}
            machine["bindings"] = body["credentials"]
            live = running and machine["started_with_bindings"]
            return 200, {"bindings": [], "live": live, "atNextStart": running and not live}
        if action == "credential-values":
            if body["values"].keys() - {binding["name"] for binding in machine["bindings"]}:
                return 400, {"error": "no such credential binding"}
            machine["values"] = body["values"]
            return 204, None
        if action == "execs" and method == "POST":
            self.execs[body["execId"]] = Exec(body["command"], body.get("env", {}) | {
                "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "GATEWAY": f"{self._gateway}/{name}"})
            return 200, {}
        if action == "execs":
            return 200, {"execs": [{"state": "running"}] if self.busy else []}
        if match := re.fullmatch(r"execs/(\w+)", action):
            if method == "DELETE":
                self.execs[match[1]].kill()
                return 200, {}
            return 200, self.execs[match[1]].read(int(query["after"]), float(query["wait"]))
        return 404, {"error": "no such action"}

    def egress(self, machine: dict[str, Any], running: bool, body: dict[str, Any]) -> tuple[int, Any]:
        removed = [site.removesuffix("/32") for site in [*body.get("removeAllowHosts", []), *body.get("removeAllowCidrs", [])]]
        before = [] if body.get("resetAllowList") else machine["allowed"] or []
        if set(removed) - set(before):
            return 400, {"error": "not in the machine's allowed hosts"}
        after = [site for site in before if site not in removed]
        after += [site.removesuffix("/32") for site in [*body.get("allowHostPatterns", []), *body.get("allowCidrs", [])]]
        if running and (machine["allowed"] is None or not after):
            return 409, {"error": "its egress can only change while it is stopped"}
        if any(not self.allows(after or None, host) for binding in machine["bindings"] for host in binding["allowed_hosts"]):
            return 400, {"error": "host is not reachable under the machine's network allow_hosts"}
        machine["allowed"] = after or None
        return 200, {}


def make_certificates(directory: Path) -> None:
    """A CA, a server for 127.0.0.1 and a client."""
    def openssl(*arguments: str) -> None:
        subprocess.run(["openssl", *arguments], cwd=directory, check=True, capture_output=True)

    new = ["-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes"]
    openssl("req", "-x509", *new, "-days", "2", "-subj", "/CN=ca", "-keyout", "ca.key", "-out", "ca.crt",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    for name, extension in (("server", "subjectAltName=IP:127.0.0.1"), ("client", "extendedKeyUsage=clientAuth")):
        (directory / "extensions").write_text(f"{extension}\nauthorityKeyIdentifier=keyid\nsubjectKeyIdentifier=hash\n")
        openssl("req", *new, "-subj", f"/CN={name}", "-keyout", f"{name}.key", "-out", f"{name}.csr")
        openssl("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.crt", "-CAkey", "ca.key", "-days", "2",
                "-extfile", "extensions", "-out", f"{name}.crt")
