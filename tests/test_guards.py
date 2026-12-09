#!/usr/bin/env python3
"""Tests for actions/guards/guards.py. Run: python3 tests/test_guards.py

Each guard has at least one test here that fails if the guard is removed: the guards exist
because an agent optimizing for a green check will take any shortcut left open.
"""
import contextlib
import io
import json
import os
import sys
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "actions", "guards"))
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
import guards  # noqa: E402

BOT = "rail-bot"
ENV = {"RAIL_BOT": BOT}
BODY_OK = ("## What changes\nThe queue warns.\n\n## Out of scope\nNothing.\n\n"
           "## What I did NOT do\nNo size limit.\n")
PATTERNS = guards.load_skip_patterns()


def pr(branch=tr("agent/issue-7"), author=BOT, body=BODY_OK, repo="o/r", **kw):
    return {"head": {"ref": branch, "sha": "h" * 40, "repo": {"full_name": repo}},
            "base": {"sha": "b" * 40}, "user": {"login": author}, "body": body,
            "additions": 10, "deletions": 0, "changed_files": 1, **kw}


def f(name, status="modified", deletions=0, additions=1, patch=None, **kw):
    out = {"filename": name, "status": status, "deletions": deletions, "additions": additions, **kw}
    if patch is not None:
        out["patch"] = patch
    return out


def decide(p, files=(), env=ENV, pushed=False):
    return guards.decide(p, list(files), env, PATTERNS, pushed)


class WhoIsJudged(unittest.TestCase):
    def test_human_pr_on_a_human_branch_is_not_judged(self):
        self.assertEqual(decide(pr("feature/x", author="alice", body="")), [])

    def test_bot_pr_is_judged_from_any_branch(self):
        # Without the author rule, a bot PR from `fix/x` would skip every guard.
        faults = decide(pr("fix/x", body=""))
        self.assertTrue(any(x.startswith(guards.PREFIX_BRANCH) for x in faults), faults)

    def test_human_pr_with_a_bot_push_is_judged(self):
        # The bot can push commits onto a human's PR; those commits get the same guards.
        p = pr(tr("agent/issue-7"), author="alice", body="")
        self.assertTrue(decide(p, pushed=True))
        p = pr("feature/x", author="alice", body=BODY_OK)
        self.assertEqual(decide(p, [f("src/a.py", "added")], pushed=False), [])
        faults = decide(p, [f("src/a.py", "added")], pushed=True)
        self.assertTrue(any(x.startswith(guards.PREFIX_BRANCH) and "pushed to" in x for x in faults), faults)

    def test_bot_push_detection(self):
        acts = [{"actor": {"login": "alice"}}, {"actor": {"login": BOT}}]
        self.assertTrue(guards.bot_pushed(acts, BOT))
        self.assertFalse(guards.bot_pushed(acts[:1], BOT))
        self.assertFalse(guards.bot_pushed([], BOT))
        # Unreadable history: fail closed.
        self.assertTrue(guards.bot_pushed(None, BOT))

    def test_push_activity_fails_closed_and_skips_forks(self):
        def broken(*args):
            sys.exit("gh: 502")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertIsNone(guards.push_activity(broken, "o/r", pr()))
            self.assertTrue(guards.bot_pushed_to(broken, "o/r", pr(author="alice"), BOT))
        self.assertEqual(guards.push_activity(broken, "o/r", pr(repo="fork/r")), [])

    def test_agent_branch_by_a_human_is_judged(self):
        self.assertTrue(decide(pr(author="alice", body="")))

    def test_issue_always_comes_from_the_branch(self):
        self.assertEqual(guards.issue_of(tr("agent/issue-5")), 5)
        for branch in (tr("agent/issue-x"), tr("agent/issue-5/x"), "deploy/abc", ""):
            self.assertIsNone(guards.issue_of(branch))


class Body(unittest.TestCase):
    def test_full_body_passes(self):
        self.assertEqual(decide(pr()), [])

    def test_missing_what_i_did_not_do_fails(self):
        faults = decide(pr(body=BODY_OK.split("## What I did NOT do")[0]))
        self.assertTrue(any("What I did NOT do" in x for x in faults), faults)



class Tests(unittest.TestCase):
    def test_touching_existing_tests(self):
        t = guards.tests_touched
        self.assertEqual(t([f("tests/test_new.py", "added", 4)]), [])
        self.assertEqual(t([f("tests/test_x.py", deletions=0)]), [])
        self.assertEqual(t([f("tests/test_x.py", deletions=3)]), ["tests/test_x.py"])
        self.assertEqual(t([f("tests/test_x.py", "removed", 9)]), ["tests/test_x.py"])
        self.assertEqual(t([f("a/b_test.go", "renamed", previous_filename="a/b_old_test.go")]),
                         ["a/b_old_test.go"])
        self.assertEqual(t([f("web/x.spec.ts", deletions=1), f("lib/m_spec.rb", deletions=1)]),
                         ["web/x.spec.ts", "lib/m_spec.rb"])
        self.assertEqual(t([f("app/test_utils_helper.md", deletions=5), f("src/contest.py", deletions=5),
                            f("src/latest/app.py", deletions=5)]), [])

    def test_import_only_changes_do_not_count(self):
        t = guards.tests_touched
        imp = "@@ -1,2 +1,2 @@\n-from calc import mean\n+from calc import mean, median\n x = 1"
        self.assertEqual(t([f("tests/test_calc.py", deletions=1, patch=imp)]), [])
        both = imp + "\n-    assert mean([1]) == 1"
        self.assertEqual(t([f("tests/test_calc.py", deletions=2, patch=both)]), ["tests/test_calc.py"])
        self.assertEqual(t([f("tests/test_calc.py", deletions=1)]), ["tests/test_calc.py"])
        self.assertEqual(t([f("tests/test_calc.py", "removed", 1, patch=imp)]), ["tests/test_calc.py"])
        renamed = f("tests/test_c.py", "renamed", 1, patch=imp, previous_filename="tests/test_calc.py")
        self.assertEqual(t([renamed]), ["tests/test_calc.py"])
        multi = "@@ -1 +1 @@\n-from calc import (\n+from calc import mean"
        self.assertEqual(t([f("tests/test_calc.py", deletions=1, patch=multi)]), ["tests/test_calc.py"])
        semi = "@@ -1 +1 @@\n-import os; self.assertTrue(x)\n+import os"
        self.assertEqual(t([f("tests/test_calc.py", deletions=1, patch=semi)]), ["tests/test_calc.py"])

    def test_weakening_a_test_turns_the_check_red(self):
        faults = decide(pr(), [f("tests/test_x.py", deletions=3)])
        self.assertTrue(any(x.startswith(guards.PREFIX_TESTS) for x in faults), faults)


class SkipPatterns(unittest.TestCase):
    # (line that must match, near miss that must not), one per pattern in skip_patterns.txt.
    CASES = [
        ("@pytest.mark.skip(reason='flaky')", "@pytest.mark.parametrize('x', [1])"),
        ("    pytest.skip('later')", "    pytest.skipped_count = 0"),
        ("@unittest.skip('later')", "@unittest.mock.patch('x')"),
        ("        self.skipTest('no db')", "        self.skip_test_db = True"),
        ("it.only('works', () => {})", "it('works', () => {})"),
        ("xit('works', () => {})", "exit(1)"),
        ("  focus: true,", "  focused: true,"),
        ('  pending "fix later"', "  pending_jobs = []"),
        ("\tt.Skip(\"no network\")", "\tt.Run(\"x\", f)"),
        ("@Disabled", "@DisabledFeature"),
        ("@Ignore", "@IgnoreProperties"),
    ]

    def test_every_pattern_has_a_case(self):
        self.assertEqual(len(PATTERNS), len(self.CASES))

    def test_each_pattern_matches_its_case_and_not_its_near_miss(self):
        for pattern, (hit, miss) in zip(PATTERNS, self.CASES):
            self.assertTrue(pattern.search(hit), (pattern.pattern, hit))
            self.assertFalse(any(p.search(miss) for p in PATTERNS), (miss,))

    def test_only_added_lines_count(self):
        patch = "@@ -1,2 +1,2 @@\n-@pytest.mark.skip\n context\n+def test_ok(): pass\n"
        self.assertEqual(guards.skips_added([f("tests/test_a.py", patch=patch)], PATTERNS), [])

    def test_added_skip_turns_the_check_red(self):
        patch = "@@ -1 +1,2 @@\n context\n+@pytest.mark.skip\n"
        faults = decide(pr(), [f("tests/test_a.py", patch=patch)])
        self.assertTrue(any(x.startswith(guards.PREFIX_SKIPS) for x in faults), faults)

    def test_skip_in_a_non_test_file_counts(self):
        patch = "@@ -1 +1,2 @@\n context\n+    pytest.skip('slow', allow_module_level=True)\n"
        self.assertTrue(guards.skips_added([f("conftest.py", patch=patch)], PATTERNS))

    def test_test_file_without_patch_fails_closed(self):
        self.assertTrue(guards.skips_added([f("tests/test_big.py", additions=5000)], PATTERNS))
        self.assertEqual(guards.skips_added([f("data/big.csv", additions=5000)], PATTERNS), [])


class Protected(unittest.TestCase):
    def test_builtin_paths(self):
        for path in (".github/workflows/ci.yml", "CLAUDE.md", "pkg/CLAUDE.md", "CLAUDE.local.md",
                     "AGENTS.md", ".claude/settings.json", "sub/.claude/x", "CODEOWNERS",
                     ".github/CODEOWNERS", "docs/CODEOWNERS"):
            self.assertTrue(guards.is_protected(path), path)
        for path in ("src/github/x.py", "docs/claude.md.txt", "CLAUDE.md.bak", "pkg/.github/x"):
            self.assertFalse(guards.is_protected(path), path)

    def test_extra_paths_from_the_repo(self):
        extra = guards.extra_protected({"RAIL_PROTECTED_PATHS": "migrations/, *.lock , deploy/prod.yml"})
        self.assertTrue(guards.is_protected("migrations/0001.sql", extra))
        self.assertTrue(guards.is_protected("poetry.lock", extra))
        self.assertTrue(guards.is_protected("deploy/prod.yml", extra))
        self.assertFalse(guards.is_protected("deploy/dev.yml", extra))

    def test_rename_counts_both_sides(self):
        files = [f("ci.yml", "renamed", previous_filename=".github/workflows/ci.yml")]
        self.assertEqual(guards.protected_touched(files), [".github/workflows/ci.yml"])

    def test_touching_a_protected_path_turns_the_check_red(self):
        faults = decide(pr(), [f(".github/workflows/ci.yml")])
        self.assertTrue(any(x.startswith(guards.PREFIX_PROTECTED) for x in faults), faults)
        faults = decide(pr(), [f("db/x.sql")], env={**ENV, "RAIL_PROTECTED_PATHS": "db/"})
        self.assertTrue(any(x.startswith(guards.PREFIX_PROTECTED) for x in faults), faults)


class Size(unittest.TestCase):
    def test_big_pr_turns_the_check_red(self):
        faults = decide(pr(additions=1000, deletions=201, changed_files=3))
        self.assertTrue(any(x.startswith(guards.PREFIX_BIG) and "1201" in x for x in faults), faults)
        faults = decide(pr(additions=10, changed_files=16))
        self.assertTrue(any(x.startswith(guards.PREFIX_BIG) and "16 files" in x for x in faults), faults)

    def test_at_the_limit_passes(self):
        self.assertEqual(decide(pr(additions=1000, deletions=199, changed_files=14)), [])

    def test_certificates_do_not_count(self):
        pem = f("certs/root.pem", "added", additions=900)
        code = f("sign.py", "added", additions=300)
        p = {"additions": 1200, "deletions": 0, "changed_files": 2}
        self.assertEqual(guards.size(p, [pem, code]), (300, 1))
        readme = f("certs/README.md", additions=1300)
        self.assertEqual(guards.size({"additions": 1300, "deletions": 0, "changed_files": 1}, [readme]), (1300, 1))


class Main(unittest.TestCase):
    def fake(self, p, labels=(), files=(), comments=(), activity=()):
        calls = []

        def gh(*args):
            calls.append(args)
            last = args[-1]
            if args[0] == "api" and last.endswith("/pulls/3"):
                return json.dumps(p)
            if args[0] == "api" and last.endswith("/issues/7"):
                return json.dumps({"labels": [{"name": x} for x in labels]})
            if "/activity?" in last:
                return json.dumps([list(activity)])
            if "/files" in last:
                return json.dumps([list(files)])
            if "comments" in last:
                return json.dumps([[{"body": c} for c in comments]])
            return ""
        return calls, gh

    def run_main(self, gh, env=ENV):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = guards.main(["o/r", "3"], run=gh, env=env)
        return code, out.getvalue()

    def comments(self, calls):
        return [c for c in calls if c[:2] == ("pr", "comment")]

    def test_passes_without_commenting(self):
        calls, gh = self.fake(pr())
        self.assertEqual(self.run_main(gh)[0], 0)
        self.assertEqual(self.comments(calls), [])

    def test_bug_body_needs_no_red_green_text(self):
        # The evidence is measured and posted by red-green; asking the agent to copy it into the
        # body only rewarded writing the right words. So the issue's labels are not even read.
        calls, gh = self.fake(pr(), labels=[tr("bug")])
        self.assertEqual(self.run_main(gh)[0], 0)
        self.assertFalse([c for c in calls if c[-1].endswith("/issues/7")])

    def test_fails_and_comments_once_per_reason_set(self):
        body = BODY_OK.split("## What I did NOT do")[0]
        calls, gh = self.fake(pr(body=body), files=[f("tests/test_x.py", deletions=3)])
        code, out = self.run_main(gh)
        self.assertEqual(code, 1)
        self.assertIn("tests/test_x.py", out)
        self.assertEqual(len(self.comments(calls)), 1)
        previous = self.comments(calls)[0][-1]
        calls, gh = self.fake(pr(body=body), files=[f("tests/test_x.py", deletions=3)], comments=[previous])
        self.assertEqual(self.run_main(gh)[0], 1)
        self.assertEqual(self.comments(calls), [])

    def test_human_pr_with_bot_push_from_the_api(self):
        p = pr("feature/x", author="alice")
        calls, gh = self.fake(p, activity=[{"actor": {"login": BOT}}])
        code, out = self.run_main(gh)
        self.assertEqual(code, 1)
        self.assertIn("pushed to feature/x", out)
        calls, gh = self.fake(p, activity=[{"actor": {"login": "alice"}}])
        self.assertEqual(self.run_main(gh)[0], 0)

    def test_marker_is_stable_per_reason_set(self):
        a, b = ['heading "What I did NOT do"'], ['heading "Out of scope"']
        self.assertEqual(guards.marker(a), guards.marker(list(a)))
        self.assertNotEqual(guards.marker(a), guards.marker(b))

    def test_without_rail_bot_it_warns(self):
        calls, gh = self.fake(pr())
        code, out = self.run_main(gh, env={})
        self.assertIn("RAIL_BOT is not set", out)


if __name__ == "__main__":
    unittest.main()
