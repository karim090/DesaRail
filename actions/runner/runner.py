#!/usr/bin/env python3
"""Pick the runner label for DesaRail's jobs, refusing self-hosted runners on public repos.

Usage: runner.py <owner/repo>   (env RAIL_RUNS_ON; writes `label=` to $GITHUB_OUTPUT)

On a public repository anyone can open a pull request, and the jobs here may run code from it
(the agent, the red/green test jobs). On a self-hosted runner that code runs inside your network,
which GitHub explicitly advises against. So a public repo must use a GitHub-hosted label; any
other label fails before a single job lands on your machines. Fail closed: if the repo's
visibility cannot be read, a self-hosted label is refused too.
"""
import json
import os
import re
import subprocess
import sys

DEFAULT = "ubuntu-latest"
# Standard GitHub-hosted labels. Larger runners with custom names are GitHub-hosted too, but
# their names can't be told apart from self-hosted ones: on public repos they are refused.
HOSTED = re.compile(r"(ubuntu|windows|macos)-[A-Za-z0-9.-]+")


def choose(runs_on, private):
    """(label, refusal). `private`: True, False or None (unknown). Pure."""
    label = (runs_on or "").strip() or DEFAULT
    if HOSTED.fullmatch(label) or private is True:
        return label, None
    why = "is public" if private is False else "visibility could not be read"
    return label, (f"RAIL_RUNS_ON={label!r} looks self-hosted and the repository {why}: on a public "
                   "repo anyone's pull request could run code on your machines. Unset RAIL_RUNS_ON "
                   "(GitHub-hosted runners) or make the repository private.")


def visibility(repo, run=subprocess.run):
    r = run(["gh", "api", f"repos/{repo}", "--jq", ".private"], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    return {"true": True, "false": False}.get((r.stdout or "").strip())


def main(argv, env=os.environ, run=subprocess.run):
    if len(argv) != 1:
        sys.exit("usage: runner.py <owner/repo>")
    runs_on = env.get("RAIL_RUNS_ON", "")
    # Hosted label: nothing to protect, skip the API call.
    private = True if HOSTED.fullmatch(runs_on.strip() or DEFAULT) else visibility(argv[0], run)
    label, refusal = choose(runs_on, private)
    if refusal:
        print(f"::error::{refusal}")
        return 1
    out = env.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"label={json.dumps(label)[1:-1]}\n")
    print(f"runner: {label}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
