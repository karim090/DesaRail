"""check_clean.sh, private layer: which files may contain a private pattern.

Why this matters: a maintainer's name can be legitimate in more than one file (LICENSE and the
README's author line) while still being a leak anywhere else. If the allow column took only one
glob, the list would have to choose between a false alarm that blocks every release and a pattern
loose enough to let the name through everywhere. The script runs on a throwaway git repo here, so
the real private list is never needed."""
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
SCRIPT = os.path.join(ROOT, "scripts", "check_clean.sh")
NAME = "jane-q-maintainer"


class PrivateAllowList(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(self.repo, "scripts"))
        shutil.copy(SCRIPT, os.path.join(self.repo, "scripts", "check_clean.sh"))
        self.patterns = os.path.join(self.tmp, "patterns.txt")
        with open(self.patterns, "w") as f:
            f.write(f"# private list\n{NAME}\tLICENSE,README.md\n")

    def run_check(self, files):
        for path, text in files.items():
            with open(os.path.join(self.repo, path), "w") as f:
                f.write(text)
        git = ["git", "-C", self.repo, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run(git[:3] + ["init", "-q"], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-qm", "init"], check=True)
        env = dict(os.environ, CHECK_CLEAN_PRIVATE=self.patterns, ALLOW_NO_GITLEAKS="1")
        return subprocess.run(["bash", "scripts/check_clean.sh", "--require-private"],
                              cwd=self.repo, env=env, capture_output=True, text=True)

    def test_name_allowed_in_every_listed_file(self):
        r = self.run_check({"LICENSE": f"Copyright {NAME}\n", "README.md": f"Author: {NAME}\n"})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

    def test_name_still_caught_in_a_file_not_listed(self):
        r = self.run_check({"LICENSE": f"Copyright {NAME}\n", "README.md": f"Author: {NAME}\n",
                            "notes.md": f"ask {NAME}\n"})
        self.assertNotEqual(r.returncode, 0)
        flagged = r.stdout.split("private pattern #1 matched:", 1)[1].split("::", 1)[0]
        self.assertIn("notes.md", flagged)
        self.assertNotIn("README.md", flagged)
        self.assertNotIn("LICENSE", flagged)


if __name__ == "__main__":
    unittest.main()
