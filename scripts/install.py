#!/usr/bin/env python3
"""Set up DesaRail in a repository: everything that can be automated, nothing that is a secret.

Usage (from a local clone of the TARGET repository, with `gh` logged in as one of its admins):
    python3 <path-to-DesaRail>/scripts/install.py [--dry-run] [--ref <DesaRail commit sha>]
                                                  [--admins a,b] [--bot <slug>[bot]] [--no-automerge]

What it does, each step only if not done yet (running it twice changes nothing):
1. Copies templates/workflows/{agent,queue,guards}.yml to .github/workflows/ and the issue template
   to .github/ISSUE_TEMPLATE/agent.yml in your clone, pinning DesaRail to --ref. A file that
   exists with different content is left alone and reported. You commit and push them.
2. Creates the labels the queue uses, named as RAIL_VOCABULARY says (set it BEFORE running this;
   the issue template's "Scenarios" and "Depends on" titles follow it too).
3. Sets the variables RAIL_ADMINS (default: you) and RAIL_BOT if given. Existing values are kept.
4. Turns on "Allow auto-merge" (unless --no-automerge, which sets RAIL_AUTOMERGE=false).
5. Once the workflows are on the default branch, creates the ruleset `desarail`: PRs required,
   `guards / guards` and `guards / red-green` required, no force-push or deletion; repo admins
   may bypass through a PR (to merge what the guards sent to a human). Before that it waits:
   a required check that never ran blocks every PR, including the one adding the workflows.
It never reads, creates or overwrites a secret (it lists secret NAMES, which is all the API returns,
to tell you which are missing). At the end it lists what is left to do by hand.
"""
import argparse
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "..")
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
sys.path.insert(0, HERE)
import doctor  # noqa: E402
import vocabulary  # noqa: E402  (path set by doctor)

FILES = {
    "templates/workflows/agent.yml": ".github/workflows/agent.yml",
    "templates/workflows/queue.yml": ".github/workflows/queue.yml",
    "templates/workflows/guards.yml": ".github/workflows/guards.yml",
    "templates/ISSUE_TEMPLATE/agent.yml": ".github/ISSUE_TEMPLATE/agent.yml",
}
def labels_for(v):
    """{name: (color, description)} of the labels to create, in the repo's vocabulary. Pure."""
    return {
        v.agent: ("0e8a16", "Queue this issue for the agent (only RAIL_ADMINS count)"),
        v.in_progress: ("fbca04", "The agent is working on it (set by the queue)"),
        v.blocked: ("d93f0b", "Needs a human; remove the label to retry"),
        v.paused: ("c5def5", "Skipped by the queue until removed"),
        v.bug: ("d73a4a", "Bug: the agent's PR must show its test failing first"),
    }


def render(src, text, v):
    """The issue template in the repo's vocabulary: its section titles are what the queue looks
    for ("Scenarios", "Depends on") and its description names the queue label. Pure."""
    if not src.endswith("ISSUE_TEMPLATE/agent.yml"):
        return text
    d = vocabulary.DEFAULT  # the template is written in the default words
    for old, new in ((f"      label: {d.scenarios}\n", f"      label: {v.scenarios}\n"),
                     (f"      label: {d.depends_on}\n", f"      label: {v.depends_on}\n"),
                     (f"(label `{d.agent}`,", f"(label `{v.agent}`,")):
        if text.count(old) != 1:
            raise ValueError(f"{src}: expected exactly one {old.strip()!r} to translate")
        text = text.replace(old, new)
    return text
REQUIRED_CHECKS = ("guards / guards", "guards / red-green")
RULESET = "desarail"
ADMIN_ROLE = 5  # repository role id of "admin" in the rulesets API

STEP_IDENTITY = """Agent identity, default = your own GitHub App: create it with the link in docs/setup.md
     (Workflows: No access), install it only on {repo}, then set variable RAIL_APP_CLIENT_ID and
     secret RAIL_APP_PRIVATE_KEY, and RAIL_BOT=<app-slug>[bot].
     Alternative: a bot machine user + PAT as secret AGENT_GH_TOKEN (docs/setup.md)."""
STEP_CLAUDE = """Claude credential, one of: secret ANTHROPIC_API_KEY, or secret CLAUDE_CODE_OAUTH_TOKEN
     (from `claude setup-token`). Check your plan's terms for automated use."""
STEP_PUSH = """Commit and push .github/ (step 1 above), let `guards` run once on a PR, then run this script
     again to create the ruleset."""
STEP_DOCTOR = "Check everything: python3 {doctor} {repo}"


def manual(repo, doctor_path, rows, on_branch):
    """What is left to do by hand, given doctor rows: a step is dropped only if the doctor READ it
    as ok (unverified still lists it). Pure."""
    done = {item for status, item, _ in rows if status == doctor.OK}
    steps = []
    if "agent identity" not in done:
        steps.append(STEP_IDENTITY)
    if "Claude credential" not in done:
        steps.append(STEP_CLAUDE)
    if not on_branch:
        steps.append(STEP_PUSH)
    steps.append(STEP_DOCTOR)
    lines = ["", "Left to do by hand (DesaRail never handles secrets):"]
    lines += [f"  {i}. " + st.format(repo=repo, doctor=doctor_path) for i, st in enumerate(steps, 1)]
    return "\n".join(lines)


def pin(text, ref):
    """Template text with DesaRail pinned to `ref` (full sha). Pure."""
    if not ref:
        return text
    return re.sub(r"(karim090/DesaRail/[^@\s]+)@v0\b", rf"\g<1>@{ref}", text)


def ruleset_body():
    return {
        "name": RULESET, "target": "branch", "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "rules": [
            {"type": "pull_request", "parameters": {
                "required_approving_review_count": 0, "dismiss_stale_reviews_on_push": False,
                "require_code_owner_review": False, "require_last_push_approval": False,
                "required_review_thread_resolution": False}},
            {"type": "required_status_checks", "parameters": {
                "strict_required_status_checks_policy": False,
                "required_status_checks": [{"context": c} for c in REQUIRED_CHECKS]}},
            {"type": "non_fast_forward"},
            {"type": "deletion"},
        ],
        "bypass_actors": [{"actor_id": ADMIN_ROLE, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}],
    }


class Gh:
    """`gh` wrapper; `dry` prints mutations instead of running them. Reads always run."""

    def __init__(self, dry, run=subprocess.run):
        self.dry, self.run, self.mutations = dry, run, []

    def read(self, *args):
        r = self.run(["gh", *args], capture_output=True, text=True)
        if r.returncode != 0:
            return None
        try:
            return json.loads(r.stdout or "null")
        except ValueError:
            return (r.stdout or "").strip()

    def write(self, *args, stdin=None):
        self.mutations.append(list(args))
        if self.dry:
            print("  would run: gh " + " ".join(args))
            return True, ""
        r = self.run(["gh", *args], capture_output=True, text=True, input=stdin)
        ok = r.returncode == 0
        print(f"  {'done' if ok else 'FAILED'}: gh " + " ".join(args))
        return ok, (r.stderr or r.stdout or "").strip()


def install(repo, gh, clone, ref, admins, bot, automerge, v):
    """Returns (warnings, guards.yml is on the default branch). Idempotent. `v`: the vocabulary."""
    warnings = []
    print("1. workflow files")
    for src, dst in FILES.items():
        want = render(src, pin(open(os.path.join(ROOT, src)).read(), ref), v)
        path = os.path.join(clone, dst)
        if os.path.exists(path):
            if open(path).read() == want:
                print(f"  ok      {dst}")
            else:
                warnings.append(f"{dst} exists with different content: left alone (compare with {src})")
                print(f"  kept    {dst} (differs from the template)")
            continue
        print(f"  {'would write' if gh.dry else 'write'}  {dst}")
        if not gh.dry:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(want)
    if not ref:
        warnings.append("templates still say @v0: pass --ref <full DesaRail commit sha> to pin it")

    print("2. labels")
    existing = {l.get("name") for l in (gh.read("api", f"repos/{repo}/labels?per_page=100") or [])}
    for name, (color, desc) in labels_for(v).items():
        if name in existing:
            print(f"  ok      {name}")
        else:
            gh.write("label", "create", name, "-R", repo, "--color", color, "--description", desc)

    print("3. variables")
    listing = gh.read("api", f"repos/{repo}/actions/variables?per_page=30")
    if not isinstance(listing, dict):
        warnings.append("could not list variables (are you a repo admin?): none were set")
    else:
        current = {v.get("name"): v.get("value") for v in listing.get("variables", [])}
        wanted = {"RAIL_ADMINS": admins, "RAIL_BOT": bot}
        if not automerge:
            wanted["RAIL_AUTOMERGE"] = "false"
        for name, value in wanted.items():
            if (current.get(name) or "").strip():
                print(f"  ok      {name} (kept: {current[name]})")
            elif value:
                gh.write("variable", "set", name, "-R", repo, "--body", value)
            else:
                warnings.append(f"variable {name} not set (pass it, or set it later)")

    info = gh.read("api", f"repos/{repo}") or {}
    print("4. auto-merge")
    if not automerge:
        print("  skipped (--no-automerge: a human merges every PR)")
    elif info.get("allow_auto_merge"):
        print("  ok      Allow auto-merge is on")
    else:
        ok, err = gh.write("api", "-X", "PATCH", f"repos/{repo}", "-F", "allow_auto_merge=true")
        if not ok:
            warnings.append(f"could not turn on Allow auto-merge: {err}")

    print("5. ruleset")
    branch = info.get("default_branch") or "main"
    rulesets = gh.read("api", f"repos/{repo}/rulesets") or []
    on_branch = isinstance(gh.read("api", f"repos/{repo}/contents/.github/workflows/guards.yml?ref={branch}"), dict)
    if any(isinstance(r, dict) and r.get("name") == RULESET for r in rulesets):
        print(f"  ok      ruleset {RULESET} exists")
    elif not on_branch:
        warnings.append("ruleset NOT created yet: push the workflows to the default branch, let `guards` "
                        "run once, then run this again (a required check that never ran blocks every PR)")
    else:
        ok, err = gh.write("api", "-X", "POST", f"repos/{repo}/rulesets", "--input", "-",
                           stdin=json.dumps(ruleset_body()))
        if not ok:
            warnings.append(f"could not create the ruleset ({err}). Some plans have no rulesets on private "
                            "repos: without them the guards warn but stop nothing, and the queue refuses to "
                            "dispatch with auto-merge on (use --no-automerge or a plan/repo that has them)")
    return warnings, on_branch


def main(argv=None, run=subprocess.run):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--dry-run", action="store_true", help="show what would change, change nothing")
    ap.add_argument("--ref", default="", help="full commit sha of the DesaRail release you reviewed")
    ap.add_argument("--admins", default="", help="RAIL_ADMINS (default: your gh login)")
    ap.add_argument("--bot", default="", help="RAIL_BOT, e.g. my-app[bot]")
    ap.add_argument("--no-automerge", action="store_true", help="every PR waits for a human")
    a = ap.parse_args(argv)
    gh = Gh(a.dry_run, run)
    repo = gh.read("repo", "view", "--json", "nameWithOwner")
    if not isinstance(repo, dict):
        sys.exit("run it from a clone of the target repository, with gh logged in")
    repo = repo["nameWithOwner"]
    admins = a.admins or ((gh.read("api", "user") or {}).get("login") or "")
    clone = os.getcwd()
    print(f"DesaRail install into {repo}{' (dry run)' if a.dry_run else ''}")
    listing = gh.read("api", f"repos/{repo}/actions/variables?per_page=30")
    values = ({x.get("name"): x.get("value") for x in listing.get("variables", [])}
              if isinstance(listing, dict) else {})
    v, source, error = doctor.effective_vocabulary(repo, lambda path: gh.read("api", path), values)
    if error:
        sys.exit(f"{source}: {error}")
    print(f"vocabulary: {source}")
    warnings, on_branch = install(repo, gh, clone, a.ref, admins, a.bot, not a.no_automerge, v)
    for w in warnings:
        print(f"::warning:: {w}")
    rows = doctor.diagnose(repo, lambda path: gh.read("api", path))
    print(manual(repo, os.path.join(HERE, "doctor.py"), rows, on_branch))
    return 0


if __name__ == "__main__":
    sys.exit(main())
