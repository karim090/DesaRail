"""Self-hosted runners must never serve a public repo: a stranger's PR would run on them."""
import os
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


if __name__ == "__main__":
    unittest.main()
