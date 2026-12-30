"""Runs commands through Hermes' own terminal environment and approval gate. Needs Hermes on the Python path."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import functools
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional
from unittest import mock

from agent.secret_scope import reset_secret_scope, set_secret_scope
from approval import context as approval_context, gate
from gateway.session_context import clear_session_vars, set_session_vars
from hermes_cli import plugin_choices, profiles
from hermes_constants import get_hermes_home, reset_hermes_home_override, set_hermes_home_override
from tools.terminal_tool import _resolve_container_task_id

from smolvm_remote import SmolvmRemoteProvider, approvals as plugin, variables
from smolvm_remote.approvals import Answers, SiteApprovals, TemporarySites
from smolvm_remote.client import SmolvmClient
from smolvm_remote.credentials import Credentials
from smolvm_remote.environment import SmolvmEnvironment
from smolvm_remote.names import chat_machines, installation, machine_name

from .fakes import FakeSmolvm, make_certificates, visit

KEY = "agent:main:telegram:dm:1"
CAN_ASK = hasattr(plugin_choices, "request_approval")


class SmolvmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        temporary = tempfile.TemporaryDirectory()
        cls.addClassCleanup(temporary.cleanup)
        cls.directory = Path(temporary.name)
        make_certificates(cls.directory)

    def setUp(self) -> None:
        self.smolvm = FakeSmolvm(self.directory)
        self.asked: list[str] = []
        self.answers: list[Optional[str]] = []
        gate.register_gateway_notify(KEY, self.on_question)
        self.addCleanup(gate.unregister_gateway_notify, KEY)
        self.addCleanup(gate.clear_session, KEY)
        self.request = functools.partial(plugin_choices.request_approval, "smolvm_remote") if CAN_ASK else None
        self.heard = Answers()
        self.addCleanup(shutil.rmtree, self.files(), ignore_errors=True)
        # Hermes calls a plugin's hooks from here
        fire = approval_context._fire_approval_hook

        def announce(name: str, **kwargs: Any) -> None:
            fire(name, **kwargs)
            if name == "post_approval_response":
                self.heard.heard(**kwargs)

        patch = mock.patch.object(approval_context, "_fire_approval_hook", announce)
        patch.start()
        self.addCleanup(patch.stop)

    @staticmethod
    def files() -> Path:
        return get_hermes_home() / "plugin-data" / "smolvm_remote"

    def on_question(self, question: dict[str, Any]) -> None:
        self.asked.append(question["command"])
        answer = self.answers.pop(0) if self.answers else "deny"
        if answer is not None:
            threading.Timer(0.05, gate.resolve_gateway_approval, (KEY, answer)).start()

    def environment(
        self, task: str = "chat", approvals: bool = True, allowed: str = "", request: Any = "gate",
        credentials: Optional[Credentials] = None, variables: Optional[dict[str, str]] = None,
    ) -> SmolvmEnvironment:
        client = SmolvmClient(self.smolvm.url, str(self.directory))
        site_approvals = SiteApprovals(
            client, allowed.split(), self.request if request == "gate" else request, self.heard,
            TemporarySites(client, self.files())) if approvals else None
        environment = SmolvmEnvironment(
            client, cwd="/tmp", timeout=60, task_id=task, image="image", cpus=1, memory_mb=512, persistent=True,
            directory=self.files(), approvals=lambda _: site_approvals, credentials=credentials, variables=variables)
        # Keeps it alive until then, because Hermes stops the microVM of a forgotten environment
        self.addCleanup(environment.cleanup)
        return environment

    @property
    def machine(self) -> dict[str, Any]:
        (machine,) = self.smolvm.machines.values()
        return machine

    def actions(self) -> list[str]:
        return [path.rpartition("/")[2] for method, path, _ in self.smolvm.requests if method in ("POST", "PUT")]

    def run_command(
        self, environment: SmolvmEnvironment, command: str, in_event_loop: bool = False, **kwargs: Any,
    ) -> dict[str, Any]:
        from tools import context
        # Hermes 1.1.2 has no such thing
        bound_dispatched_call = getattr(context, "bound_dispatched_call", contextlib.nullcontext)
        tokens = set_session_vars(platform="telegram", chat_id="1", session_key=KEY)

        def execute() -> dict[str, Any]:
            return environment.execute(command, **{"bounded_capture": True, **kwargs})

        async def execute_in_event_loop() -> dict[str, Any]:
            return execute()

        try:
            with bound_dispatched_call():
                return asyncio.run(execute_in_event_loop()) if in_event_loop else execute()
        finally:
            clear_session_vars(tokens)


@unittest.skipUnless(CAN_ASK, "this Hermes can't ask while a tool runs")
class Asking(SmolvmTest):
    def test_a_yes_opens_the_site_and_leaves_the_retry_to_the_agent(self) -> None:
        environment, self.answers = self.environment(), ["once"]
        first = self.run_command(environment, visit("pypi.org"))["output"].splitlines()
        self.assertEqual(first[0], "pypi.org refused")
        self.assertRegex(first[1], "pypi.org was blocked at first, and the user has now allowed it.*run what is missing again")
        self.assertEqual(self.run_command(environment, visit("pypi.org"))["output"].strip(), "pypi.org connected")
        self.assertEqual(len(self.asked), 1)
        self.assertIn("connect to pypi.org", self.asked[0])

    def test_a_program_that_keeps_trying_gets_through(self) -> None:
        self.answers = ["once"]
        output = self.run_command(self.environment(), visit("pypi.org", patience=30))["output"]
        self.assertTrue(output.startswith("pypi.org connected"), output)
        self.assertEqual(len(self.asked), 1)

    def test_it_asks_when_hermes_runs_the_tool_in_an_event_loop(self) -> None:
        for patience in (0, 30):  # the command ends before the question, or waits for the answer
            with self.subTest(patience=patience):
                environment, self.asked, self.answers = self.environment(f"chat {patience}"), [], ["once"]
                output = self.run_command(environment, visit("pypi.org", patience), in_event_loop=True)["output"]
                self.assertIn("the user has now allowed it", output)
                self.assertEqual(len(self.asked), 1)

    def test_a_no_is_explained_to_the_agent(self) -> None:
        with self.assertNoLogs("smolvm_remote"):
            result = self.run_command(self.environment(), visit("evil.example"))
        self.assertEqual(result["output"].splitlines(),
                         ["evil.example refused", "[network: evil.example is blocked: the user said no]"])

    def test_silence_is_not_reported_as_a_no(self) -> None:
        self.answers = [None]
        with mock.patch.object(approval_context, "_get_approval_timeout", return_value=1), self.assertLogs("smolvm_remote"):
            result = self.run_command(self.environment(), visit("pypi.org"))
        self.assertIn("pypi.org is blocked: the user was asked and didn't answer in time", result["output"])

    def test_a_question_that_hermes_did_not_ask_is_not_reported_as_a_no(self) -> None:
        with mock.patch.object(gate, "is_approval_bypass_active", return_value=True), self.assertLogs("smolvm_remote"):
            result = self.run_command(self.environment(), visit("pypi.org"))
        self.assertEqual(self.asked, [])
        self.assertIn("pypi.org is blocked: Hermes didn't ask the user", result["output"])

    def test_once_expires_and_session_does_not(self) -> None:
        environment, self.answers = self.environment(), ["once", "session"]
        with mock.patch.object(plugin, "ONCE", 1):
            self.run_command(environment, f"{visit('once.example')}; {visit('session.example')}")
            self.assertEqual(len(self.asked), 2)
            time.sleep(2)
        self.assertNotIn("once.example", self.machine["allowed"])
        self.assertIn("session.example", self.machine["allowed"])

    def test_a_site_is_closed_early_when_the_microvm_goes_on_without_the_chat(self) -> None:
        environment, self.answers = self.environment(), ["once", "session"]
        self.run_command(environment, f"{visit('once.example')}; {visit('session.example')}")
        self.smolvm.busy = True
        environment.cleanup()
        self.assertEqual((self.machine["state"], self.machine["allowed"]), ("running", ["nowhere.invalid", "session.example"]))
        self.assertFalse(TemporarySites.pending(self.files()))

    def test_answers_to_two_chats_at_once_stay_apart(self) -> None:
        """Both chats ask about one site, and both answers arrive before either chat reads its own."""
        other, both_answered, results = "agent:main:telegram:dm:2", threading.Barrier(2, timeout=20), {}
        heard = self.heard.heard

        def hear(**kwargs: Any) -> None:
            heard(**kwargs)
            both_answered.wait()

        def ask(key: str) -> None:
            from tools import context
            tokens = set_session_vars(platform="telegram", chat_id=key[-1], session_key=key)
            try:
                with context.bound_dispatched_call():
                    allowed = self.request("network", "connect to pypi.org", rule_key="site:pypi.org")
                    results[key] = allowed, self.heard.last("pypi.org")
            finally:
                clear_session_vars(tokens)

        for key, answer in ((KEY, "once"), (other, "session")):
            gate.register_gateway_notify(
                key, lambda _, key=key, answer=answer: threading.Timer(0.05, gate.resolve_gateway_approval, (key, answer)).start())
            self.addCleanup(gate.clear_session, key)
        self.addCleanup(gate.unregister_gateway_notify, other)
        with mock.patch.object(self.heard, "heard", hear):
            chats = [threading.Thread(target=ask, args=(key,)) for key in (KEY, other)]
            for chat in chats:
                chat.start()
            for chat in chats:
                chat.join(30)
        self.assertEqual(results, {KEY: (True, "once"), other: (True, "session")})

    def test_hermes_remembers_a_session_answer_after_the_microvm_restarts(self) -> None:
        environment, self.answers = self.environment(), ["session"]
        self.run_command(environment, visit("pypi.org"))
        self.machine["state"] = "stopped"
        with mock.patch.object(plugin, "ONCE", 0.1):
            self.assertIn("has now allowed it", self.run_command(environment, visit("pypi.org"))["output"])
            time.sleep(0.5)
        self.assertEqual(self.run_command(environment, visit("pypi.org"))["output"].strip(), "pypi.org connected")
        self.assertEqual(len(self.asked), 1)

    def test_a_question_does_not_use_up_the_commands_time(self) -> None:
        self.answers = [None]
        threading.Timer(7, gate.resolve_gateway_approval, (KEY, "once")).start()
        result = self.run_command(self.environment(), visit("slow.example", patience=30), timeout=4)
        self.assertEqual((result["output"].splitlines()[0], result["returncode"]), ("slow.example connected", 0))

    def test_a_background_process_is_asked_about_at_the_next_command(self) -> None:
        environment, self.answers = self.environment(), ["session"]
        self.smolvm.connect(self.machine, "background.example")
        self.assertIn("background.example was blocked at first", self.run_command(environment, "true")["output"])
        self.assertEqual(self.run_command(environment, "echo hi")["output"].strip(), "hi")

    def test_an_address_can_be_approved_but_not_a_private_one(self) -> None:
        environment, self.answers = self.environment(), ["session"]
        output = self.run_command(environment, f"{visit('1.1.1.1')}; {visit('192.168.1.1')}")["output"]
        self.assertIn("192.168.1.1 is blocked: microVMs can't reach private addresses", output)
        self.assertEqual(len(self.asked), 1)
        self.assertIn("1.1.1.1 connected", self.run_command(environment, visit("1.1.1.1"))["output"])

    def test_stopping_the_turn_ends_the_question(self) -> None:
        from tools.context import set_interrupt
        self.answers, results = [None], []
        environment = self.environment()
        worker = threading.Thread(
            target=lambda: results.append(self.run_command(environment, visit("pypi.org", patience=30))))
        worker.start()
        while not self.asked:
            time.sleep(0.02)
        set_interrupt(True, worker.ident)
        worker.join(15)
        set_interrupt(False, worker.ident)
        self.assertEqual(results[0]["returncode"], 130)
        self.assertFalse(gate.has_blocking_approval(KEY))

    def test_a_command_cannot_ask_without_end(self) -> None:
        self.answers = ["once"] * 5
        with mock.patch.object(plugin, "MAX_QUESTIONS", 2):
            result = self.run_command(self.environment(), "; ".join(visit(f"s{n}.example") for n in range(4)))
        self.assertEqual(len(self.asked), 2)
        self.assertEqual(result["output"].count("more than"), 2)

    def test_hermes_announces_answers_the_way_the_plugin_expects(self) -> None:
        environment, self.answers = self.environment(), ["always"]
        with mock.patch.object(self.heard, "heard") as heard, mock.patch.object(gate, "save_permanent_grants", return_value=True):
            # Hermes keeps this answer for every later test, so no other one may use the site
            self.run_command(environment, visit("always.example"))
        self.assertEqual(heard.call_args.kwargs["choice"], "always")
        self.assertTrue(heard.call_args.kwargs["pattern_key"].endswith(":site:always.example"))


class Enforcing(SmolvmTest):
    def test_a_new_microvm_starts_with_the_allowed_sites_only(self) -> None:
        self.environment(allowed="pypi.org *.github.com 192.0.2.0/24")
        created = next(body for method, path, body in self.smolvm.requests if (method, path) == ("POST", ""))
        self.assertEqual(created["allowedHosts"], ["nowhere.invalid"])
        self.assertIn({"cidr": "127.0.0.0/8", "action": "deny"}, created["egressRules"])
        self.assertEqual(self.machine["allowed"], ["nowhere.invalid", "pypi.org", "*.github.com", "192.0.2.0/24"])
        self.assertLess(self.actions().index("egress"), self.actions().index("start"))

    def test_an_empty_list_never_reaches_smolvm(self) -> None:
        self.environment()  # smolvm would take it for no limit
        self.assertEqual(self.machine["allowed"], ["nowhere.invalid"])

    def test_allowed_sites_need_no_question(self) -> None:
        result = self.run_command(self.environment(allowed="*.github.com"), visit("api.github.com"))
        self.assertEqual((result["output"].strip(), self.asked), ("api.github.com connected", []))

    def test_a_setting_that_is_not_a_site_is_refused(self) -> None:
        for wrong in ("*", "https://pypi.org", "192.0.2.1:22", "localhost"):
            with self.assertRaisesRegex(ValueError, "isn't a site"):
                self.environment(allowed=wrong)

    def test_a_hermes_that_cannot_ask_refuses_and_says_why(self) -> None:
        result = self.run_command(self.environment(request=None), visit("pypi.org"))
        self.assertIn("pypi.org refused", result["output"])
        self.assertIn("this version of Hermes can't ask", result["output"])

    def test_output_that_hermes_reads_itself_stays_exact(self) -> None:
        result = self.run_command(self.environment(request=None), visit("pypi.org"), bounded_capture=False)
        self.assertEqual(result["output"].strip(), "pypi.org refused")

    def test_housekeeping_does_not_ask(self) -> None:
        environment = self.environment()
        self.smolvm.connect(self.machine, "pypi.org")
        self.assertEqual(self.run_command(environment, "echo hi", cwd="/", bounded_capture=False)["output"].strip(), "hi")
        self.assertEqual(self.asked, [])

    def test_a_command_still_times_out(self) -> None:
        started = time.monotonic()
        result = self.run_command(self.environment(), "echo before; exec sleep 30", timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertEqual((result["returncode"], result["hermes_timed_out"]), (124, True))
        self.assertTrue(result["output"].endswith("[Command timed out after 1s]"), result["output"])

    def test_commands_run_when_the_log_cannot_be_read(self) -> None:
        environment = self.environment()
        self.smolvm.broken = "egress-events"
        lines = self.run_command(environment, f"echo works; {visit('pypi.org')}")["output"].splitlines()
        self.assertEqual(lines[:2], ["works", "pypi.org refused"])
        self.assertIn("nobody can be asked: smolvm server: broken", lines[2])

    def test_turning_approvals_on_or_off_restarts_a_running_microvm(self) -> None:
        self.environment(approvals=False)
        for approvals, allowed in ((True, ["nowhere.invalid"]), (False, None)):
            self.smolvm.requests.clear()
            self.environment(approvals=approvals)
            self.assertEqual([action for action in self.actions() if action in ("start", "stop")], ["stop", "start"])
            self.assertEqual(self.machine["allowed"], allowed)
            self.smolvm.requests.clear()
            self.environment(approvals=approvals)  # nothing to restart the second time
            self.assertNotIn("stop", self.actions())

    def test_a_microvm_from_the_earlier_version_explains_the_way_back(self) -> None:
        self.environment()
        self.machine.update(state="stopped", interceptor=True)
        with self.assertRaisesRegex(RuntimeError, "machine update --name hermes-chat-[0-9a-f]+ --no-egress-interceptor"):
            self.environment()


class FollowingSettings(SmolvmTest):
    """In a chat that stays open while they change."""

    def setUp(self) -> None:
        super().setUp()
        self.settings: dict[str, Any] = {"url": self.smolvm.url, "certificates": str(self.directory)}
        self.provider = SmolvmRemoteProvider(
            lambda key, default=None: self.settings.get(key, default), self.files, self.request, self.heard)
        self.chat = self.provider.create_environment(cwd="/tmp", timeout=60, task_id="chat")
        self.addCleanup(self.chat.cleanup)

    def visit(self, site: str) -> str:
        return self.run_command(self.chat, visit(site))["output"].splitlines()[0]

    def restarts(self) -> int:
        return self.actions().count("start") - 1

    def test_turning_approvals_on_protects_the_next_command(self) -> None:
        self.assertEqual(self.visit("evil.example"), "evil.example connected")
        self.settings["site_approvals"] = True
        result = self.run_command(self.chat, visit("evil.example"))
        self.assertEqual(result["output"].splitlines()[0], "evil.example refused")
        self.assertTrue(result["environment_recreated"])
        self.assertEqual(self.visit("evil.example"), "evil.example refused")
        self.assertEqual(self.restarts(), 1)
        self.settings["site_approvals"] = False
        self.assertEqual(self.visit("evil.example"), "evil.example connected")
        self.assertEqual(self.restarts(), 2)

    def test_allowed_sites_change_without_a_restart(self) -> None:
        self.settings.update(site_approvals=True, allowed_sites="pypi.org")
        self.assertEqual(self.visit("pypi.org"), "pypi.org connected")
        self.settings["allowed_sites"] = "github.com"
        self.assertEqual((self.visit("pypi.org"), self.visit("github.com")), ("pypi.org refused", "github.com connected"))
        self.assertEqual(self.restarts(), 1)

    def test_a_command_does_not_run_if_the_protection_cannot_be_turned_on(self) -> None:
        self.settings.update(site_approvals=True, allowed_sites="*")
        with self.assertRaisesRegex(ValueError, "isn't a site"):
            self.visit("evil.example")
        self.settings["allowed_sites"] = ""
        for broken in ("stop", "egress", "start"):
            self.smolvm.broken = broken
            with self.assertRaisesRegex(RuntimeError, "broken"):
                self.visit("evil.example")
        self.smolvm.broken = None
        self.assertEqual(self.visit("evil.example"), "evil.example refused")

    def test_settings_that_cannot_be_read_or_are_another_profiles_change_nothing(self) -> None:
        self.settings["site_approvals"] = True
        self.assertEqual(self.visit("evil.example"), "evil.example refused")
        with mock.patch.dict(self.settings, clear=True):
            self.assertEqual(self.visit("evil.example"), "evil.example refused")
        self.settings["site_approvals"] = False
        home = set_hermes_home_override(str(self.directory / "another"))
        try:
            self.assertEqual(self.visit("evil.example"), "evil.example refused")
        finally:
            reset_hermes_home_override(home)


class ClosingTemporarySites(SmolvmTest):
    def setUp(self) -> None:
        super().setUp()
        self.name = self.environment().name
        client = SmolvmClient(self.smolvm.url, str(self.directory))
        self.sites = TemporarySites(client, self.files())
        self.approvals = SiteApprovals(client, [], None, self.heard, self.sites)
        self.approvals.machine = self.name

    def closed(self, site: str) -> bool:
        give_up = time.monotonic() + 5
        while site in self.machine["allowed"] and time.monotonic() < give_up:
            time.sleep(0.02)
        return site not in self.machine["allowed"]

    def crash_after_allowing(self, *sites: str) -> None:
        with mock.patch.object(TemporarySites, "_later"):
            for site in sites:
                self.approvals.allow(site, lasting=False)

    def start_hermes(self) -> None:
        settings = {"url": self.smolvm.url, "certificates": str(self.directory)}
        SmolvmRemoteProvider(lambda key, default=None: settings.get(key, default), self.files).close_expired_sites()

    def test_hermes_closes_them_when_it_starts_after_a_crash(self) -> None:
        with mock.patch.object(plugin, "ONCE", 1):
            self.crash_after_allowing("once.example", "1.1.1.1")
            self.start_hermes()
            time.sleep(0.3)
            self.assertIn("once.example", self.machine["allowed"])  # its time isn't up
            self.assertTrue(self.closed("once.example") and self.closed("1.1.1.1"))
        time.sleep(0.2)
        self.assertFalse(TemporarySites.pending(self.files()))

    def test_a_site_that_was_allowed_for_longer_stays_open(self) -> None:
        with mock.patch.object(plugin, "ONCE", 0.2):
            self.approvals.allow("pypi.org", lasting=False)
            self.approvals.allow("pypi.org", lasting=True)
            time.sleep(0.5)
        self.assertIn("pypi.org", self.machine["allowed"])

    def test_what_fails_is_tried_again(self) -> None:
        with mock.patch.object(plugin, "ONCE", 0):
            self.crash_after_allowing("once.example")
        (path,) = (self.files() / "temporary-sites").glob("*.json")
        self.smolvm.broken = "egress"
        with self.assertLogs("smolvm_remote", "WARNING") as logs:
            self.sites._due(path, 0.3)
        self.assertIn("once.example stays allowed", logs.output[0])
        self.smolvm.broken = None
        self.assertTrue(self.closed("once.example"))

    def test_what_is_closed_already_is_forgotten(self) -> None:
        self.crash_after_allowing("once.example")
        self.environment()  # starts with the sites from the settings
        self.assertFalse(TemporarySites.pending(self.files()))
        self.crash_after_allowing("once.example")
        self.smolvm.machines.clear()
        self.sites.close(self.name)
        self.assertFalse(TemporarySites.pending(self.files()))

    def test_a_damaged_file_does_not_stop_the_plugin(self) -> None:
        self.crash_after_allowing("once.example")
        (path,) = (self.files() / "temporary-sites").glob("*.json")
        path.write_text("{")
        with self.assertLogs("smolvm_remote", "WARNING"):
            self.start_hermes()
            time.sleep(0.2)
        self.assertFalse(path.exists())


class HoldingCredentials(SmolvmTest):
    def setUp(self) -> None:
        super().setUp()
        self.use_secrets(TOKEN="s3cret")

    def use_secrets(self, **secrets: str) -> None:
        """As Hermes does for each message, with the secrets of the profile that it's for."""
        self.addCleanup(reset_secret_scope, set_secret_scope(secrets))

    @staticmethod
    def credentials(**entries: Any) -> Credentials:
        return Credentials(entries)

    GIT = {"hosts": ["github.com"], "secret": "TOKEN", "basic_user": "x-access-token", "methods": ["GET", "POST"]}
    API = {"hosts": ["api.github.com"], "secret": "TOKEN", "env": "GH_TOKEN"}

    def test_smolvm_gets_the_tokens_and_the_microvm_does_not(self) -> None:
        self.environment(credentials=self.credentials(git=self.GIT, api=self.API))
        self.assertEqual(self.machine["bindings"], [
            {"name": "git", "allowed_hosts": ["github.com"], "set_header": "authorization", "methods": ["GET", "POST"]},
            {"name": "api", "allowed_hosts": ["api.github.com"], "environment_variable": "GH_TOKEN"}])
        self.assertEqual(self.machine["values"], {"git": "Basic eC1hY2Nlc3MtdG9rZW46czNjcmV0", "api": "s3cret"})
        self.assertEqual(self.machine["allowed"], ["nowhere.invalid", "github.com", "api.github.com"])
        self.assertLess(self.actions().index("credential-values"), self.actions().index("start"))
        elsewhere = [body for _, path, body in self.smolvm.requests if not path.endswith("/credential-values")]
        self.assertNotIn("s3cret", json.dumps(elsewhere))

    def test_a_running_microvm_gets_credentials_and_loses_them(self) -> None:
        self.environment()
        self.environment(credentials=self.credentials(git=self.GIT))
        self.assertTrue(self.machine["started_with_bindings"])
        self.environment()
        self.assertEqual((self.machine["bindings"], self.machine["allowed"]), ([], ["nowhere.invalid"]))

    def test_a_new_token_is_used_by_the_next_command(self) -> None:
        environment = self.environment(credentials=self.credentials(api=self.API))
        self.smolvm.requests.clear()
        self.run_command(environment, "true")
        self.assertNotIn("credential-values", self.actions())
        self.use_secrets(TOKEN="renewed")
        self.run_command(environment, "true")
        self.assertEqual(self.machine["values"], {"api": "renewed"})
        self.use_secrets(TOKEN="")
        self.assertEqual(self.run_command(environment, "echo hi")["output"].strip(), "hi")
        self.assertEqual(self.machine["values"], {"api": "renewed"})

    def test_housekeeping_does_not_bring_an_old_token_back(self) -> None:
        environment = self.environment(credentials=self.credentials(api=self.API))
        thread_of_a_background_process = contextvars.copy_context()
        self.use_secrets(TOKEN="renewed")
        self.run_command(environment, "true")
        thread_of_a_background_process.run(environment.execute, "cat /dev/null", cwd="/")
        self.assertEqual(self.machine["values"], {"api": "renewed"})

    def test_a_secret_that_is_not_set_is_named(self) -> None:
        self.use_secrets(OTHER="x")
        with self.assertRaisesRegex(ValueError, "api needs the secret TOKEN, which isn't set"):
            self.environment(credentials=self.credentials(api=self.API))

    def test_a_restarted_microvm_gets_the_tokens_again(self) -> None:
        environment = self.environment(credentials=self.credentials(api=self.API))
        self.machine.update(state="stopped", values={})
        self.run_command(environment, "true")
        self.assertEqual(self.machine["values"], {"api": "s3cret"})

    def test_they_work_without_site_approvals(self) -> None:
        self.environment(approvals=False, credentials=self.credentials(git=self.GIT))
        self.assertEqual((self.machine["allowed"], len(self.machine["bindings"])), (None, 1))

    def test_a_single_host_can_be_a_string(self) -> None:
        self.environment(credentials=self.credentials(git={**self.GIT, "hosts": "github.com", "methods": "GET POST"}))
        (binding,) = self.machine["bindings"]
        self.assertEqual((binding["allowed_hosts"], binding["methods"]), (["github.com"], ["GET", "POST"]))

    def test_mistakes_in_the_settings_are_named(self) -> None:
        for wrong, message in (({"tokens": "x"}, "git has an unknown setting: tokens"), ({"env": "X"}, "git can have env or"),
                               ({"hosts": []}, "git needs hosts")):
            with self.assertRaisesRegex(ValueError, message):
                self.credentials(git={**self.GIT, **wrong})
        with self.assertRaisesRegex(ValueError, "git needs settings of its own"):
            self.credentials(git="TOKEN")

    def test_a_token_in_the_settings_is_refused_and_not_repeated(self) -> None:
        with self.assertRaisesRegex(ValueError, "must be a name") as raised:
            self.credentials(git={**self.GIT, "secret": "ghp_s3cret"})
        self.assertNotIn("s3cret", str(raised.exception))

    def test_the_path_from_an_older_version_is_explained(self) -> None:
        with self.assertRaisesRegex(ValueError, "not the path of a file"):
            Credentials("~/credentials.json")


class SettingVariables(SmolvmTest):
    def output(self, settings: dict[str, Any], command: str) -> str:
        return self.run_command(self.environment(variables=variables(settings)), command)["output"].strip()

    def test_a_change_reaches_an_existing_microvm(self) -> None:
        for name in ("Hal 9000", "O'Hal $HOME"):
            self.assertEqual(self.output({"NAME": name}, 'echo "$NAME"'), name)
        self.assertEqual(self.output({}, 'echo "${NAME-unset}"'), "unset")
        self.assertEqual(len(self.smolvm.machines), 1)

    def test_a_command_can_set_another_value(self) -> None:
        self.assertEqual(self.output({"NAME": "hal"}, "NAME=other printenv NAME"), "other")

    def test_values_look_as_they_do_in_yaml(self) -> None:
        self.assertEqual(variables({"A": True, "B": 1, "C": 1.5, "D": ""}), {"A": "true", "B": "1", "C": "1.5", "D": ""})

    def test_mistakes_are_named(self) -> None:
        for wrong, message in (({"A B": "x"}, "'A B' in the env"), ({"A": None}, "A in the env"), ({"A": ["x"]}, "A in the env"),
                               ("A=x", "must hold variables")):
            with self.assertRaisesRegex(ValueError, message):
                variables(wrong)

    def test_a_variable_of_a_credential_is_refused(self) -> None:
        credentials = Credentials({"api": {"secret": "TOKEN", "hosts": ["api.github.com"], "env": "GH_TOKEN"}})
        with self.assertRaisesRegex(ValueError, "GH_TOKEN can't be in the env"):
            variables({"GH_TOKEN": "x"}, credentials)

    def test_the_settings_from_an_older_version_are_explained(self) -> None:
        provider = SmolvmRemoteProvider(lambda key, default=None: {"git_name": "hal"}.get(key, default), self.files)
        with self.assertRaisesRegex(ValueError, "GIT_COMMITTER_EMAIL in its env setting instead"):
            provider.create_environment(cwd="/tmp", timeout=60)


class FollowingRenames(SmolvmTest):
    """With Hermes' own profile commands and chat keys, as the gateway that serves every profile makes them."""

    def setUp(self) -> None:
        super().setUp()
        # Hermes adds a command for each profile to the user's home
        elsewhere = mock.patch.dict(os.environ, HOME=os.environ["HERMES_HOME"])
        elsewhere.start()
        self.addCleanup(elsewhere.stop)
        self.profiles = Path(os.environ["HERMES_HOME"]) / "profiles"
        self.create("before")

    def create(self, name: str, **options: Any) -> None:
        profiles.create_profile(name, no_alias=True, **options)
        self.addCleanup(lambda: shutil.rmtree(self.profiles, ignore_errors=True))

    def open_chat(self, profile: str, chat: Optional[str] = "local:dm:1") -> str:
        """Returns the microVM that the chat uses."""
        home = set_hermes_home_override(str(self.profiles / profile))
        session = set_session_vars(platform="local", chat_id="1", session_key=f"agent:{profile}:{chat}" if chat else "")
        try:
            return self.environment(task=_resolve_container_task_id("tool-call")).name
        finally:
            clear_session_vars(session)
            reset_hermes_home_override(home)

    def test_names_stay_the_same_between_versions(self) -> None:
        self.assertEqual(
            chat_machines(Path("/home/hermes/.hermes/profiles/dev"), "session:agent:dev:local:dm:1", "0f" * 16),
            [("hermes-session-agent-dev-local-db98993ddef6", False), ("hermes-session-agent-dev-local-74e2fdec7a9c", True)])

    def test_a_renamed_profile_keeps_its_microvms(self) -> None:
        for chat in ("local:dm:1", None):
            with self.subTest(chat=chat):
                machine = self.open_chat("before", chat)
                profiles.rename_profile("before", "between")
                profiles.rename_profile("between", "after")
                self.assertEqual(self.open_chat("after", chat), machine)
                self.assertNotEqual(self.open_chat("after", "local:dm:2"), machine)
                profiles.rename_profile("after", "before")

    def test_a_chat_with_two_microvms_uses_the_newer_and_keeps_both(self) -> None:
        old = self.open_chat("before")
        kept = self.smolvm.machines.pop(old)
        profiles.rename_profile("before", "after")
        new = self.open_chat("after")
        self.smolvm.machines[old] = kept
        with self.assertLogs("smolvm_remote", "WARNING") as logs:
            self.assertEqual(self.open_chat("after"), new)
        self.assertIn(old, logs.output[0])
        self.assertEqual(set(self.smolvm.machines), {old, new})
        self.assertNotIn("DELETE", [method for method, _, _ in self.smolvm.requests])
        del self.smolvm.machines[new]
        self.assertEqual(self.open_chat("after"), old)

    def test_another_profile_never_gets_them(self) -> None:
        for chat in ("local:dm:1", None):
            with self.subTest(chat=chat):
                old = self.open_chat("before", chat)
                profiles.rename_profile("before", "after")
                self.create("copy", clone_from="after", clone_all=True)
                self.assertNotEqual(self.open_chat("copy", chat), old)
                shutil.rmtree(self.profiles / "copy")
                profiles.rename_profile("after", "before")


class SharingAServer(SmolvmTest):
    """Hermes on two computers, with the same home path and chat keys."""

    def open_chat(self, computer: str) -> str:
        with mock.patch.object(self, "files", lambda: self.computers / computer):
            return self.environment("default").name

    def setUp(self) -> None:
        super().setUp()
        self.computers = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.computers)

    def test_each_gets_its_own_microvm(self) -> None:
        one, two = self.open_chat("one"), self.open_chat("two")
        self.assertNotEqual(one, two)
        self.assertEqual((self.open_chat("one"), self.open_chat("two")), (one, two))

    def test_a_microvm_from_an_older_version_goes_to_the_first_that_uses_it(self) -> None:
        name = self.open_chat("one")
        old = machine_name("default", f"{get_hermes_home()}\0default")
        self.smolvm.machines[old] = self.smolvm.machines.pop(name)
        self.assertEqual(self.open_chat("one"), old)
        self.assertNotEqual(two := self.open_chat("two"), old)
        self.assertEqual((self.open_chat("one"), self.open_chat("two")), (old, two))
        self.assertEqual(set(self.smolvm.machines), {old, two})

    def test_processes_that_start_together_agree_on_the_id(self) -> None:
        found, start = [], threading.Barrier(8)

        def first_use() -> None:
            start.wait()
            found.append(installation(self.computers / "new" / "directory"))

        threads = [threading.Thread(target=first_use) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual((len(found), len(set(found))), (8, 1))
        self.assertRegex(found[0], "^[0-9a-f]{32}$")
        self.assertEqual([path.name for path in (self.computers / "new" / "directory").iterdir()], ["installation"])


class ReadingTheLog(unittest.TestCase):
    def news(self, *looks: list[str]) -> list[list[str]]:
        approvals = SiteApprovals(mock.Mock(), [], None, Answers(), mock.Mock())
        found = []
        for look in looks:
            events = [dict(zip(("operation", "dest"), line.split(" ", 1), strict=True)) for line in look]
            with mock.patch.object(approvals, "_log", return_value=events):
                found.append(approvals.news())
        return found

    def test_only_new_lines_count_when_the_window_moves(self) -> None:
        a, b, c, d = (f"resolve {name}.example" for name in "abcd")
        self.assertEqual(self.news([a, b, b], [a, b, b], [b, b, c], [d], [d, a]),
                         [["a.example", "b.example"], [], ["c.example"], ["d.example"], ["a.example"]])

    def test_what_is_worth_asking_about(self) -> None:
        self.assertEqual(self.news([
            "resolve PyPI.org.", "resolve pypi.org.lan.example", "resolve printer", "resolve printer.local",
            "resolve _http._tcp.deb.debian.org", "resolve 1.0.0.127.in-addr.arpa", "resolve bad\u001b[31m.example",
            "connect 1.1.1.1:443", "connect [2606:4700::1111]:443", "sendto 1.1.1.1:443", "icmp 1.1.1.1",
        ]), [["pypi.org", "1.1.1.1", "2606:4700::1111"]])


if __name__ == "__main__":
    unittest.main()
