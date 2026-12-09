#!/usr/bin/env python3
"""What is missing for DesaRail to run safely in a repository. Read-only.

Usage: scripts/doctor.py <owner/repo>      (needs `gh` logged in as a repo admin)

Prints one line per item: `ok`, `missing`, `unverified` (could not be read: not the same as
missing) or `info` (worth knowing, nothing to fix). Exit 1 if anything is missing. The auto-merge safety check is the SAME function the
queue runs before dispatching (agent_queue.preflight): the doctor and the queue cannot disagree.
"""
import base64
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "actions", "queue"))
sys.path.insert(0, os.path.join(HERE, "..", "actions", "runner"))
sys.path.insert(0, os.path.join(HERE, "..", "actions", "vocabulary"))
import agent_queue  # noqa: E402
import runner  # noqa: E402
import vocabulary  # noqa: E402

# A wrapper is a workflow that calls DesaRail's reusable with `uses:`. In DesaRail's own repo
# agent.yml/queue.yml/guards.yml ARE the reusables, so a file name alone proves nothing.
REUSABLES = ("agent", "queue", "guards")
CLAUDE_SECRETS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
OK, MISSING, UNVERIFIED, INFO = "ok", "missing", "unverified", "info"


def names(listing, key):
    """Names from a paginated-or-not list response, or None if it could not be read. Pure."""
    if isinstance(listing, dict):
        listing = listing.get(key)
    if not isinstance(listing, list):
        return None
    return {x.get("name") for x in listing if isinstance(x, dict)}


def calls_reusable(text, which):
    """True if the workflow text calls DesaRail's `which` reusable (any owner: forks too). Pure."""
    pattern = r"^\s*uses:\s*[\w.-]+/DesaRail/\.github/workflows/" + re.escape(which) + r"\.yml@\S+"
    return bool(re.search(pattern, text or "", re.M | re.I))


def file_text(get, repo, path, ref):
    """Decoded text of a file on `ref`, or None if it could not be read."""
    found = get(f"repos/{repo}/contents/{path}?ref={ref}")
    if not isinstance(found, dict) or not isinstance(found.get("content"), str):
        return None
    try:
        return base64.b64decode(found["content"]).decode("utf-8", "replace")
    except ValueError:
        return None


def labels_of(v):
    """The labels the queue and the guards need, in the repo's vocabulary. Pure."""
    return (v.agent, v.in_progress, v.blocked, v.paused, v.bug)


def effective_vocabulary(repo, get, values):
    """(Vocabulary or None, where it comes from, error or None). RAIL_VOCABULARY is read like
    `vars` in a workflow: the repository's variable wins over the organization's."""
    raw, source = (values or {}).get("RAIL_VOCABULARY"), "repository variable"
    if not (raw or "").strip():
        org = get(f"repos/{repo}/actions/organization-variables?per_page=30")
        found = ({x.get("name"): x.get("value") for x in org.get("variables", [])}
                 if isinstance(org, dict) else {})
        raw, source = found.get("RAIL_VOCABULARY"), "organization variable"
        if not (raw or "").strip():
            source = "defaults (RAIL_VOCABULARY not set)" if isinstance(org, dict) else \
                "defaults (organization variables could not be read)"
    try:
        return vocabulary.load(raw), source, None
    except vocabulary.VocabularyError as e:
        return None, source, str(e)


def vocabulary_rows(v, source, error, wrapper_text):
    """Rows for the vocabulary: the effective one (printed whole: it decides which labels and
    branches the rail reads) and whether the agent wrapper names its runs the same way. Pure."""
    if error:
        return [(MISSING, "vocabulary", f"{source}: {error}. The queue, the guards and the agent fail until fixed")]
    changed = {k: x for k, x in v.as_dict().items() if x != vocabulary.DEFAULT.as_dict()[k]}
    out = [(OK, "vocabulary", f"{source}: " + json.dumps(v.as_dict(), ensure_ascii=False)
            + (f" (changed: {', '.join(sorted(changed))})" if changed else ""))]
    if "run_title" in changed and wrapper_text is not None and "run_title" not in wrapper_text:
        out.append((MISSING, "agent wrapper run-name",
                    f"run_title is {v.run_title!r} but the agent wrapper's run-name does not read it: the "
                    "queue would not recognize its runs and would dispatch the issue again. Copy "
                    "run-name from templates/workflows/agent.yml"))
    return out


def wrapper_rows(repo, branch, get, values):
    """Rows for the three wrappers. agent/queue: the file the queue uses (RAIL_AGENT_WORKFLOW /
    RAIL_QUEUE_WORKFLOW, default agent.yml / queue.yml) must call the reusable. guards: no
    variable; any workflow in .github/workflows/ that calls it."""
    out, hint = [], "copy it from templates/workflows/ (scripts/install.py does it)"
    names = {"agent": (agent_queue.agent_workflow(values), "RAIL_AGENT_WORKFLOW"),
             "queue": (agent_queue.queue_workflow(values), "RAIL_QUEUE_WORKFLOW")}
    for which, (name, var) in names.items():
        if name is None:
            out.append((MISSING, f"{which} wrapper", f"{var} must be a bare .yml file name"))
            continue
        item = f".github/workflows/{name}"
        text = file_text(get, repo, item, branch)
        if text is None:
            out.append((MISSING, item, hint + (f" (or set {var} to your file name)" if name == f"{which}.yml" else "")))
        elif not calls_reusable(text, which):
            out.append((MISSING, item, f"exists but does not call DesaRail's {which}.yml: if your wrapper "
                        f"has another name, set {var} to it"))
        else:
            out.append((OK, item, f"calls DesaRail's {which}.yml"))
    listing = get(f"repos/{repo}/contents/.github/workflows?ref={branch}")
    if not isinstance(listing, list):
        out.append((UNVERIFIED, "guards wrapper", "could not list .github/workflows/"))
        return out
    files = sorted(f.get("name", "") for f in listing if isinstance(f, dict)
                   and re.search(r"\.ya?ml$", f.get("name", "")))
    found = [n for n in files if calls_reusable(file_text(get, repo, f".github/workflows/{n}", branch), "guards")]
    out.append((OK, "guards wrapper", f".github/workflows/{found[0]} calls DesaRail's guards.yml") if found
               else (MISSING, "guards wrapper", "no workflow in .github/workflows/ calls DesaRail's guards.yml: " + hint))
    return out


LOCK_MEANING = {"no-automerge": ("a human merges every agent PR", "RAIL_AUTOMERGE decides"),
                "no-rescue": ("stuck PRs wait for a human", "RAIL_NO_RESCUE decides")}


def lock_rows(locks):
    """One row per lock file: on, off, or unreadable (which the queue and publish treat as on). Pure."""
    out = []
    for name, state in locks.items():
        on, off = LOCK_MEANING[name]
        item = f"lock {agent_queue.LOCK_DIR}/{name}"
        if state == "unreadable":
            out.append((UNVERIFIED, item, f"could not list {agent_queue.LOCK_DIR}: the queue and publish "
                        f"treat it as present ({on})"))
        else:
            out.append((OK, item, f"present: {on}, whatever the variables say" if state == "on"
                        else f"absent: {off}"))
    return out


def diagnose(repo, get):
    """[(status, item, hint)]. `get(path)` returns parsed JSON or None. Pure given `get`."""
    out = []
    info = get(f"repos/{repo}")
    if not isinstance(info, dict):
        return [(UNVERIFIED, "repository", f"could not read {repo}: is gh logged in with access to it?")]
    branch = info.get("default_branch") or "main"

    variables = get(f"repos/{repo}/actions/variables?per_page=30")
    values = ({v.get("name"): v.get("value") for v in variables.get("variables", [])}
              if isinstance(variables, dict) else None)
    out += wrapper_rows(repo, branch, get, values or {})

    vocab, source, error = effective_vocabulary(repo, get, values)
    agent_wf = agent_queue.agent_workflow(values or {})
    wrapper = file_text(get, repo, f".github/workflows/{agent_wf}", branch) if agent_wf else None
    out += vocabulary_rows(vocab, source, error, wrapper)

    labels = names(get(f"repos/{repo}/labels?per_page=100"), None)
    for label in labels_of(vocab or vocabulary.DEFAULT):
        if labels is None:
            out.append((UNVERIFIED, f"label {label}", "could not list labels"))
        else:
            out.append((OK if label in labels else MISSING, f"label {label}", "scripts/install.py creates it"))

    secrets = names(get(f"repos/{repo}/actions/secrets?per_page=100"), "secrets")
    org_note = " (repo level; organization-level values are not checked)"

    def var(name, hint):
        if values is None:
            out.append((UNVERIFIED, f"variable {name}", "could not list variables (needs repo admin)"))
        else:
            out.append((OK if (values.get(name) or "").strip() else MISSING, f"variable {name}", hint + org_note))

    var("RAIL_ADMINS", "logins allowed to queue work (comma-separated, no spaces)")
    var("RAIL_BOT", "login of the agent identity: `<app-slug>[bot]` for a GitHub App")
    if secrets is None or values is None:
        out.append((UNVERIFIED, "agent identity", "could not list secrets/variables"))
    else:
        app = bool((values.get("RAIL_APP_CLIENT_ID") or "").strip()) and "RAIL_APP_PRIVATE_KEY" in secrets
        pat = "AGENT_GH_TOKEN" in secrets
        out.append((OK if app or pat else MISSING, "agent identity",
                    "GitHub App: variable RAIL_APP_CLIENT_ID + secret RAIL_APP_PRIVATE_KEY; or secret "
                    "AGENT_GH_TOKEN (bot PAT)" + org_note))
        out.append((OK if secrets & set(CLAUDE_SECRETS) else MISSING, "Claude credential",
                    "secret ANTHROPIC_API_KEY or CLAUDE_CODE_OAUTH_TOKEN" + org_note))

    runs_on = (values or {}).get("RAIL_RUNS_ON", "")
    refusal = runner.choose(runs_on, info.get("private"))[1]
    out.append((MISSING if refusal else OK, "runner", refusal or f"jobs run on {runner.choose(runs_on, True)[0]}"))

    locks = agent_queue.read_locks(repo, get, ref=branch)
    out += lock_rows(locks)
    automerge = (values or {}).get("RAIL_AUTOMERGE", "")
    bot = ((values or {}).get("RAIL_BOT") or "").strip()
    by_file = agent_queue.locked(locks, "no-automerge")
    if automerge.strip().lower() == "false" or by_file:
        out.append((OK, "auto-merge safety", (f"{agent_queue.LOCK_DIR}/no-automerge" if by_file
                                              else "RAIL_AUTOMERGE=false") + ": a human merges every PR"))
        why = agent_queue.preflight(*agent_queue.read_preflight(repo, bot, get))
        if why and why.startswith(agent_queue.NOT_REQUIRED):
            # Not an error with auto-merge off, but the reviewer should know the guards only warn.
            later = ("create the ruleset after `guards` has run once on a PR (scripts/install.py does it)")
            out.append((INFO, "ruleset", f"{why}: the guards report on each PR but block nothing. " + (
                "Private repos on GitHub Free have no rulesets; on a plan that has them, " + later
                if info.get("private") else "Public repo: " + later)))
        elif why:
            # `guards` is required; what failed is the check that the agent cannot bypass it.
            out.append((INFO, "ruleset", f"`guards` is required, but the bypass check failed: {why}. "
                        "Auto-merge is off, so a human still merges every PR."))
    else:
        if not info.get("allow_auto_merge"):
            out.append((MISSING, "repo setting 'Allow auto-merge'", "Settings → General → Allow auto-merge"))
        why = agent_queue.preflight(*agent_queue.read_preflight(repo, bot, get))
        out.append((MISSING if why else OK, "auto-merge safety (same check as the queue)",
                    (why + ". Until fixed the queue dispatches nothing. Private repos on some plans "
                     "have no rulesets: then set RAIL_AUTOMERGE=false") if why
                    else "`guards` is required and the agent cannot bypass the rules"))
    return out


def main(argv, get=agent_queue.gh_get):
    if len(argv) != 1:
        sys.exit("usage: doctor.py <owner/repo>")
    rows = diagnose(argv[0], get)
    width = max(len(item) for _, item, _ in rows)
    for status, item, hint in rows:
        print(f"{status:<10} {item:<{width}}  {'' if status == OK and not hint else hint}")
    return 1 if any(s == MISSING for s, _, _ in rows) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
