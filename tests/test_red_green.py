#!/usr/bin/env python3
"""Tests for actions/guards/red_green.py. Run: python3 tests/test_red_green.py

Why it matters: a `bug` PR claims its new test reproduces the bug. Only running that test
against the base sha (must fail, as a test failure) and the head (must pass) proves it;
the agent's own description of red and green is not evidence.
"""
import contextlib
import io
import json
import os
import shlex
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "actions", "guards"))
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
import red_green as rg  # noqa: E402

BOT = "rail-bot"


def write(path, text):
    with open(path, "w") as fh:
        fh.write(text)


def read(path):
    with open(path) as fh:
        return fh.read()


def pr(branch=tr("agent/issue-7"), author=BOT):
    return {"head": {"ref": branch, "sha": "h" * 40, "repo": {"full_name": "o/r"}},
            "base": {"sha": "b" * 40}, "user": {"login": author}}


FILES = [{"filename": "tests/test_bug.py", "status": "added"},
         {"filename": "tests/test_old.py", "status": "modified"},
         {"filename": "tests/test_gone.py", "status": "removed"},
         {"filename": "src/app.py", "status": "modified"}]


class Resolve(unittest.TestCase):
    def test_applies_only_to_the_bots_bug_prs(self):
        r = rg.resolve(pr(), {tr("bug")}, FILES, BOT)
        self.assertTrue(r["applicable"])
        self.assertEqual(r["files"], ["tests/test_bug.py", "tests/test_old.py"])
        self.assertEqual(r["base_sha"], "b" * 40)

    def test_never_applies_to_code_the_bot_did_not_touch(self):
        # Applicable gates every checkout of PR code: a stranger's PR must never get here.
        self.assertFalse(rg.resolve(pr(author="stranger"), {tr("bug")}, FILES, BOT)["applicable"])
        self.assertFalse(rg.resolve(pr(), {tr("bug")}, FILES, "")["applicable"])
        self.assertTrue(rg.resolve(pr(author="alice"), {tr("bug")}, FILES, BOT, pushed=True)["applicable"])

    def test_not_a_bug_or_not_an_agent_branch(self):
        self.assertFalse(rg.resolve(pr(), {"feature"}, FILES, BOT)["applicable"])
        self.assertFalse(rg.resolve(pr("fix/x"), {tr("bug")}, FILES, BOT)["applicable"])

    def test_main_resolve_writes_outputs(self):
        def gh(*args):
            last = args[-1]
            if last.endswith("/pulls/3"):
                return json.dumps(pr())
            if last.endswith("/issues/7"):
                return json.dumps({"labels": [{"name": tr("bug")}]})
            if "/activity?" in last:
                return json.dumps([[]])
            if "/files" in last:
                return json.dumps([FILES])
            return ""
        with tempfile.NamedTemporaryFile("r", delete=False) as out:
            path = out.name
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                rg.main(["resolve", "o/r", "3"], env={"RAIL_BOT": BOT, "GITHUB_OUTPUT": path}, run=gh)
            text = read(path)
        finally:
            os.remove(path)
        self.assertIn("applicable<<", text)
        self.assertIn('["tests/test_bug.py", "tests/test_old.py"]', text)


class Run(unittest.TestCase):
    def test_files_are_shell_quoted(self):
        cmd = rg.command_for("pytest {files}", ["tests/a b.py", "tests/x.py; touch pwned"])
        self.assertEqual(shlex.split(cmd), ["pytest", "tests/a b.py", "tests/x.py; touch pwned"])

    def test_paths_cannot_escape_the_checkout(self):
        for bad in ("../x", "/etc/passwd", "a/../../x", "."):
            self.assertIsNone(rg.safe_relative(bad), bad)
        self.assertEqual(rg.safe_relative("tests/a.py"), "tests/a.py")

    def test_copy_tests_copies_only_the_listed_files_and_never_follows_links(self):
        with tempfile.TemporaryDirectory() as head, tempfile.TemporaryDirectory() as base:
            os.makedirs(os.path.join(head, "tests"))
            write(os.path.join(head, "tests", "test_bug.py"), "new")
            write(os.path.join(head, "tests", "other.py"), "other")
            os.symlink("/etc/hosts", os.path.join(head, "tests", "test_link.py"))
            rg.copy_tests(["tests/test_bug.py", "tests/test_link.py"], head, base)
            self.assertEqual(read(os.path.join(base, "tests", "test_bug.py")), "new")
            self.assertTrue(os.path.islink(os.path.join(base, "tests", "test_link.py")))
            self.assertFalse(os.path.exists(os.path.join(base, "tests", "other.py")))
            with self.assertRaises(ValueError):
                rg.copy_tests(["../evil.py"], head, base)

    def test_the_test_cannot_see_the_output_file(self):
        env = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": "/tmp/out", "GITHUB_ENV": "/tmp/env",
               "ACTIONS_RUNTIME_TOKEN": "t", "GH_TOKEN": "t", "HOME": "/tmp"}
        code, out = rg.run_command('echo "[$GITHUB_OUTPUT][$GITHUB_ENV][$ACTIONS_RUNTIME_TOKEN][$GH_TOKEN]"', ".", env)
        self.assertEqual((code, out.strip()), (0, "[][][][]"))

    def test_exit_code_and_timeout(self):
        env = {"PATH": os.environ["PATH"]}
        self.assertEqual(rg.run_command("exit 3", ".", env)[0], 3)
        self.assertEqual(rg.run_command("sleep 5", ".", env, timeout=0.5)[0], "timeout")


class Phases(unittest.TestCase):
    def test_red_needs_a_test_failure(self):
        self.assertFalse(rg.phase_passes("red", 0, set()))        # already passes: no repro
        self.assertTrue(rg.phase_passes("red", 1, set()))
        self.assertTrue(rg.phase_passes("red", 2, set()))         # any non-zero without codes
        self.assertFalse(rg.phase_passes("red", 2, {1}))          # false red: collection error
        self.assertTrue(rg.phase_passes("red", 1, {1}))
        self.assertFalse(rg.phase_passes("red", "timeout", set()))

    def test_green_needs_zero(self):
        self.assertTrue(rg.phase_passes("green", 0, set()))
        self.assertFalse(rg.phase_passes("green", 1, set()))
        self.assertFalse(rg.phase_passes("green", "timeout", set()))

    def test_codes(self):
        self.assertEqual(rg.parse_codes(""), set())
        self.assertEqual(rg.parse_codes("1, 2"), {1, 2})
        for bad in ("x", "0", "1,0"):
            with self.assertRaises(ValueError):
                rg.parse_codes(bad)

    def test_run_phase_end_to_end(self):
        with tempfile.TemporaryDirectory() as head, tempfile.TemporaryDirectory() as base:
            os.makedirs(os.path.join(head, "tests"))
            write(os.path.join(head, "tests", "check.sh"), "test -f fixed\n")
            write(os.path.join(head, "fixed"), "")
            env = {"PATH": os.environ["PATH"], "RAIL_TEST_COMMAND": "bash {files}",
                   "RG_FILES": json.dumps(["tests/check.sh"]), "RG_BASE_DIR": base, "RG_HEAD_DIR": head}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rg.run_phase("red", env), 0)      # base has no `fixed`: fails
                self.assertEqual(rg.run_phase("green", env), 0)    # head has it: passes
                self.assertEqual(rg.run_phase("red", {**env, "RAIL_RED_EXIT_CODES": "7"}), 1)
                self.assertEqual(rg.run_phase("red", {**env, "RAIL_RED_EXIT_CODES": "zz"}), 1)
            os.remove(os.path.join(head, "fixed"))
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rg.run_phase("green", env), 1)


class Judge(unittest.TestCase):
    def judge(self, **kw):
        args = dict(resolve_ok=True, applicable=True, reason="", has_command=True,
                    files=["tests/test_bug.py"], red_result="success", green_result="success", red_codes="")
        args.update(kw)
        return rg.judge(**args)

    def test_red_then_green_passes(self):
        self.assertTrue(self.judge()[0])

    def test_verdict_comes_from_job_results(self):
        self.assertFalse(self.judge(red_result="failure")[0])
        self.assertFalse(self.judge(green_result="failure")[0])
        self.assertFalse(self.judge(red_result="cancelled")[0])
        self.assertFalse(self.judge(green_result="skipped")[0])

    def test_not_applicable_passes_explicitly(self):
        ok, msg = self.judge(applicable=False, reason=tr("the issue is not a `bug`"), red_result="skipped",
                             green_result="skipped")
        self.assertTrue(ok)
        self.assertIn("not applicable", msg)

    def test_unverifiable_is_red(self):
        self.assertFalse(self.judge(has_command=False, red_result="skipped", green_result="skipped")[0])
        self.assertFalse(self.judge(files=[])[0])
        self.assertFalse(self.judge(resolve_ok=False)[0])
        self.assertFalse(self.judge(red_codes="nope")[0])

    def test_verdict_writes_the_summary(self):
        with tempfile.NamedTemporaryFile("r", delete=False) as s:
            path = s.name
        env = {"GITHUB_STEP_SUMMARY": path, "RG_RESOLVE_RESULT": "success", "RG_APPLICABLE": "true",
               "RG_FILES": '["tests/test_bug.py"]', "RG_RED_RESULT": "success", "RG_GREEN_RESULT": "success",
               "RG_RED_EXIT": "1", "RG_GREEN_EXIT": "0", "RG_RED_TAIL": "1 failed ~~~~", "RG_GREEN_TAIL": "1 passed",
               "RG_BASE_SHA": "b" * 40, "RAIL_TEST_COMMAND": "pytest {files}"}
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(rg.verdict(env), 0)
            text = read(path)
        finally:
            os.remove(path)
        self.assertIn("b" * 40, text)
        self.assertIn("1 failed", text)

    def test_output_stays_verbatim_and_cannot_close_its_block(self):
        # The comment is the bug's evidence: a traceback's `~~~~^^^` must read as it was printed,
        # and a line of tildes in the output must not end the block and inject markdown.
        tail = "x = f(a)\n    ~~~~^^^\n~~~~~~\n# injected heading"
        block = rg.fence(tail)
        bar = block.split("text\n", 1)[0]
        self.assertIn(tail, block)
        self.assertEqual(block.splitlines()[-1], bar)
        inner = block.splitlines()[1:-1]
        self.assertFalse([l for l in inner if l.strip().startswith(bar)])


class Evidence(unittest.TestCase):
    """The PR shows the real red/green output: the agent no longer writes it in the body, where
    it could be skipped or invented, so the check that measured it publishes it."""

    ENV = {"RG_REPO": "o/r", "RG_PR": "9", "RG_RESOLVE_RESULT": "success", "RG_APPLICABLE": "true",
           "RG_FILES": '["tests/test_bug.py"]', "RG_RED_RESULT": "success", "RG_GREEN_RESULT": "success",
           "RG_RED_EXIT": "1", "RG_GREEN_EXIT": "0", "RG_RED_TAIL": "AssertionError: 3 != 2",
           "RG_GREEN_TAIL": "Ran 1 test OK", "RG_BASE_SHA": "b" * 40, "RG_HEAD_SHA": "c" * 40,
           "RAIL_TEST_COMMAND": "pytest {files}"}

    def verdict(self, comments, env=None, fail=False):
        calls = []

        def run(*args):
            calls.append(args)
            if fail:
                sys.exit("gh api failed: HTTP 403")
            if "--paginate" in args:
                return json.dumps([comments])
            return "{}"
        with contextlib.redirect_stdout(io.StringIO()) as out:
            code = rg.verdict(env or self.ENV, run)
        return code, [c for c in calls if "-X" in c], out.getvalue()

    def test_first_run_posts_sha_and_both_outputs(self):
        code, writes, _ = self.verdict([])
        self.assertEqual(code, 0)
        (call,) = writes
        self.assertEqual(call[:4], ("api", "-X", "POST", "repos/o/r/issues/9/comments"))
        body = call[-1]
        for needle in (rg.COMMENT_MARKER, "b" * 40, "AssertionError: 3 != 2", "Ran 1 test OK"):
            self.assertIn(needle, body)

    def test_later_run_edits_its_own_comment_not_a_planted_one(self):
        planted = {"id": 1, "user": {"login": "someone"}, "body": rg.COMMENT_MARKER + " fake"}
        ours = {"id": 2, "user": {"login": "github-actions[bot]"}, "body": rg.COMMENT_MARKER + " old"}
        _, writes, _ = self.verdict([planted, ours])
        (call,) = writes
        self.assertEqual(call[:4], ("api", "-X", "PATCH", "repos/o/r/issues/comments/2"))

    def test_nothing_ran_nothing_posted(self):
        env = {**self.ENV, "RG_APPLICABLE": "false", "RG_REASON": tr("the issue is not a `bug`"),
               "RG_RED_RESULT": "skipped", "RG_GREEN_RESULT": "skipped"}
        code, writes, _ = self.verdict([], env)
        self.assertEqual((code, writes), (0, []))

    def test_comment_failure_does_not_change_the_verdict(self):
        code, _, out = self.verdict([], fail=True)
        self.assertEqual(code, 0)
        self.assertIn("::warning::could not publish", out)
        env = {**self.ENV, "RG_RED_RESULT": "failure"}
        self.assertEqual(self.verdict([], env, fail=True)[0], 1)


if __name__ == "__main__":
    unittest.main()
