import json
import os
import pathlib
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest

from sideledger import store
from tests.helpers import ROOT, fire, run


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.home = self.tmp / "home"

    def rows(self, session="sess-1"):
        os.environ["SIDELEDGER_HOME"] = str(self.home)
        self.addCleanup(os.environ.pop, "SIDELEDGER_HOME", None)
        conn = store.connect()
        self.addCleanup(conn.close)
        return store.actions(conn, session)


class HookTest(Base):
    def test_records_a_bash_command_silently(self):
        result = fire(self.home, "bash_deploy")
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        row = self.rows()[0]
        self.assertEqual((row["categories"], row["rating"], row["turn"], row["failed"]), ("deploy", "irreversible", 1, 0))
        self.assertTrue(row["cwd"].endswith("/work/app"))

    def test_nothing_but_the_redacted_command_reaches_disk(self):
        for name in ("prompt", "bash_deploy", "bash_failed"):
            fire(self.home, name)
        raw = (self.home / "ledger.db").read_bytes()
        for canary in (b"PROMPTCANARY", b"TOKENCANARY", b"DESCCANARY", b"RESPONSECANARY", b"ERRORCANARY"):
            self.assertNotIn(canary, raw)

    def test_failed_commands_are_recorded_and_flagged(self):
        fire(self.home, "bash_failed")
        row = self.rows()[0]
        self.assertEqual((row["rating"], row["failed"]), ("irreversible", 1))

    def test_prompts_start_a_new_turn(self):
        fire(self.home, "prompt")
        fire(self.home, "bash_local")
        fire(self.home, "prompt")
        fire(self.home, "bash_deploy")
        self.assertEqual([r["turn"] for r in self.rows()], [1, 2])

    def test_sessions_are_kept_apart(self):
        fire(self.home, "bash_local")
        fire(self.home, "bash_local", session_id="sess-2")
        self.assertEqual(len(self.rows("sess-1")), 1)
        self.assertEqual(len(self.rows("sess-2")), 1)

    def test_other_tools_are_ignored(self):
        fire(self.home, "read_tool")
        self.assertEqual(self.rows(), [])

    def test_bad_input_never_blocks_the_agent_and_leaves_a_trace(self):
        result = run(self.home, "hook", stdin="not json SECRETCANARY")
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        log = (self.home / "hook-errors.log").read_text()
        self.assertIn("JSONDecodeError", log)
        self.assertNotIn("SECRETCANARY", log)

    def test_payload_of_the_wrong_shape_does_not_crash(self):
        result = run(self.home, "hook", stdin="[1, 2]")
        self.assertEqual(result.returncode, 0)
        self.assertTrue((self.home / "hook-errors.log").exists())


class TurnEndTest(Base):
    def stop(self, **overrides):
        result = fire(self.home, "stop", **overrides)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_a_turn_with_an_irreversible_action_shows_a_note(self):
        fire(self.home, "prompt")
        fire(self.home, "bash_local")
        fire(self.home, "bash_deploy")
        note = json.loads(self.stop())
        self.assertEqual(list(note), ["systemMessage"])
        self.assertIn("1 irreversible", note["systemMessage"])
        self.assertIn("fly deploy --access-token [REDACTED]", note["systemMessage"])
        self.assertIn("sideledger receipt", note["systemMessage"])
        self.assertNotIn("TOKENCANARY", note["systemMessage"])
        self.assertNotIn("pytest", note["systemMessage"])

    def test_a_local_turn_prints_nothing(self):
        fire(self.home, "prompt")
        fire(self.home, "bash_local")
        self.assertEqual(self.stop(), "")

    def test_only_the_turn_that_just_ended_counts(self):
        fire(self.home, "prompt")
        fire(self.home, "bash_deploy")
        fire(self.home, "prompt")
        fire(self.home, "bash_local")
        self.assertEqual(self.stop(), "")

    def test_an_unknown_session_prints_nothing(self):
        self.assertEqual(self.stop(session_id="never-seen"), "")

    def test_never_blocks_the_agent(self):
        fire(self.home, "prompt")
        fire(self.home, "bash_deploy")
        note = json.loads(self.stop(stop_hook_active=True))
        self.assertNotIn("decision", note)
        self.assertNotIn("continue", note)

    def test_a_long_turn_is_cut_short(self):
        fire(self.home, "prompt")
        for n in range(8):
            fire(self.home, "bash_deploy", tool_input=dict(command="fly deploy --app a%d" % n))
        note = json.loads(self.stop())["systemMessage"]
        self.assertIn("8 irreversible", note)
        self.assertIn("and 3 more", note)


class InstallTest(Base):
    def settings(self):
        return self.tmp / "settings.json"

    def test_adds_every_hook_to_a_new_file(self):
        result = run(self.home, "install", "--settings", str(self.settings()))
        self.assertEqual(result.returncode, 0, result.stderr)
        hooks = json.loads(self.settings().read_text())["hooks"]
        expected = shlex.quote(sys.executable) + " -m sideledger hook"
        self.assertEqual(hooks["PostToolUse"][0]["matcher"], "Bash")
        self.assertEqual(hooks["PostToolUseFailure"][0]["matcher"], "Bash")
        self.assertNotIn("matcher", hooks["UserPromptSubmit"][0])
        self.assertNotIn("matcher", hooks["Stop"][0])
        for event in ("PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop"):
            self.assertEqual(hooks[event][0]["hooks"], [dict(type="command", command=expected)])

    def test_the_turn_note_can_be_left_out_and_taken_out_again(self):
        other = dict(hooks=[dict(type="command", command="other-tool")])
        self.settings().write_text(json.dumps(dict(hooks=dict(Stop=[other]))))
        run(self.home, "install", "--settings", str(self.settings()))
        self.assertEqual(len(json.loads(self.settings().read_text())["hooks"]["Stop"]), 2)
        result = run(self.home, "install", "--no-turn-receipt", "--settings", str(self.settings()))
        self.assertEqual(result.returncode, 0, result.stderr)
        hooks = json.loads(self.settings().read_text())["hooks"]
        self.assertEqual(hooks["Stop"], [other])
        self.assertIn("PostToolUse", hooks)

    def test_keeps_existing_settings_and_other_hooks(self):
        other = dict(matcher="Bash", hooks=[dict(type="command", command="other-tool")])
        self.settings().write_text(json.dumps(dict(model="x", hooks=dict(PostToolUse=[other]))))
        run(self.home, "install", "--settings", str(self.settings()))
        data = json.loads(self.settings().read_text())
        self.assertEqual(data["model"], "x")
        self.assertEqual(data["hooks"]["PostToolUse"][0], other)
        self.assertEqual(len(data["hooks"]["PostToolUse"]), 2)

    def test_running_twice_does_not_duplicate_and_replaces_an_old_path(self):
        old = dict(matcher="Bash", hooks=[dict(type="command", command="/old/python -m sideledger hook")])
        self.settings().write_text(json.dumps(dict(hooks=dict(PostToolUse=[old]))))
        run(self.home, "install", "--settings", str(self.settings()))
        run(self.home, "install", "--settings", str(self.settings()))
        entries = json.loads(self.settings().read_text())["hooks"]["PostToolUse"]
        self.assertEqual(len(entries), 1)
        self.assertNotIn("/old/python", entries[0]["hooks"][0]["command"])

    def test_refuses_a_broken_settings_file_and_leaves_it_alone(self):
        for broken in ("not json", "[1]", json.dumps(dict(hooks=[1])), json.dumps(dict(hooks=dict(PostToolUse=7)))):
            self.settings().write_text(broken)
            result = run(self.home, "install", "--settings", str(self.settings()))
            self.assertNotEqual(result.returncode, 0, broken)
            self.assertEqual(self.settings().read_text(), broken)

    def test_uninstall_removes_only_our_hooks(self):
        other = dict(matcher="Bash", hooks=[dict(type="command", command="other-tool")])
        self.settings().write_text(json.dumps(dict(model="x", hooks=dict(PostToolUse=[other]))))
        run(self.home, "install", "--settings", str(self.settings()))
        result = run(self.home, "uninstall", "--settings", str(self.settings()))
        self.assertEqual(result.returncode, 0, result.stderr)
        data = json.loads(self.settings().read_text())
        self.assertEqual(data, dict(model="x", hooks=dict(PostToolUse=[other])))

    def test_writes_through_a_symlink_and_keeps_the_mode(self):
        real = self.tmp / "dotfiles.json"
        real.write_text("{}")
        real.chmod(0o640)
        self.settings().symlink_to(real)
        run(self.home, "install", "--settings", str(self.settings()))
        self.assertTrue(self.settings().is_symlink())
        self.assertIn("hooks", json.loads(real.read_text()))
        self.assertEqual(stat.S_IMODE(real.stat().st_mode), 0o640)


class TemporaryInterpreterTest(unittest.TestCase):
    def test_cache_paths_are_temporary(self):
        from sideledger.__main__ import _temporary_interpreter
        for path in ("/home/a/.cache/uv/archive-v0/qMN-R/bin/python",
                     "/Users/a/Library/Caches/uv/environments-v2/x/bin/python3",
                     "C:\\Users\\a\\AppData\\Local\\uv\\cache\\archive-v0\\x\\Scripts\\python.exe",
                     "/home/a/.local/pipx/.cache/1a2b/bin/python"):
            self.assertTrue(_temporary_interpreter(path), path)
        for path in ("/home/a/.local/share/uv/tools/sideledger/bin/python",
                     "/home/a/.local/pipx/venvs/sideledger/bin/python", "/usr/bin/python3"):
            self.assertFalse(_temporary_interpreter(path), path)

    def test_a_custom_uv_cache_counts(self):
        from sideledger.__main__ import _temporary_interpreter
        os.environ["UV_CACHE_DIR"] = "/opt/uvcache"
        self.addCleanup(os.environ.pop, "UV_CACHE_DIR", None)
        self.assertTrue(_temporary_interpreter("/opt/uvcache/x/bin/python"))
        self.assertFalse(_temporary_interpreter("/opt/uvcache-other/bin/python"))


class DoctorTest(Base):
    def settings(self):
        return self.tmp / "settings.json"

    def doctor(self):
        return run(self.home, "doctor", "--settings", str(self.settings()))

    def test_passes_after_install(self):
        run(self.home, "install", "--settings", str(self.settings()))
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("all good", result.stdout)

    def test_the_turn_note_is_optional(self):
        run(self.home, "install", "--no-turn-receipt", "--settings", str(self.settings()))
        result = self.doctor()
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("No note at the end of a turn", result.stdout)

    def test_fails_when_not_installed(self):
        result = self.doctor()
        self.assertEqual(result.returncode, 1)
        self.assertIn("sideledger install", result.stdout)

    def test_fails_when_the_interpreter_is_gone(self):
        command = shlex.quote(str(self.tmp / "gone" / "python")) + " -m sideledger hook"
        hooks = dict((event, [dict(hooks=[dict(type="command", command=command)])])
                     for event in ("UserPromptSubmit", "PostToolUse", "PostToolUseFailure"))
        self.settings().write_text(json.dumps(dict(hooks=hooks)))
        result = self.doctor()
        self.assertEqual(result.returncode, 1)
        self.assertIn("no longer exists", result.stdout)

    def test_fails_when_hooks_logged_errors(self):
        run(self.home, "install", "--settings", str(self.settings()))
        run(self.home, "hook", stdin="not json")
        self.assertEqual(self.doctor().returncode, 1)


class PreCommitTest(Base):
    def setUp(self):
        super().setUp()
        self.repo = pathlib.Path(os.path.realpath(self.tmp)) / "repo"
        self.repo.mkdir()
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        self.hook = self.repo / ".git" / "hooks" / "pre-commit"

    def git(self, *args):
        env = dict(os.environ, SIDELEDGER_HOME=str(self.home), PYTHONPATH=str(ROOT), GIT_AUTHOR_NAME="t",
                   GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.com")
        env.pop("CLAUDECODE", None)
        return subprocess.run(["git", *args], cwd=self.repo, capture_output=True, text=True, env=env)

    def test_adds_a_hook_that_stops_a_commit(self):
        result = run(self.home, "install", "--pre-commit", cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(os.access(self.hook, os.X_OK))
        self.assertIn("sideledger check", self.hook.read_text())
        (self.repo / "a.txt").write_text("a")
        self.git("add", "a.txt")
        self.assertEqual(self.git("commit", "-q", "-m", "clean").returncode, 0)
        fire(self.home, "bash_deploy", cwd=str(self.repo))
        (self.repo / "a.txt").write_text("b")
        self.git("add", "a.txt")
        blocked = self.git("commit", "-q", "-m", "after a deploy")
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("unreviewed irreversible", blocked.stdout + blocked.stderr)

    def test_running_twice_is_fine(self):
        run(self.home, "install", "--pre-commit", cwd=self.repo)
        result = run(self.home, "install", "--pre-commit", cwd=self.repo)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already runs", result.stdout)

    def test_leaves_someone_elses_hook_alone(self):
        self.hook.parent.mkdir(parents=True, exist_ok=True)
        self.hook.write_text("#!/bin/sh\nnpm test\n")
        result = run(self.home, "install", "--pre-commit", cwd=self.repo)
        self.assertEqual(result.returncode, 1)
        self.assertIn("sideledger check || exit 1", result.stderr)
        self.assertEqual(self.hook.read_text(), "#!/bin/sh\nnpm test\n")

    def test_outside_a_repo_is_an_error(self):
        outside = self.tmp / "plain"
        outside.mkdir()
        result = run(self.home, "install", "--pre-commit", cwd=outside, env=dict(GIT_CEILING_DIRECTORIES=str(self.tmp)))
        self.assertEqual(result.returncode, 2)

    def test_does_not_touch_claude_code_settings(self):
        settings = self.tmp / "settings.json"
        run(self.home, "install", "--pre-commit", "--settings", str(settings), cwd=self.repo)
        self.assertFalse(settings.exists())


if __name__ == "__main__":
    unittest.main()
