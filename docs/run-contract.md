# Run contract

What a run of the agent promises, and what the queue relies on. Changing any of these names
breaks the other side.

## Names

The values below are the defaults. `RAIL_VOCABULARY` (docs/setup.md, section 7) changes the
labels, the task type names, the `Depends on` and `Scenarios` titles, both branch prefixes, the
run title, the unmetered provider's name and the spend artifact prefix, all through one loader
(`actions/vocabulary`), so both sides always read the same names.

| Thing | Value |
|---|---|
| Agent workflow (wrapper) | `name: Agent`, `run-name: Agent #N` — the queue attributes runs to issues by this title |
| Work branch | `agent/issue-N` |
| Partial-work branch | `agent-partial/issue-N` |
| PR body file | `.desarail-pr.md` at the repo root, written by the agent, not committed |
| PR | against `main`, opened by the workflow, body contains `Closes #N` |
| Labels | `agent` (admin), `in-progress`, `blocked` (queue), `paused` (admin), `type:*`, `area:*`, `provider:*`, `bug` |
| Task types | `doc`, `fix`, `feature` (default), `infra`, `analysis`; `rescue` is set by the queue, never a label |
| Required checks | `guards / guards`, `guards / red-green` |
| Spend artifact | `desarail-cost-<provider>-<usd or na>-run-<id>` |
| Hidden comment markers | `<!-- desarail:<kind> ... -->` |

## The issue

Created with `templates/ISSUE_TEMPLATE/agent.yml`: Brief, Scenarios, Out of scope, Depends on.
The queue requires a title, a body, at least one scenario (`GIVEN`/`WHEN`/`THEN` or a
"Scenarios" heading), and that every `#N` under "Depends on" exists. Every `#N` there counts as a
dependency — the queue does not read sentences. A `owner/repo#N` reference is another repo's and
is ignored. A dependency must be an issue closed as **completed**; a PR number there is ignored.

## The run

- Dispatched by the queue with `issue`, `type`, `model`, `max_turns`, or by an `@claude` comment
  from an admin.
- **The agent commits; the workflow publishes.** The agent commits on a local `agent/issue-N` and
  writes the PR body to `.desarail-pr.md`; it does not push or open the PR. After it finishes, a
  step mints a **new** token and runs `publish`: pushes the branch (`--force-with-lease` on a
  rescue, which never opens a second PR), opens the PR with `Closes #N` added if missing, enables
  auto-merge or mentions `RAIL_REVIEWER`, and deletes `agent-partial/issue-N`. No branch or no
  commits over `main` = nothing published, and the queue blocks the issue. No body file = a stub
  body that the guards reject.
- Why: an App installation token lives one hour and runs can last longer; the agent's own token
  may be expired by the time the work is done.
- Tools: `Read, Glob, Grep, Edit, Write, Bash`. `Monitor` is disallowed and background tasks are
  off (`CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`): headless, nobody wakes the agent up, so a run
  that ends its turn waiting for a background job ends "success" without a PR.
- Auto-merge is enabled by the publish step, after the single push: an earlier green push would
  merge and anything pushed after it would be orphaned.
- With `RAIL_AUTOMERGE=false` the publish step mentions `RAIL_REVIEWER` instead.

## The PR body

```
## What changes
(plain language)

## Out of scope

## What I did NOT do
(and why)
```

`guards / guards` enforces the three headings. A `bug`'s evidence is not asked of the body:
`guards / red-green` runs the new test on the base sha and on the PR head, and posts the base sha
and the end of both outputs as one PR comment, edited in place on every run.

After an `@claude` comment on an `agent/issue-N` PR, the agent pushes its own commits and rewrites
`.desarail-pr.md`; a step then replaces the PR body with it (with a new token). On any other
branch, or if the agent wrote no file, the body is left as is.

## When a run is cut

- **Timeout, cancellation, agent error or failed publish:** the job commits whatever is in the
  working tree and pushes it, with a fresh token, to `agent-partial/issue-N`. The queue relaunches once; the prompt tells the agent to start from that
  branch and delete it when it opens the PR. A second cut → `blocked`.
- **Runner died** (the agent step has no conclusion): relaunched once in the same queue pass.
- **Quota cut:** the final result has `is_error: true`, 1 turn and USD 0. That is not the task's
  fault: the queue removes `in-progress`, comments the reset time, and waits until `resetsAt`
  (from the transcript; without it, one hour after the run ended), or switches to the next
  provider in `RAIL_PROVIDERS`. Six cuts in a row = a dead credential, not quota → `blocked`.
- **No PR and none of the above:** `blocked` with a comment. Never relaunched on its own; removing
  `blocked` relaunches it.

## Stuck PRs

A PR with failing checks, a conflict with `main`, or green without auto-merge where it should have
it is "stuck". Unless `RAIL_NO_RESCUE=true` or the failing check is `guards / guards`, the queue
dispatches a `rescue` run on the same branch (rebase, fix, `--force-with-lease`, no new PR), up to
`RAIL_MAX_RESCUES` per PR and only while each rescue pushed something. Then → `blocked`.

## Queue states

- **Busy** = a live `Agent` run, an open `agent/*` PR, or an `in-progress` issue (covers the gap
  between dispatch and the run showing up). Up to `RAIL_PARALLEL` at once.
- **Candidate** = open, `agent` added by an admin (never `RAIL_BOT`), no `in-progress`/`blocked`/`paused`,
  well formed, dependencies closed as completed. Lowest number first; never two in flight sharing
  an `area:*` label.
- **Orphan** = `in-progress` with no run and no PR after `RAIL_ORPHAN_GRACE_MIN` → `blocked`
  (or a partial-work relaunch).
- Dependency cycles and dependencies closed as "not planned" → `blocked` with the reason, instead
  of waiting forever.
- `paused` (by an admin) is skipped silently. `RAIL_PAUSED=true` stops the whole queue.
- If a live run cannot be attributed to an issue (e.g. an `@claude` run), that pass judges nothing.

Every pass prints one summary line with what it decided and why. `dry_run` prints it without
acting.
