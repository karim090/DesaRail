#!/usr/bin/env python3
"""Publish the agent's work: push `agent/issue-N`, open its PR, enable auto-merge.

Runs as a workflow step AFTER the agent, with a token minted right before it. A GitHub App
installation token lives one hour and the agent run can last longer: a run that pushed at
minute 70 with the token it started with finished the work and lost it ("Bad credentials" on
an ephemeral runner). So the agent only commits; this step pushes with a fresh token.

Usage: publish.py        (env: GH_TOKEN, REPO, ISSUE, TYPE, BASE, RAIL_AUTOMERGE, RAIL_REVIEWER)
       publish.py body   (env: GH_TOKEN, REPO, PR) after an `@claude` run on an agent PR: the
                         agent pushed itself, so only the PR body is replaced with its file.
       publish.py merge-note  (env: GH_TOKEN, REPO, RAIL_AUTOMERGE, RAIL_REVIEWER, GITHUB_OUTPUT)
                         before the agent: `note` = what the prompt says happens to the PR.

- Branch: only `agent/issue-N`. Missing or with no commits over origin/BASE = nothing to publish
  (the queue sees "no PR" and blocks the issue, which is the signal a human needs).
- `rescue`: the branch already has a PR; push with --force-with-lease, never open a second PR.
- PR body: the file the agent wrote (BODY_FILE); "Closes #N" is added if missing. No file = a
  stub body, which the guards then reject for its missing headings.
- RAIL_AUTOMERGE=false, or the file .github/desarail/no-automerge on the default branch (read
  through the API, never from the agent's workspace; unreadable = present): no auto-merge, the
  reviewer (if any) is mentioned instead.
- Afterwards the partial-work branch of the issue is deleted (best effort).
"""
import base64
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vocabulary"))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "queue"))
import agent_queue  # noqa: E402
import vocabulary  # noqa: E402

# Branch names come from RAIL_VOCABULARY, the same loader the queue and the guards read them with.
V = vocabulary.from_env()

BODY_FILE = ".desarail-pr.md"
STUB = "The agent did not write a PR body ({}).".format(BODY_FILE)


def branch_of(issue):
    return V.branch(issue)


def partial_of(issue):
    return V.partial(issue)


def body_for(issue, written):
    """PR body: what the agent wrote, plus `Closes #N` if it is not there. Pure."""
    body = (written or "").strip() or STUB
    if not re.search(rf"(?i)\b(close[sd]?|fix(e[sd])?|resolve[sd]?)\s*:?\s+#{issue}\b", body):
        body = f"Closes #{issue}\n\n{body}"
    return body


def body_update(head_ref, written):
    """New body after an `@claude` run, or None to leave it. Pure.

    Only on `agent/issue-N` PRs (a human's PR keeps the body they wrote) and only if the agent
    wrote the file: without it, the old body may be stale but a stub would be worse.
    """
    issue = V.issue_of_branch(head_ref)
    if issue is None or not (written or "").strip():
        return None
    return body_for(issue, written)


def update_body(env, runner):
    repo, number = env["REPO"], env["PR"]
    head = json.loads(runner(["gh", "pr", "view", number, "-R", repo, "--json", "headRefName"]).stdout)["headRefName"]
    written = open(BODY_FILE).read() if os.path.exists(BODY_FILE) else ""
    body = body_update(head, written)
    if body is None:
        print(f"::notice::PR body left as is (branch {head}, {BODY_FILE} "
              f"{'written' if written.strip() else 'not written'}; only {V.branch('N')} PRs with it change)")
        return 0
    path = os.path.join(env.get("RUNNER_TEMP", "."), "desarail-pr-body.md")
    with open(path, "w") as f:
        f.write(body)
    runner(["gh", "pr", "edit", number, "-R", repo, "--body-file", path])
    print(f"PR #{number}: body replaced with {BODY_FILE}")
    return 0


def plan(issue, task_type, base, has_branch, ahead, open_pr, automerge, reviewer):
    """What to do, as a list of (action, arg). Pure.

    has_branch: local agent/issue-N exists; ahead: its commits over origin/BASE;
    open_pr: number of the open PR for the branch, or None.
    """
    if not has_branch:
        return [("notice", f"no local {branch_of(issue)}: nothing to publish")]
    if ahead == 0:
        return [("notice", f"{branch_of(issue)} has no commits over origin/{base}: nothing to publish")]
    steps = [("push_lease" if task_type == "rescue" else "push", branch_of(issue))]
    if task_type == "rescue":
        if open_pr is None:
            steps.append(("error", "rescue run but the branch has no open PR: not opening a new one"))
        return steps
    if open_pr is None:
        steps.append(("create_pr", branch_of(issue)))
    if (automerge or "").strip().lower() == "false":
        if (reviewer or "").strip():
            steps.append(("mention", reviewer.strip().lstrip("@")))
    else:
        steps.append(("automerge", branch_of(issue)))
    steps.append(("delete_partial", partial_of(issue)))
    return steps


def automerge_setting(env, get):
    """RAIL_AUTOMERGE as publish applies it: "false" when .github/desarail/no-automerge is on the
    default branch (or cannot be read). One reader for publishing and for the agent's prompt."""
    lock = agent_queue.read_locks(env["REPO"], get)["no-automerge"]
    if lock != "off":
        print(f"::notice::{agent_queue.LOCK_DIR}/no-automerge: {lock}, so no auto-merge")
        return "false"
    return env.get("RAIL_AUTOMERGE")


def merge_note(automerge, reviewer):
    """What the agent's prompt says the workflow does with the PR, from the same plan() that
    publishes it: a prompt saying "enables auto-merge" on a repo where a human merges makes the
    agent tell the reviewer something false. Pure."""
    steps = plan("0", "feature", "main", True, 1, None, automerge, reviewer)
    if any(action == "automerge" for action, _ in steps):
        return "enables auto-merge"
    mention = next((arg for action, arg in steps if action == "mention"), None)
    return f"asks @{mention} to review it" if mention else "leaves it for a human to review"


def run(args, check=True, env=None):
    r = subprocess.run(args, capture_output=True, text=True, env=env)
    if check and r.returncode != 0:
        sys.exit(f"{' '.join(args[:3])}... failed: {r.stderr.strip()}")
    return r


def api_get(runner):
    """`gh api` GET through `runner`: parsed JSON, or None on any failure."""
    def get(path):
        r = runner(["gh", "api", path], check=False)
        if r.returncode != 0:
            return None
        try:
            return json.loads(r.stdout or "null")
        except ValueError:
            return None
    return get


def git_auth(token):
    """`git -c` args that send ONLY this token: the empty value first resets any extraheader
    a previous checkout or action configured (two Authorization headers = undefined)."""
    basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return ["-c", "http.https://github.com/.extraheader=",
            "-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]


def main(env=os.environ, runner=run, argv=()):
    if list(argv) == ["body"]:
        return update_body(env, runner)
    if list(argv) == ["merge-note"]:
        note = merge_note(automerge_setting(env, api_get(runner)), env.get("RAIL_REVIEWER"))
        with open(env["GITHUB_OUTPUT"], "a") as f:
            f.write(f"note={note}\n")
        return 0
    issue, repo = env["ISSUE"], env["REPO"]
    task_type, base = env.get("TYPE") or "feature", env.get("BASE") or "main"
    token = env.get("GH_TOKEN") or ""
    if not token:
        sys.exit("GH_TOKEN is empty: the publish token was not minted")
    br = branch_of(issue)
    url = f"https://github.com/{repo}.git"
    auth = git_auth(token)
    has_branch = runner(["git", "rev-parse", "--verify", "-q", f"refs/heads/{br}"], check=False).returncode == 0
    ahead = 0
    if has_branch:
        runner(["git", *auth, "fetch", "-q", url, f"+refs/heads/{base}:refs/remotes/origin/{base}"])
        ahead = int(runner(["git", "rev-list", "--count", f"origin/{base}..{br}"]).stdout.strip() or 0)
    prs = json.loads(runner(["gh", "pr", "list", "-R", repo, "--head", br, "--state", "open",
                             "--json", "number"]).stdout or "[]") if has_branch and ahead else []
    open_pr = prs[0]["number"] if prs else None
    automerge = automerge_setting(env, api_get(runner)) if has_branch and ahead else env.get("RAIL_AUTOMERGE")
    failed = False
    for action, arg in plan(issue, task_type, base, has_branch, ahead, open_pr,
                            automerge, env.get("RAIL_REVIEWER")):
        if action == "notice":
            print(f"::notice::{arg}")
        elif action == "error":
            print(f"::error::{arg}")
            failed = True
        elif action == "push":
            runner(["git", *auth, "push", url, f"refs/heads/{arg}:refs/heads/{arg}"])
        elif action == "push_lease":
            # Lease against what the agent fetched: if someone pushed meanwhile, refuse.
            runner(["git", *auth, "push", f"--force-with-lease=refs/heads/{arg}:refs/remotes/origin/{arg}",
                    url, f"refs/heads/{arg}:refs/heads/{arg}"])
        elif action == "create_pr":
            written = open(BODY_FILE).read() if os.path.exists(BODY_FILE) else ""
            title = json.loads(runner(["gh", "issue", "view", issue, "-R", repo, "--json", "title"]).stdout)["title"]
            with open(os.path.join(env.get("RUNNER_TEMP", "."), "desarail-pr-body.md"), "w") as f:
                f.write(body_for(issue, written))
                path = f.name
            runner(["gh", "pr", "create", "-R", repo, "--base", base, "--head", arg,
                    "--title", f"{title} (#{issue})", "--body-file", path])
        elif action == "automerge":
            r = runner(["gh", "pr", "merge", arg, "-R", repo, "--auto", "--squash"], check=False)
            if r.returncode != 0:
                # The queue sees "green without auto-merge" and blocks the issue: visible, not silent.
                print(f"::warning::could not enable auto-merge: {r.stderr.strip()}")
        elif action == "mention":
            runner(["gh", "pr", "comment", br, "-R", repo, "--body", f"@{arg} ready for review."])
        elif action == "delete_partial":
            runner(["git", *auth, "push", url, "--delete", f"refs/heads/{arg}"], check=False)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(argv=sys.argv[1:]))
