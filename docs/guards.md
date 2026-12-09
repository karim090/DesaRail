# Guards

Two required checks, both defined in `.github/workflows/guards.yml` and triggered by the
consuming repo's `templates/workflows/guards.yml` on `pull_request_target`:

- **`guards / guards`**: reads the PR, its files and its issue through the API. Never checks out or runs
  PR code.
- **`guards / red-green`**: for bot PRs on `bug` issues, runs the PR's new tests against the base commit
  and against the PR.

`pull_request_target` means GitHub uses the workflow file **from the base branch**: a PR cannot
change the guard that judges it. Add both checks to your `main` ruleset only after seeing them
run once (a required check that never reports blocks every PR). The names are
`<wrapper job>/<reusable job>`: keep the wrapper's job id `guards` or the names change.

## Which PRs are judged

A PR is the agent's — and is judged — when any of these is true:

1. its author is `RAIL_BOT`;
2. its branch is `agent/issue-N`;
3. `RAIL_BOT` pushed to it (read from the repository's activity), even if a human opened it.

A bot PR (1 or 3) from a branch that is not `agent/issue-N` is rejected outright: the issue
number comes from the branch name, never from the PR body, which the agent writes.

Any other PR passes `guards / guards` immediately with "not the agent's", and **no PR checkout happens**
for it in either check.

## `guards / guards`: what turns it red

Each rule has a unit test that fails if the rule is removed (`tests/test_guards.py`).

| Rule | Red when | Why |
|---|---|---|
| Existing tests | The PR deletes, renames, or removes lines from a test file that already existed. Adding test files or lines is fine. Moving a numeric floor constant up does not count. | The agent sometimes "fixes" a failing test by deleting or weakening it. |
| Skips and focus | An **added** line (`+`) contains a skip or focus marker: `@pytest.mark.skip`/`xfail`, `pytest.skip(`, `unittest.skip`, `it.skip`/`describe.skip`/`test.skip`, `.only`, `xit`/`xdescribe`/`xtest`, `fit`/`fdescribe`, `focus:`, `pending`, `t.Skip(`, `@Disabled`, `@Ignore`. The list lives in `actions/guards/skip_patterns.txt`. | Same, by another route; and `.only` silently skips the rest of the suite. |
| Protected paths | The PR touches `.github/`, `CLAUDE.md` or `AGENTS.md` (any directory), `.claude/`, `CODEOWNERS` (any directory), or a glob in `RAIL_PROTECTED_PATHS`. A rename counts on both sides. | The agent must not change its own rules, its instructions, or who reviews what. |
| Size | More than 1,200 changed lines or 15 files (certificates excluded). | Nobody reviews a huge PR properly; split the issue instead. |
| PR body | The body lacks `## What changes`, `## Out of scope` or `## What I did NOT do`. (A `bug`'s evidence is not read from the body: `guards / red-green` measures it and posts it.) | An auto-merged PR must say what it left out. |
| Branch | Bot PR not on `agent/issue-N`. | See above. |

On red, the check posts one comment with the reasons (not repeated while the reasons don't
change) and the queue marks the issue `blocked`. Editing the PR body re-runs the check.
A human reviews and merges by hand, or closes the PR and splits the issue.

## `guards / red-green`: the test must fail first

Only for bot PRs whose issue has the `bug` label. Jobs:

1. **resolve** (API only): finds the base sha and the test files the PR adds or changes.
2. **run** (executes PR code): `permissions: contents: read`, no secrets referenced,
   `persist-credentials: false`, no cache, a timeout.
   - Checks out the **base** sha, copies in only the PR's test files, runs `RAIL_TEST_COMMAND`
     (with `{files}` replaced by those files, shell-quoted) → it must **fail**. If
     `RAIL_RED_EXIT_CODES` is set (pytest: `1`), the exit code must be one of them: an import or
     collection error (pytest exit `2`, `4`) is a false red — the test fails because the symbol it
     imports does not exist yet, not because the assertion catches the bug.
   - Checks out the **PR head**, same command → it must **pass**.
3. **verdict** (reads outputs only): passes or fails on the red and green job results, and writes
   the base sha and the end of both outputs to the check summary and to one PR comment, edited in
   place on every run (only its own comment: the job posts as `github-actions[bot]` with
   `pull-requests: write`). This comment is the bug's evidence; the agent no longer writes it.
   If the comment cannot be posted the verdict stands and a warning points to the summary.

Outcomes:

- Non-bug PR, or not the bot's: passes with "not applicable". (It never relies on being skipped:
  GitHub counts a skipped required check as passing.)
- No `RAIL_TEST_COMMAND`: red with "not verified" — the PR waits for a human.
- No test files in the PR: red.

### What red → green does not prove

It stops a lazy agent, not an adversarial one: a test can detect which checkout it runs on and
fail on purpose. And the **run** job executes PR code on your runner — on self-hosted runners
or ARC that is code inside your network, at the same trust level as the agent itself. Keep it on
ephemeral, unprivileged runners. See `SECURITY.md`.

## Calibrating

- Too many false "existing tests touched": refactor tests in a human PR, or let the human merge.
- Extra paths the agent must not touch (deploy manifests, lock files, migrations):
  `RAIL_PROTECTED_PATHS`, comma-separated globs.
- Test runners with other exit-code conventions: set `RAIL_RED_EXIT_CODES` accordingly.
