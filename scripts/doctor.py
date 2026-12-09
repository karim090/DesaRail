#!/usr/bin/env python3
"""What is missing for DesaRail to run safely in a repository. Read-only.

Usage: scripts/doctor.py <owner/repo>      (needs `gh` logged in as a repo admin)

Prints one line per item: `ok`, `missing`, `unverified` (could not be read: not the same as
missing) or `info` (worth knowing, nothing to fix). Exit 1 if anything is missing. The auto-merge safety check is the SAME function the
queue runs before dispatching (agent_queue.preflight): the doctor and the queue cannot disagree.
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "actions", "queue"))
sys.path.insert(0, os.path.join(HERE, "..", "actions", "runner"))
import agent_queue  # noqa: E402
import runner  # noqa: E402

WORKFLOWS = ("agent.yml", "queue.yml", "guards.yml")
LABELS = (agent_queue.AGENT, agent_queue.IN_PROGRESS, agent_queue.BLOCKED, agent_queue.PAUSED, "bug")
CLAUDE_SECRETS = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")
OK, MISSING, UNVERIFIED, INFO = "ok", "missing", "unverified", "info"


def names(listing, key):
    """Names from a paginated-or-not list response, or None if it could not be read. Pure."""
    if isinstance(listing, dict):
        listing = listing.get(key)
    if not isinstance(listing, list):
        return None
    return {x.get("name") for x in listing if isinstance(x, dict)}


def diagnose(repo, get):
    """[(status, item, hint)]. `get(path)` returns parsed JSON or None. Pure given `get`."""
    out = []
    info = get(f"repos/{repo}")
    if not isinstance(info, dict):
        return [(UNVERIFIED, "repository", f"could not read {repo}: is gh logged in with access to it?")]
    branch = info.get("default_branch") or "main"

    for wf in WORKFLOWS:
        found = get(f"repos/{repo}/contents/.github/workflows/{wf}?ref={branch}")
        out.append((OK if isinstance(found, dict) else MISSING, f".github/workflows/{wf}",
                    "copy it from templates/workflows/ (scripts/install.py does it)"))

    labels = names(get(f"repos/{repo}/labels?per_page=100"), None)
    for label in LABELS:
        if labels is None:
            out.append((UNVERIFIED, f"label {label}", "could not list labels"))
        else:
            out.append((OK if label in labels else MISSING, f"label {label}", "scripts/install.py creates it"))

    variables = get(f"repos/{repo}/actions/variables?per_page=30")
    values = ({v.get("name"): v.get("value") for v in variables.get("variables", [])}
              if isinstance(variables, dict) else None)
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

    automerge = (values or {}).get("RAIL_AUTOMERGE", "")
    bot = ((values or {}).get("RAIL_BOT") or "").strip()
    if automerge.strip().lower() == "false":
        out.append((OK, "auto-merge safety", "RAIL_AUTOMERGE=false: a human merges every PR"))
        why = agent_queue.preflight(*agent_queue.read_preflight(repo, bot, get))
        if why:
            # Not an error with auto-merge off, but the reviewer should know the guards only warn.
            out.append((INFO, "ruleset", f"{why}: the guards report on each PR but block nothing; "
                        "whoever merges reads them (private repos on GitHub Free have no rulesets)"))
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
