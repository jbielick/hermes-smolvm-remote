"""A smolvm server that runs commands on this computer and answers the way smolvm 1.46.3 does. Needs `openssl`."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import pty
import re
import signal
import socket
import ssl
import struct
import subprocess
import tempfile
import termios
import threading
import time
from fnmatch import fnmatch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qsl

from websockets.frames import Opcode
from websockets.protocol import Protocol, Side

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

    def __init__(self, machine: str, command: list[str], environment: dict[str, str]) -> None:
        self.machine = machine
        self._output = tempfile.TemporaryFile()
        self._process = subprocess.Popen(
            command, stdout=self._output, stderr=subprocess.STDOUT, start_new_session=True, env=environment)

    def kill(self) -> None:
        if self._process.poll() is None:
            os.killpg(self._process.pid, signal.SIGKILL)

    @property
    def code(self) -> Optional[int]:
        return self._process.poll()

    def read(self, after: int, wait: float) -> dict[str, Any]:
        give_up = time.monotonic() + wait
        while True:
            code = self._process.poll()
            data = os.pread(self._output.fileno(), 1 << 20, after)
            if data or code is not None or time.monotonic() > give_up:
                return {"output": [{"data": base64.b64encode(data).decode()}] if data else [],
                        "next": after + len(data), "done": code is not None and not data, "exitCode": code}
            time.sleep(0.02)


class Terminal(Exec):
    """A command on a terminal, which a WebSocket shows."""

    def __init__(self, machine: str, body: dict[str, Any], environment: dict[str, str]) -> None:
        self.machine, self.output, self.applied, self.typed = machine, b"", 0, b""
        self._screen, inside = pty.openpty()
        self.resize(body["cols"], body["rows"])
        self._process = subprocess.Popen(
            body["command"], stdin=inside, stdout=inside, stderr=inside, start_new_session=True, env=environment,
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        os.close(inside)
        self._ended = threading.Event()
        threading.Thread(target=self._collect, daemon=True).start()

    def _collect(self) -> None:
        try:
            while data := os.read(self._screen, 1 << 16):
                self.output += data
        except OSError:
            pass  # it ended
        self._process.wait()
        self._ended.set()

    def resize(self, columns: int, rows: int) -> None:
        fcntl.ioctl(self._screen, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def attach(self, connection: socket.socket, after: int) -> None:
        """The way of `attach` in smolvm's src/api/handlers/exec_sessions.rs."""
        protocol = Protocol(Side.SERVER, max_size=None)

        def send(message: Any) -> None:
            if isinstance(message, bytes):
                protocol.send_binary(message)
            else:
                protocol.send_text(json.dumps(message).encode())

        send({"type": "hello", "stdinApplied": self.applied})
        connection.settimeout(0.02)
        while True:
            ended = self._ended.is_set()
            if data := self.output[after:]:
                send(struct.pack(">BQ", 1, after) + data)
                after += len(data)
            elif ended:
                send({"type": "exit", "exitCode": self.code if self.code >= 0 else None,
                      "error": None if self.code >= 0 else "deleted"})
                protocol.send_close()
            for piece in protocol.data_to_send():
                connection.sendall(piece)
            if ended and not data:
                return
            try:
                if not (received := connection.recv(1 << 16)):
                    return
            except TimeoutError:
                continue
            protocol.receive_data(received)
            for frame in protocol.events_received():
                if frame.opcode is Opcode.BINARY:
                    sequence, = struct.unpack_from(">Q", frame.data)
                    if sequence == self.applied + 1:
                        self.applied, self.typed = sequence, self.typed + frame.data[8:]
                        os.write(self._screen, frame.data[8:])
                    send({"type": "stdin", "applied": self.applied})
                elif frame.opcode is Opcode.TEXT and (event := json.loads(frame.data))["type"] == "resize":
                    self.resize(event["cols"], event["rows"])
                elif frame.opcode is Opcode.CLOSE:
                    return


class FakeSmolvm:
    def __init__(self, certificates: Path) -> None:
        self.machines: dict[str, dict[str, Any]] = {}
        self.requests: list[tuple[str, str, Any]] = []
        self.execs: dict[str, Exec] = {}
        self.attached: list[socket.socket] = []
        self.unreachable = False  # for WebSockets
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
                if path.endswith("/attach"):
                    self.attach(path.split("/")[3], int(dict(parse_qsl(query))["after"]))
                    return
                status, result = fake.route(self.command, path, body, dict(parse_qsl(query)))
                self.reply(status, json.dumps(result).encode())

            def attach(self, identity: str, after: int) -> None:
                self.close_connection = True
                if fake.unreachable:
                    return
                if identity not in fake.execs:
                    self.wfile.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
                    return
                key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
                self.wfile.write((
                    "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {base64.b64encode(hashlib.sha1(key.encode()).digest()).decode()}\r\n\r\n").encode())
                fake.attached.append(self.connection)
                try:
                    fake.execs[identity].attach(self.connection, after)
                except OSError:
                    pass  # the test cut it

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

    def cut(self) -> None:
        """Break the connections of all shells."""
        while self.attached:
            self.attached.pop().shutdown(socket.SHUT_RDWR)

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
                "state": "created", "allowed": body.get("allowedHosts"), "rules": body.get("egressRules"), "log": [],
                "labels": body.get("labels", {}),
                "bindings": [], "started_with_bindings": False, "values": {}, "interceptor": False}
            return 200, {}
        if method == "GET" and not name:
            return 200, {"machines": [
                {"name": name, "state": machine["state"], "labels": machine["labels"], "createdAt": number}
                for number, (name, machine) in enumerate(self.machines.items())]}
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
            if not running and not body.get("autoStart", True):
                return 409, {"error": "machine is not running and autoStart is false"}
            environment = body.get("env", {}) | {
                "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/tmp", "GATEWAY": f"{self._gateway}/{name}"}
            self.execs[body["execId"]] = (
                Terminal(name, body, environment) if body.get("tty") else Exec(name, body["command"], environment))
            return 200, {}
        if action == "execs":
            states = ["running" if session.code is None else "exited" for session in self.execs.values() if session.machine == name]
            return 200, {"execs": [{"state": state} for state in states + ["running"] * self.busy]}
        if match := re.fullmatch(r"execs/(\w+)", action):
            if match[1] not in self.execs:
                return 404, {"error": "no such exec"}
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
