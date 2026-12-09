#!/usr/bin/env python3
"""DesaRail guards: the required check on the agent's pull requests.

Usage: guards.py <owner/repo> <pr-number>
Env:   GH_TOKEN, RAIL_BOT (the agent's machine user), RAIL_PROTECTED_PATHS (optional),
       GITHUB_STEP_SUMMARY (optional).

Why a required check and not the queue: the agent enables auto-merge when it opens the PR,
and if CI goes green before anything reads the PR, it merges unjudged. A check that the
branch ruleset requires closes that race: GitHub does not merge without the verdict.

It runs on `pull_request_target`, so GitHub takes the workflow from the base branch and a PR
cannot edit its own guard. It reads the PR through the API and never runs the PR's code.

A PR is judged when its author is RAIL_BOT, when RAIL_BOT pushed to its head branch (the
bot can push commits onto a human's PR), or when its branch is `agent/issue-N`. If the push
history cannot be read, the PR is judged: the guard fails closed. Reasons to fail (each one alone turns the check red):

- body: the PR body lacks the required headings (`agent_queue.BODY_HEADINGS`) with content
  under them, or, on a `bug` issue, the red output with the base sha and the green output.
- branch: the bot authored or pushed to a PR whose branch is not `agent/issue-N` (the queue
  only knows that shape; anything else is the agent acting outside its run contract).
- tests: the PR deletes, renames, or removes lines from a test file that already existed.
  Adding tests is expected; weakening the ones that exist is not.
- skips: an added line skips, disables or focuses tests (`skip_patterns.txt`).
- protected: the PR touches `.github/`, `CLAUDE.md`, `AGENTS.md`, `.claude/`, `CODEOWNERS`
  or a path in RAIL_PROTECTED_PATHS. The agent must not edit its own rules or CI.
- size: more than 1,200 lines or 15 files (`agent_queue.too_big`), certificates excluded.
  A big PR is not merged unattended: a human reviews it, or the issue gets split.

Exit 0 if it passes (or the PR is not the agent's), 1 with the reasons in the log, in the
step summary and in one PR comment (not repeated while the reasons stay the same).
"""
import fnmatch
import hashlib
import json
import os
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "queue"))
import agent_queue  # noqa: E402

BRANCH = re.compile(r"agent/issue-(\d+)")
TEST_FILE = re.compile(r"(^|/)(tests?|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go)$"
                       r"|\.(test|spec)\.[jt]sx?$|_spec\.rb$")
CERTIFICATE = re.compile(r"\.(pem|crt)$")
# Paths the agent never edits: its own instructions, CI and ownership rules. `.github/` only
# counts at the root (GitHub ignores nested ones); the rest count in any directory.
PROTECTED = re.compile(r"^\.github/|(^|/)\.claude/|(^|/)CLAUDE(\.local)?\.md$|(^|/)AGENTS\.md$"
                       r"|(^|/)CODEOWNERS$")
SKIP_PATTERNS_FILE = os.path.join(HERE, "skip_patterns.txt")

PREFIX_BRANCH = "bot PR from an unexpected branch: "
PREFIX_TESTS = "existing tests touched: "
PREFIX_SKIPS = "tests skipped or focused: "
PREFIX_PROTECTED = "protected paths touched: "
PREFIX_BIG = "PR too big: "
PREFIXES = (PREFIX_BRANCH, PREFIX_TESTS, PREFIX_SKIPS, PREFIX_PROTECTED, PREFIX_BIG)
MARKER = "<!-- desarail:guards:{} -->"


def issue_of(branch):
    """Issue number from the branch, or None. Never from the body: the agent writes the body."""
    m = BRANCH.fullmatch(branch or "")
    return int(m.group(1)) if m else None


def bot_pushed(activities, bot):
    """Did `bot` push to the branch? `activities` is the `repos/{repo}/activity` list for the
    head ref, or None when it could not be read (then the answer is yes: fail closed). Pure."""
    if activities is None:
        return True
    return bool(bot) and any((a.get("actor") or {}).get("login") == bot for a in activities)


def bot_involved(author, bot, pushed):
    """The bot authored the PR or pushed to its branch. Pure."""
    return bool(bot) and (author == bot or pushed)


def judged(author, branch, bot, pushed=False):
    """Is this PR the agent's? By author or pusher (the bot, from any branch) or by branch. Pure."""
    return bot_involved(author, bot, pushed) or issue_of(branch) is not None


def wrong_branch(author, branch, bot, pushed=False):
    """Reason if the bot authored or pushed to a PR not on `agent/issue-N`, else None. Pure."""
    if bot_involved(author, bot, pushed) and issue_of(branch) is None:
        who = "authored" if author == bot else "pushed to"
        return f"{PREFIX_BRANCH}the bot {who} {branch or '(none)'} (expected agent/issue-N)"
    return None


def size(pr, files):
    """(lines, files) of the PR for `too_big`, certificates excluded: they are base64 nobody
    reads by eye, and a fingerprint test is what pins them, not the review. Pure."""
    certs = [f for f in files if CERTIFICATE.search(f["filename"])]
    lines = pr.get("additions", 0) + pr.get("deletions", 0)
    lines -= sum(f.get("additions", 0) + f.get("deletions", 0) for f in certs)
    return lines, pr.get("changed_files", 0) - len(certs)


IMPORT_LINE = re.compile(r"^\s*(import\s+\S.*|from\s+\S+\s+import\s+[^(\s].*)$")


def only_imports_removed(patch):
    """True when the patch removes lines and every removed line is a one-line Python import. Pure.

    GitHub's `patch` has no file headers, so every line starting with `-` is a removed line.
    """
    removed = [line[1:] for line in (patch or "").splitlines() if line.startswith("-")]
    return bool(removed) and all(";" not in line and IMPORT_LINE.match(line) for line in removed)


def tests_touched(files):
    """Paths of existing test files the PR deletes, renames or modifies removing lines. Pure.

    `files` is the `pulls/{n}/files` list. Adding files, or only adding lines, does not count.
    """
    out = []
    for f in files:
        name, previous = f.get("filename", ""), f.get("previous_filename") or ""
        status = f.get("status")
        if not (TEST_FILE.search(name) or (status == "renamed" and TEST_FILE.search(previous))):
            continue
        if status in ("removed", "renamed") or (status != "added" and f.get("deletions", 0) > 0
                                                and not only_imports_removed(f.get("patch"))):
            out.append(previous if status == "renamed" and previous else name)
    return out


def load_skip_patterns(path=SKIP_PATTERNS_FILE):
    with open(path, encoding="utf-8") as fh:
        return [re.compile(line.rstrip("\n")) for line in fh
                if line.strip() and not line.lstrip().startswith("#")]


def added_lines(patch):
    """The `+` lines of a unified diff, without the `+`. Pure."""
    return [line[1:] for line in (patch or "").splitlines()
            if line.startswith("+") and not line.startswith("+++")]


def skips_added(files, patterns):
    """`path: line` for each added line that matches a skip pattern. Pure.

    A test file without a patch (GitHub omits it on large diffs) cannot be checked, so it
    counts as a hit: the guard fails closed instead of guessing.
    """
    out = []
    for f in files:
        name = f.get("filename", "")
        if f.get("status") == "removed":
            continue
        if not f.get("patch"):
            if TEST_FILE.search(name) and f.get("additions", 0) > 0:
                out.append(f"{name}: (diff not available, cannot check)")
            continue
        for line in added_lines(f["patch"]):
            if any(p.search(line) for p in patterns):
                out.append(f"{name}: {line.strip()[:120]}")
    return out


def extra_protected(env):
    """RAIL_PROTECTED_PATHS: comma-separated fnmatch globs; one ending in `/` is a prefix."""
    return [p.strip() for p in (env.get("RAIL_PROTECTED_PATHS") or "").split(",") if p.strip()]


def is_protected(path, extra=()):
    if PROTECTED.search(path):
        return True
    for glob in extra:
        if glob.endswith("/") and path.startswith(glob) or fnmatch.fnmatchcase(path, glob):
            return True
    return False


def protected_touched(files, extra=()):
    """Protected paths the PR touches; a rename counts on both sides. Pure."""
    out = []
    for f in files:
        for name in (f.get("filename", ""), f.get("previous_filename") or ""):
            if name and is_protected(name, extra) and name not in out:
                out.append(name)
    return out


def decide(pr, files, issue_labels, env, patterns, pushed=False):
    """Reasons the PR fails (empty list = it passes). Pure. `pushed`: see `bot_pushed`."""
    author, branch = pr["user"]["login"], pr["head"]["ref"]
    bot = (env.get("RAIL_BOT") or "").strip()
    if not judged(author, branch, bot, pushed):
        return []
    faults = list(agent_queue.pr_body_missing(pr.get("body") or "", "bug" in issue_labels))
    reason = wrong_branch(author, branch, bot, pushed)
    if reason:
        faults.append(reason)
    checks = ((PREFIX_TESTS, tests_touched(files)),
              (PREFIX_SKIPS, skips_added(files, patterns)),
              (PREFIX_PROTECTED, protected_touched(files, extra_protected(env))))
    for prefix, hits in checks:
        if hits:
            faults.append(prefix + "; ".join(hits))
    big = agent_queue.too_big(*size(pr, files))
    if big:
        faults.append(PREFIX_BIG + big)
    return faults


def marker(faults):
    """Hidden comment marker: same reasons, same marker. Pure."""
    return MARKER.format(hashlib.sha1("|".join(faults).encode()).hexdigest()[:10])


def comment_text(faults):
    body = [x for x in faults if not x.startswith(PREFIXES)]
    rest = [x for x in faults if x.startswith(PREFIXES)]
    parts = [f"{marker(faults)}\n**DesaRail guards:**"]
    if body:
        parts.append(f"the PR body is missing {', '.join(body)}. Fill in "
                     + ", ".join(f"«{h}»" for h in agent_queue.BODY_HEADINGS)
                     + " (and, on a `bug`, the RED output with the base sha and the GREEN one)."
                     " Editing the body re-runs this check.")
    for x in rest:
        parts.append(f"\n- {x}")
    if rest:
        parts.append("\n\nThis PR does not merge unattended: a human reviews it and merges by hand,"
                     " or the PR is fixed (only add tests, leave protected paths alone, split"
                     " a big change into smaller issues).")
    return " ".join(parts)


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"gh {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def paginated(run, path):
    return [x for page in json.loads(run("api", "--paginate", "--slurp", path)) for x in page]


def push_activity(run, repo, pr):
    """Pushes to the PR's head branch (`repos/{repo}/activity`), [] for a fork head (the bot
    pushes to this repo only), or None if the call fails: `bot_pushed` then fails closed."""
    head = pr["head"]
    if (head.get("repo") or {}).get("full_name") != repo:
        return []
    try:
        return paginated(run, f"repos/{repo}/activity?ref=refs/heads/{head['ref']}"
                              "&activity_type=push&per_page=100")
    except (SystemExit, ValueError, TypeError) as e:
        print(f"::warning::could not read the push history of {head['ref']} ({e}): judging the PR")
        return None


def bot_pushed_to(run, repo, pr, bot):
    return bool(bot) and bot_pushed(push_activity(run, repo, pr), bot)


def main(argv, run=gh, env=None):
    env = os.environ if env is None else env
    if len(argv) != 2:
        sys.exit("usage: guards.py <owner/repo> <pr-number>")
    repo, number = argv
    if not (env.get("RAIL_BOT") or "").strip():
        print("::warning::RAIL_BOT is not set: PRs are judged by branch only, "
              "a bot PR from another branch passes unjudged")
    pr = json.loads(run("api", f"repos/{repo}/pulls/{number}"))
    bot = (env.get("RAIL_BOT") or "").strip()
    pushed = bot_pushed_to(run, repo, pr, bot)
    if not judged(pr["user"]["login"], pr["head"]["ref"], bot, pushed):
        print(f"PR #{number} by {pr['user']['login']} from {pr['head']['ref']}: "
              "not the agent's, nothing to judge")
        return 0
    n = issue_of(pr["head"]["ref"])
    labels = set()
    if n is not None:
        labels = {x["name"] for x in json.loads(run("api", f"repos/{repo}/issues/{n}"))["labels"]}
    files = paginated(run, f"repos/{repo}/pulls/{number}/files?per_page=100")
    faults = decide(pr, files, labels, env, load_skip_patterns(), pushed)
    if not faults:
        print(f"PR #{number}: guards OK")
        return 0
    print(f"::error::PR #{number} fails the guards: {', '.join(faults)}")
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write("### DesaRail guards: red\n" + "".join(
                f"- {x if x.startswith(PREFIXES) else 'missing ' + x}\n" for x in faults))
    previous = paginated(run, f"repos/{repo}/issues/{number}/comments?per_page=100")
    if not any(marker(faults) in (c.get("body") or "") for c in previous):
        run("pr", "comment", str(number), "-R", repo, "--body", comment_text(faults))
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
