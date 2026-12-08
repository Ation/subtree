"""Tests for the Subtree herdr integration (section 9 of `docs/requirements.md`).

The herdr CLI is never run for real: `subprocess.run` is replaced with a fake
that answers from canned JSON and records every command, following the same
hand-patching style as `tests/test_remove.py`.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest

import conftest  # noqa: F401 — installs sublime/sublime_plugin stubs

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import subtree  # noqa: E402

MAIN = "/repo/worktrees/master"
NEW = "/repo/worktrees/feature/x"
MACHINE_A = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
MACHINE_B = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
MACHINE_OFF = "cccccccccccccccccccccccccccccccc"


def _ws(workspace_id, checkout_path=None, repo_root=None, linked=False):
    ws = {"workspace_id": workspace_id, "label": workspace_id}
    if checkout_path is not None:
        ws["worktree"] = {
            "checkout_path": checkout_path,
            "is_linked_worktree": linked,
            "repo_root": repo_root or checkout_path,
            "repo_key": (repo_root or checkout_path) + "/.git",
            "repo_name": "master",
        }
    return ws


def _workspace_list(*workspaces):
    return {"id": "cli:workspace:list",
            "result": {"type": "workspace_list", "workspaces": list(workspaces)}}


def _machine_list(*profiles):
    return [
        {"id": mid, "label": label, "target": "ssh://x", "session": "default",
         "enabled": enabled, "selected": False}
        for mid, label, enabled in profiles
    ]


class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _ok(payload):
    return _Result(0, json.dumps(payload), "")


def _err(code, message):
    return _Result(1, "", json.dumps({"error": {"code": code, "message": message},
                                      "id": "cli:x"}))


class _FakeHerdr:
    """Dispatches a fake `subprocess.run` on (machine, subcommand words).

    `responses` maps a key like ("", "workspace list") or (MACHINE_A,
    "worktree open") to a `_Result`, a callable returning one, or an
    exception instance to raise.
    """

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    @staticmethod
    def _key(cmd):
        rest = cmd[1:]
        machine = ""
        if rest[:1] == ["--machine"]:
            machine = rest[1]
            rest = rest[2:]
        return machine, " ".join(rest[:2])

    def __call__(self, cmd, **kwargs):
        self.calls.append((list(cmd), kwargs))
        response = self.responses.get(self._key(cmd))
        if response is None:
            raise AssertionError("unexpected herdr call: {}".format(cmd))
        if callable(response):
            response = response(cmd)
        if isinstance(response, BaseException):
            raise response
        return response


class _HerdrTestCase(unittest.TestCase):
    def _patch(self, obj, name, value):
        original = getattr(obj, name)
        setattr(obj, name, value)
        self.addCleanup(lambda: setattr(obj, name, original))

    def _install(self, responses, executable="/fake/herdr"):
        fake = _FakeHerdr(responses)
        self._patch(subtree.subprocess, "run", fake)
        self._patch(subtree, "_find_herdr_executable", lambda: executable)
        return fake

    def _commands(self, fake):
        return [cmd for cmd, _ in fake.calls]


class TestFindHerdrExecutable(_HerdrTestCase):
    """R090003 — PATH first, then the fallback directories."""

    def test_path_lookup_wins(self):
        self._patch(subtree.shutil, "which", lambda name: "/usr/bin/herdr")
        self.assertEqual(subtree._find_herdr_executable(), "/usr/bin/herdr")

    def test_fallback_dir_used_when_not_on_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            binary = os.path.join(tmp, "herdr")
            with open(binary, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(binary, 0o755)
            self._patch(subtree.shutil, "which", lambda name: None)
            self._patch(subtree, "HERDR_FALLBACK_DIRS", (tmp,))
            self.assertEqual(subtree._find_herdr_executable(), binary)

    def test_non_executable_fallback_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "herdr"), "w") as f:
                f.write("")
            self._patch(subtree.shutil, "which", lambda name: None)
            self._patch(subtree, "HERDR_FALLBACK_DIRS", (tmp,))
            self.assertIsNone(subtree._find_herdr_executable())


class TestHerdrCall(_HerdrTestCase):
    """R090004 / R090005 — one CLI invocation, JSON in, JSON out."""

    def test_local_call_uses_local_timeout_and_parses_stdout(self):
        fake = self._install({("", "workspace list"): _ok(_workspace_list())})
        payload = subtree._herdr_call("/fake/herdr", ["workspace", "list"])
        self.assertEqual(payload["result"]["type"], "workspace_list")
        cmd, kwargs = fake.calls[0]
        self.assertEqual(cmd, ["/fake/herdr", "workspace", "list"])
        self.assertEqual(kwargs["timeout"], subtree.HERDR_LOCAL_TIMEOUT)

    def test_machine_call_prefixes_flag_and_uses_remote_timeout(self):
        fake = self._install({(MACHINE_A, "workspace list"): _ok(_workspace_list())})
        subtree._herdr_call("/fake/herdr", ["workspace", "list"], machine=MACHINE_A)
        cmd, kwargs = fake.calls[0]
        self.assertEqual(cmd[:3], ["/fake/herdr", "--machine", MACHINE_A])
        self.assertEqual(kwargs["timeout"], subtree.HERDR_REMOTE_TIMEOUT)

    def test_json_error_on_stderr_becomes_herdr_error(self):
        self._install({("", "workspace get"): _err("workspace_not_found", "w9 not found")})
        with self.assertRaises(subtree.HerdrError) as ctx:
            subtree._herdr_call("/fake/herdr", ["workspace", "get", "w9"])
        self.assertIn("workspace_not_found", str(ctx.exception))
        self.assertIn("w9 not found", str(ctx.exception))

    def test_plain_text_stderr_is_passed_through(self):
        self._install({("", "workspace list"): _Result(1, "", "error: unknown machine 'x'")})
        with self.assertRaises(subtree.HerdrError) as ctx:
            subtree._herdr_call("/fake/herdr", ["workspace", "list"])
        self.assertIn("unknown machine", str(ctx.exception))

    def test_timeout_becomes_herdr_error(self):
        self._install({("", "workspace list"): subprocess.TimeoutExpired("herdr", 5)})
        with self.assertRaises(subtree.HerdrError) as ctx:
            subtree._herdr_call("/fake/herdr", ["workspace", "list"])
        self.assertIn("timed out", str(ctx.exception))

    def test_missing_binary_becomes_herdr_error(self):
        self._install({("", "workspace list"): FileNotFoundError("herdr")})
        with self.assertRaises(subtree.HerdrError):
            subtree._herdr_call("/fake/herdr", ["workspace", "list"])

    def test_unparseable_stdout_becomes_herdr_error(self):
        self._install({("", "workspace list"): _Result(0, "not json", "")})
        with self.assertRaises(subtree.HerdrError):
            subtree._herdr_call("/fake/herdr", ["workspace", "list"])


class TestHerdrMatching(_HerdrTestCase):
    """R090006 / R090008 — selecting workspaces by checkout path."""

    def test_parent_match_ignores_workspaces_without_provenance(self):
        workspaces = [
            _ws("w1", MAIN),
            _ws("w2"),
            _ws("w3", "/elsewhere/master"),
            _ws("w4", NEW, repo_root=MAIN, linked=True),
        ]
        self.assertEqual(subtree._herdr_match_parents(workspaces, MAIN, local=False), ["w1"])

    def test_remote_match_normalises_trailing_slash(self):
        workspaces = [_ws("w1", MAIN + "/")]
        self.assertEqual(subtree._herdr_match_parents(workspaces, MAIN, local=False), ["w1"])

    def test_local_match_resolves_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = os.path.join(tmp, "real")
            os.mkdir(real)
            link = os.path.join(tmp, "link")
            os.symlink(real, link)
            workspaces = [_ws("w1", real)]
            self.assertEqual(subtree._herdr_match_parents(workspaces, link, local=True), ["w1"])
            self.assertEqual(subtree._herdr_match_parents(workspaces, link, local=False), [])

    def test_linked_match_requires_repo_root_to_be_main(self):
        workspaces = [
            _ws("w1", MAIN),
            _ws("w2", NEW, repo_root=MAIN, linked=True),
            _ws("w3", NEW, repo_root="/other/master", linked=True),
            _ws("w4"),
        ]
        self.assertEqual(
            subtree._herdr_match_linked(workspaces, MAIN, NEW, local=False), ["w2"]
        )


class TestHerdrSyncOpen(_HerdrTestCase):
    """R090007 — open the new worktree in every matching parent workspace."""

    def _responses(self, overrides=None):
        responses = {
            ("", "workspace list"): _ok(_workspace_list(_ws("w1", MAIN), _ws("w2"))),
            ("", "machine list"): _ok(_machine_list(
                (MACHINE_A, "Container", True),
                (MACHINE_OFF, "Disabled", False),
                (MACHINE_B, "Pi", True),
            )),
            (MACHINE_A, "workspace list"): _ok(_workspace_list(_ws("w7", MAIN))),
            (MACHINE_B, "workspace list"): _ok(_workspace_list(_ws("w1", "/other"))),
            ("", "worktree open"): _ok({"result": {
                "type": "worktree_opened", "already_open": False,
                "workspace": {"workspace_id": "w9"}}}),
            (MACHINE_A, "worktree open"): _ok({"result": {
                "type": "worktree_opened", "already_open": True,
                "workspace": {"workspace_id": "w8"}}}),
        }
        responses.update(overrides or {})
        return responses

    def test_exact_command_sequence_local_and_remote(self):
        fake = self._install(self._responses())
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertTrue(result["available"])
        self.assertEqual(result["acted"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(result["skipped"], 0)
        self.assertEqual(self._commands(fake), [
            ["/fake/herdr", "workspace", "list"],
            ["/fake/herdr", "machine", "list", "--json"],
            ["/fake/herdr", "--machine", MACHINE_A, "workspace", "list"],
            ["/fake/herdr", "--machine", MACHINE_B, "workspace", "list"],
            ["/fake/herdr", "worktree", "open", "--workspace", "w1",
             "--path", NEW, "--no-focus"],
            ["/fake/herdr", "--machine", MACHINE_A, "worktree", "open",
             "--workspace", "w7", "--path", NEW, "--no-focus"],
        ])

    def test_disabled_machine_is_never_contacted(self):
        fake = self._install(self._responses())
        subtree._herdr_sync(MAIN, NEW, "open")
        self.assertFalse(any(MACHINE_OFF in cmd for cmd in self._commands(fake)))

    def test_already_open_counts_as_success_and_is_logged(self):
        self._install(self._responses())
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertTrue(any("already open" in line for line in result["lines"]))
        self.assertEqual(result["acted"], 2)

    def test_unreachable_machine_is_skipped_and_others_continue(self):
        fake = self._install(self._responses({
            (MACHINE_A, "workspace list"): subprocess.TimeoutExpired("herdr", 15),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["acted"], 1)
        self.assertTrue(any("Container" in line and "skipped" in line
                            for line in result["lines"]))
        self.assertIn(["/fake/herdr", "--machine", MACHINE_B, "workspace", "list"],
                      self._commands(fake))

    def test_failed_open_is_counted_not_raised(self):
        self._install(self._responses({
            ("", "worktree open"): _err("worktree_not_found", "nope"),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["acted"], 1)

    def test_machine_list_failure_still_syncs_locally(self):
        self._install(self._responses({
            ("", "machine list"): _Result(1, "", "boom"),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertEqual(result["acted"], 1)
        self.assertTrue(any("saved machines" in line for line in result["lines"]))

    def test_no_match_anywhere_acts_on_nothing(self):
        fake = self._install(self._responses({
            ("", "workspace list"): _ok(_workspace_list(_ws("w2"))),
            (MACHINE_A, "workspace list"): _ok(_workspace_list()),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertEqual(result["acted"], 0)
        self.assertFalse(any("worktree" in cmd for cmd in self._commands(fake)))

    def test_missing_binary_means_unavailable_without_calls(self):
        fake = self._install({}, executable=None)
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertFalse(result["available"])
        self.assertIn("not found", result["reason"])
        self.assertEqual(fake.calls, [])

    def test_local_server_down_skips_remote_machines_too(self):
        """R090003 — no local session means no sync at all (Q22)."""
        fake = self._install({
            ("", "workspace list"): _Result(1, "", "connection refused"),
        })
        result = subtree._herdr_sync(MAIN, NEW, "open")
        self.assertFalse(result["available"])
        self.assertIn("connection refused", result["reason"])
        self.assertEqual(self._commands(fake), [["/fake/herdr", "workspace", "list"]])


class TestHerdrTabLayout(_HerdrTestCase):
    """R090011 — lay out the tabs of a newly created worktree workspace."""

    TABS = ["agent", "files", "review"]

    def _responses(self, already_open=False, overrides=None):
        responses = {
            ("", "workspace list"): _ok(_workspace_list(_ws("w1", MAIN))),
            ("", "machine list"): _ok(_machine_list((MACHINE_A, "Pi", True))),
            (MACHINE_A, "workspace list"): _ok(_workspace_list(_ws("w7", MAIN))),
            ("", "worktree open"): _ok({"result": {
                "type": "worktree_opened", "already_open": already_open,
                "workspace": {"workspace_id": "w9", "active_tab_id": "w9:t1"}}}),
            (MACHINE_A, "worktree open"): _ok({"result": {
                "type": "worktree_opened", "already_open": already_open,
                "workspace": {"workspace_id": "w3", "active_tab_id": "w3:t1"}}}),
            ("", "tab rename"): _ok({"result": {"type": "tab_info"}}),
            ("", "tab create"): _ok({"result": {"type": "tab_created"}}),
            (MACHINE_A, "tab rename"): _ok({"result": {"type": "tab_info"}}),
            (MACHINE_A, "tab create"): _ok({"result": {"type": "tab_created"}}),
        }
        responses.update(overrides or {})
        return responses

    def _tab_commands(self, fake):
        return [cmd for cmd in self._commands(fake) if "tab" in cmd]

    def test_new_workspace_gets_tabs_in_order_on_every_target(self):
        fake = self._install(self._responses())
        result = subtree._herdr_sync(MAIN, NEW, "open", tabs=self.TABS)
        self.assertEqual(result["acted"], 2)
        self.assertEqual(result["failed"], 0)
        self.assertEqual(self._tab_commands(fake), [
            ["/fake/herdr", "tab", "rename", "w9:t1", "agent"],
            ["/fake/herdr", "tab", "create", "--workspace", "w9", "--cwd", NEW,
             "--label", "files", "--no-focus"],
            ["/fake/herdr", "tab", "create", "--workspace", "w9", "--cwd", NEW,
             "--label", "review", "--no-focus"],
            ["/fake/herdr", "--machine", MACHINE_A, "tab", "rename", "w3:t1", "agent"],
            ["/fake/herdr", "--machine", MACHINE_A, "tab", "create", "--workspace", "w3",
             "--cwd", NEW, "--label", "files", "--no-focus"],
            ["/fake/herdr", "--machine", MACHINE_A, "tab", "create", "--workspace", "w3",
             "--cwd", NEW, "--label", "review", "--no-focus"],
        ])

    def test_already_open_workspace_is_left_alone(self):
        fake = self._install(self._responses(already_open=True))
        result = subtree._herdr_sync(MAIN, NEW, "open", tabs=self.TABS)
        self.assertEqual(result["acted"], 2)
        self.assertEqual(self._tab_commands(fake), [])

    def test_empty_tab_list_disables_layout(self):
        fake = self._install(self._responses())
        subtree._herdr_sync(MAIN, NEW, "open", tabs=[])
        self.assertEqual(self._tab_commands(fake), [])

    def test_first_failing_tab_call_stops_layout_and_counts_once(self):
        fake = self._install(self._responses(overrides={
            ("", "tab create"): _err("internal", "boom"),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open", tabs=self.TABS)
        self.assertEqual(result["acted"], 2)
        self.assertEqual(result["failed"], 1)
        local_tabs = [c for c in self._tab_commands(fake) if "--machine" not in c]
        self.assertEqual(len(local_tabs), 2)  # rename + first create, then stop
        self.assertTrue(any("tab" in line and "boom" in line for line in result["lines"]))

    def test_missing_active_tab_id_counts_as_failure(self):
        fake = self._install(self._responses(overrides={
            ("", "worktree open"): _ok({"result": {
                "already_open": False, "workspace": {"workspace_id": "w9"}}}),
        }))
        result = subtree._herdr_sync(MAIN, NEW, "open", tabs=self.TABS)
        self.assertEqual(result["failed"], 1)
        self.assertFalse(any("--machine" not in c for c in self._tab_commands(fake)))


class TestHerdrSyncClose(_HerdrTestCase):
    """R090008 — close the removed worktree's workspace on every target."""

    def test_closes_linked_workspace_locally_and_remotely(self):
        fake = self._install({
            ("", "workspace list"): _ok(_workspace_list(
                _ws("w1", MAIN), _ws("w2", NEW, repo_root=MAIN, linked=True),
            )),
            ("", "machine list"): _ok(_machine_list((MACHINE_A, "Container", True))),
            (MACHINE_A, "workspace list"): _ok(_workspace_list(
                _ws("w3", NEW, repo_root="/other/master", linked=True),
                _ws("w4", NEW, repo_root=MAIN, linked=True),
            )),
            ("", "workspace close"): _ok({"result": {"type": "workspace_closed"}}),
            (MACHINE_A, "workspace close"): _ok({"result": {"type": "workspace_closed"}}),
        })
        result = subtree._herdr_sync(MAIN, NEW, "close")
        self.assertEqual(result["acted"], 2)
        self.assertEqual(self._commands(fake)[-2:], [
            ["/fake/herdr", "workspace", "close", "w2"],
            ["/fake/herdr", "--machine", MACHINE_A, "workspace", "close", "w4"],
        ])

    def test_parent_workspace_is_never_closed(self):
        fake = self._install({
            ("", "workspace list"): _ok(_workspace_list(_ws("w1", MAIN))),
            ("", "machine list"): _ok([]),
        })
        result = subtree._herdr_sync(MAIN, NEW, "close")
        self.assertEqual(result["acted"], 0)
        self.assertFalse(any("close" in cmd for cmd in self._commands(fake)))


class TestHerdrAfterOperation(_HerdrTestCase):
    """R090002 / R090010 — the setting gate and the user-facing report."""

    def _capture_status(self):
        messages = []
        self._patch(subtree.sublime, "status_message", messages.append)
        return messages

    def test_setting_off_spawns_nothing(self):
        fake = self._install({})
        config = {"settings": {"herdr_integration": False}}
        self.assertIsNone(
            subtree._herdr_after_operation(config, MAIN, NEW, "open", "Create")
        )
        self.assertEqual(fake.calls, [])

    def test_setting_absent_defaults_to_on(self):
        fake = self._install({("", "workspace list"): _Result(1, "", "down")})
        subtree._herdr_after_operation({}, MAIN, NEW, "open", "Create")
        self.assertEqual(len(fake.calls), 1)

    def test_unavailable_reports_to_console_only(self):
        self._install({}, executable=None)
        messages = self._capture_status()
        subtree._herdr_after_operation({}, MAIN, NEW, "open", "Create")
        self.assertEqual(messages, [])

    def test_no_match_posts_no_status_message(self):
        self._install({
            ("", "workspace list"): _ok(_workspace_list(_ws("w2"))),
            ("", "machine list"): _ok([]),
        })
        messages = self._capture_status()
        subtree._herdr_after_operation({}, MAIN, NEW, "open", "Open")
        self.assertEqual(messages, [])

    def test_summary_status_message_with_counts(self):
        self._install({
            ("", "workspace list"): _ok(_workspace_list(_ws("w1", MAIN))),
            ("", "machine list"): _ok(_machine_list((MACHINE_A, "Pi", True))),
            (MACHINE_A, "workspace list"): subprocess.TimeoutExpired("herdr", 15),
            ("", "worktree open"): _ok({"result": {"workspace": {"workspace_id": "w5"}}}),
        })
        messages = self._capture_status()
        subtree._herdr_after_operation({}, MAIN, NEW, "open", "Create")
        self.assertEqual(
            messages,
            ["Subtree (Create): opened in 1 herdr workspace(s), 1 machine(s) unreachable"],
        )


class TestHerdrIntegrationSetting(unittest.TestCase):
    """R010005 / R090002 — the `settings.herdr_integration` key."""

    def _config_dir(self, tmp, settings):
        config = {
            "meta_information": {"repository_name": "my_app", "main_worktree": "master"},
            "settings": settings,
            "worktrees": [
                {"name": "master", "created_from": None,
                 "project_file": "my_app_master.sublime-project"},
            ],
        }
        subtree._write_json(os.path.join(tmp, subtree.CONFIG_FILENAME), config)
        return config

    def test_read_config_rejects_non_boolean(self):
        with tempfile.TemporaryDirectory() as tmp:
            self._config_dir(tmp, {"herdr_integration": "on"})
            with self.assertRaises(ValueError) as ctx:
                subtree._read_config(tmp)
            self.assertIn("herdr_integration", str(ctx.exception))

    def test_getter_defaults_to_true_and_honours_false(self):
        self.assertTrue(subtree._get_herdr_integration({}))
        self.assertTrue(subtree._get_herdr_integration({"settings": {}}))
        self.assertFalse(subtree._get_herdr_integration({"settings": {"herdr_integration": False}}))

    def test_write_config_fills_in_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config_dir(tmp, {"copy_directories": []})
            subtree._write_config(tmp, config)
            with open(os.path.join(tmp, subtree.CONFIG_FILENAME)) as f:
                written = json.load(f)
            self.assertEqual(written["settings"]["herdr_integration"], True)


class TestHerdrTabsSetting(TestHerdrIntegrationSetting):
    """R090011 — the `settings.herdr_tabs` key."""

    def test_read_config_rejects_non_list_and_blank_labels(self):
        for bad in ("agent", ["agent", ""], ["agent", 3]):
            with tempfile.TemporaryDirectory() as tmp:
                self._config_dir(tmp, {"herdr_tabs": bad})
                with self.assertRaises(ValueError) as ctx:
                    subtree._read_config(tmp)
                self.assertIn("herdr_tabs", str(ctx.exception))

    def test_getter_defaults_and_honours_empty_list(self):
        self.assertEqual(subtree._get_herdr_tabs({}), ["agent", "files", "review"])
        self.assertEqual(subtree._get_herdr_tabs({"settings": {"herdr_tabs": []}}), [])
        self.assertEqual(subtree._get_herdr_tabs({"settings": {"herdr_tabs": ["x"]}}), ["x"])

    def test_write_config_fills_in_default_tabs(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = self._config_dir(tmp, {})
            subtree._write_config(tmp, config)
            with open(os.path.join(tmp, subtree.CONFIG_FILENAME)) as f:
                written = json.load(f)
            self.assertEqual(written["settings"]["herdr_tabs"], ["agent", "files", "review"])

    def test_after_operation_passes_configured_tabs(self):
        fake = _FakeHerdr({
            ("", "workspace list"): _ok(_workspace_list(_ws("w1", MAIN))),
            ("", "machine list"): _ok([]),
            ("", "worktree open"): _ok({"result": {
                "already_open": False,
                "workspace": {"workspace_id": "w9", "active_tab_id": "w9:t1"}}}),
            ("", "tab rename"): _ok({"result": {}}),
        })
        original_run, original_find = subtree.subprocess.run, subtree._find_herdr_executable
        subtree.subprocess.run, subtree._find_herdr_executable = fake, lambda: "/fake/herdr"
        self.addCleanup(setattr, subtree.subprocess, "run", original_run)
        self.addCleanup(setattr, subtree, "_find_herdr_executable", original_find)
        subtree._herdr_after_operation(
            {"settings": {"herdr_tabs": ["solo"]}}, MAIN, NEW, "open", "Create",
        )
        self.assertEqual([c for c, _ in fake.calls][-1],
                         ["/fake/herdr", "tab", "rename", "w9:t1", "solo"])


if __name__ == "__main__":
    unittest.main()
