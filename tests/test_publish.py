"""The push happens AFTER the agent, with a token minted for it: an App token lives one hour and
a long run that pushed with its starting token lost all its work."""
import contextlib
import io
import json
import os
import re
import sys
import tempfile
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "actions", "publish"))
import publish  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


class Plan(unittest.TestCase):
    def actions(self, **kw):
        args = dict(issue="7", task_type="feature", base="main", has_branch=True, ahead=2,
                    open_pr=None, automerge="", reviewer="")
        args.update(kw)
        return [a for a, _ in publish.plan(**args)]

    def test_new_work_is_pushed_then_pr_then_automerge(self):
        self.assertEqual(self.actions(), ["push", "create_pr", "automerge", "delete_partial"])

    def test_no_branch_or_no_commits_publishes_nothing(self):
        self.assertEqual(self.actions(has_branch=False), ["notice"])
        self.assertEqual(self.actions(ahead=0), ["notice"])

    def test_existing_pr_is_not_duplicated(self):
        self.assertNotIn("create_pr", self.actions(open_pr=12))

    def test_rescue_force_pushes_with_lease_and_never_opens_a_pr(self):
        self.assertEqual(self.actions(task_type="rescue", open_pr=12), ["push_lease"])
        self.assertEqual(self.actions(task_type="rescue", open_pr=None), ["push_lease", "error"])

    def test_automerge_false_mentions_the_reviewer_instead(self):
        acts = self.actions(automerge="false", reviewer="@alice")
        self.assertNotIn("automerge", acts)
        self.assertIn("mention", acts)
        self.assertEqual(self.actions(automerge="FALSE"), ["push", "create_pr", "delete_partial"])


class Body(unittest.TestCase):
    def test_closes_is_added_once(self):
        self.assertTrue(publish.body_for("7", "## What changes\nx").startswith("Closes #7"))
        self.assertEqual(publish.body_for("7", "Fixes #7\nx").count("#7"), 1)

    def test_other_issue_number_does_not_count(self):
        self.assertTrue(publish.body_for("7", "Closes #70").startswith("Closes #7\n"))

    def test_missing_body_gives_a_stub_the_guards_reject(self):
        self.assertIn(publish.STUB, publish.body_for("7", ""))


class Main(unittest.TestCase):
    """Fake git/gh: every push carries the token given to THIS step, never another one."""

    def fake(self, has_branch=True, ahead="2", prs="[]", locks=()):
        """locks: files in .github/desarail/ on the default branch; None = the API fails."""
        calls = []

        def run(args, check=True, env=None):
            calls.append(args)
            out = ""
            if args[:2] == ["gh", "api"]:
                listing = {"repos/o/r/contents/.github": [{"name": "workflows", "type": "dir"}] + (
                               [{"name": "desarail", "type": "dir"}] if locks else []),
                           "repos/o/r/contents/.github/desarail": [{"name": x} for x in locks or ()]}
                if locks is None or args[2] not in listing:
                    return SimpleNamespace(returncode=1, stdout="", stderr="HTTP 502")
                return SimpleNamespace(returncode=0, stdout=json.dumps(listing[args[2]]), stderr="")
            if args[:2] == ["git", "rev-parse"]:
                return SimpleNamespace(returncode=0 if has_branch else 1, stdout="", stderr="")
            if "rev-list" in args:
                out = ahead
            elif args[:3] == ["gh", "pr", "list"]:
                out = prs
            elif args[:3] == ["gh", "issue", "view"]:
                out = json.dumps({"title": "Fix it"})
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        return run, calls

    def env(self, **kw):
        tmp = tempfile.mkdtemp()
        e = {"ISSUE": "7", "REPO": "o/r", "GH_TOKEN": "fresh-token", "BASE": "main", "RUNNER_TEMP": tmp}
        e.update(kw)
        return e

    def test_the_prompt_promises_what_publish_will_do(self):
        # The agent writes the PR body from what the prompt tells it. A prompt that says
        # "enables auto-merge" on a repo with the lock file makes the agent tell the reviewer
        # the PR merges on its own when it waits for them.
        cases = [((), {}, "enables auto-merge"),
                 (("no-automerge",), {"RAIL_REVIEWER": "rev"}, "asks @rev to review it"),
                 (("no-automerge",), {}, "leaves it for a human to review"),
                 (None, {}, "leaves it for a human to review"),  # unreadable lock = present
                 ((), {"RAIL_AUTOMERGE": "false", "RAIL_REVIEWER": "rev"}, "asks @rev to review it")]
        for locks, extra, note in cases:
            run, _ = self.fake(locks=locks)
            env = self.env(**extra)
            env["GITHUB_OUTPUT"] = os.path.join(env["RUNNER_TEMP"], "out")
            self.assertEqual(publish.main(env, run, ["merge-note"]), 0)
            with open(env["GITHUB_OUTPUT"]) as f:
                self.assertEqual(f.read(), f"note={note}\n", (locks, extra))

    def test_push_uses_the_fresh_token_and_resets_older_headers(self):
        run, calls = self.fake()
        self.assertEqual(publish.main(self.env(), run), 0)
        pushes = [c for c in calls if "push" in c]
        self.assertTrue(pushes)
        for c in pushes:
            headers = [c[i + 1] for i, a in enumerate(c) if a == "-c"]
            self.assertEqual(headers[0], "http.https://github.com/.extraheader=")
            self.assertIn(publish.git_auth("fresh-token")[3], headers)

    def test_no_automerge_file_wins_over_the_variable(self):
        # RAIL_AUTOMERGE unset (or misspelled) would enable auto-merge; the file on the default
        # branch says a human merges, and the reviewer is called instead. Unreadable = present.
        for locks, auto in (((), True), (("no-automerge",), False), (None, False)):
            run, calls = self.fake(locks=locks)
            self.assertEqual(publish.main(self.env(RAIL_REVIEWER="rev"), run), 0)
            merged = [c for c in calls if c[:3] == ["gh", "pr", "merge"]]
            mentioned = [c for c in calls if c[:3] == ["gh", "pr", "comment"]]
            self.assertEqual((bool(merged), bool(mentioned)), (auto, not auto), locks)

    def test_empty_token_refuses_to_run(self):
        run, calls = self.fake()
        with self.assertRaises(SystemExit):
            publish.main(self.env(GH_TOKEN=""), run)
        self.assertEqual(calls, [])

    def test_nothing_to_publish_makes_no_push(self):
        run, calls = self.fake(has_branch=False)
        self.assertEqual(publish.main(self.env(), run), 0)
        self.assertFalse([c for c in calls if "push" in c or c[:3] == ["gh", "pr", "create"]])


class CommentModeBody(unittest.TestCase):
    """After `@claude` on an agent PR the body must describe the PR as it now is (it kept the
    first run's text), but a human's PR keeps the body its author wrote."""

    def edits(self, head, written):
        calls = []

        def run(args, check=True, env=None):
            calls.append(args)
            out = json.dumps({"headRefName": head}) if args[:3] == ["gh", "pr", "view"] else ""
            return SimpleNamespace(returncode=0, stdout=out, stderr="")
        cwd, tmp = os.getcwd(), tempfile.mkdtemp()
        try:
            os.chdir(tmp)
            if written is not None:
                with open(publish.BODY_FILE, "w") as f:
                    f.write(written)
            env = {"REPO": "o/r", "PR": "12", "GH_TOKEN": "t", "RUNNER_TEMP": tmp}
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(publish.main(env, run, ["body"]), 0)
            edits = [c for c in calls if c[:3] == ["gh", "pr", "edit"]]
            return [open(c[c.index("--body-file") + 1]).read() for c in edits]
        finally:
            os.chdir(cwd)

    def test_agent_pr_gets_the_new_body(self):
        (body,) = self.edits(tr("agent/issue-7"), "## What changes\nnow with median")
        self.assertIn("now with median", body)
        self.assertTrue(body.startswith("Closes #7"))

    def test_human_pr_is_left_alone(self):
        self.assertEqual(self.edits("docs/x", "## What changes\nmine"), [])

    def test_no_file_leaves_the_old_body(self):
        self.assertEqual(self.edits(tr("agent/issue-7"), None), [])


class Wiring(unittest.TestCase):
    """agent.yml must mint a NEW token after the agent and publish with it (not the agent's)."""

    def test_publish_step_uses_a_token_minted_after_the_agent(self):
        text = open(os.path.join(ROOT, ".github", "workflows", "agent.yml")).read()
        agent = text.index("id: agent\n")
        fresh = text.index("id: publish_token")
        publish_step = text.index("actions/publish/publish.py\n")
        self.assertLess(agent, fresh)
        self.assertLess(fresh, publish_step)
        self.assertIn("GH_TOKEN: ${{ steps.publish_token.outputs.token }}", text[fresh:])

    def test_the_prompt_takes_the_merge_note_from_publish(self):
        # Not from the variables: only publish.py knows about the lock file.
        text = open(os.path.join(ROOT, ".github", "workflows", "agent.yml")).read()
        note_step = text.index("publish.py merge-note")
        self.assertLess(note_step, text.index("id: agent\n"))
        self.assertIn("steps.merge.outputs.note", text)
        self.assertNotIn("enables auto-merge", text)

    def test_no_checkout_leaves_the_workflow_token_for_the_agent(self):
        # checkout v7 stores GITHUB_TOKEN in a file claude-code-action does not clean, and git
        # then pushes with it instead of the App token: a push by github-actions[bot] starts no
        # guards and leaves CI waiting for approval (an @claude run did exactly that).
        text = open(os.path.join(ROOT, ".github", "workflows", "agent.yml")).read()
        steps = text.split("      - ")
        checkouts = [s for s in steps if s.startswith("uses: actions/checkout@")]
        self.assertGreaterEqual(len(checkouts), 2)
        for step in checkouts:
            self.assertIn("persist-credentials: false", step, step.splitlines()[0])

    def test_test_runners_are_allowed_only_on_the_agents_own_pr(self):
        # claude-code-action denies python, pytest, bash... on PRs authored by any bot, so
        # `@claude` on the agent's PR pushed code it could not test. Lifting it for every PR
        # would let `@claude` run another App's PR code (dependabot...) with our token.
        text = open(os.path.join(ROOT, ".github", "workflows", "agent.yml")).read()
        m = re.search(r"^\s*restrict_untrusted_prs: \$\{\{(.*)\}\}\s*$", text, re.M)
        self.assertIsNotNone(m, "restrict_untrusted_prs must be set from an expression")
        expr = m.group(1)
        for gh_expr, py in (("&&", " and "), ("||", " or "),
                            ("github.event.issue.user.login", "login"), ("vars.RAIL_BOT", "bot")):
            expr = expr.replace(gh_expr, py)

        def restrict(login, bot):
            return eval(expr, {"__builtins__": {}}, {"login": login, "bot": bot})
        self.assertEqual(restrict("app[bot]", "app[bot]"), "false")
        self.assertEqual(restrict("dependabot[bot]", "app[bot]"), "true")
        self.assertEqual(restrict("alice", "app[bot]"), "true")
        self.assertEqual(restrict("app[bot]", ""), "true")
        self.assertEqual(restrict("", ""), "true")  # dispatch: no issue in the event

    def test_git_has_the_agent_token_before_the_agent(self):
        # In @claude mode the action fetches the PR branch before setting up its credential:
        # without one, a private repo fails the fetch and the agent never starts.
        text = open(os.path.join(ROOT, ".github", "workflows", "agent.yml")).read()
        step = text[text.index("name: Git credential for the agent"):text.index("id: agent\n")]
        self.assertIn("TOKEN: ${{ steps.agent_token.outputs.token }}", step)
        self.assertIn("git config --local http.https://github.com/.extraheader", step)


if __name__ == "__main__":
    unittest.main()
