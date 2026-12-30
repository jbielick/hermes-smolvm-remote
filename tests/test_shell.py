"""Runs `hermes smolvm` on a terminal, as Hermes' Terminal tab does, and `/shell`."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import pty
import re
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Iterator, Optional
from unittest import mock

from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override

from smolvm_remote import SmolvmRemoteProvider

from .fakes import Terminal, visit
from .test_approvals import SmolvmTest

PROGRAM = """
import argparse, json, sys
import tests
from pathlib import Path
from smolvm_remote import SmolvmRemoteProvider, add_arguments
settings, directory = json.loads(sys.argv[1]), Path(sys.argv[2])
parser = argparse.ArgumentParser()
add_arguments(parser)
provider = SmolvmRemoteProvider(lambda key, default=None: settings.get(key, default), lambda: directory)
sys.exit(provider.command_line(parser.parse_args(sys.argv[3:])))
"""


class Tab:
    """A terminal tab with `hermes smolvm` in it."""

    def __init__(self, command: list[str], columns: int = 100) -> None:
        self._screen, self.inside = pty.openpty()
        self.resize(columns)
        self.before = termios.tcgetattr(self.inside)
        self.output = ""
        self.process = subprocess.Popen(
            command, stdin=self.inside, stdout=self.inside, stderr=self.inside, start_new_session=True,
            cwd=Path(__file__).parent.parent, env={**os.environ, "TERM": "xterm-256color"},
            preexec_fn=lambda: fcntl.ioctl(0, termios.TIOCSCTTY, 0))
        threading.Thread(target=self._collect, daemon=True).start()

    def _collect(self) -> None:
        with contextlib.suppress(OSError):
            while data := os.read(self._screen, 1 << 16):
                self.output += data.decode(errors="replace")

    def resize(self, columns: int) -> None:
        fcntl.ioctl(self._screen, termios.TIOCSWINSZ, struct.pack("HHHH", 30, columns, 0, 0))

    def type(self, text: str) -> None:
        os.write(self._screen, text.encode())

    def wait_for(self, pattern: str) -> re.Match[str]:
        give_up = time.monotonic() + 20
        while not (match := re.search(pattern, self.output)):
            if time.monotonic() > give_up:
                raise AssertionError(f"{pattern!r} didn't appear in {self.output!r}")
            time.sleep(0.02)
        return match

    def close(self) -> None:
        self.process.kill()
        self.process.wait()
        for end in (self._screen, self.inside):
            with contextlib.suppress(OSError):
                os.close(end)


class ShellTest(SmolvmTest):
    def setUp(self) -> None:
        super().setUp()
        self.settings: dict[str, Any] = {"url": self.smolvm.url, "certificates": str(self.directory)}

    @contextlib.contextmanager
    def tab(self, *arguments: str) -> Iterator[Tab]:
        tab = Tab([sys.executable, "-c", PROGRAM, json.dumps(self.settings), str(self.files()), *arguments])
        try:
            yield tab
        finally:
            tab.close()

    @contextlib.contextmanager
    def shell(self, machine: str) -> Iterator[Tab]:
        with self.tab("shell", machine) as tab:
            tab.type("echo rea''dy\n")
            tab.wait_for("ready")
            yield tab

    def leave(self, tab: Tab) -> int:
        tab.type("exit 7\n")
        return tab.process.wait(20)

    def eventually(self, condition: Any) -> None:
        give_up = time.monotonic() + 10
        while not condition() and time.monotonic() < give_up:
            time.sleep(0.02)
        self.assertTrue(condition())

    @property
    def terminal(self) -> Terminal:
        (terminal,) = [session for session in self.smolvm.execs.values() if isinstance(session, Terminal)]
        return terminal


class UsingAShell(ShellTest):
    def test_it_is_a_real_terminal(self) -> None:
        self.settings["env"] = {"COLOR": "blue"}
        with self.shell(self.environment().name) as tab:
            tab.type("test -t 0 && echo on-a''-terminal; stty size; echo $COLOR-$TERM; pwd\n")
            tab.wait_for(r"on-a-terminal\s+30 100\s+blue-xterm-256color\s+/tmp\s")
            tab.resize(70)
            tab.process.send_signal(signal.SIGWINCH)
            time.sleep(0.5)
            tab.type("stty size\n")
            tab.wait_for("30 70")
            tab.type("sleep 100\n")
            time.sleep(0.3)
            tab.type("\x03echo went''on\n")
            tab.wait_for("wenton")
            self.assertEqual(self.leave(tab), 7)
            self.assertEqual(termios.tcgetattr(tab.inside), tab.before)

    def test_leaving_does_not_look_like_a_lost_connection(self) -> None:
        name = self.environment().name
        for _ in range(5):
            with self.shell(name) as tab:
                tab.type("trap 'seq 20000; echo good''bye' EXIT\n")
                time.sleep(0.2)
                tab.type("\x04")
                self.assertEqual(tab.process.wait(20), 0)
                tab.wait_for("goodbye")
                self.assertNotIn("smolvm server", tab.output)

    def test_a_dropped_connection_goes_on_where_it_stopped(self) -> None:
        with self.shell(self.environment().name) as tab:
            tab.type("for i in 1 2 3 4 5 6; do echo line$i; sleep 0.3; done\n")
            tab.wait_for("line2")
            self.smolvm.unreachable = True
            self.smolvm.cut()
            tab.wait_for("connection lost, trying again")
            tab.type("echo typed''offline\n")
            time.sleep(0.5)
            self.smolvm.unreachable = False
            tab.wait_for("typedoffline")
            self.assertEqual(re.findall(r"line\d", tab.output), [f"line{number}" for number in range(1, 7)])
            self.assertEqual(self.terminal.typed.count(b"offline"), 1)
            self.assertEqual(self.leave(tab), 7)

    def test_a_shell_that_is_gone_ends_the_command(self) -> None:
        with self.shell(self.environment().name) as tab:
            self.smolvm.unreachable = True
            self.smolvm.cut()
            tab.wait_for("connection lost")
            self.terminal.kill()
            self.smolvm.execs.clear()
            self.smolvm.unreachable = False
            tab.wait_for("the shell is gone")
            self.assertEqual(tab.process.wait(20), 1)


class StartingAndStopping(ShellTest):
    def test_an_idle_microvm_is_started_with_its_protection_and_stopped_again(self) -> None:
        environment = self.environment(approvals=False)  # it could reach every site then
        environment.cleanup()
        self.assertEqual(self.machine["state"], "stopped")
        self.settings["site_approvals"] = True
        with self.shell(environment.name) as tab:
            tab.type(visit("evil.example") + "\n")
            tab.wait_for("evil.example refused")
            self.assertEqual(self.leave(tab), 7)
        self.assertEqual(self.machine["state"], "stopped")

    def test_the_microvm_of_an_open_chat_is_left_as_it_is(self) -> None:
        environment, self.answers = self.environment(), []
        environment._approvals.allow("pypi.org", lasting=True)
        with self.shell(environment.name) as tab:
            self.assertEqual(self.leave(tab), 7)
        self.assertEqual(self.machine["state"], "running")
        self.assertIn("pypi.org", self.machine["allowed"])

    def test_the_last_one_out_stops_it(self) -> None:
        environment = self.environment()
        with self.shell(environment.name) as tab:
            environment.cleanup()  # the chat was idle
            self.assertEqual(self.machine["state"], "running")
            self.leave(tab)
        self.assertEqual(self.machine["state"], "stopped")

    def test_a_deleted_profile_does_not_keep_it_running(self) -> None:
        environment = self.environment()
        with mock.patch.object(Path, "mkdir", side_effect=FileNotFoundError("Profile 'dev' was deleted")):
            environment.cleanup()
        self.assertEqual(self.machine["state"], "stopped")

    def test_a_chat_that_comes_back_keeps_it(self) -> None:
        environment = self.environment()
        with self.shell(environment.name) as tab:
            environment.cleanup()
            self.environment()
            self.leave(tab)
        self.assertEqual(self.machine["state"], "running")

    def test_closing_the_tab_ends_the_shell(self) -> None:
        environment = self.environment()
        environment.cleanup()
        with self.shell(environment.name) as tab:
            tab.process.send_signal(signal.SIGHUP)
            tab.process.wait(20)
        self.eventually(lambda: self.terminal.code is not None)
        self.assertEqual(self.machine["state"], "stopped")


class Choosing(ShellTest):
    def command(self, *arguments: str) -> tuple[int, str]:
        with self.tab(*arguments) as tab:
            code = tab.process.wait(20)
            time.sleep(0.1)
            return code, tab.output

    def test_only_this_hermes_microvms_are_listed_and_opened(self) -> None:
        mine, other = self.environment("mine").name, self.environment("other").name
        self.smolvm.machines[other]["labels"] = {"hermes-installation": "another"}
        code, output = self.command("list")
        self.assertEqual((code, mine in output, other in output), (0, True, False))
        for name in (other, "missing", "../machines"):
            code, output = self.command("shell", name)
            self.assertEqual(code, 1)
            self.assertIn(f"This Hermes has no microVM {name}", output)

    def test_without_a_name_you_can_choose(self) -> None:
        self.environment("older"), self.environment("newer")
        with self.tab("shell") as tab:
            tab.wait_for("Which one")
            tab.type("2\n")
            time.sleep(1)
            tab.type("echo rea''dy\n")
            tab.wait_for("ready")
            self.assertIn("hermes-older", self.terminal.machine)
            self.leave(tab)

    def test_it_says_when_there_is_nothing(self) -> None:
        self.assertIn("no microVMs yet", self.command("shell")[1])
        self.settings["url"] = "https://127.0.0.1:1"
        self.assertIn("No answer from the smolvm server", self.command("list")[1])


class AskingInAChat(ShellTest):
    def hint(self, key: str = "", home: Optional[str] = None) -> str:
        provider = SmolvmRemoteProvider(lambda name, default=None: self.settings.get(name, default), self.files)
        token = set_hermes_home_override(home or str(get_hermes_home()))
        try:
            return provider.shell_hint("", session_key=key, platform="telegram")
        finally:
            reset_hermes_home_override(token)

    def test_it_names_the_chats_microvm(self) -> None:
        self.assertIn("no microVM yet", self.hint("agent:main:telegram:dm:1"))
        self.assertEqual(self.smolvm.machines, {})
        name = self.environment("session:agent:main:telegram:dm:1").name
        self.assertIn(f"\nhermes smolvm shell {name}\n", self.hint("agent:main:telegram:dm:1"))
        self.assertIn("no microVM yet", self.hint("agent:main:telegram:dm:2"))

    def test_it_names_the_profile(self) -> None:
        home = str(get_hermes_home() / "profiles" / "dev")
        Path(home).mkdir(parents=True, exist_ok=True)
        token = set_hermes_home_override(home)
        try:
            name = self.environment("profile:dev:session:agent:dev:local:dm:1").name
        finally:
            reset_hermes_home_override(token)
        self.assertIn(f"\nhermes -p dev smolvm shell {name}\n", self.hint("agent:dev:local:dm:1", home))

    def test_it_takes_over_a_microvm_from_an_older_version(self) -> None:
        name = self.environment("session:agent:main:telegram:dm:1").name
        self.machine["labels"] = {}
        self.hint("agent:main:telegram:dm:1")
        with self.shell(name) as tab:
            self.leave(tab)

    def test_it_says_what_is_wrong(self) -> None:
        self.settings["url"] = "https://127.0.0.1:1"
        self.assertIn("No answer from the smolvm server", self.hint("agent:main:telegram:dm:1"))


del SmolvmTest, ShellTest  # not tests themselves

if __name__ == "__main__":
    unittest.main()
