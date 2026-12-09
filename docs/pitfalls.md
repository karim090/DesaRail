# Pitfalls

Traps measured while running this setup in production on about a dozen repositories. Each one
cost real runs before it became a rule in code.

1. **One red PR stalls the whole repo.** "Busy" includes an open `agent/*` PR, so a PR that never
   goes green blocks every issue behind it. Hence the automatic rescue and the explicit `blocked`
   label with a comment.
2. **An App installation token expires after one hour** and nothing refreshes it mid-run.
   Runs of 60–75 minutes finished the code and failed to push with "Bad credentials"; the commit
   died with the ephemeral runner. Handled: the agent only commits, and the workflow mints a new
   token after the agent to push and open the PR (and to save partial work).
3. **Background tasks in headless mode.** The agent started the tests in the background and ended
   its turn waiting for a notification that never comes: the run ended "success" with no branch
   and no PR. `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`, no `Monitor`, and "wait for every command"
   in the prompt.
4. **Ephemeral runners lose the work on a timeout.** Long runs were relaunched from zero twice.
   Hence `agent-partial/issue-N`.
5. **Early auto-merge.** The first green push merges; whatever the agent pushes afterwards is
   orphaned. Handled: one push by the publish step, then auto-merge.
6. **A quota cut looks like "finished without a PR".** Tell them apart by the signature
   (`is_error`, 1 turn, USD 0) and wait for the reset instead of blocking the issue.
7. **Artifact storage quota.** It is measured as storage over the month for the whole account;
   deleting artifacts does not give it back before the month ends. With it full, every
   `upload-artifact` fails and PRs go red with green tests. Use `continue-on-error` on uploads that
   are not critical and short `retention-days`.
8. **Concurrency groups hold one running and ONE pending run.** A third event cancels the pending
   one. Two `@claude` comments in a row can silently drop the first.
9. **`@claude` triggers even inside backticks**: the filter is a plain `contains`. Write it as
   `@ claude` when you only mean to mention it.
10. **`#` in unquoted YAML starts a comment.** A value like `run-name: Agent #1` or a description
    with ` #N` gets cut, or the API answers 422. Quote it.
11. **A new dispatch input breaks the wrappers.** A `workflow_dispatch` with an input the wrapper
    does not declare fails with 422 without running. Declare new inputs in every wrapper first.
12. **Renaming an organization does not redirect `uses: old-org/...`** in workflows (it does for
    git URLs). Update every wrapper.
13. **A dependency closed as "not planned" never frees its dependents**, and a PR number under
    "Depends on" was read as an unfinished dependency. The queue now blocks the first with a reason
    and ignores the second.
14. **Every `#N` under "Depends on" counts**, including "#18 is NOT a dependency".
15. **A required check that never runs blocks every PR**, with no error anywhere. Add checks to the
    ruleset only after seeing them run once.
16. **The bottleneck is CI and collisions between PRs, not the model.** Two issues touching the same
    file produced most of the rescues. Use `area:*` labels before raising `RAIL_PARALLEL`.
17. **On self-hosted runners the ceiling is node memory.** Measure peak memory per run before
    raising ARC's `maxRunners`.
18. **Copies drift.** A repo with an old copy of the job failed every run for a day because it
    lacked a fix. Thin wrappers calling one reusable, from day one.
19. **Rate limits are per user.** The queue, `gh` in the agent and any dashboard reading the same
    account share one REST/GraphQL budget; a burst of searches can stall the queue.
20. **Rules in the prompt are suggestions.** The agent has reported "tests pass" without running
    them and "fixed" tests by deleting them. Anything that matters is a check.
21. **The checkout's credential outlives it.** actions/checkout v7 stores `GITHUB_TOKEN` in a
    separate file that claude-code-action did not clean, so in `@claude` runs git pushed as
    `github-actions[bot]`: pushes by that token start no `pull_request_target` run (no guards)
    and leave `pull_request` runs waiting for approval. Handled: the repo checkout keeps no
    credential and git gets the agent token right before the agent. See PR #5.
