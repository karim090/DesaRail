#!/usr/bin/env python3
"""DesaRail queue: decides which `agent` issue runs now in this repository.

Rules (one at a time per repo by default, in dependency order):
- Busy repo = there is a live run of the agent workflow, an open `agent/*` PR, or an
  `in-progress` issue (covers the gap between dispatching and the run showing up in the API).
  The next one starts only once the previous one is merged: the agent clones main, and a
  dependency that lives on another branch does not exist for it.
- Candidate = open issue whose `agent` label was added by a login in RAIL_ADMINS that is not
  RAIL_BOT, without `in-progress`, `blocked` or `paused`, well formed (`shape`), whose
  `Depends on #N` are all closed as completed. Among candidates, the lowest number.
  The labeler is read from the issue's `labeled` events, so the agent (the bot) can never
  queue or unblock itself.
- A cycle of `Depends on` between `agent` issues, or a dependency closed without being
  completed (not planned) => `blocked` + comment + notification: otherwise they wait forever
  in silence.
- `paused` = a deliberate pause by a human: the queue skips it without commenting or alerting.
  `blocked` is only for failures ("ended without a PR", PR closed without merge, malformed).
  Removing either one relaunches.
- `in-progress` without a live run nor an open PR (the agent ended without a PR, or the PR was
  closed without merge) => `blocked` + comment + notification. Never relaunched on its own.
  Exception: if the last run ended on a usage-limit cut (not a failure of the agent), remove
  `in-progress`, comment the reset time, and dispatch nothing until `resetsAt`; the queue
  picks it up again by itself.
  Another one: if the run died with its runner (agent step without a conclusion), remove
  `in-progress` and relaunch in the same pass, once; two cuts in a row => `blocked`.
  Another one: if the run was cut with work in progress (job timeout, cancellation, agent
  error) and the workflow saved it to `agent-partial/issue-N`, relaunch once to continue
  from there; two in a row => `blocked`.
- `in-progress` with its PR open but stuck (red checks, conflict with main, or green without
  auto-merge where it should have it) => `blocked` + comment with the reason. The PR still
  occupies the repo: what changes is that it becomes visible.
  Before that, if it is a conflict or a red check (and RAIL_NO_RESCUE is not true, and the red
  is not from `guards`), the agent is relaunched on the same branch (`type=rescue`). Rescue
  again while every rescue pushed something (the sha changed), up to RAIL_MAX_RESCUES per PR.
- Every run is attributed to its issue by the title `Agent #N` (`issue_of_run`). PR,
  `in-progress`, cuts and the turn limit are judged by the run of THAT issue; with a live run
  that cannot be attributed (an `@claude` comment, an old wrapper) nothing is judged.
- An agent PR without the mandatory body block ("What changes", "Out of scope", "What I did
  NOT do") => auto-merge
  is disabled, the missing parts are commented and the issue becomes `blocked`. A PR that does
  not say what it left out never merges on its own. When the repo runs the guards check, the
  body is judged there instead.
- PRs over 1,200 lines or 15 files are not judged here: the guards check fails and the queue
  sees `stuck` => `blocked`.

Configuration (Actions variables, through RAIL_VARS; missing or invalid = default, never pauses):
- RAIL_ADMINS: comma-separated logins allowed to add `agent`. Empty = nothing dispatches.
- RAIL_BOT: the agent's machine user. Never counts as an admin, even if listed.
- RAIL_PAUSED=true: kill switch. No dispatch, no label changes; notifies on pause and resume.
- RAIL_AUTOMERGE=false: agent PRs wait for a human (a green PR without auto-merge is expected).
- RAIL_NO_RESCUE=true: stuck PRs wait for a human instead of being rescued.
- Files .github/desarail/no-automerge and .github/desarail/no-rescue on the default branch do
  the same whatever the variables say (read through the API; unreadable = on).
- RAIL_ORPHAN_GRACE_MIN: minutes before an `in-progress` without a run counts as orphaned (15).
- RAIL_MAX_RESCUES: automatic rescues per PR (3).
- RAIL_MODEL[_<TYPE>], RAIL_MAX_TURNS[_<TYPE>]: model and turn limit per task type (label
  `type:*`, no label = feature). Fall back to the variable without type and then to "no
  --model / --max-turns". An issue with two `type:*` labels is `blocked` ("a single type").
- RAIL_PROVIDERS: providers in order (default `anthropic,oauth`). The queue dispatches with the
  first one that is not exhausted, has its secret and, if metered, has a monthly cap
  RAIL_MONTHLY_CAP_USD_<SUFFIX> (0 or missing = not used) not yet spent. Spend is summed over
  ALL the owner's repositories with RAIL_SPEND_TOKEN (without it, or if one repo cannot be
  read, metered providers are not used). The choice travels in the label `provider:<name>`,
  which the agent workflow reads. A usage-limit cut exhausts ONLY that provider until
  `resetsAt`: the issue is relaunched with the next one.
- RAIL_QUOTA_THRESHOLD_<SUFFIX> (0-1, missing = 1): if the provider's last run across the owner
  reported `utilization >= threshold` (5h or 7d window, future reset), the provider counts as
  exhausted until that reset, like a cut. Without readable data it is not applied.
- RAIL_PARALLEL: issues at a time per repo (default 1). `Depends on` is always respected.
- RAIL_AGENT_WORKFLOW / RAIL_QUEUE_WORKFLOW: wrapper file names (default agent.yml / queue.yml).
- Labels `area:<x>` (optional): with parallel > 1, two issues sharing an `area:*` never run at
  the same time (one in flight, `in-progress` or with its PR open, occupies its areas). Without
  the label, no restriction. Parallel runs on the same files otherwise turn into rescues.
- A rescue resolves its model/turns with RAIL_<X>_RESCUE > RAIL_<X>_FIX > RAIL_<X>: rebasing or
  fixing a red check is fix work.

Usage: agent_queue.py [--dry-run]. Needs GH_TOKEN and GITHUB_REPOSITORY.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vocabulary"))
import vocabulary  # noqa: E402

# Every word the queue reads or writes comes from RAIL_VOCABULARY (actions/vocabulary): the same
# loader the guards, publish and the agent's prompt use. Invalid = the queue does not start.
V = vocabulary.from_env()
AGENT = V.agent
IN_PROGRESS = V.in_progress
BLOCKED = V.blocked
PAUSED = V.paused
# Workflow files in the consuming repo (templates/workflows/). The queue reads the agent's runs
# and dispatches it by file name; it reads its own previous runs to notice pause/resume.
# RAIL_AGENT_WORKFLOW / RAIL_QUEUE_WORKFLOW rename them (DesaRail's own repo needs it: there these
# names are the reusables themselves).
AGENT_WORKFLOW = "agent.yml"
QUEUE_WORKFLOW = "queue.yml"
_WORKFLOW_FILE = re.compile(r"[A-Za-z0-9._-]+\.ya?ml")


def workflow_file(env, key, default):
    """File name of a wrapper workflow from `key` (default if unset), or None if the value is
    not a bare `.yml`/`.yaml` file name: it goes into API paths and `gh workflow run`. Pure."""
    v = (env.get(key) or "").strip()
    if not v:
        return default
    return v if _WORKFLOW_FILE.fullmatch(v) and not v.startswith(".") else None


def agent_workflow(env):
    return workflow_file(env, "RAIL_AGENT_WORKFLOW", AGENT_WORKFLOW)


def queue_workflow(env):
    return workflow_file(env, "RAIL_QUEUE_WORKFLOW", QUEUE_WORKFLOW)


# Open PRs whose branch starts with this occupy a slot (with the default vocabulary: `agent/`).
BRANCH_PREFIX = V.branch_prefix[:V.branch_prefix.rfind("/") + 1] or V.branch_prefix
# Between `gh workflow run` and the run showing up in the API there is a delay (longer with a
# degraded Actions). Before this grace period, `in-progress` without a run is NOT orphaned.
ORPHAN_GRACE = timedelta(minutes=15)
MAX_RESCUES = 3
RED = {"failure", "timed_out"}
# Size from which the guards check stops the PR (`guards.py`).
MAX_LINES = 1200
MAX_FILES = 15
# Fixed headings of the PR body (the prompt requires them). See `pr_body_missing`.
BODY_HEADINGS = ("What changes", "Out of scope", "What I did NOT do")
# Name of the guards job (templates/workflows/guards.yml). See `has_guards`.
GUARDS_CHECK = "guards"
# Without an artifact carrying `resetsAt`, the cut is considered over one hour after the run
# ended (anchored to the end of the run, not to `now`: otherwise every pass recomputes a
# future reset and the queue stays paused forever).
QUOTA_FALLBACK = timedelta(hours=1)
# Consecutive cuts that cover a 5 h window with the 1 h fallback. More than that is a dead
# credential (same signature as a usage limit), not a usage limit.
MAX_CUTS = 6

# Task types (labels `type:*`). No label = DEFAULT_TYPE. Models are NOT in the code: they are
# set as variables (`resolve`).
TYPES = vocabulary.TYPES
DEFAULT_TYPE = "feature"
TYPE_PREFIX = V.type_prefix
AREA_PREFIX = V.area_prefix

# Model providers (RAIL_PROVIDERS). `oauth` uses CLAUDE_CODE_OAUTH_TOKEN and is unmetered here;
# every other provider is metered and needs a monthly USD cap. `anthropic` has a fixed URL
# (provider.py); any other name is a custom Anthropic-compatible endpoint.
DEFAULT_UNMETERED = V.oauth_provider
PROVIDER_PREFIX = V.provider_prefix
BUILT_IN = ("anthropic", DEFAULT_UNMETERED)
DEFAULT_PROVIDERS = ["anthropic", DEFAULT_UNMETERED]
BUILT_IN_SECRET = {DEFAULT_UNMETERED: "CLAUDE_CODE_OAUTH_TOKEN", "anthropic": "ANTHROPIC_API_KEY"}
_PROVIDER_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
# Artifact left by the agent workflow on every metered run: the spend travels in its name, so
# the queue sums it without downloading anything (and it outlives the transcript).
_COST_ARTIFACT = re.compile("^" + re.escape(V.cost_artifact_prefix) + r"([a-z0-9-]+)-(\d+(?:\.\d+)?|na)-run-\d+$")
_CHOSEN = re.compile(r"DESARAIL_PROVIDER=([a-z0-9-]+)")
# A run that ended longer ago than this cannot be exhausting anyone anymore.
EXHAUSTED_WINDOW = timedelta(hours=6)

# "Depends on #1", "Depends on: #1 and #3", "- Depends on #1", or the heading
# "### Depends on" with the #N on the following lines (as the issue template renders it).
_DEPENDS = re.compile(r"(?i)^[#\s*>-]*" + re.escape(V.depends_on).replace(r"\ ", r"\s+") + r"\b:?(.*)$")
_HEADING = re.compile(r"^\s*#{1,6}\s")


# A bare `#N`. An `owner/repo#N` belongs to ANOTHER repo: the queue cannot see it, and reading
# it as issue N of this repo jams the queue.
_NUM = re.compile(r"(?<![\w/.-])#(\d+)")
# State of a `Depends on` `#N` that turns out to be a PR: not a dependency. A merged PR has no
# state_reason=completed and used to block the issue forever.
IS_PR = ("pr", None)


_SCENARIOS = re.compile(r"\b(GIVEN|WHEN|THEN)\b|(?im:^[#*\s]*" + re.escape(V.scenarios) + r"\b)")


def shape(issue, state_of):
    """What the issue lacks to be dispatched, or None if it is fine. Pure.

    Minimal on purpose (non-empty body + scenarios + valid dependencies): a strict validation
    blocks legitimate issues. issue: {title, body}.
    """
    missing = []
    if not (issue.get("title") or "").strip():
        missing.append("title")
    body = issue.get("body") or ""
    if not body.strip():
        missing.append("body")
    elif not _SCENARIOS.search(body):
        missing.append(f"scenarios (GIVEN/WHEN/THEN or a \"{V.scenarios}\" heading)")
    # Empty section ("_No response_" from the template) = no dependencies: not a problem.
    nonexistent = sorted(d for d in dependencies(body)
                         if d != issue.get("number") and state_of.get(d, (None,))[0] is None)
    if nonexistent:
        missing.append("existing dependencies (" + ", ".join(f"#{d}" for d in nonexistent)
                       + " does not exist)")
    return ", ".join(missing) or None


_IS_ERROR = re.compile(r'"is_error"\s*:\s*true')
_TURNS = re.compile(r'"num_turns"\s*:\s*(\d+)')
_COST = re.compile(r'"total_cost_usd"\s*:\s*([\d.eE+-]+)')
_RESETS_AT = re.compile(r'"resetsAt"\s*:\s*(\d+)')


def is_cut(log):
    """Is the log from a run cut before doing any work (usage limit or credential)? Pure.

    Signature of the final result: `is_error` true, 1 turn and USD 0. A failure of the agent
    has turns and cost.
    """
    log = log or ""
    turns, cost = _TURNS.findall(log), _COST.findall(log)
    if not (_IS_ERROR.search(log) and turns and cost):
        return False
    try:
        return int(turns[-1]) <= 1 and float(cost[-1]) == 0
    except ValueError:
        return False


def reset_from_artifact(text):
    """`resetsAt` of the `rate_limit_event` in claude-execution-output.json, or None. Pure."""
    resets = []
    try:
        for msg in json.loads(text or "[]"):
            if isinstance(msg, dict) and msg.get("type") == "rate_limit_event":
                r = (msg.get("rate_limit_info") or {}).get("resetsAt")
                if isinstance(r, (int, float)):
                    resets.append(r)
    except (ValueError, TypeError):
        resets = [int(r) for r in _RESETS_AT.findall(text or "")]
    return datetime.fromtimestamp(max(resets), timezone.utc) if resets else None


def quota_cut(log, end, artifact=None):
    """If the run (log, ended at `end`) was a cut, return when it resets (UTC); otherwise None.
    Pure. The reset comes from the artifact; without it, `end + QUOTA_FALLBACK`.

    Does not depend on `now`: the caller pauses only if the reset is in the future.
    """
    if not is_cut(log):
        return None
    return reset_from_artifact(artifact) or end + QUOTA_FALLBACK


def notify(title, message, repository="", issue=None):
    """POST JSON to RAIL_NOTIFY_WEBHOOK; without it, nothing. A failed notification never
    stops the queue."""
    url = (os.environ.get("RAIL_NOTIFY_WEBHOOK") or "").strip()
    if not url:
        return
    data = json.dumps({"title": title, "message": message, "repository": repository,
                       "issue": issue}).encode()
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except (OSError, ValueError) as e:  # a failed notification must not stop the queue
        print(f"notify failed: {e}")


def alert(repo, n, title, last, reason):
    """Notification when blocking."""
    notify(f"{repo.split('/')[-1]}#{n} blocked",
           f"{repo}#{n} {title}\n{reason}\n\n{(last or '(no comments)')[:500]}", repo, n)


def dependencies(body):
    deps = set()
    lines = (body or "").splitlines()
    for k, line in enumerate(lines):
        m = _DEPENDS.match(line)
        if not m:
            continue
        inline = _NUM.findall(m.group(1))
        deps.update(int(n) for n in inline)
        if inline or m.group(1).strip(" :\t"):
            continue
        # heading format: the #N of the following lines, up to the next heading or the first
        # line with text and no #N (for example "_No response_")
        for nxt in lines[k + 1:]:
            if not nxt.strip():
                continue
            nums = _NUM.findall(nxt)
            if _HEADING.match(nxt) or not nums:
                break
            deps.update(int(n) for n in nums)
    return deps


def _csv(value):
    return [x.strip() for x in (value or "").split(",") if x.strip()]


def allowed_labelers(env):
    """Logins whose `agent` label counts: RAIL_ADMINS minus RAIL_BOT. Pure.

    The bot is removed even if listed: the agent must never be able to queue or unblock itself.
    Comparison is case-insensitive (GitHub logins are)."""
    bot = (env.get("RAIL_BOT") or "").strip().lower()
    return {a.lower() for a in _csv(env.get("RAIL_ADMINS"))} - {bot, ""}


def _by_admin(issue, admins):
    return (issue.get("labeler") or "").lower() in admins


def candidates(issues, state_of, admins):
    """Numbers of the issues that can be dispatched now, in order (lowest first). Pure.

    A dependency only counts when closed as completed: an issue that depends on another one
    dispatched in this same pass waits anyway (its branch is not in main).
    """
    out = []
    for i in issues:
        labels = set(i["labels"])
        if AGENT not in labels or labels & {IN_PROGRESS, BLOCKED, PAUSED}:
            continue
        if not _by_admin(i, admins):
            continue
        pending = [d for d in dependencies(i["body"])
                   if d != i["number"] and state_of.get(d) not in (("closed", "completed"), IS_PR)]
        if pending:
            continue
        out.append(i["number"])
    return sorted(out)


def cycles(issues):
    """`Depends on` cycles among `issues`: one per strongly connected component, as a list of
    numbers that starts and ends at the lowest one ([1, 2, 1]). Pure."""
    nodes = {i["number"] for i in issues}
    graph = {i["number"]: sorted(d for d in dependencies(i["body"]) if d in nodes and d != i["number"])
             for i in issues}
    # Tarjan: every component of more than one node is a cycle nobody unblocks alone.
    index, low, stack, on_stack, comps = {}, {}, [], set(), []

    def visit(v):
        index[v] = low[v] = len(index)
        stack.append(v)
        on_stack.add(v)
        for w in graph[v]:
            if w not in index:
                visit(w)
                low[v] = min(low[v], low[w])
            elif w in on_stack:
                low[v] = min(low[v], index[w])
        if low[v] == index[v]:
            comp = set()
            while True:
                w = stack.pop()
                on_stack.discard(w)
                comp.add(w)
                if w == v:
                    break
            if len(comp) > 1:
                comps.append(comp)

    for v in sorted(graph):
        if v not in index:
            visit(v)

    def path(origin, current, seen, comp):
        for w in graph[current]:
            if w == origin:
                return [current, origin]
            if w in comp and w not in seen:
                rest = path(origin, w, seen | {w}, comp)
                if rest:
                    return [current, *rest]
        return None

    return sorted(path(min(c), min(c), {min(c)}, c) for c in comps)


def stuck_dependencies(issues, state_of, admins):
    """[(number, reason)] of the issues waiting for something that will never arrive. Pure.

    - A `Depends on` cycle among open `agent` issues: each one waits for another.
    - A dependency closed without being completed (not planned): `candidates` waits forever.
    Only issues the queue would dispatch (labeled by an admin, without `in-progress`,
    `blocked` or `paused`): an already `blocked` one is not commented again on the next pass.
    """
    in_cycle = {}
    for c in cycles(issues):
        for n in c[:-1]:
            in_cycle[n] = c
    out = []
    for i in sorted(issues, key=lambda x: x["number"]):
        if set(i["labels"]) & {IN_PROGRESS, BLOCKED, PAUSED} or not _by_admin(i, admins):
            continue
        reasons = []
        if i["number"] in in_cycle:
            reasons.append("dependency cycle " + " → ".join(f"#{n}" for n in in_cycle[i["number"]])
                           + f": remove a dependency from one of the `{V.depends_on}` lines")
        for d in sorted(dependencies(i["body"])):
            state, why = state_of.get(d, (None, None))
            if d != i["number"] and state == "closed" and why != "completed":
                reasons.append(f"#{d} (in `{V.depends_on}`) is closed as {(why or 'not completed').replace('_', ' ')}"
                               f": it will never be in main. Remove it from there, or reopen it "
                               "and close it as completed")
        if reasons:
            out.append((i["number"], "; ".join(reasons)))
    return out


def choose(issues, state_of, busy, admins):
    """issues: [{number, body, labels, labeler}]; state_of: {n: (state, reason)}.

    Returns (number_or_None, reason). Pure: no network, so it can be tested.
    """
    if busy:
        return None, "busy"
    everything = candidates(issues, state_of, admins)
    if not everything:
        return None, "no candidates"
    return everything[0], "chosen"


def areas_of(labels):
    """The areas (`area:<x>`) of an issue. Pure."""
    return {l[len(AREA_PREFIX):] for l in labels
            if l.startswith(AREA_PREFIX) and l[len(AREA_PREFIX):].strip()}


def choose_many(issues, state_of, free, admins, taken_areas=()):
    """Up to `free` issues to dispatch at once (RAIL_PARALLEL). Pure.

    `taken_areas`: areas of what is already in flight. A candidate sharing an `area:*` with that,
    or with another one chosen in this pass, waits; the next one without a clash takes its place.
    """
    labels = {i["number"]: i["labels"] for i in issues}
    taken, out = set(taken_areas), []
    for n in candidates(issues, state_of, admins):
        if len(out) >= max(free, 0):
            break
        areas = areas_of(labels[n])
        if areas & taken:
            continue
        taken |= areas
        out.append(n)
    return out


def stuck(pr, checks, with_automerge):
    """pr: {mergeable_state, auto_merge}; checks: [{name, status, conclusion}].

    Returns the reason why the PR will not merge on its own, or None. Pure.
    """
    if pr.get("mergeable_state") == "dirty":
        return "conflict with main"
    if any(c["status"] != "completed" for c in checks):
        return None  # something is still running: not stuck, just early
    reds = sorted({c["name"] for c in checks if c["conclusion"] in RED})
    if reds:
        return "red checks: " + ", ".join(reds)
    if with_automerge and not pr.get("auto_merge"):
        return "green checks but no auto-merge (the agent did not enable it)"
    return None


# `run-name` of the agent wrapper: run_title + issue (default "Agent #<issue>"). An `@claude`
# comment or an old wrapper does not carry it: that run cannot be attributed.
def issue_of_run(run):
    """Issue a run of the agent workflow belongs to (by its `display_title`), or None. Pure."""
    return V.issue_of_run_title(run.get("display_title"))


def attribute(runs):
    """(issues with a run in the list, number of unattributed runs). Pure."""
    attributed = [issue_of_run(r) for r in runs]
    return {n for n in attributed if n is not None}, attributed.count(None)


def in_doubt(n, live, unattributed):
    """Can issue `n` not be judged? Yes if it has a live run, or if a live run is attributed to
    nobody (it could be its own). With one run per repo this is "there is a run". Pure."""
    return n in live or unattributed > 0


def run_of(finished, n, slots):
    """Last finished run of issue `n`, or None. Pure. `finished` goes newest to oldest. With one
    slot an unattributed run also counts (only one issue is in flight); with more, a run of
    another issue or a doubtful one is not `n`'s."""
    for r in finished:
        if issue_of_run(r) == n:
            return r
    if slots == 1:
        return next((r for r in finished if issue_of_run(r) is None), None)
    return None


_RESCUE_MARK = re.compile(r"<!-- desarail:rescue pr=(\d+) sha=(\S+) -->")


def rescue_mark(pr, sha):
    """Hidden mark the queue leaves in the rescue comment. Pure."""
    return f"<!-- desarail:rescue pr={pr} sha={sha} -->"


def previous_rescues(comments, pr):
    """[(sha, created)] of the rescues of PR `pr` according to its issue comments, in order.
    Pure. Rescue again only if the last one pushed something (the sha changed) and the limit was
    not reached: batches that touch the same files make a PR clash more than once."""
    return [(m.group(2), c["created_at"]) for c in comments
            for m in _RESCUE_MARK.finditer(c.get("body") or "") if int(m.group(1)) == pr]


def rescuable(no_rescue, reason, checks):
    """Is a PR stuck because of `reason` rescued (agent relaunched on its branch)? Pure.

    Only a conflict with main or red checks. Not when RAIL_NO_RESCUE is true (stuck PRs wait for
    a human), not on a red `guards` check (size, touched tests, protected paths, red→green:
    rebasing does not fix those), nor on "green without auto-merge". The body block is another
    rule.
    """
    if no_rescue:
        return False
    if reason == "conflict with main":
        return True
    reds = {c["name"] for c in checks if c["conclusion"] in RED}
    return reason.startswith("red checks") and not any(_is_guards(name) for name in reds)


def issue_of_pr(pr):
    """Number N of the agent's PR for issue N (branch V.branch(N)), or None. Pure."""
    return V.issue_of_branch(pr["head"]["ref"])


def prs_to_judge(prs, open_issues):
    """`agent/issue-N` PRs the queue has to judge. Pure.

    Every PR that occupies the repo is judged: it is enough that its issue is still open and not
    `blocked` nor `paused`. `in-progress` is not required: a manual relaunch removes it while the
    PR is still open, and an unjudged PR would occupy the repo silently.
    """
    by_number = {i["number"]: {l["name"] for l in i["labels"]} for i in open_issues}
    return [p for p in prs
            if issue_of_pr(p) in by_number
            and not by_number[issue_of_pr(p)] & {BLOCKED, PAUSED}]


def prs_without_issue(prs, open_issues):
    """`agent/issue-N` PRs that occupy the repo but whose issue is closed or missing. Pure."""
    open_n = {i["number"] for i in open_issues}
    return [p for p in prs if issue_of_pr(p) is not None and issue_of_pr(p) not in open_n]


def _is_guards(name):
    return name == GUARDS_CHECK or name.startswith(GUARDS_CHECK + " /")


def has_guards(checks):
    """Does the PR already have the guards check run? Pure.

    In a reusable workflow the check is named `<wrapper job> / <reusable job>`. With it, the
    verdict on the body is the check's and the queue does not judge it: a red falls in `stuck`.
    """
    return any(_is_guards(c["name"]) for c in checks)


def pr_body_missing(body):
    """What the agent PR body lacks (list of texts; empty = complete). Pure.

    Requires the three headings with content under them. A `bug`'s red/green evidence is not
    asked of the body: the red-green check measures it and posts it on the PR.
    """
    body = body or ""
    lines = body.splitlines()
    missing = []
    for title in BODY_HEADINGS:
        key = title.casefold()
        idx = [k for k, l in enumerate(lines)
               if re.match(r"^\s*(?:#{1,6}\s*|\*\*|__)\s*" + re.escape(key) + r"\b", l.casefold())]
        if not idx:
            missing.append(f'heading "{title}"')
            continue
        rest = []
        for l in lines[idx[0] + 1:]:
            if re.match(r"^\s*#{1,6}\s", l):
                break
            rest.append(l)
        if not "".join(rest).strip():
            missing.append(f'content under "{title}"')
    return missing


def too_big(lines, files):
    """Why the PR is too big (used by `guards.py`), or None. Pure."""
    if lines > MAX_LINES or files > MAX_FILES:
        return f"{lines} lines in {files} files (limit {MAX_LINES} / {MAX_FILES})"
    return None


def orphaned(set_iso, now, grace=ORPHAN_GRACE):
    when = datetime.fromisoformat(set_iso.replace("Z", "+00:00"))
    return now - when > grace


def type_of(labels):
    """Task type from the `type:*` labels: (type, None), or (None, reason) if there is more than
    one. None = DEFAULT_TYPE. An unknown `type:` is ignored. Pure."""
    types = sorted({V.type_of_label(l) for l in labels} - {None})
    if len(types) > 1:
        return None, "a single type (it has " + ", ".join(f"`{V.type_label(t)}`" for t in types) + ")"
    return (types[0] if types else DEFAULT_TYPE), None


def resolve(task_type, env):
    """(model, max_turns) for the type, as strings ("" = do not pass the flag). Pure.

    Order: RAIL_<X>_<TYPE> > RAIL_<X> (a rescue also goes through RAIL_<X>_FIX). Empty or invalid
    (turns that are not an integer > 0) skips to the next level; with none, "". `env` already
    has repo > org merged by Actions.
    """
    def value(name, valid=lambda v: True):
        keys = [f"{name}_{task_type.upper()}"] + ([f"{name}_FIX"] if task_type == "rescue" else [])
        for key in (*keys, name):
            v = (env.get(key) or "").strip()
            if v and valid(v):
                return v
        return ""
    turns = value("RAIL_MAX_TURNS", lambda v: v.isascii() and v.isdigit() and int(v) > 0)
    return value("RAIL_MODEL"), str(int(turns)) if turns else ""


def rail_env(env):
    """env + the Actions variables in RAIL_VARS (JSON of `vars`); the direct env wins. Pure."""
    try:
        vars_ = json.loads(env.get("RAIL_VARS") or "{}")
    except ValueError:
        vars_ = {}
    if not isinstance(vars_, dict):
        vars_ = {}
    out = {k: v for k, v in vars_.items() if isinstance(v, str)}
    out.update(env)
    return out


def paused(env):
    """Only `RAIL_PAUSED=true` stops; missing, empty or any other value does not. Pure."""
    return (env.get("RAIL_PAUSED") or "").strip().lower() == "true"


def no_rescue(env):
    """Only `RAIL_NO_RESCUE=true` disables rescues. Pure."""
    return (env.get("RAIL_NO_RESCUE") or "").strip().lower() == "true"


def orphan_grace(env):
    """RAIL_ORPHAN_GRACE_MIN (minutes > 0); missing or invalid = the default. Pure."""
    try:
        minutes = float((env.get("RAIL_ORPHAN_GRACE_MIN") or "").strip())
    except ValueError:
        return ORPHAN_GRACE
    return timedelta(minutes=minutes) if minutes > 0 else ORPHAN_GRACE


def max_rescues(env):
    """RAIL_MAX_RESCUES (integer > 0); missing or invalid = the default. Pure."""
    try:
        n = int((env.get("RAIL_MAX_RESCUES") or "").strip())
    except ValueError:
        return MAX_RESCUES
    return n if n > 0 else MAX_RESCUES


def automerge(env):
    """Does the agent PR merge on its own? Only RAIL_AUTOMERGE=false says no. Pure."""
    return (env.get("RAIL_AUTOMERGE") or "").strip().lower() != "false"


# Locks that do not depend on a variable: a file in the repo, read from the default branch
# through the API (the agent's workspace could lack it; a PR touching .github/ is rejected by the
# guards). A misspelled or deleted RAIL_AUTOMERGE / RAIL_NO_RESCUE no longer turns them back on.
LOCK_DIR = ".github/desarail"
LOCKS = ("no-automerge", "no-rescue")


def read_locks(repo, get, ref=None):
    """{lock: "on" | "off" | "unreadable"} for LOCKS. `get(path)` returns parsed JSON or None.

    Only a listing that shows the file missing says "off": a failed read is "unreadable", which
    counts as on (fail closed). Listing the parent instead of fetching the file is what tells a
    404 from an API failure with a `get` that returns None for both.
    """
    q = f"?ref={ref}" if ref else ""
    parent = get(f"repos/{repo}/contents/.github{q}")
    if not isinstance(parent, list):
        return {name: "unreadable" for name in LOCKS}
    if not any(e.get("name") == "desarail" and e.get("type") == "dir" for e in parent):
        return {name: "off" for name in LOCKS}
    files = get(f"repos/{repo}/contents/{LOCK_DIR}{q}")
    if not isinstance(files, list):
        return {name: "unreadable" for name in LOCKS}
    names = {e.get("name") for e in files}
    return {name: "on" if name in names else "off" for name in LOCKS}


def locked(locks, name):
    """Is the lock on? Anything but a confirmed "off" is on. Pure."""
    return locks.get(name) != "off"


_PAUSE_IN_SUMMARY = re.compile(r"SUMMARY\b.*?\bpaused=(true|false)")


def pause_in_log(log):
    """Pause state a pass left in its SUMMARY line: True/False, or None if there is none. Pure."""
    states = _PAUSE_IN_SUMMARY.findall(log or "")
    return states[-1] == "true" if states else None


def turn_limit_cut(artifact):
    """Did the run end on the turn limit (RAIL_MAX_TURNS)? Pure.

    The final `result` of claude-execution-output.json has subtype `error_max_turns`.
    """
    try:
        return any(isinstance(m, dict) and m.get("type") == "result"
                   and m.get("subtype") == "error_max_turns"
                   for m in json.loads(artifact or "[]"))
    except (ValueError, TypeError):
        return False


def infra_cut(run, steps, artifact):
    """Did the run die with its runner (not because of the agent)? Pure.

    Observed shape: job `failure` with the agent step's conclusion null, no `result` and no
    artifact. steps: [{name, conclusion}] of the job. Without the step in view the artifact
    decides: no `result` means a cut. A job timeout leaves the step `cancelled`: not infra.
    """
    if run.get("conclusion") != "failure":
        return False
    agent = [s for s in steps if "claude-code-action" in (s.get("name") or "")]
    if agent:
        return agent[-1].get("conclusion") is None
    try:
        return not any(isinstance(m, dict) and m.get("type") == "result"
                       for m in json.loads(artifact or "[]"))
    except (ValueError, TypeError):
        return True


_INFRA_MARK = re.compile(r"<!-- desarail:infra run=(\d+) -->")


def infra_mark(run_id):
    """Hidden mark the queue leaves when relaunching after a dead runner. Pure."""
    return f"<!-- desarail:infra run={run_id} -->"


def relaunched_for_infra(comments):
    """Ids of the runs for which the queue already relaunched the issue (dead runner). Pure."""
    return {int(m.group(1)) for c in comments for m in _INFRA_MARK.finditer(c.get("body") or "")}


_PARTIAL_MARK = re.compile(r"<!-- desarail:partial run=(\d+) -->")


def partial_branch(n):
    """Branch where the agent workflow saves the work of a cut run. Pure."""
    return V.partial(n)


def partial_mark(run_id):
    """Hidden mark the queue leaves when relaunching from the partial work. Pure."""
    return f"<!-- desarail:partial run={run_id} -->"


def relaunched_for_partial(comments):
    """Ids of the cut runs for which the queue already relaunched from the partial branch. Pure."""
    return {int(m.group(1)) for c in comments for m in _PARTIAL_MARK.finditer(c.get("body") or "")}


def suffix(name):
    """`anthropic` -> `ANTHROPIC`, `my-proxy` -> `MY_PROXY` (suffix of RAIL_KEY_/RAIL_PROVIDER_). Pure."""
    return name.upper().replace("-", "_")


def providers(env):
    """RAIL_PROVIDERS as an ordered list without repeats; missing or without any valid name =
    the built-ins (`anthropic,oauth`); those without a secret are skipped with a reason. Pure."""
    out = []
    for p in (env.get("RAIL_PROVIDERS") or "").split(","):
        p = p.strip().lower()
        if _PROVIDER_NAME.fullmatch(p) and p not in out:
            out.append(p)
    return out or list(DEFAULT_PROVIDERS)


def provider_of(labels):
    """Name in the `provider:<name>` label (the first one), or None. Pure."""
    for l in sorted(labels):
        if l.startswith(PROVIDER_PREFIX) and _PROVIDER_NAME.fullmatch(l[len(PROVIDER_PREFIX):]):
            return l[len(PROVIDER_PREFIX):]
    return None


def provider_in_log(log):
    """Provider a run used (line printed by the provider action); without it, the unmetered
    provider (the signature of a usage-limit cut is that of a subscription limit). Pure."""
    found = _CHOSEN.findall(log or "")
    return found[-1] if found else DEFAULT_UNMETERED


def monthly_cap(name, env):
    """Monthly USD cap of the provider, or None if it has none. Pure.

    `oauth` without a variable = no cap. Every other one without a variable (or invalid, or
    negative) = 0: "not used" until someone sets a cap.
    """
    raw = (env.get(f"RAIL_MONTHLY_CAP_USD_{suffix(name)}") or "").strip()
    if not raw and name == DEFAULT_UNMETERED:
        return None
    try:
        cap = float(raw)
    except ValueError:
        return 0.0
    return cap if cap > 0 else 0.0


def key_for(name, secrets):
    """Name of the secret with the provider's credential, or None if there is none. Pure.

    `secrets`: names of the secrets that are set (None = unknown: only `oauth` is assumed, as
    nothing metered may be used blind).
    """
    if secrets is None:
        return BUILT_IN_SECRET[DEFAULT_UNMETERED] if name == DEFAULT_UNMETERED else None
    for candidate in (f"RAIL_KEY_{suffix(name)}", BUILT_IN_SECRET.get(name)):
        if candidate and candidate in secrets:
            return candidate
    return None


def base_url_for(name, env):
    """Provider URL if the variable `RAIL_PROVIDER_<SUFFIX>_URL` sets it, otherwise ""."""
    return (env.get(f"RAIL_PROVIDER_{suffix(name)}_URL") or "").strip()


def available(name, env, secrets):
    """None if the provider can be used; otherwise the reason (for the log). Pure.

    Does not look at exhaustion or spend: `choose_provider` adds that.
    """
    suf = suffix(name)
    if not key_for(name, secrets):
        expected = BUILT_IN_SECRET.get(name) or f"RAIL_KEY_{suf}"
        return f"no secret ({expected})"
    if name not in BUILT_IN and not base_url_for(name, env):
        return f"no URL (RAIL_PROVIDER_{suf}_URL)"
    cap = monthly_cap(name, env)
    if cap is not None and cap <= 0:
        return f"cap 0 (RAIL_MONTHLY_CAP_USD_{suf} unset or 0): not used"
    return None


def choose_provider(order, env, secrets, exhausted, spend_of):
    """First provider of `order` that can be used. Returns (name|None, notes, until). Pure.

    exhausted: {name: reset datetime} (only those still exhausted); spend_of(name) -> USD of the
    month or None if it could not be read (a metered provider without readable spend is not
    used: the safe direction is not to spend). `until` = the nearest reset among the exhausted
    ones, or None if none was skipped for quota.
    """
    notes, resets = [], []
    for p in order:
        if p in exhausted:
            resets.append(exhausted[p])
            notes.append(f"{p}: exhausted until {exhausted[p].strftime('%H:%MZ')}")
            continue
        reason = available(p, env, secrets)
        if reason:
            notes.append(f"{p}: {reason}")
            continue
        cap = monthly_cap(p, env)
        if cap is not None:
            spent = spend_of(p)
            if spent is None:
                notes.append(f"{p}: could not read this month's spend, not used")
                continue
            if spent >= cap:
                notes.append(f"{p}: spent USD {spent:.2f} of {cap:.2f} this month across the owner's repos, skipped")
                continue
        return p, notes, None
    return None, notes, min(resets) if resets else None


def quota_threshold(name, env):
    """RAIL_QUOTA_THRESHOLD_<SUFFIX> as a fraction in (0, 1]; missing or invalid = 1 (only the
    100 % cut). Pure."""
    try:
        u = float((env.get(f"RAIL_QUOTA_THRESHOLD_{suffix(name)}") or "").strip())
    except ValueError:
        return 1.0
    return u if 0 < u <= 1 else 1.0


def provider_from_artifacts(names):
    """Provider of a run by its artifacts: `desarail-cost-<prov>-…` is uploaded only by a metered
    run, so without it the run was unmetered. Pure."""
    for name in names:
        m = _COST_ARTIFACT.match(name)
        if m:
            return m.group(1)
    return DEFAULT_UNMETERED


def _epoch(v):
    """`resetsAt` (epoch in s, or ms if large) as a UTC datetime, or None. Pure."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return datetime.fromtimestamp(v / 1000 if v > 1e12 else v, timezone.utc)


def _windows(unified):
    """{"5h"|"7d": (utilization, reset|None)} of an `unifiedWindows`; windows without a numeric
    utilization do not count. None if nothing is left. Pure."""
    out = {}
    for short, key in (("5h", "five_hour"), ("7d", "seven_day")):
        w = (unified or {}).get(key) if isinstance(unified, dict) else None
        u = w.get("utilization") if isinstance(w, dict) else None
        if isinstance(u, (int, float)) and not isinstance(u, bool):
            out[short] = (float(u), _epoch(w.get("resetsAt")))
    return out or None


def quota_from_execution(text):
    """Quota windows of the LAST `rate_limit_event` with `unifiedWindows` in
    claude-execution-output.json, or None. Pure."""
    try:
        messages = json.loads(text or "[]")
    except (ValueError, TypeError):
        return None
    quota = None
    for msg in messages if isinstance(messages, list) else []:
        if isinstance(msg, dict) and msg.get("type") == "rate_limit_event":
            info = msg.get("rate_limit_info")
            v = _windows(info.get("unifiedWindows")) if isinstance(info, dict) else None
            quota = v or quota
    return quota


_LOG_PREFIX = re.compile(r"(?m)^[^\t\n]*\t[^\t\n]*\t\S+Z ?")
_LOG_WINDOW = re.compile(r'"(five_hour|seven_day)"\s*:\s*\{([^{}]*)\}')


def quota_from_log(log):
    """Best effort when there is no artifact: the windows of the last occurrence in the log (the
    JSON is multi-line and every line has the `job\\tstep\\t<date>Z` prefix). None if none. Pure."""
    text = _LOG_PREFIX.sub("", log or "")
    seen = {}
    for key, body in _LOG_WINDOW.findall(text):
        u = re.search(r'"utilization"\s*:\s*([0-9.]+)', body)
        r = re.search(r'"resetsAt"\s*:\s*(\d+)', body)
        if u:
            try:
                seen[key] = {"utilization": float(u.group(1)),
                             **({"resetsAt": int(r.group(1))} if r else {})}
            except ValueError:
                continue
    return _windows(seen)


def _clock(t, now):
    return t.strftime("%H:%MZ") if t - now < timedelta(hours=24) else t.strftime("%d/%m %H:%MZ")


def exhausted_by_threshold(name, quota, threshold, now):
    """(until|None, log line). Pure.

    The provider counts as exhausted if any window has utilization >= threshold and a future
    reset; until that window's reset (if both crossed, the later one). Without data (`quota`
    None) it does not apply: the queue never stops for being unable to read.
    """
    if not quota:
        return None, f"quota {name}: no readable data (threshold {threshold:g}) => threshold not applied"
    parts = " / ".join(f"{v} {quota[v][0]:.2f}" if v in quota else f"{v} ?" for v in ("5h", "7d"))
    crossed = [r for u, r in quota.values() if u >= threshold and r and r > now]
    until = max(crossed) if crossed else None
    end = f"exhausted until {_clock(until, now)}" if until else "available"
    return until, f"quota {name}: {parts} (threshold {threshold:g}) => {end}"


def spend_from_artifacts(names):
    """{provider: USD} summing the `desarail-cost-*` artifacts. An `na` (metered run without a
    readable cost) leaves the provider at None: its spend is unknown. Pure."""
    spend = {}
    for name in names:
        m = _COST_ARTIFACT.match(name)
        if not m:
            continue
        prov, cost = m.groups()
        if cost == "na" or spend.get(prov, 0.0) is None:
            spend[prov] = None
        else:
            spend[prov] = spend.get(prov, 0.0) + float(cost)
    return spend


def month_spend(repo, now, run=subprocess.run, env=None):
    """This month's (UTC) spend per provider of ONE repo from its `desarail-cost-*` artifacts, or
    None if they could not be listed (nothing metered is used). A provider without artifacts
    spent 0."""
    r = run(["gh", "api", "--paginate", "--slurp", f"repos/{repo}/actions/artifacts?per_page=100"],
            capture_output=True, text=True, env=env)
    if r.returncode != 0:
        return None
    try:
        month = now.strftime("%Y-%m")
        return spend_from_artifacts(
            a["name"] for page in json.loads(r.stdout or "[]") for a in page["artifacts"]
            if not a.get("expired") and (a.get("created_at") or "").startswith(month))
    except (ValueError, KeyError, TypeError):
        return None


def sum_spend(by_repo):
    """({provider: USD|None}, [repos that failed]) from {repo: month_spend(repo) | None}. Pure.
    A provider at None in any repo (metered run without a readable cost) stays None."""
    total, failed = {}, []
    for repo, s in by_repo.items():
        if s is None:
            failed.append(repo)
            continue
        for prov, usd in s.items():
            before = total.get(prov, 0.0)
            total[prov] = None if usd is None or before is None else before + usd
    return total, failed


def owner_repos(owner, run=subprocess.run, env=None):
    """Names of the non-archived repos of `owner` (organization or user), or None.

    An organization lists all its repos; for a user account, `orgs/` fails and the token's own
    repos are listed instead (`users/<u>/repos` would only show public ones), filtered by owner.
    """
    def read(path):
        r = run(["gh", "api", "--paginate", "--slurp", path], capture_output=True, text=True, env=env)
        if r.returncode != 0:
            return None
        try:
            return [x for page in json.loads(r.stdout or "[]") for x in page]
        except (ValueError, TypeError):
            return None
    try:
        repos = read(f"orgs/{owner}/repos?type=all&per_page=100")
        if repos is None:
            repos = read("user/repos?affiliation=owner&per_page=100")
            if repos is None:
                return None
            repos = [x for x in repos if ((x.get("owner") or {}).get("login") or "").lower() == owner.lower()]
        return sorted(x["name"] for x in repos if not x.get("archived"))
    except (KeyError, TypeError, AttributeError):
        return None


def owner_spend(owner, now, token, run=subprocess.run):
    """This month's (UTC) spend per provider summed over ALL the owner's repos: ({provider:
    USD|None}, [repos that failed]). `github.token` only sees its own repo, so this lists and
    reads with `token` (read-only). Without a token, or if the repos cannot be listed, returns
    (None, [reason]): the metered provider is not used."""
    if not token:
        return None, ["no RAIL_SPEND_TOKEN secret"]
    env = {**os.environ, "GH_TOKEN": token}
    repos = owner_repos(owner, run, env)
    if repos is None:
        return None, [f"repo list of {owner}"]
    return sum_spend({x: month_spend(f"{owner}/{x}", now, run, env) for x in repos})


def owner_quota(owner, repo, name, now, token, run=subprocess.run, max_runs=20, workflow=AGENT_WORKFLOW):
    """Quota windows of the last finished run with `name` across ALL the owner's repos, or None if
    there is no readable data. With RAIL_SPEND_TOKEN it reads every repo; without it, only `repo`
    (what `github.token` sees). The quota comes from the transcript and, if missing, the log.
    `workflow`: this repo's agent wrapper name, assumed for the owner's other repos too."""
    env = {**os.environ, "GH_TOKEN": token} if token else None

    def read(*args):
        r = run(["gh", *args], capture_output=True, text=True, env=env)
        return r.stdout if r.returncode == 0 else None

    def json_of(*args):
        try:
            return json.loads(read("api", *args) or "null")
        except ValueError:
            return None

    repos = (owner_repos(owner, run, env) or []) if token else [repo.split("/")[1]]
    runs = []
    for x in repos:
        found = (json_of(f"repos/{owner}/{x}/actions/workflows/{workflow}/runs?status=completed&per_page=10")
                 or {}).get("workflow_runs") or []
        runs += [(r["updated_at"], f"{owner}/{x}", r["id"]) for r in found
                 if r.get("conclusion") not in ("skipped", "cancelled")
                 and now - iso(r["updated_at"]) <= timedelta(days=7)]
    for _, rep, run_id in sorted(runs, reverse=True)[:max_runs]:
        arts = [a for a in (json_of(f"repos/{rep}/actions/runs/{run_id}/artifacts?per_page=100")
                            or {}).get("artifacts") or [] if not a.get("expired")]
        if provider_from_artifacts(a["name"] for a in arts) != name:
            continue
        transcript = next((a["name"] for a in arts if a["name"].startswith("transcript-")), None)
        if transcript:
            with tempfile.TemporaryDirectory() as d:
                read("run", "download", str(run_id), "-R", rep, "-n", transcript, "-D", d)
                for root, _, names in os.walk(d):
                    if "claude-execution-output.json" in names:
                        with open(os.path.join(root, "claude-execution-output.json")) as f:
                            quota = quota_from_execution(f.read())
                        if quota:
                            return quota
        return quota_from_log(read("run", "view", str(run_id), "-R", rep, "--log"))
    return None


NOT_REQUIRED = "the `guards` check is not a required status check on the default branch"


def preflight(rules, rulesets, bot_id, app_id=None):
    """Why auto-merge is not safe on the default branch, or None. Pure. Fail closed.

    rules: list from `repos/{repo}/rules/branches/{branch}` (None = the call failed).
    rulesets: [ruleset JSON from `repos/{repo}/rulesets/{id}`] that could be read (bypass actors
    are only returned to tokens allowed to see them; unreadable ones are skipped).
    bot_id: numeric id of RAIL_BOT; None if RAIL_BOT is not set; False if it is set but its id
    could not be read (refuses: the bypass check cannot be done).
    app_id: when RAIL_BOT is a GitHub App (`<slug>[bot]`), the App's id: rulesets list an App as
    an `Integration` bypass actor, not as a User. None = not an App; False = unreadable, which
    refuses only if some ruleset has an Integration bypass actor (a private App's `apps/{slug}`
    is 404 to the queue and to the admin's `gh`; with no Integration actor there is nothing to match).

    Auto-merge only waits for the checks the branch REQUIRES: if `guards` is not required, an
    agent PR merges green without ever being judged. A bot that can bypass the rules can merge
    around them.
    """
    if rules is None:
        return "could not read the default branch rules"
    required = [c.get("context") or ""
                for r in rules if isinstance(r, dict) and r.get("type") == "required_status_checks"
                for c in ((r.get("parameters") or {}).get("required_status_checks") or [])]
    if not any(_is_guards(c) for c in required):
        return f"{NOT_REQUIRED} (required: {', '.join(required) or 'none'})"
    if bot_id is False:
        return "could not read the account id of RAIL_BOT (to check the ruleset bypass list)"
    integrations = sorted({a.get("actor_id") for rs in rulesets for a in (rs.get("bypass_actors") or [])
                           if a.get("actor_type") == "Integration"})
    if app_id is False and integrations:
        return ("could not read the id of the GitHub App behind RAIL_BOT, so it cannot be told apart "
                f"from the App bypass actors {integrations} of the rulesets")
    bypassers = {("User", bot_id)} if bot_id is not None else set()
    if app_id is not None:
        bypassers.add(("Integration", app_id))
    for rs in rulesets:
        for actor in (rs.get("bypass_actors") or []):
            if (actor.get("actor_type"), actor.get("actor_id")) in bypassers:
                return f"RAIL_BOT is a bypass actor of ruleset {rs.get('name') or rs.get('id')}"
    return None


def gh_get(path):
    """GET through `gh api`; None on any failure (callers fail closed on None)."""
    r = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if r.returncode != 0:
        return None
    try:
        return json.loads(r.stdout or "null")
    except ValueError:
        return None


def read_preflight(repo, bot, get=gh_get):
    """Reads what `preflight` needs. Any failure of the rules call returns rules=None.
    Shared with scripts/doctor.py: one implementation of "is auto-merge safe here?"."""
    info = get(f"repos/{repo}")
    branch = (info or {}).get("default_branch") if isinstance(info, dict) else None
    rules = get(f"repos/{repo}/rules/branches/{branch}") if branch else None
    if not isinstance(rules, list):
        rules = None
    rulesets = []
    for rid in sorted({r.get("ruleset_id") for r in rules or [] if isinstance(r, dict) and r.get("ruleset_id")}):
        rs = get(f"repos/{repo}/rulesets/{rid}")
        if isinstance(rs, dict):
            rulesets.append(rs)
    user = get(f"users/{bot}") if bot else None
    bot_id = (user.get("id") if isinstance(user, dict) else None) or (False if bot else None)
    app_id = None
    if bot.endswith("[bot]"):
        app = get(f"apps/{bot[:-len('[bot]')]}")
        app_id = (app.get("id") if isinstance(app, dict) else None) or False
    return rules, rulesets, bot_id, app_id


def secret_names(env):
    """Names of the secrets that are set (RAIL_SECRET_NAMES, comma-separated), or None if the
    variable does not exist (the caller did not pass them). Pure."""
    if env.get("RAIL_SECRET_NAMES") is None:
        return None
    return {s.strip() for s in env["RAIL_SECRET_NAMES"].split(",") if s.strip()}


def parallel(env):
    """RAIL_PARALLEL (integer >= 1); missing or invalid = 1. Pure."""
    v = (env.get("RAIL_PARALLEL") or "").strip()
    return int(v) if v.isascii() and v.isdigit() and int(v) >= 1 else 1


def branch_exists(repo, branch):
    """Does the branch exist? A `gh api` 404 also prints JSON (with `message`): look at `name`."""
    try:
        return json.loads(gh("api", f"repos/{repo}/branches/{branch}", check=False) or "{}").get("name") == branch
    except ValueError:
        return False


def gh(*args, check=True):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        sys.exit(f"gh {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def api(path):
    return json.loads(gh("api", "--paginate", "--slurp", path) or "[]")


def iso(t):
    return datetime.fromisoformat(t.replace("Z", "+00:00"))


def artifact_of(repo, run_id):
    """Text of claude-execution-output.json from the `transcript-*-run-ID` artifact, or None."""
    arts = [a for page in api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")
            for a in page["artifacts"]
            if a["name"].startswith("transcript-") and a["name"].endswith(f"-run-{run_id}")]
    if not arts:
        return None
    with tempfile.TemporaryDirectory() as d:
        gh("run", "download", str(run_id), "-R", repo, "-n", arts[0]["name"], "-D", d, check=False)
        for root, _, names in os.walk(d):
            if "claude-execution-output.json" in names:
                with open(os.path.join(root, "claude-execution-output.json")) as f:
                    return f.read()
    return None


def steps_of(repo, run_id):
    """[{name, conclusion}] of the steps of the run's jobs."""
    return [s for page in api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
            for j in page["jobs"] for s in j.get("steps") or []]


def previous_pause(repo, workflow=QUEUE_WORKFLOW):
    """Pause state of the previous pass (the last successful one that is not this one), or None."""
    current = os.environ.get("GITHUB_RUN_ID")
    runs = [r for page in api(f"repos/{repo}/actions/workflows/{workflow}/runs?status=success&per_page=10")
            for r in page["workflow_runs"] if str(r["id"]) != current]
    if not runs:
        return None
    return pause_in_log(gh("run", "view", str(runs[0]["id"]), "-R", repo, "--log", check=False))


def main():
    dry = "--dry-run" in sys.argv
    repo = os.environ["GITHUB_REPOSITORY"]
    name = repo.split("/")[1]
    owner = repo.split("/")[0]
    envr = rail_env(os.environ)
    grace = orphan_grace(envr)
    admins = allowed_labelers(envr)
    agent_wf, queue_wf = agent_workflow(envr), queue_workflow(envr)
    if agent_wf is None or queue_wf is None:
        print("::error::RAIL_AGENT_WORKFLOW / RAIL_QUEUE_WORKFLOW must be a bare workflow file name "
              f"like rail-agent.yml (got {envr.get('RAIL_AGENT_WORKFLOW')!r} / {envr.get('RAIL_QUEUE_WORKFLOW')!r})")
        print(f"SUMMARY paused=true decision=bad workflow name dry_run={dry}")
        return

    # Kill switch: before reading or touching anything. `agent` issues stay where they are.
    if paused(envr):
        print(f"SUMMARY paused=true decision=queue paused (RAIL_PAUSED=true) dry_run={dry}")
        if not dry and previous_pause(repo, queue_wf) is False:
            notify(f"{name} paused", f"{repo}: RAIL_PAUSED=true. The queue does not dispatch until resumed.", repo)
        return
    locks = read_locks(repo, gh_get)
    for name, state in locks.items():
        if state != "off":
            print(f"::notice::{LOCK_DIR}/{name}: {state} (counts as on)")
    with_automerge = automerge(envr) and not locked(locks, "no-automerge")
    rescue_off = no_rescue(envr) or locked(locks, "no-rescue")
    # Preflight (fail closed): with auto-merge on, refuse to touch anything unless the default
    # branch requires the guards check and the bot cannot bypass the rules. Reported like a
    # pause, so it notifies once on refusal and once when fixed.
    if with_automerge:
        refusal = preflight(*read_preflight(repo, (envr.get("RAIL_BOT") or "").strip()))
        if refusal:
            print(f"::error::preflight refused: {refusal}. Set it up as in docs/setup.md, or set "
                  f"RAIL_AUTOMERGE=false (or add {LOCK_DIR}/no-automerge) so a human merges.")
            print(f"SUMMARY paused=true decision=preflight refused dry_run={dry}")
            if not dry and previous_pause(repo, queue_wf) is False:
                notify(f"{name}: queue refused to run", f"{repo}: {refusal}.", repo)
            return
    resumes = not dry and previous_pause(repo, queue_wf) is True
    if not admins:
        print(f"::warning::RAIL_ADMINS is empty (or only lists RAIL_BOT): no `{AGENT}` label counts, "
              "nothing will be dispatched")

    every = [r for page in api(f"repos/{repo}/actions/workflows/{agent_wf}/runs?per_page=50")
             for r in page["workflow_runs"]]
    runs = [r for r in every
            if r["status"] in ("queued", "in_progress", "waiting", "pending", "requested")]
    prs = [p for page in api(f"repos/{repo}/pulls?state=open&per_page=100") for p in page
           if p["head"]["ref"].startswith(BRANCH_PREFIX)]

    open_issues = [i for page in api(f"repos/{repo}/issues?state=open&per_page=100") for i in page
                   if "pull_request" not in i]

    now = datetime.now(timezone.utc)

    blocked = set()

    def block(n, title, reason, comment):
        # comments are read before commenting: the last one has to be the agent's
        before = [c for page in api(f"repos/{repo}/issues/{n}/comments?per_page=100")
                  for c in page]
        gh("issue", "edit", str(n), "-R", repo,
           "--remove-label", IN_PROGRESS, "--add-label", BLOCKED)
        gh("issue", "comment", str(n), "-R", repo, "--body", comment)
        blocked.add(n)
        alert(repo, n, title, before[-1]["body"] if before else None, reason)

    # Usage-limit cut: the limit belongs to ONE provider, it is not a failure of the agent. `cut`
    # looks only at the last real finished run (the `skipped`/`cancelled` ones are created by
    # every comment and hide the real one), and only if it failed (the log is not downloaded
    # when it went fine). The recent failures are also read to know which providers are still
    # exhausted: a successful relaunch with the next provider must not bring back the one that
    # was exhausted.
    cut = pause_until = None
    cuts_by_run = {}  # run id -> (reset, provider) of the runs that were a cut
    cuts = 0
    exhausted = {}
    consecutive = True
    finished = [r for r in every if r["status"] == "completed"
                and r["conclusion"] not in ("skipped", "cancelled")]
    for k, r in enumerate(finished[:MAX_CUTS]):
        if r["conclusion"] != "failure" or (k and now - iso(r["updated_at"]) > EXHAUSTED_WINDOW):
            consecutive = False
            continue
        log = gh("run", "view", str(r["id"]), "-R", repo, "--log", check=False)
        if not is_cut(log):
            consecutive = False
            continue
        cut_end = quota_cut(log, iso(r["updated_at"]), artifact_of(repo, r["id"]))
        cut_provider = provider_in_log(log)
        cuts_by_run[r["id"]] = (cut_end, cut_provider)
        if cut_end > now:
            exhausted[cut_provider] = max(exhausted.get(cut_provider, cut_end), cut_end)
        if k == 0:
            cut = cut_end
            pause_until = cut_end if cut_end > now else None
        if consecutive:
            cuts += 1

    # Provider to dispatch with: the first of RAIL_PROVIDERS that is not exhausted. The month's
    # spend is read only when needed (a metered provider with a cap gets its turn).
    order = providers(envr)
    # Quota threshold: above RAIL_QUOTA_THRESHOLD_<SUFFIX> the provider counts as exhausted until
    # the window resets, like a cut. Only read when a threshold < 1 is set.
    quota_lines = []
    for p in order:
        threshold = quota_threshold(p, envr)
        if threshold >= 1:
            continue
        try:
            quota = owner_quota(owner, repo, p, now, os.environ.get("RAIL_SPEND_TOKEN"), workflow=agent_wf)
        except (OSError, KeyError, TypeError, ValueError, AttributeError) as e:
            print(f"quota {p}: could not read ({e!r})")  # never stop the queue for being unable to read
            quota = None
        until, line = exhausted_by_threshold(p, quota, threshold, now)
        quota_lines.append(line)
        if until:
            exhausted[p] = max(exhausted.get(p, until), until)
    spend = []

    def spend_of(provider_name):
        if not spend:
            spend.append(owner_spend(owner, now, os.environ.get("RAIL_SPEND_TOKEN")))
            if spend[0][1]:
                print(f"owner spend: could not read {', '.join(spend[0][1])}")
        total, failed = spend[0]
        if failed or total is None:
            return None  # one unreadable repo = unknown spend
        amount = total.get(provider_name, 0.0)
        print(f"owner spend on {provider_name}: " + (f"USD {amount:.2f}" if amount is not None else "unreadable"))
        return amount

    provider, provider_notes, provider_reset = choose_provider(
        order, envr, secret_names(os.environ), exhausted, spend_of)
    for note in provider_notes:
        print(f"provider {note}")
    pause_until = provider_reset if provider is None and provider_reset else None
    reset_clock = (pause_until or cut).strftime("%H:%MZ") if (pause_until or cut) else None

    # orphaned in-progress: no live run nor open PR => blocked (never relaunched on its own)
    open_branches = {p["head"]["ref"] for p in prs}
    released = set()
    turn_cuts = {}  # run id -> did it hit the turn limit? read once, when needed
    transcripts = {}  # run id -> claude-execution-output.json (or None)
    live, unattributed = attribute(runs)
    slots = parallel(envr)
    for i in open_issues:
        labels = {l["name"] for l in i["labels"]}
        # `paused` belongs to a human: the queue does not label nor comment it.
        if (IN_PROGRESS not in labels or PAUSED in labels or in_doubt(i["number"], live, unattributed)
                or V.branch(i["number"]) in open_branches):
            continue
        set_events = [e for page in api(f"repos/{repo}/issues/{i['number']}/events?per_page=100")
                      for e in page if e["event"] == "labeled" and e["label"]["name"] == IN_PROGRESS]
        if set_events and not orphaned(set_events[-1]["created_at"], datetime.now(timezone.utc), grace):
            continue
        released.add(i["number"])
        # Quota and turns are judged on the last run of THIS issue, not the repo's.
        own = run_of(finished, i["number"], slots)
        own_cut = cuts_by_run.get(own["id"]) if own else None
        if own_cut and cuts >= MAX_CUTS:
            print(f"#{i['number']}: {cuts} consecutive cuts => blocked")
            if not dry:
                block(i["number"], i["title"], f"{cuts} consecutive cuts: usage limit or credential",
                      f"The queue marked it `{BLOCKED}`: {cuts} consecutive cuts (1 turn, USD 0): "
                      "usage limit or expired credential. Check the credential; to relaunch, "
                      f"remove `{BLOCKED}`.")
            continue
        if own_cut:
            cut_clock = (pause_until or own_cut[0]).strftime("%H:%MZ")
            if provider:
                print(f"#{i['number']}: run cut by the usage limit of {own_cut[1]} => relaunched with {provider}")
                text = f"Usage limit of `{own_cut[1]}` reached, relaunching with `{provider}`."
            else:
                print(f"#{i['number']}: run cut by the usage limit => relaunched at {cut_clock}")
                text = f"Usage limit reached, relaunching at {cut_clock}."
            if not dry:
                gh("issue", "edit", str(i["number"]), "-R", repo, "--remove-label", IN_PROGRESS)
                gh("issue", "comment", str(i["number"]), "-R", repo, "--body", text)
            continue
        if own and own["id"] not in turn_cuts:
            transcripts[own["id"]] = artifact_of(repo, own["id"])
            turn_cuts[own["id"]] = turn_limit_cut(transcripts[own["id"]])
        if own and turn_cuts[own["id"]]:
            print(f"#{i['number']}: run cut by the turn limit => blocked")
            if not dry:
                block(i["number"], i["title"], "reached the turn limit (RAIL_MAX_TURNS)",
                      f"The queue marked it `{BLOCKED}`: the run reached the turn limit "
                      "(`RAIL_MAX_TURNS`) and ended without a PR. Split the issue into smaller "
                      f"steps or raise the limit; to relaunch, remove `{BLOCKED}`.")
            continue
        # Dead runner: not a failure of the agent. Relaunch once; if the issue's previous run was
        # also a relaunched cut, that is two in a row => blocked.
        if (own and own["conclusion"] == "failure"
                and infra_cut(own, steps_of(repo, own["id"]), transcripts[own["id"]])):
            comments = [c for page in api(f"repos/{repo}/issues/{i['number']}/comments?per_page=100")
                        for c in page]
            rest = finished[finished.index(own) + 1:]
            previous = run_of(rest, i["number"], slots)
            if previous and previous["id"] in relaunched_for_infra(comments):
                print(f"#{i['number']}: runner died twice in a row => blocked")
                if not dry:
                    block(i["number"], i["title"], "runner died twice in a row",
                          f"The queue marked it `{BLOCKED}`: the runner died twice in a row "
                          f"(runs {previous['id']} and {own['id']}): check the runners. "
                          f"To relaunch, remove `{BLOCKED}`.")
                continue
            print(f"#{i['number']}: runner died in run {own['id']} => relaunched")
            if not dry:
                gh("issue", "edit", str(i["number"]), "-R", repo, "--remove-label", IN_PROGRESS)
                gh("issue", "comment", str(i["number"]), "-R", repo, "--body",
                   f"The runner died in run {own['id']} (the agent step has no conclusion): not a "
                   "failure of the agent, relaunching once. If it dies again the issue becomes "
                   f"`{BLOCKED}`.\n" + infra_mark(own["id"]))
            continue
        # Cut with work in progress (job timeout, cancellation or agent error): the agent
        # workflow saved it in agent-partial/issue-N. Relaunch once to continue from there instead
        # of losing the run; if the previous run was already a continuation, that is two cuts in
        # a row => blocked. `finished` excludes cancelled runs (a second event cancels within
        # minutes); a timeout is one.
        closed_runs = [r for r in every if r["status"] == "completed" and r["conclusion"] != "skipped"]
        last = run_of(closed_runs, i["number"], slots)
        if last and last["conclusion"] in ("cancelled", "failure") and branch_exists(repo, partial_branch(i["number"])):
            own = last
            comments = [c for page in api(f"repos/{repo}/issues/{i['number']}/comments?per_page=100")
                        for c in page]
            previous = run_of(closed_runs[closed_runs.index(own) + 1:], i["number"], slots)
            if previous and previous["id"] in relaunched_for_partial(comments):
                print(f"#{i['number']}: cut twice in a row with work in progress => blocked")
                if not dry:
                    block(i["number"], i["title"], "cut twice in a row",
                          f"The queue marked it `{BLOCKED}`: runs {previous['id']} and "
                          f"{own['id']} were cut without a PR. The work done is on branch "
                          f"`{partial_branch(i['number'])}`. Split the issue or raise "
                          f"`RAIL_TIMEOUT_MIN`; to relaunch, remove `{BLOCKED}`.")
                continue
            print(f"#{i['number']}: run {own['id']} cut with work in progress => relaunched")
            if not dry:
                gh("issue", "edit", str(i["number"]), "-R", repo, "--remove-label", IN_PROGRESS)
                gh("issue", "comment", str(i["number"]), "-R", repo, "--body",
                   f"Run {own['id']} was cut without a PR ({own['conclusion']}). The work done is "
                   f"on `{partial_branch(i['number'])}`: relaunching once to continue from there. "
                   f"If it is cut again the issue becomes `{BLOCKED}`.\n" + partial_mark(own["id"]))
            continue
        print(f"#{i['number']}: in-progress without a run nor an open PR => blocked")
        if not dry:
            block(i["number"], i["title"], "ended without a PR (or PR closed without merge)",
                  f"The queue marked it `{BLOCKED}`: the run ended without an open PR "
                  "(or the PR was closed without merge). Read the agent's last comment; "
                  f"to relaunch, remove `{BLOCKED}`.")

    # Stuck agent PR: without this, a red PR with auto-merge occupies the repo forever and the
    # queue only says `busy`. With a live run it is not judged: it may be an `@claude` fixing it.
    for p in prs_without_issue(prs, open_issues):
        print(f"::warning::PR #{p['number']} ({p['head']['ref']}) occupies the repo but its issue "
              "is closed or missing: the queue does not judge it")
    # Rescues also take slots: several rebasing at once on the same main clash again with each
    # other as soon as the first one merges.
    free_for_rescue = slots - len(runs)
    if locked(locks, "no-automerge"):
        # The lock also undoes an auto-merge enabled before it was added (or by hand).
        for p in prs:
            if p.get("auto_merge"):
                print(f"PR #{p['number']}: auto-merge on with {LOCK_DIR}/no-automerge => disabled")
                if not dry:
                    gh("pr", "merge", str(p["number"]), "-R", repo, "--disable-auto", check=False)
    for p in prs_to_judge(prs, open_issues):
        n = issue_of_pr(p)
        if in_doubt(n, live, unattributed):
            continue
        pr = json.loads(gh("api", f"repos/{repo}/pulls/{p['number']}"))
        checks = [c for page in api(f"repos/{repo}/commits/{pr['head']['sha']}/check-runs?per_page=100")
                  for c in page["check_runs"]]
        pr_issue = next((i for i in open_issues if i["number"] == n), {})
        # With the guards check in place, it already judged the body (and a red makes the PR
        # `stuck` below); without it (repo without the guards wrapper yet) it is judged here.
        missing = [] if has_guards(checks) else pr_body_missing(pr.get("body"))
        if missing:
            text = ", ".join(missing)
            print(f"#{n}: PR #{p['number']} without the mandatory block ({text}) => blocked")
            released.add(n)
            if not dry:
                gh("pr", "merge", str(p["number"]), "-R", repo, "--disable-auto", check=False)
                gh("pr", "comment", str(p["number"]), "-R", repo, "--body",
                   f"The queue disabled auto-merge: the PR lacks {text}. Complete the body with "
                   "\"What changes\", \"Out of scope\" and \"What I did NOT do\". A PR that does not "
                   "say what it left out does not merge on its own.")
                block(n, pr_issue.get("title", ""), f"PR #{p['number']} without the block: {text}",
                      f"The queue marked it `{BLOCKED}`: PR #{p['number']} lacks the mandatory "
                      f"block ({text}). Auto-merge was disabled; complete the body and remove "
                      f"`{BLOCKED}`.")
            continue
        reason = stuck(pr, checks, with_automerge)
        if not reason:
            continue
        if rescuable(rescue_off, reason, checks):
            before = previous_rescues(
                [c for page in api(f"repos/{repo}/issues/{n}/comments?per_page=100") for c in page],
                p["number"])
            if before and now - iso(before[-1][1]) < grace:
                continue  # just rescued: the run may not be in the API yet
            limit = max_rescues(envr)
            if before and before[-1][0] == pr["head"]["sha"]:
                pass  # the last rescue pushed nothing: another one would only repeat the cost
            elif len(before) >= limit:
                reason = f"{len(before)} rescues and still stuck; {reason}"
            else:
                if provider is None:
                    print(f"#{n}: PR #{p['number']} stuck ({reason}); no provider to rescue it, waiting")
                    continue
                if free_for_rescue <= 0:
                    print(f"#{n}: PR #{p['number']} stuck ({reason}); no free slot to rescue it "
                          f"(parallel={slots}), waiting")
                    continue
                free_for_rescue -= 1
                print(f"#{n}: PR #{p['number']} stuck ({reason}) => rescue with {provider}")
                if not dry:
                    rescue(repo, n, p["number"], pr["head"]["sha"], reason, provider,
                           pr_issue.get("labels", []), envr, len(before) + 1, limit)
                continue
        print(f"#{n}: PR #{p['number']} stuck ({reason}) => blocked")
        released.add(n)
        if not dry:
            title = next((i["title"] for i in open_issues if i["number"] == n), "")
            block(n, title, f"PR #{p['number']} stuck ({reason})",
                  f"The queue marked it `{BLOCKED}`: PR #{p['number']} will not merge on its own "
                  f"({reason}). While it stays open the repo is busy. Fix it (by hand or with "
                  "`@claude` on the PR): once merged, the issue closes on its own. If the PR is "
                  f"closed without merge, removing `{BLOCKED}` relaunches the issue.")

    labeled = [i for i in open_issues if AGENT in {l["name"] for l in i["labels"]}]
    for i in labeled:
        events = api(f"repos/{repo}/issues/{i['number']}/events?per_page=100")
        added = [e for page in events for e in page
                 if e["event"] == "labeled" and e["label"]["name"] == AGENT]
        i["labeler"] = (added[-1].get("actor") or {}).get("login") if added else None

    state_of = {}
    for i in labeled:
        for d in dependencies(i["body"]):
            if d not in state_of:
                dep = json.loads(gh("api", f"repos/{repo}/issues/{d}", check=False) or "{}")
                if "pull_request" in dep:
                    print(f"::warning::#{i['number']}: \"{V.depends_on}\" names #{d}, which is a PR: "
                          f"ignored (only issues go after \"{V.depends_on}\")")
                    state_of[d] = IS_PR
                    continue
                state_of[d] = (dep.get("state"), dep.get("state_reason"))

    issues = [{"number": i["number"], "title": i["title"], "body": i["body"] or "",
               "labels": [l["name"] for l in i["labels"]], "labeler": i.get("labeler")}
              for i in labeled]
    for i in issues:
        if i["number"] in released:  # the API labels predate this pass
            i["labels"] = [l for l in i["labels"] if l != IN_PROGRESS]
            if i["number"] in blocked:
                i["labels"].append(BLOCKED)
    for i in issues:
        if (AGENT in i["labels"] and not set(i["labels"]) & {IN_PROGRESS, BLOCKED, PAUSED}
                and not _by_admin(i, admins)):
            print(f"#{i['number']}: `{AGENT}` added by {i['labeler'] or 'unknown'}, who is not in "
                  "RAIL_ADMINS (or is RAIL_BOT): ignored")

    # Shape: an issue without the minimum burns a whole run for the agent to comment "I was
    # missing X". It is blocked before dispatching.
    for i in issues:
        if set(i["labels"]) & {IN_PROGRESS, BLOCKED, PAUSED} or not _by_admin(i, admins):
            continue
        lacking = shape(i, state_of)
        if lacking:
            print(f"#{i['number']}: malformed, lacks {lacking} => blocked")
            i["labels"].append(BLOCKED)
            if not dry:
                block(i["number"], i["title"], f"malformed: lacks {lacking}",
                      f"Malformed issue: lacks {lacking}. The queue marked it `{BLOCKED}` without "
                      f"spending a run; fix the issue and remove `{BLOCKED}` to relaunch.")
    # Two `type:*` labels is a shape failure: the model to run it with is unknown.
    for i in issues:
        if set(i["labels"]) & {IN_PROGRESS, BLOCKED, PAUSED} or not _by_admin(i, admins):
            continue
        _, error = type_of(i["labels"])
        if error:
            print(f"#{i['number']}: {error} => blocked")
            i["labels"].append(BLOCKED)
            if not dry:
                block(i["number"], i["title"], f"malformed: {error}",
                      f"Malformed issue: {error}. The queue marked it `{BLOCKED}` without "
                      f"spending a run; keep a single `{TYPE_PREFIX}*` label and remove `{BLOCKED}` "
                      "to relaunch.")
    # Cycle or discarded dependency: it would wait forever without notice.
    for n, reason in stuck_dependencies(issues, state_of, admins):
        i = next(x for x in issues if x["number"] == n)
        print(f"#{n}: {reason} => blocked")
        i["labels"].append(BLOCKED)
        if not dry:
            block(n, i["title"], reason,
                  f"The queue marked it `{BLOCKED}`: {reason}. Fix the issue and remove "
                  f"`{BLOCKED}` to relaunch.")
    # An in-progress that was not released keeps its slot even if its run is not in the API yet:
    # otherwise two consecutive passes dispatch two issues. A `paused` one is not released (it
    # is not touched), but it does not occupy either: it has no run.
    live_in_progress = {i["number"] for i in issues
                        if IN_PROGRESS in i["labels"] and PAUSED not in i["labels"]
                        and i["number"] not in released}
    # Slots in use: one per issue in flight (in-progress or with its PR open) and, if there are
    # more live runs than that (an `@claude`), one per run. With RAIL_PARALLEL=1 this is exactly
    # "there is a run, an agent/* PR or an in-progress issue".
    occupying = set(live_in_progress)
    for p in prs:
        n = V.issue_of_branch(p["head"]["ref"])
        occupying.add(n if n is not None else p["head"]["ref"])
    free = slots - max(len(occupying), len(runs))
    busy = free <= 0
    if pause_until:
        chosen, reason = [], f"paused by usage limit until {reset_clock}"
    elif busy:
        chosen, reason = [], "busy"
    elif provider is None:
        chosen, reason = [], "no provider available (see provider … above)"
    else:
        taken_areas = set().union(*(areas_of(i["labels"]) for i in issues if i["number"] in occupying))
        # An issue already in flight (its PR open without `in-progress`, e.g. relaunched by
        # hand) is never dispatched twice: with RAIL_PARALLEL > 1 it would be.
        idle = [i for i in issues if i["number"] not in occupying]
        chosen = choose_many(idle, state_of, free, admins, taken_areas)
        waiting = [n for n in candidates(idle, state_of, admins) if n not in chosen
                   and areas_of(next(i["labels"] for i in issues if i["number"] == n)) & taken_areas]
        for n in waiting:
            print(f"#{n}: waits, its area is already in flight "
                  f"({', '.join(sorted(areas_of(next(i['labels'] for i in issues if i['number'] == n)) & taken_areas))})")
        reason = "chosen" if chosen else ("area busy" if waiting else "no candidates")
    queued = len([i for i in issues if not set(i["labels"]) & {IN_PROGRESS, BLOCKED, PAUSED}])
    for line in quota_lines:
        print(line)
    print(f"SUMMARY busy={busy} runs={len(runs)} agent_prs={len(prs)} "
          f"queued={queued} decision={reason} issue={chosen[0] if chosen else None} "
          f"parallel={slots} provider={provider} paused=false dry_run={dry}")
    if resumes:
        notify(f"{name} resumed", f"{repo}: the queue is no longer paused or refused. It dispatches again.", repo)
    for n in chosen:
        labels = next(i["labels"] for i in issues if i["number"] == n)
        task_type, _ = type_of(labels)
        model, max_turns = resolve(task_type, envr)
        print(f"#{n} type={task_type} model={model} max_turns={max_turns} provider={provider}")
        if dry:
            continue
        _label_provider(repo, n, provider, labels)
        error = dispatch(repo, n, task_type, model, max_turns, workflow=agent_wf)
        if error:
            # Without a run, `in-progress` leaves it orphaned and the next pass marks it
            # `blocked` as if the agent had failed.
            gh("issue", "edit", str(n), "-R", repo, "--remove-label", IN_PROGRESS, check=False)
            sys.exit(f"dispatch of #{n} failed: {error}")


def _label_provider(repo, n, provider, labels):
    """Adds `in-progress` and `provider:<name>` (removing any other provider label). The provider
    travels as a label, read by the provider action: no extra workflow input."""
    gh("label", "create", PROVIDER_PREFIX + provider, "-R", repo, "--force",
       "--description", "Model provider of the run (set by the queue)", check=False)
    old = [x for x in labels if x.startswith(PROVIDER_PREFIX) and x != PROVIDER_PREFIX + provider]
    gh("issue", "edit", str(n), "-R", repo, "--add-label", IN_PROGRESS,
       "--add-label", PROVIDER_PREFIX + provider,
       *[a for v in old for a in ("--remove-label", v)])


def rescue(repo, n, pr, sha, reason, provider, labels, envr, k=1, limit=MAX_RESCUES):
    """Relaunches the agent on the branch of a stuck PR (`type=rescue`) and leaves the mark."""
    model, max_turns = resolve("rescue", envr)
    _label_provider(repo, n, provider, [l["name"] for l in labels])
    error = dispatch(repo, n, "rescue", model, max_turns, workflow=agent_workflow(envr))
    if error:
        print(f"::warning::rescue of #{n} (PR #{pr}) failed: {error}")
        return
    cause = ("in conflict with main: relaunching the agent to rebase"
             if reason == "conflict with main"
             else f"stuck ({reason}): relaunching the agent to fix it")
    gh("issue", "comment", str(n), "-R", repo, "--body",
       f"PR #{pr} {cause}. Rescue {k} of {limit}; if the agent pushes nothing or the limit is "
       f"reached, the issue becomes `{BLOCKED}`.\n"
       + rescue_mark(pr, sha))


def dispatch(repo, n, task_type, model, max_turns, run=subprocess.run, workflow=AGENT_WORKFLOW):
    """Launches the agent workflow for #n; returns None or the gh error.

    A wrapper that does not declare type/model/max_turns (an older copy of the template) rejects
    the WHOLE dispatch with 422 "Unexpected inputs", which would stop every repo still on it.
    In that case retry with `issue` only and warn.
    """
    base = ["gh", "workflow", "run", workflow, "-R", repo, "-f", f"issue={n}"]
    r = run([*base, "-f", f"type={task_type}", "-f", f"model={model}",
             "-f", f"max_turns={max_turns}"], capture_output=True, text=True)
    if r.returncode == 0:
        return None
    if "Unexpected inputs" not in r.stderr:
        return r.stderr.strip()
    print(f"::warning::{workflow} of {repo} does not declare type/model/max_turns: dispatching "
          f"#{n} with issue only (type={task_type} model={model} max_turns={max_turns} are lost)")
    r = run(base, capture_output=True, text=True)
    return None if r.returncode == 0 else r.stderr.strip()


if __name__ == "__main__":
    main()
