#!/usr/bin/env python3
"""DesaRail red→green: on a `bug` issue, the PR's tests must fail on the base sha and pass
on the PR head, measured here and not taken from what the agent wrote in the PR body.

Three steps, each in its own job of guards.yml:

  resolve <owner/repo> <pr>   API only. Is this the bot's PR (author or pusher) on a `bug`
                              issue? Which test files does it add or change? Writes the
                              base/head shas and the files.
  run red|green               Runs RAIL_TEST_COMMAND with `{files}` replaced by the
                              shell-quoted test files. `red`: in the base checkout with only
                              the PR's test files copied in; exits 0 only if the command
                              failed as a test failure. `green`: in the head checkout; exits
                              0 only if the command passed. These are the only steps that
                              execute PR code: their jobs have read-only contents, no secrets
                              and no persisted credentials.
  verdict                     Decides from the red and green JOB RESULTS (`needs.*.result`),
                              never from their outputs: the code under test can write to
                              GITHUB_OUTPUT. The outputs (exit code, log tail) only feed the
                              step summary, labelled as reported by the job.

The "false red": on the base sha a new test often fails because the symbol it imports does
not exist yet (ImportError, a collection error), not because the assertion fails. That says
nothing about the bug. With RAIL_RED_EXIT_CODES set (pytest: `1` = tests failed; 2, 3, 4
and 5 are interrupted, internal error, usage error, no tests) only those codes count as red.
"""
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import guards  # noqa: E402

TAIL = 3000
TIMEOUT_S = 15 * 60
# Variables a test must not see: with GITHUB_OUTPUT a test could write its own exit code.
HIDDEN_ENV = re.compile(r"^(GITHUB_(OUTPUT|ENV|PATH|STATE|STEP_SUMMARY|TOKEN)|ACTIONS_.*|GH_TOKEN|INPUT_.*)$")


# ---------- resolve (API only) ----------

def test_files(files):
    """Test files the PR adds or changes (not removed ones), in PR order. Pure."""
    return [f["filename"] for f in files
            if f.get("status") != "removed" and guards.TEST_FILE.search(f.get("filename", ""))]


def resolve(pr, issue_labels, files, bot, pushed=False):
    """{applicable, reason, base_sha, head_sha, files}. Pure.

    Applies only to PRs the bot authored or pushed to (`pushed`, see guards.bot_pushed), on
    `agent/issue-N`, whose issue has `bug`: those claim to reproduce a bug. Every checkout of
    PR code in guards.yml is gated on `applicable`, so code from anyone else never runs.
    """
    out = {"applicable": False, "reason": "", "base_sha": pr["base"]["sha"],
           "head_sha": pr["head"]["sha"], "files": []}
    author, branch = pr["user"]["login"], pr["head"]["ref"]
    if not bot:
        out["reason"] = "RAIL_BOT is not set"
    elif not guards.bot_involved(author, bot, pushed):
        out["reason"] = f"neither authored nor pushed by the bot (author {author})"
    elif guards.issue_of(branch) is None:
        out["reason"] = f"branch {branch} is not {guards.agent_queue.V.branch('N')}"
    elif guards.agent_queue.V.bug not in issue_labels:
        out["reason"] = f"the issue is not a `{guards.agent_queue.V.bug}`"
    else:
        out["applicable"] = True
        out["files"] = test_files(files)
    return out


def write_outputs(values, path=None):
    path = path or os.environ.get("GITHUB_OUTPUT")
    if not path:
        print(json.dumps(values, indent=2))
        return
    with open(path, "a") as fh:
        for k, v in values.items():
            v = json.dumps(v) if isinstance(v, (list, dict, bool)) else str(v)
            delim = f"EOF_{secrets.token_hex(8)}"
            fh.write(f"{k}<<{delim}\n{v}\n{delim}\n")


# ---------- run (executes PR code) ----------

def command_for(template, files):
    """RAIL_TEST_COMMAND with `{files}` replaced by the shell-quoted files. Pure.

    File names come from the PR: unquoted, a name like `a.py; curl …` would be a command.
    """
    return template.replace("{files}", " ".join(shlex.quote(f) for f in files))


def safe_relative(path):
    """A repo-relative path that stays inside the checkout, or None. Pure."""
    norm = os.path.normpath(path)
    if os.path.isabs(path) or norm.startswith("..") or norm in ("", "."):
        return None
    return norm


def copy_tests(files, head_dir, base_dir):
    """Copies the PR's test files from the head checkout into the base one. Symlinks are
    copied as links (never followed), and paths that escape the checkout are refused."""
    for f in files:
        rel = safe_relative(f)
        if rel is None:
            raise ValueError(f"refusing path outside the checkout: {f!r}")
        src, dst = os.path.join(head_dir, rel), os.path.join(base_dir, rel)
        os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
        if os.path.lexists(dst):
            os.remove(dst)
        shutil.copy2(src, dst, follow_symlinks=False)


def clean_env(env):
    return {k: v for k, v in env.items() if not HIDDEN_ENV.match(k)}


def run_command(command, cwd, env, timeout=TIMEOUT_S):
    """(exit code or "timeout", output tail). The command runs in its own process group,
    which is killed when it ends, so nothing it started keeps running into later steps."""
    p = subprocess.Popen(["bash", "-c", command], cwd=cwd, env=clean_env(env),
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    try:
        out, _ = p.communicate(timeout=timeout)
        code = p.returncode
    except subprocess.TimeoutExpired:
        out, code = b"", "timeout"
    finally:
        try:
            os.killpg(p.pid, 9)
        except (ProcessLookupError, PermissionError):
            pass
        if code == "timeout":
            out, _ = p.communicate()
    return code, out.decode("utf-8", "replace")[-TAIL:]


def phase_passes(phase, code, red_codes):
    """Does the phase's job succeed? red: a test failure (an exit in `red_codes`, or any
    non-zero when empty); green: exit 0. A timeout never passes. Pure."""
    if not isinstance(code, int):
        return False
    if phase == "green":
        return code == 0
    return code != 0 and (not red_codes or code in red_codes)


def run_phase(phase, env):
    """Runs one phase and returns its exit status: the job result IS the verdict input."""
    if phase not in ("red", "green"):
        sys.exit(f"unknown phase {phase!r}")
    try:
        red_codes = parse_codes(env.get("RAIL_RED_EXIT_CODES", ""))
    except ValueError as e:
        print(f"::error::invalid RAIL_RED_EXIT_CODES: {e}")
        return 1
    files = json.loads(env.get("RG_FILES") or "[]")
    command = command_for(env["RAIL_TEST_COMMAND"], files)
    base, head = env["RG_BASE_DIR"], env["RG_HEAD_DIR"]
    if phase == "red":
        copy_tests(files, head, base)
        cwd = base
    else:
        cwd = head
    code, tail = run_command(command, cwd, env)
    ok = phase_passes(phase, code, red_codes)
    # Test output can contain `::` workflow commands; never let the runner interpret them.
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}")
    print(f"$ {command}\n{tail}\nexit: {code}")
    print(f"::{token}::")
    write_outputs({"exit_code": code, "tail": tail}, env.get("GITHUB_OUTPUT"))
    expected = {"red": "a test failure" + (f" (exit {sorted(red_codes)})" if red_codes else " (non-zero)"),
                "green": "exit 0"}[phase]
    print(f"{phase}: exit {code}, expected {expected}: {'ok' if ok else 'NO'}")
    return 0 if ok else 1


# ---------- verdict (reads outputs only) ----------

def parse_codes(text):
    """RAIL_RED_EXIT_CODES → set of ints (empty = any non-zero). Raises ValueError. Pure."""
    codes = set()
    for part in (text or "").split(","):
        if part.strip():
            codes.add(int(part.strip()))
    if 0 in codes:
        raise ValueError("0 is not a red exit code")
    return codes


def judge(resolve_ok, applicable, reason, has_command, files, red_result, green_result, red_codes):
    """(passes, message) from the red/green job results (success, failure, cancelled,
    skipped). Pure.

    Not applicable passes: GitHub counts a skipped required check as success anyway, so this
    job always runs and says why it does not apply instead of relying on a skip.
    """
    if not resolve_ok:
        return False, "not verified: could not read the PR (the resolve job failed)"
    if not applicable:
        return True, f"not applicable: {reason}"
    if not has_command:
        return False, ("not verified: RAIL_TEST_COMMAND is not set, so red→green was not run."
                       " A human checks it before merging")
    if not files:
        return False, f"the PR of a `{guards.agent_queue.V.bug}` adds or changes no test file: nothing reproduces the bug"
    try:
        codes = parse_codes(red_codes)
    except ValueError as e:
        return False, f"not verified: invalid RAIL_RED_EXIT_CODES ({e})"
    expected = (f"a test failure (exit {', '.join(map(str, sorted(codes)))})" if codes
                else "a non-zero exit")
    if red_result != "success":
        return False, (f"no red on the base sha (red job: {red_result or 'did not run'}): the PR's"
                       f" tests had to end with {expected} there. Either they already pass (they"
                       " do not reproduce the bug) or it is a false red, usually an import or"
                       " collection error. See the red job log")
    if green_result != "success":
        return False, f"the PR's tests do not pass on the PR head (green job: {green_result or 'did not run'})"
    return True, f"red on the base sha ({expected}), green on the PR head"


def fence(text):
    """Code block holding `text` verbatim: the fence is longer than any run of `~` in it, so the
    output cannot close it (Python's tracebacks underline with `~~~~^^^^`). Pure."""
    text = text or ""
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    bar = "~" * max(4, longest + 1)
    return f"{bar}text\n{text}\n{bar}\n"


COMMENT_MARKER = "<!-- desarail:red-green -->"
COMMENT_AUTHOR = "github-actions[bot]"


def evidence(env):
    """Base sha and the red/green output as the jobs reported them, or "" if neither ran. Pure."""
    if env.get("RG_APPLICABLE") != "true" or env.get("RG_RED_RESULT") in (None, "", "skipped"):
        return ""
    return (f"Base sha: `{env.get('RG_BASE_SHA', '')}` · head sha: `{env.get('RG_HEAD_SHA', '')}`\n\n"
            "Exit codes and logs below are as reported by the jobs that ran the PR's"
            " code (informational; the verdict uses the job results).\n\n"
            f"**Red** (job {env.get('RG_RED_RESULT')}, exit {env.get('RG_RED_EXIT') or '?'}):\n\n"
            f"{fence(env.get('RG_RED_TAIL'))}\n"
            f"**Green** (job {env.get('RG_GREEN_RESULT')}, exit {env.get('RG_GREEN_EXIT') or '?'}):\n\n"
            f"{fence(env.get('RG_GREEN_TAIL'))}")


def own_comment(comments):
    """Id of this check's earlier comment, or None. Only ours: anyone can paste the marker. Pure."""
    for c in comments:
        if (c.get("user") or {}).get("login") == COMMENT_AUTHOR and COMMENT_MARKER in (c.get("body") or ""):
            return c["id"]
    return None


def publish_evidence(env, text, run):
    """One PR comment with the evidence, edited in place on every run. Not fatal: the verdict
    stands on the job results, and the step summary has the same text."""
    repo, number = env.get("RG_REPO"), env.get("RG_PR")
    if not (repo and number):
        return
    try:
        previous = guards.paginated(run, f"repos/{repo}/issues/{number}/comments?per_page=100")
        cid = own_comment(previous)
        if cid is None:
            run("api", "-X", "POST", f"repos/{repo}/issues/{number}/comments", "-f", f"body={text}")
        else:
            run("api", "-X", "PATCH", f"repos/{repo}/issues/comments/{cid}", "-f", f"body={text}")
    except (SystemExit, ValueError, TypeError, KeyError) as e:
        print(f"::warning::could not publish the red→green evidence on the PR ({e}); it is in the job summary")


def verdict(env, run=None):
    """RG_* come from the job env, set by guards.yml from `needs.*`."""
    run = run or gh
    ok, message = judge(
        env.get("RG_RESOLVE_RESULT") == "success", env.get("RG_APPLICABLE") == "true",
        env.get("RG_REASON", ""), bool((env.get("RAIL_TEST_COMMAND") or "").strip()),
        json.loads(env.get("RG_FILES") or "[]"), env.get("RG_RED_RESULT"), env.get("RG_GREEN_RESULT"),
        env.get("RAIL_RED_EXIT_CODES", ""))
    head = f"### DesaRail red→green: {'ok' if ok else 'red'}\n\n{message}\n\n"
    proof = evidence(env)
    summary = env.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as fh:
            fh.write(head + proof)
    if proof:
        publish_evidence(env, f"{COMMENT_MARKER}\n{head}{proof}", run)
    print(("" if ok else "::error::") + "red→green: " + message)
    return 0 if ok else 1


def gh(*args):
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f"gh {' '.join(args)} failed: {r.stderr.strip()}")
    return r.stdout


def main(argv, env=None, run=gh):
    env = os.environ if env is None else env
    if argv[:1] == ["resolve"] and len(argv) == 3:
        repo, number = argv[1:]
        pr = json.loads(run("api", f"repos/{repo}/pulls/{number}"))
        n = guards.issue_of(pr["head"]["ref"])
        labels = set()
        if n is not None:
            labels = {x["name"] for x in json.loads(run("api", f"repos/{repo}/issues/{n}"))["labels"]}
        files = guards.paginated(run, f"repos/{repo}/pulls/{number}/files?per_page=100")
        bot = (env.get("RAIL_BOT") or "").strip()
        values = resolve(pr, labels, files, bot, guards.bot_pushed_to(run, repo, pr, bot))
        print(f"red→green: {'applies' if values['applicable'] else 'n/a: ' + values['reason']}")
        write_outputs(values, env.get("GITHUB_OUTPUT"))
        return 0
    if argv[:1] == ["run"] and len(argv) == 2:
        return run_phase(argv[1], env)
    if argv == ["verdict"]:
        return verdict(env, run)
    sys.exit("usage: red_green.py resolve <owner/repo> <pr> | run red|green | verdict")


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
