"""Tests of the vocabulary (actions/vocabulary): one loader for every word DesaRail reads or
writes. Run: python3 tests/test_vocabulary.py

CI runs this file, like the rest of the suite, under three vocabularies (tests/words.py).
"""
import ast
import glob
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "actions", "publish"))
sys.path.insert(0, os.path.join(ROOT, "actions", "guards"))
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
import agent_queue as q  # noqa: E402
import doctor  # noqa: E402
import guards  # noqa: E402
import install  # noqa: E402
import publish  # noqa: E402
import vocabulary  # noqa: E402

LOADER = os.path.join(ROOT, "actions", "vocabulary", "vocabulary.py")


def read(*path):
    with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
        return f.read()


class Loader(unittest.TestCase):
    def test_unset_is_the_defaults_so_current_adopters_change_nothing(self):
        self.assertIs(vocabulary.load(None), vocabulary.DEFAULT)
        self.assertIs(vocabulary.load("  "), vocabulary.DEFAULT)
        self.assertEqual(vocabulary.DEFAULT.branch(7), "agent/issue-7")
        self.assertEqual(vocabulary.DEFAULT.type_label("rescue"), "type:rescue")

    def test_types_are_merged_with_the_defaults(self):
        v = vocabulary.load('{"types": {"rescue": "rescate"}}')
        self.assertEqual(v.types["fix"], "fix")
        self.assertEqual(v.type_of_label("type:rescate"), "rescue")
        self.assertIsNone(v.type_of_label("type:rescue"))  # the old name no longer means it

    def test_an_invalid_value_is_an_error_never_the_defaults(self):
        # Falling back to the defaults would make the queue look for `agent` on a repo whose
        # issues say `queued`: nothing runs and nothing says why. Every case here is a typo or
        # a collision that would misread labels or branches.
        bad = {
            "not JSON": "{agent: queued}",
            "not an object": '["queued"]',
            "misspelled key": '{"agnet": "queued"}',
            "label with a comma": '{"agent": "a,b"}',
            "two labels equal": '{"paused": "blocked"}',
            "label starting with a prefix": '{"agent": "type:agent"}',
            "prefix starting another": '{"area_prefix": "type:x"}',
            "two type names equal": '{"types": {"fix": "doc"}}',
            "unknown task type": '{"types": {"hotfix": "hf"}}',
            "partial starts with the branch prefix": '{"partial_prefix": "agent/issue-partial-"}',
            "branch starts with the partial prefix": '{"branch_prefix": "agent-partial/issue-x"}',
            "run title with a digit": '{"run_title": "Run 2 #"}',
            "oauth named like the API provider": '{"oauth_provider": "anthropic"}',
            "depends_on with symbols": '{"depends_on": "Depends on:"}',
            "not a string": '{"agent": 1}',
        }
        for why, raw in bad.items():
            with self.subTest(why), self.assertRaises(vocabulary.VocabularyError):
                vocabulary.load(raw)

    def test_the_loader_refuses_to_run_with_an_invalid_value(self):
        # The agent workflow's first DesaRail step: an invalid RAIL_VOCABULARY stops the run
        # before the agent spends anything.
        with tempfile.NamedTemporaryFile() as out:
            env = {**os.environ, "RAIL_VOCABULARY": '{"agnet": "x"}', "GITHUB_OUTPUT": out.name}
            r = subprocess.run([sys.executable, "-I", LOADER, "--github-output", "3"],
                               env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(open(out.name).read(), "")


class OneBranchName(unittest.TestCase):
    """The queue dispatches an issue again when it does not see the agent's PR for it. If the
    branch the agent pushes (prompt + publish) and the branch the queue and the guards look for
    ever differ, every issue runs twice and the guards reject the PR."""

    def outputs(self, issue):
        with tempfile.NamedTemporaryFile(mode="r") as out:
            env = {**os.environ, "GITHUB_OUTPUT": out.name}
            subprocess.run([sys.executable, "-I", LOADER, "--github-output", str(issue)], env=env, check=True)
            return dict(line.split("=", 1) for line in out.read().splitlines())

    def test_every_place_agrees_on_the_branch_of_an_issue(self):
        for n in (1, 42):
            pushed = publish.branch_of(n)  # what the agent's work is pushed to
            self.assertEqual(self.outputs(n)["branch"], pushed)  # what the prompt names
            self.assertEqual(q.issue_of_pr({"head": {"ref": pushed}}), n)  # the queue sees it
            self.assertTrue(pushed.startswith(q.BRANCH_PREFIX))  # it occupies the repo
            self.assertEqual(guards.issue_of(pushed), n)  # the guards accept it
            self.assertEqual(tr(f"agent/issue-{n}"), pushed)

    def test_the_partial_branch_is_never_taken_for_the_agents_pr(self):
        partial = publish.partial_of(9)
        self.assertEqual(partial, q.partial_branch(9))
        self.assertEqual(self.outputs(9)["partial"], partial)
        self.assertIsNone(q.issue_of_pr({"head": {"ref": partial}}))
        self.assertIsNone(guards.issue_of(partial))

    def test_the_agent_workflow_takes_its_branches_from_the_loader(self):
        yml = read(".github", "workflows", "agent.yml")
        self.assertIn("vocabulary.py --github-output", yml)
        self.assertIn("steps.vocab.outputs.branch, steps.vocab.outputs.partial", yml)
        self.assertIn("BRANCH: ${{ steps.vocab.outputs.partial }}", yml)


def code_strings(path):
    """(line, text) of every string in the code of a Python file, docstrings excluded."""
    tree = ast.parse(read(path))
    docs = {id(n.body[0].value) for n in ast.walk(tree)
            if isinstance(n, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            and n.body and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    return [(n.lineno, n.value) for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docs]


class NoWordOutsideTheLoader(unittest.TestCase):
    """A default word written directly in the code works with the defaults and silently breaks
    every repo with its own vocabulary. Only the loader holds them."""

    D = vocabulary.DEFAULT
    EXACT = {D.agent, D.in_progress, D.blocked, D.paused, D.bug, D.oauth_provider}
    INSIDE = re.compile("|".join(map(re.escape, (
        D.type_prefix, D.area_prefix, D.provider_prefix, D.depends_on, D.depends_on.lower(), D.scenarios,
        D.branch_prefix, D.partial_prefix, D.cost_artifact_prefix, D.run_title)))
        + r"|`(" + "|".join(map(re.escape, (D.agent, D.in_progress, D.blocked, D.paused, D.bug))) + ")`")
    # In YAML `type:` is also a key: there, the words that only the rail uses, and labels quoted.
    IN_YAML = re.compile("|".join(map(re.escape, (
        D.depends_on, D.scenarios, D.branch_prefix, D.partial_prefix, D.cost_artifact_prefix, D.run_title)))
        + r"""|[`'"](""" + "|".join(map(re.escape, (D.agent, D.in_progress, D.blocked, D.paused, D.bug,
                                                     D.oauth_provider))) + r""")[`'"]""")
    # Same text, other meaning: the reusable workflows' file names.
    ALLOWED = {("scripts/doctor.py", "agent")}

    def test_python_code(self):
        found = []
        for path in sorted(glob.glob(os.path.join(ROOT, "actions", "*", "*.py"))
                           + glob.glob(os.path.join(ROOT, "scripts", "*.py"))):
            rel = os.path.relpath(path, ROOT)
            if rel == os.path.join("actions", "vocabulary", "vocabulary.py"):
                continue
            found += [f"{rel}:{line}: {s[:80]!r}" for line, s in code_strings(path)
                      if (s in self.EXACT or self.INSIDE.search(s)) and (rel, s) not in self.ALLOWED]
        self.assertEqual(found, [])

    def test_reusable_workflows(self):
        found = []
        for name in ("agent", "queue", "guards"):
            for i, line in enumerate(read(".github", "workflows", f"{name}.yml").splitlines(), 1):
                code = line if line.lstrip().startswith("run:") else line.split(" #", 1)[0]
                if not line.lstrip().startswith("#") and self.IN_YAML.search(code):
                    found.append(f"{name}.yml:{i}: {line.strip()[:80]}")
        self.assertEqual(found, [])


class Doctor(unittest.TestCase):
    REPO = "o/r"

    def get(self, repo_vars, org_vars):
        answers = {f"repos/{self.REPO}/actions/organization-variables?per_page=30":
                   None if org_vars is None else {"variables": [{"name": k, "value": x} for k, x in org_vars.items()]}}
        return lambda path: answers.get(path), repo_vars

    def test_the_repository_variable_wins_over_the_organizations(self):
        # Like `vars` in a workflow: doctor has to show the vocabulary the workflows will use.
        get, values = self.get({"RAIL_VOCABULARY": '{"agent": "repo"}'}, {"RAIL_VOCABULARY": '{"agent": "org"}'})
        v, source, error = doctor.effective_vocabulary(self.REPO, get, values)
        self.assertEqual((v.agent, source, error), ("repo", "repository variable", None))
        get, values = self.get({}, {"RAIL_VOCABULARY": '{"agent": "org"}'})
        self.assertEqual(doctor.effective_vocabulary(self.REPO, get, values)[0].agent, "org")

    def test_prints_the_effective_vocabulary_whole(self):
        rows = doctor.vocabulary_rows(V, "repository variable", None, None)
        self.assertEqual(rows[0][0], doctor.OK)
        self.assertIn(json.dumps(V.as_dict(), ensure_ascii=False), rows[0][2])

    def test_invalid_vocabulary_is_missing(self):
        get, values = self.get({"RAIL_VOCABULARY": '{"agnet": "x"}'}, {})
        rows = doctor.vocabulary_rows(*doctor.effective_vocabulary(self.REPO, get, values), None)
        self.assertEqual(rows[0][0], doctor.MISSING)

    def test_a_wrapper_that_does_not_read_run_title_is_missing(self):
        # A changed run_title with an old wrapper titles runs "Agent #N": the queue does not
        # recognise them as the issue's run and dispatches the issue again.
        v = vocabulary.load('{"run_title": "Claude #"}')
        old = "run-name: \"${{ inputs.issue && format('Agent #{0}', inputs.issue) || '' }}\""
        rows = doctor.vocabulary_rows(v, "repository variable", None, old)
        self.assertIn((doctor.MISSING, "agent wrapper run-name"), [(s, item) for s, item, _ in rows])
        template = read("templates", "workflows", "agent.yml")
        self.assertEqual(len(doctor.vocabulary_rows(v, "repository variable", None, template)), 1)


class IssueTemplate(unittest.TestCase):
    def test_an_issue_written_with_the_installed_template_is_read_by_the_queue(self):
        # The template's section titles are what the queue looks for: installed in a repo with
        # its own words, an issue filled in with it has to pass the shape check and its
        # dependencies have to count.
        text = install.render("templates/ISSUE_TEMPLATE/agent.yml", read("templates", "ISSUE_TEMPLATE", "agent.yml"), V)
        self.assertIn(f"(label `{V.agent}`,", text)
        headings = re.findall(r"(?m)^\s+label: (.+)$", text)
        # What GitHub writes in the issue body for a filled-in form.
        fill = {V.scenarios: "Something happens.", V.depends_on: "#3"}
        body = "\n\n".join(f"### {h}\n\n{fill.get(h, 'x')}" for h in headings)
        self.assertIsNone(q.shape({"number": 9, "title": "t", "body": body}, {3: ("open", None)}))
        self.assertEqual(q.dependencies(body), {3})


if __name__ == "__main__":
    unittest.main()
