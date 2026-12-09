"""Installer and doctor, against a fake `gh` (no network).

Why these matter: the installer runs with an admin's credentials on someone else's repo, so it
must never touch secrets, never overwrite what the owner already set, and change nothing on a
second run. The doctor must call "missing" only what it actually read as missing, and judge
auto-merge safety with the very same function the queue uses."""
import base64
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
import agent_queue  # noqa: E402
import doctor  # noqa: E402
import install  # noqa: E402

REPO = "o/r"
# The repo under test carries the vocabulary of the run (tests/words.py): doctor and install read
# it from the repository variable, like the workflows do.
VOCAB_VAR = {"RAIL_VOCABULARY": os.environ["RAIL_VOCABULARY"]} if os.environ.get("RAIL_VOCABULARY") else {}
GOOD_RULES = [{"type": "required_status_checks", "ruleset_id": 1,
               "parameters": {"required_status_checks": [{"context": "guards / guards"}]}}]


class FakeGh:
    """State of a repo as `gh api` would return it; records every command."""

    def __init__(self, labels=(), variables=None, rulesets=(), workflows_on_main=False,
                 auto_merge=False, ruleset_post_fails=None):
        self.labels, self.variables = list(labels), dict(variables or {})
        self.rulesets, self.workflows_on_main = list(rulesets), workflows_on_main
        self.auto_merge, self.ruleset_post_fails = auto_merge, ruleset_post_fails
        self.calls = []

    def __call__(self, args, capture_output=True, text=True, input=None):
        self.calls.append(args)
        a = args[1:]
        ok = lambda out="": SimpleNamespace(returncode=0, stdout=out, stderr="")  # noqa: E731
        if a[:2] == ["repo", "view"]:
            return ok(json.dumps({"nameWithOwner": REPO}))
        if a == ["api", "user"]:
            return ok(json.dumps({"login": "owner"}))
        if a[:1] == ["api"] and a[1] == f"repos/{REPO}":
            return ok(json.dumps({"default_branch": "main", "allow_auto_merge": self.auto_merge, "private": True}))
        if a[:1] == ["api"] and a[1].startswith(f"repos/{REPO}/labels"):
            return ok(json.dumps([{"name": n} for n in self.labels]))
        if a[:1] == ["api"] and a[1].startswith(f"repos/{REPO}/actions/variables"):
            return ok(json.dumps({"variables": [{"name": k, "value": v} for k, v in self.variables.items()]}))
        if a[:1] == ["api"] and a[1] == f"repos/{REPO}/rulesets":
            return ok(json.dumps(self.rulesets))
        if a[:1] == ["api"] and "/contents/.github/workflows/" in a[1]:
            return ok("{}") if self.workflows_on_main else SimpleNamespace(returncode=1, stdout="", stderr="404")
        if a[:3] == ["api", "-X", "POST"] and self.ruleset_post_fails:
            return SimpleNamespace(returncode=1, stdout="", stderr=self.ruleset_post_fails)
        return ok("{}")

    def mutations(self):
        reads = (["repo", "view"], ["api", "user"])
        return [c[1:] for c in self.calls
                if c[1:3] not in reads and not (c[1] == "api" and c[2] != "-X")]


def run_install(fake, *argv):
    clone = tempfile.mkdtemp()
    cwd = os.getcwd()
    os.chdir(clone)
    try:
        with redirect_stdout(StringIO()) as out:
            install.main(list(argv), run=fake)
    finally:
        os.chdir(cwd)
    return clone, out.getvalue()


class Install(unittest.TestCase):
    def test_never_touches_secrets(self):
        fake = FakeGh()
        run_install(fake, "--ref", "a" * 40, "--bot", "x[bot]")
        # Listing secret NAMES (a plain GET; the API never returns values) is how it tells what is
        # missing. Any write to secrets, or the `gh secret` command, is out.
        touching = [c for c in fake.calls if "secret" in c or ("-X" in c and any("secrets" in x for x in c))]
        self.assertFalse(touching)

    def test_reports_what_it_changed(self):
        # Run for real on someone's repo, the admin must see every change it made, not only plans.
        _, out = run_install(FakeGh(variables=VOCAB_VAR), "--bot", "x[bot]")
        self.assertIn(f"done: gh label create {V.agent}", out)
        self.assertIn("done: gh variable set RAIL_BOT", out)

    def test_manual_steps_skip_what_is_already_done(self):
        # A list that repeats finished steps trains people to skip it, including the steps that matter.
        rows = [(doctor.OK, "agent identity", ""), (doctor.MISSING, "Claude credential", "")]
        text = install.manual(REPO, "doctor.py", rows, on_branch=True)
        self.assertNotIn("GitHub App", text)
        self.assertNotIn("Commit and push", text)
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", text)
        unread = install.manual(REPO, "doctor.py", [(doctor.UNVERIFIED, "agent identity", "")], False)
        self.assertIn("GitHub App", unread)  # could not read it: not the same as done
        self.assertIn("Commit and push", unread)

    def test_second_run_changes_nothing(self):
        fake = FakeGh(labels=install.labels_for(V), variables={"RAIL_ADMINS": "owner", "RAIL_BOT": "x[bot]", **VOCAB_VAR},
                      rulesets=[{"name": install.RULESET}], workflows_on_main=True, auto_merge=True)
        clone, _ = run_install(fake, "--ref", "a" * 40)
        before = {p: open(os.path.join(clone, p)).read() for p in install.FILES.values()}
        fake.calls.clear()
        os.chdir(clone)
        try:
            with redirect_stdout(StringIO()):
                install.main(["--ref", "a" * 40], run=fake)
        finally:
            os.chdir(ROOT)
        self.assertEqual(fake.mutations(), [])
        self.assertEqual(before, {p: open(os.path.join(clone, p)).read() for p in install.FILES.values()})

    def test_existing_variable_is_kept(self):
        fake = FakeGh(variables={"RAIL_ADMINS": "someone-else"})
        run_install(fake, "--admins", "owner")
        self.assertFalse([m for m in fake.mutations() if m[:2] == ["variable", "set"] and m[2] == "RAIL_ADMINS"])

    def test_dry_run_changes_nothing(self):
        fake = FakeGh()
        clone, out = run_install(fake, "--dry-run", "--bot", "x[bot]")
        self.assertEqual(fake.mutations(), [])
        self.assertFalse(os.path.exists(os.path.join(clone, ".github")))
        self.assertIn("would run", out)

    def test_ruleset_waits_until_the_workflows_are_on_main(self):
        # A required check that never reported blocks every PR, including the one adding it.
        fake = FakeGh(workflows_on_main=False)
        _, out = run_install(fake)
        self.assertFalse([m for m in fake.mutations() if "rulesets" in " ".join(m)])
        self.assertIn("ruleset NOT created yet", out)

    def test_ruleset_requires_both_checks_and_a_pr(self):
        body = install.ruleset_body()
        types = {r["type"] for r in body["rules"]}
        self.assertTrue({"pull_request", "required_status_checks", "non_fast_forward", "deletion"} <= types)
        checks = next(r for r in body["rules"] if r["type"] == "required_status_checks")
        self.assertEqual({c["context"] for c in checks["parameters"]["required_status_checks"]},
                         set(install.REQUIRED_CHECKS))
        # And the queue's own preflight accepts what the installer creates.
        rules = [{"type": "required_status_checks", "parameters": checks["parameters"]}]
        self.assertIsNone(agent_queue.preflight(rules, [], None))

    def test_unsupported_plan_is_reported_not_silent(self):
        fake = FakeGh(workflows_on_main=True, ruleset_post_fails="Upgrade to GitHub Pro")
        _, out = run_install(fake)
        self.assertIn("could not create the ruleset", out)

    def test_pin_replaces_only_desarail_refs(self):
        text = "uses: karim090/DesaRail/.github/workflows/agent.yml@v0\nuses: other/x@v0\n"
        pinned = install.pin(text, "b" * 40)
        self.assertIn("agent.yml@" + "b" * 40, pinned)
        self.assertIn("other/x@v0", pinned)


def template(which):
    return open(os.path.join(ROOT, "templates", "workflows", f"{which}.yml")).read()


def reusable(which):
    return open(os.path.join(ROOT, ".github", "workflows", f"{which}.yml")).read()


class Doctor(unittest.TestCase):
    def get_for(self, **state):
        base = {
            f"repos/{REPO}": {"default_branch": "main", "allow_auto_merge": True, "private": True},
            f"repos/{REPO}/labels?per_page=100": [{"name": n} for n in doctor.labels_of(V)],
            f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
                {"name": "RAIL_ADMINS", "value": "owner"}, {"name": "RAIL_BOT", "value": "x[bot]"},
                {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"},
                *({"name": k, "value": x} for k, x in VOCAB_VAR.items())]},
            f"repos/{REPO}/actions/secrets?per_page=100": {"secrets": [
                {"name": "RAIL_APP_PRIVATE_KEY"}, {"name": "ANTHROPIC_API_KEY"}]},
            f"repos/{REPO}/rules/branches/main": GOOD_RULES,
            f"repos/{REPO}/rulesets/1": {"name": "desarail", "bypass_actors": []},
            # .github/ without desarail/: no lock files, the variables decide.
            f"repos/{REPO}/contents/.github?ref=main": [{"name": "workflows", "type": "dir"}],
            "users/x[bot]": {"id": 41},
            "apps/x": {"id": 900},
        }
        base.update(self.workflows({w: template(w) for w in doctor.REUSABLES}))
        base.update(state)
        return lambda path: base.get(path)

    @staticmethod
    def workflows(files):
        """API answers for .github/workflows/ holding `files` ({file name without .yml: text})."""
        out = {f"repos/{REPO}/contents/.github/workflows?ref=main": [{"name": f"{n}.yml"} for n in files]}
        for n, text in files.items():
            out[f"repos/{REPO}/contents/.github/workflows/{n}.yml?ref=main"] = {
                "content": base64.b64encode(text.encode()).decode()}
        return out

    def statuses(self, get):
        return {item: status for status, item, _ in doctor.diagnose(REPO, get)}

    def test_no_automerge_file_is_shown_and_makes_auto_merge_safe(self):
        # A private repo on Free (no rules) with the file and no RAIL_AUTOMERGE: a human merges,
        # so doctor must neither demand rulesets nor "Allow auto-merge".
        get = self.get_for(**{
            f"repos/{REPO}": {"default_branch": "main", "allow_auto_merge": False, "private": True},
            f"repos/{REPO}/rules/branches/main": [],
            f"repos/{REPO}/contents/.github?ref=main": [{"name": "desarail", "type": "dir"}],
            f"repos/{REPO}/contents/.github/desarail?ref=main": [{"name": "no-automerge", "type": "file"}]})
        rows = {item: (status, hint) for status, item, hint in doctor.diagnose(REPO, get)}
        self.assertIn("present", rows["lock .github/desarail/no-automerge"][1])
        self.assertIn("absent", rows["lock .github/desarail/no-rescue"][1])
        self.assertEqual(rows["auto-merge safety"][0], doctor.OK)
        with redirect_stdout(StringIO()):
            self.assertEqual(doctor.main([REPO], get), 0)

    def test_unreadable_lock_is_unverified(self):
        s = self.statuses(self.get_for(**{f"repos/{REPO}/contents/.github?ref=main": None}))
        self.assertEqual(s["lock .github/desarail/no-automerge"], doctor.UNVERIFIED)

    def test_complete_setup_is_all_ok(self):
        self.assertEqual(set(self.statuses(self.get_for()).values()), {doctor.OK})

    def test_unreadable_is_unverified_not_missing(self):
        s = self.statuses(self.get_for(**{f"repos/{REPO}/actions/secrets?per_page=100": None}))
        self.assertEqual(s["agent identity"], doctor.UNVERIFIED)

    def test_app_as_bypass_actor_is_caught_like_the_queue_does(self):
        s = self.statuses(self.get_for(**{f"repos/{REPO}/rulesets/1": {
            "name": "desarail", "bypass_actors": [{"actor_type": "Integration", "actor_id": 900}]}}))
        self.assertEqual(s["auto-merge safety (same check as the queue)"], doctor.MISSING)

    def test_no_rules_is_missing_safety(self):
        s = self.statuses(self.get_for(**{f"repos/{REPO}/rules/branches/main": []}))
        self.assertEqual(s["auto-merge safety (same check as the queue)"], doctor.MISSING)

    def test_self_hosted_on_public_repo_is_missing(self):
        get = self.get_for(**{
            f"repos/{REPO}": {"default_branch": "main", "allow_auto_merge": True, "private": False},
            f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
                {"name": "RAIL_ADMINS", "value": "o"}, {"name": "RAIL_BOT", "value": "x[bot]"},
                {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"}, {"name": "RAIL_RUNS_ON", "value": "arc"}]}})
        self.assertEqual(self.statuses(get)["runner"], doctor.MISSING)

    def test_free_private_repo_with_automerge_off_is_info_not_error(self):
        # GitHub Free has no rulesets on private repos. With RAIL_AUTOMERGE=false that is the
        # documented setup: the doctor must say the guards only warn, and still exit 0.
        get = self.get_for(**{
            f"repos/{REPO}/rules/branches/main": [],
            f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
                {"name": "RAIL_ADMINS", "value": "owner"}, {"name": "RAIL_BOT", "value": "x[bot]"},
                {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"}, {"name": "RAIL_AUTOMERGE", "value": "false"},
                *({"name": k, "value": x} for k, x in VOCAB_VAR.items())]}})
        self.assertEqual(self.statuses(get)["ruleset"], doctor.INFO)
        with redirect_stdout(StringIO()):
            self.assertEqual(doctor.main([REPO], get), 0)

    def test_private_app_unreadable_does_not_claim_the_ruleset_blocks_nothing(self):
        # DesaRail itself: the ruleset exists and requires guards, but a private App is 404 on
        # apps/{slug}. "block nothing" was false there; with no App among the bypass actors
        # there is nothing to tell apart, and with one the text must say what really failed.
        off = {f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
            {"name": "RAIL_ADMINS", "value": "owner"}, {"name": "RAIL_BOT", "value": "x[bot]"},
            {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"}, {"name": "RAIL_AUTOMERGE", "value": "false"}]},
            "apps/x": None}
        self.assertNotIn("ruleset", self.statuses(self.get_for(**off)))
        app_bypass = {f"repos/{REPO}/rulesets/1": {
            "name": "desarail", "bypass_actors": [{"actor_type": "Integration", "actor_id": 900}]}}
        rows = {item: hint for _, item, hint in doctor.diagnose(REPO, self.get_for(**off, **app_bypass))}
        self.assertIn("is required", rows["ruleset"])
        self.assertNotIn("block nothing", rows["ruleset"])

    def test_reusables_are_not_mistaken_for_wrappers(self):
        # DesaRail's own repo: agent/queue/guards.yml are the reusables. A doctor that only looks
        # at file names says "ok" while the rail's real wrappers (rail-*.yml) go unchecked.
        files = {w: reusable(w) for w in doctor.REUSABLES}
        s = self.statuses(self.get_for(**self.workflows(files)))
        self.assertEqual(s[".github/workflows/agent.yml"], doctor.MISSING)
        self.assertEqual(s[".github/workflows/queue.yml"], doctor.MISSING)
        self.assertEqual(s["guards wrapper"], doctor.MISSING)

    def test_renamed_wrappers_are_found_through_the_variables(self):
        files = {**{w: reusable(w) for w in doctor.REUSABLES},
                 **{f"rail-{w}": template(w) for w in doctor.REUSABLES}}
        variables = {f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
            {"name": "RAIL_ADMINS", "value": "owner"}, {"name": "RAIL_BOT", "value": "x[bot]"},
            {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"},
            {"name": "RAIL_AGENT_WORKFLOW", "value": "rail-agent.yml"},
            {"name": "RAIL_QUEUE_WORKFLOW", "value": "rail-queue.yml"}]}}
        s = self.statuses(self.get_for(**self.workflows(files), **variables))
        self.assertEqual(s[".github/workflows/rail-agent.yml"], doctor.OK)
        self.assertEqual(s[".github/workflows/rail-queue.yml"], doctor.OK)
        self.assertEqual(s["guards wrapper"], doctor.OK)

    def test_ruleset_hint_matches_the_repo_visibility(self):
        # "Free has no rulesets on private repos" is wrong advice on a public repo, which can have one.
        def hint(private):
            get = self.get_for(**{
                f"repos/{REPO}": {"default_branch": "main", "allow_auto_merge": True, "private": private},
                f"repos/{REPO}/rules/branches/main": [],
                f"repos/{REPO}/actions/variables?per_page=30": {"variables": [
                    {"name": "RAIL_ADMINS", "value": "owner"}, {"name": "RAIL_BOT", "value": "x[bot]"},
                    {"name": "RAIL_APP_CLIENT_ID", "value": "Iv1"}, {"name": "RAIL_AUTOMERGE", "value": "false"}]}})
            return next(h for st, item, h in doctor.diagnose(REPO, get) if item == "ruleset")
        self.assertNotIn("GitHub Free", hint(False))
        self.assertIn("after `guards` has run once", hint(False))
        self.assertIn("GitHub Free", hint(True))

    def test_exit_code_reflects_missing(self):
        with redirect_stdout(StringIO()):
            self.assertEqual(doctor.main([REPO], self.get_for()), 0)
            self.assertEqual(doctor.main([REPO], self.get_for(**{f"repos/{REPO}/labels?per_page=100": []})), 1)


if __name__ == "__main__":
    unittest.main()
