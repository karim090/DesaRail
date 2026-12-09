"""Self-hosted runners must never serve a public repo: a stranger's PR would run on them."""
import os
import re
import sys
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "actions", "runner"))
import runner  # noqa: E402


def gh_says(stdout, code=0):
    calls = []

    def run(args, **_):
        calls.append(args)
        return SimpleNamespace(returncode=code, stdout=stdout)
    return run, calls


class Choose(unittest.TestCase):
    def test_self_hosted_on_public_repo_is_refused(self):
        self.assertIsNotNone(runner.choose("my-arc-set", private=False)[1])

    def test_unknown_visibility_fails_closed(self):
        self.assertIsNotNone(runner.choose("my-arc-set", private=None)[1])

    def test_self_hosted_on_private_repo_is_allowed(self):
        self.assertEqual(runner.choose("my-arc-set", private=True), ("my-arc-set", None))

    def test_hosted_labels_are_allowed_anywhere(self):
        for label in ("ubuntu-latest", "ubuntu-24.04", "ubuntu-24.04-arm", "windows-2025", "macos-15"):
            self.assertEqual(runner.choose(label, private=False), (label, None), label)

    def test_empty_means_github_hosted(self):
        self.assertEqual(runner.choose("  ", private=False), ("ubuntu-latest", None))

    def test_lookalike_label_is_not_hosted(self):
        # "ubuntu" alone or a prefix match must not pass as GitHub-hosted.
        self.assertIsNotNone(runner.choose("ubuntu", private=False)[1])
        self.assertIsNotNone(runner.choose("self-hosted-ubuntu-latest", private=False)[1])


class Main(unittest.TestCase):
    def test_public_repo_with_self_hosted_label_exits_1(self):
        run, _ = gh_says("false\n")
        self.assertEqual(runner.main(["o/r"], {"RAIL_RUNS_ON": "arc"}, run), 1)

    def test_api_failure_with_self_hosted_label_exits_1(self):
        run, _ = gh_says("", code=1)
        self.assertEqual(runner.main(["o/r"], {"RAIL_RUNS_ON": "arc"}, run), 1)

    def test_private_repo_with_self_hosted_label_passes(self):
        run, _ = gh_says("true\n")
        self.assertEqual(runner.main(["o/r"], {"RAIL_RUNS_ON": "arc"}, run), 0)

    def test_hosted_label_makes_no_api_call(self):
        run, calls = gh_says("false\n")
        self.assertEqual(runner.main(["o/r"], {}, run), 0)
        self.assertEqual(calls, [])


WORKFLOWS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".github", "workflows")


def runs_on_exprs(name):
    """{job: python expression} for every job of a reusable whose runs-on is an expression."""
    text = open(os.path.join(WORKFLOWS, name)).read()
    out, job = {}, None
    for line in text.splitlines():
        m = re.match(r"^  ([a-z][a-z-]*):\s*$", line)
        if m:
            job = m.group(1)
        m = re.match(r"^    runs-on: (.*)$", line)
        if m:
            value = m.group(1)
            e = re.fullmatch(r"\$\{\{(.*)\}\}", value)
            if not e:
                out[job] = repr(value)  # a literal label
                continue
            expr = e.group(1)
            for gh_expr, py in (("&&", " and "), ("||", " or "),
                                ("github.event.repository.visibility", "visibility"),
                                ("vars.RAIL_RUNS_ON", "runs_on"),
                                ("needs.runner.outputs.label", "label")):
                expr = expr.replace(gh_expr, py)
            out[job] = expr
    return out


def label_for(expr, visibility, runs_on, label=""):
    return eval(expr, {"__builtins__": {}},
                {"visibility": visibility, "runs_on": runs_on, "label": label})


class NoHostedJobInAPrivateRepo(unittest.TestCase):
    """A private repo with its own runners must not pay for GitHub-hosted minutes: the queue's
    cron alone was ~2,900 min/month per repo. A public one must still never put a job on them."""

    def test_every_job_follows_rail_runs_on_in_a_private_repo(self):
        for name in ("queue.yml", "agent.yml", "guards.yml"):
            for job, expr in runs_on_exprs(name).items():
                for visibility in ("private", None):  # None: schedule carries no repository
                    self.assertEqual(label_for(expr, visibility, "arc", "arc"), "arc",
                                     f"{name} job {job} ({visibility})")
        # guards and red-green also run when `runner` failed (no label): still not hosted.
        exprs = runs_on_exprs("guards.yml")
        for job in ("guards", "red-green"):
            self.assertEqual(label_for(exprs[job], "private", "arc", ""), "arc", job)

    def test_runner_check_goes_hosted_when_the_event_says_public(self):
        for name in ("queue.yml", "agent.yml", "guards.yml"):
            expr = runs_on_exprs(name)["runner"]
            self.assertEqual(label_for(expr, "public", "arc"), "ubuntu-latest", name)
            self.assertEqual(label_for(expr, "private", ""), "ubuntu-latest", name)
            self.assertEqual(label_for(expr, None, ""), "ubuntu-latest", name)

    def test_fallbacks_never_use_a_self_hosted_label_on_a_public_repo(self):
        # guards and red-green run even when `runner` refused (no label): on a public repo that
        # refusal must not land them on the self-hosted label anyway.
        exprs = runs_on_exprs("guards.yml")
        for job in ("guards", "red-green"):
            self.assertEqual(label_for(exprs[job], "public", "arc", ""), "ubuntu-latest", job)


if __name__ == "__main__":
    unittest.main()
