"""The user's own shell in a microVM, for `hermes smolvm shell`. Not for Windows, which has no `termios`.

smolvm runs the shell and keeps its output, so that a dropped connection goes on where it stopped.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import select
import signal
import struct
import sys
import termios
import threading
import time
import tty
import uuid
from typing import Any, Optional

from websockets.exceptions import InvalidStatus, WebSocketException

from .client import SmolvmClient, SmolvmError
from .machine import BOOT_TIMEOUT, OWNER, Machine

# How long smolvm keeps a shell that lost its connection
DETACHED = 120
HEADER = struct.Struct(">BQ")  # of smolvm's output: which stream, and the offset
SEQUENCE = struct.Struct(">Q")  # of the input
LOST = (OSError, WebSocketException)
# smolvm's answers to keys that came too late, because the shell has ended or is about to
ENDING = ("EXEC_EXITED", "CONFLICT")


class Shell:
    """One shell, from its start until it ends or can't be reached any more."""

    def __init__(self, client: SmolvmClient, machine: str, variables: dict[str, str], keyboard: int, screen: int) -> None:
        self._client, self._keyboard, self._screen = client, keyboard, screen
        identity = uuid.uuid4().hex
        self._path = f"/{machine}/execs/{identity}"
        self._offset = self._sequence = 0
        self._unsent: dict[int, bytes] = {}  # what smolvm hasn't confirmed
        self._socket: Any = None
        self._sending = threading.Lock()
        self._wake_read, self._wake_write = os.pipe()
        columns, rows = os.get_terminal_size(screen)
        # Not `autoStart`, which would skip the site approvals
        client.call("POST", f"/{machine}/execs", {
            "command": ["bash", "-c", "cd ~; exec bash -l"], "execId": identity, "env": variables, "tty": True,
            "cols": columns, "rows": rows, "autoStart": False}, timeout=BOOT_TIMEOUT, retry_for=10)

    def resized(self, *_: Any) -> None:
        """For a signal handler, which must not send anything itself: the main thread could be sending already."""
        os.write(self._wake_write, b"r")

    def run(self) -> int:
        threading.Thread(target=self._type, daemon=True).start()
        give_up: Optional[float] = None  # set while there is no connection
        said = False
        while True:
            try:
                with self._client.socket(f"{self._path}/attach", after=self._offset) as socket:
                    give_up, said = None, False
                    if (code := self._show(socket)) is not None:
                        return code
            except InvalidStatus as exc:
                if exc.response.status_code < 500:
                    self._say("the shell is gone")
                    return 1
            except LOST:
                pass
            if give_up is None:
                # Says nothing yet: a shell's end can reset the connection before the exit code is read,
                # and the next connection gets it
                give_up = time.monotonic() + DETACHED
                time.sleep(0.1)
                continue
            if not said:
                self._say("connection lost, trying again")
                said = True
            elif time.monotonic() > give_up:
                self._say("no connection to the smolvm server")
                return 1
            time.sleep(1)

    def end(self) -> None:
        with self._sending:
            self._socket = None
        os.write(self._wake_write, b"q")
        try:
            self._client.call("DELETE", self._path, timeout=10)
        except SmolvmError:
            pass  # it ended already

    def _show(self, socket: Any) -> Optional[int]:
        """Returns the exit code, or None if the connection ended before the shell."""
        try:
            for message in socket:
                if isinstance(message, bytes):
                    _, offset = HEADER.unpack_from(message)
                    data = message[HEADER.size:]
                    self._write(data)
                    self._offset = offset + len(data)
                    # The server closes the connection right after the exit code, which is still to be read then
                    with contextlib.suppress(*LOST):
                        socket.send(json.dumps({"type": "ack", "offset": self._offset}))
                    continue
                event = json.loads(message)
                if event["type"] == "hello":
                    self._resume(socket, event["stdinApplied"])
                elif event["type"] == "stdin":
                    self._confirm(event["applied"])
                elif event["type"] == "error" and event.get("code") not in ENDING:
                    return None  # it didn't take a key, and takes no later ones until that one is sent again
                elif event["type"] == "lost":
                    self._say("some output was lost")
                elif event["type"] == "exit":
                    if event.get("error"):
                        self._say(event["error"])
                    return 1 if event.get("exitCode") is None else event["exitCode"]
        finally:
            with self._sending:
                self._socket = None
        return None

    def _resume(self, socket: Any, applied: int) -> None:
        self._confirm(applied)
        with self._sending:
            with contextlib.suppress(*LOST):  # as with "ack"
                for sequence, data in sorted(self._unsent.items()):
                    socket.send(SEQUENCE.pack(sequence) + data)
            self._socket = socket
        self.resized()  # the window can have another size by now

    def _confirm(self, applied: int) -> None:
        with self._sending:
            for sequence in [sequence for sequence in self._unsent if sequence <= applied]:
                del self._unsent[sequence]

    def _type(self) -> None:
        """Sends the keys and the window's size."""
        while True:
            ready, _, _ = select.select([self._keyboard, self._wake_read], [], [])
            if self._wake_read in ready:
                if b"q" in os.read(self._wake_read, 1024):
                    return
                columns, rows = os.get_terminal_size(self._screen)
                self._send(json.dumps({"type": "resize", "cols": columns, "rows": rows}))
            if self._keyboard in ready:
                try:
                    data = os.read(self._keyboard, 1 << 16)
                except OSError:
                    data = b""
                if not data:  # the terminal is gone
                    os.kill(os.getpid(), signal.SIGHUP)
                    return
                with self._sending:
                    self._sequence += 1
                    self._unsent[self._sequence] = data
                    sequence = self._sequence
                self._send(SEQUENCE.pack(sequence) + data)

    def _send(self, message: Any) -> None:
        with self._sending:
            socket = self._socket
        if socket is not None:
            try:
                socket.send(message)
            except LOST:
                pass  # keys are sent again with the next connection

    def _write(self, data: bytes) -> None:
        while data:
            data = data[os.write(self._screen, data):]

    def _say(self, text: str) -> None:
        self._write(f"\r\n[smolvm server: {text}]\r\n".encode())


def machines(client: SmolvmClient, own: str) -> list[dict[str, Any]]:
    """This Hermes home's microVMs, the newest first."""
    found = [machine for machine in client.call("GET", "")["machines"] if (machine.get("labels") or {}).get(OWNER) == own]
    return sorted(found, key=lambda machine: machine.get("createdAt") or 0, reverse=True)


class ShellMachine(Machine):
    """A chat's microVM, for a shell from another process than the one that runs the chat."""

    def open(self, own: str, variables: dict[str, str]) -> int:
        info = self._info() if re.fullmatch(r"[a-z0-9][a-z0-9-]*", self.name) else {}
        if (info.get("labels") or {}).get(OWNER) != own:
            raise ValueError(f"This Hermes has no microVM {self.name}. `hermes smolvm list` shows the ones it has")
        for number in (signal.SIGHUP, signal.SIGTERM):  # the terminal was closed
            signal.signal(number, lambda *_: sys.exit(1))
        try:
            # A running one is left as it is, because its chat may be using it
            if info["state"] != "running":
                print(f"Starting {self.name} ...", file=sys.stderr)
                self._leave_running()
                self._boot()
            return self._attach(variables)
        finally:
            for number in (signal.SIGHUP, signal.SIGTERM):
                signal.signal(number, signal.SIG_IGN)
            if self._unattended.exists():
                running = self._info().get("state") == "running"
                if not (running and self._in_use()):
                    if running:
                        self._stop()
                    self._unattended.unlink(missing_ok=True)

    def _attach(self, variables: dict[str, str]) -> int:
        keyboard, screen = sys.stdin.fileno(), sys.stdout.fileno()
        terminal = {name: os.environ[name] for name in ("TERM", "COLORTERM") if os.environ.get(name)}
        shell = Shell(self._client, self.name, {**terminal, **variables}, keyboard, screen)
        before = termios.tcgetattr(keyboard)
        try:
            tty.setraw(keyboard, termios.TCSADRAIN)  # keeps what was typed already
            signal.signal(signal.SIGWINCH, shell.resized)
            return shell.run()
        finally:
            signal.signal(signal.SIGWINCH, signal.SIG_DFL)
            try:
                termios.tcsetattr(keyboard, termios.TCSADRAIN, before)
            except termios.error:
                pass  # the terminal is gone
            shell.end()


def describe(machine: dict[str, Any]) -> str:
    created = time.strftime("%Y-%m-%d %H:%M", time.localtime(machine.get("createdAt") or 0))
    return f"{machine['state']:8}  {created}  {machine['name']}"


def choose(found: list[dict[str, Any]]) -> str:
    for number, machine in enumerate(found, 1):
        print(f"{number:3}  {describe(machine)}")
    answer = input("Which one? ").strip()
    if not answer.isdigit() or not 1 <= int(answer) <= len(found):
        raise ValueError("That isn't one of the numbers")
    return found[int(answer) - 1]["name"]
