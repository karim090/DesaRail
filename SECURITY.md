# Security model

DesaRail runs an AI agent with write access to your repository. This page says what each
control closes and, as importantly, what stays open. Read it before enabling auto-merge.

## Assumptions

- The agent is **not trusted**. It can be wrong, lazy, or steered by text it reads (an issue, a
  file, a web page, a dependency's README). Every rule that matters is enforced outside the
  agent's process, in code it cannot change.
- Admins (`RAIL_ADMINS`) are trusted. Anyone with write access to the repo can also dispatch the
  `Agent` workflow by hand; the queue's label checks do not stop that.
- `main` is protected by a ruleset or branch protection that requires a PR and the `guards / guards` check.
  **Without that, none of the guarantees below hold** (see `docs/setup.md`).

## What each control closes

| Control | Closes | Does not close |
|---|---|---|
| Separate agent identity (your App, or a machine user) + admins-only `agent` label and `@claude` | The agent queuing, unblocking or waking itself up (the bot never counts as an admin, read from the `labeled` event). PRs that look human-authored. | A human admin labelling a malicious issue. |
| Agent tokens without Workflows permission (App tokens requested without it; machine-user token created without it) | The agent adding or changing a workflow (e.g. an `on: push` that would run with your secrets, or a `runs-on` pointing at a privileged runner). | Changing scripts that existing workflows call (build scripts, test config, `prepare.sh`). Those are reviewed by the guards' path list only if you add them to `RAIL_PROTECTED_PATHS`. |
| `guards` on `pull_request_target` | The PR editing its own guard: GitHub runs the base branch's workflow file. Deleting, renaming or trimming existing tests; adding `skip`/`only`/`xfail`/focus markers; touching `.github/`, `CLAUDE.md`, `AGENTS.md`, `.claude/`, `CODEOWNERS` and `RAIL_PROTECTED_PATHS`; oversized PRs; a PR body without its "What changes / Out of scope / What I did NOT do" block. Bot PRs from a branch other than `agent/issue-N`. | Weak new tests, wrong logic that passes the tests, subtle changes inside allowed files. That is what human review and your test suite are for. |
| Guards judge by author **and** by pusher | A bot push onto a PR opened by a human: the guards read who pushed (repository activity) and judge the PR as the bot's. | — |
| Red → green on `bug` | A lazy agent claiming "the test reproduces the bug" without it doing so: the workflow runs the new test on the base commit (must fail with an allowed exit code) and on the PR (must pass). | An **adversarial** agent: a test can detect which checkout it runs on and fail on purpose. Red → green raises the floor; it is not a proof. |
| Push rulesets (where available) | Pushes touching protected paths, rejected before they exist. | Availability depends on plan and repo visibility; verify in your account. The `guards / guards` check is the barrier that holds everywhere. |
| Composite actions loaded from the reusable's own commit | A moved tag changing the code that runs with your secrets mid-release. | A tag you pin in your wrappers: pin DesaRail by full commit sha. |
| Partial-work branch, ephemeral runners | Losing interrupted work; state leaking between runs on ARC (one pod per job). | Non-ephemeral self-hosted runners (see below). |

## What stays open

- **Open egress.** The agent runs `Bash` on the runner with internet access. It can download code
  and send data out. Restrict egress at the network level (on Kubernetes: a NetworkPolicy allowing
  DNS + internet only, nothing in-cluster or on your LAN); DesaRail does not filter traffic.
- **The App's private key is the most sensitive secret.** Anyone with it can mint tokens for every
  repo the App is installed on, with every permission the App has, for as long as the key is
  valid. Install the App only on repos that use DesaRail, give it only the permissions in
  `docs/setup.md`, keep `RAIL_APP_PRIVATE_KEY` as a secret (org secrets: limit them to those repos),
  never add the App as a ruleset bypass actor (the queue's preflight refuses that), and revoke the
  key on the App's page if it may have leaked.
- **Tokens in the runner.** Each token is minted per use with only contents/issues/pull-requests
  write and checks/actions read — never workflows — and lives at most one hour. The private key is
  only handed to the token-minting step, not to the agent; the agent's process can read its own
  run's token and the model credential. A machine-user token (`AGENT_GH_TOKEN`) does not expire
  that fast: scope it to those repos, give the machine user no other access, set an expiry. Treat a
  leak as "someone can open PRs as the agent" — which the guards and the required checks still
  judge. Metered credentials have a monthly USD cap in the queue, not at the
  provider: set a spend limit at the provider too.
- **`pull_request_target` runs with secrets available to the workflow.** The `guards` job never
  checks out or executes PR code; it reads the diff through the API. The red → green **run** job
  does execute PR code: it is limited to bot-authored PRs on `bug` issues, runs with
  `contents: read`, references no secrets, uses `persist-credentials: false`, no cache and a
  timeout, and its verdict is computed by a separate job that only reads its outputs. That job
  has `pull-requests: write` to post those outputs as one PR comment, inside a code fence: the
  text is the PR code's, so treat it as untrusted. It never checks out PR code. For any PR
  that is not the bot's, guards skip every checkout.
- **PR code on your runner.** The red → green run job and the agent itself execute code on
  whatever `RAIL_RUNS_ON` points at. On self-hosted runners or ARC that is code running inside
  your network, at the same trust level as the agent. Never point it at a privileged runner
  (docker-in-docker, host mounts), never at a non-ephemeral runner that keeps state between jobs,
  and keep those runners off networks they do not need.
- **Test runners in `@claude` runs on the agent's PRs.** claude-code-action denies commands that
  run checkout code (interpreters, test runners, package managers, shells) on any PR whose author
  is a bot or lacks write access (`restrict_untrusted_prs`). DesaRail lifts that only when the
  PR's author is `RAIL_BOT`, so `@claude` can run the tests on the agent's own PR; for every other
  PR (other Apps such as dependabot, other bots, authors without write access) and whenever
  `RAIL_BOT` is unset, the restriction stays on. This assumes that only accounts with write access
  and the agent's App can push to `agent/*` branches, as on any branch of a repo without
  forks in play (fork PRs are skipped). Code there was written by the agent, which already runs
  commands with the same tokens when the queue dispatches it, or by someone with write access.
  If others can push to those branches (a broad collaborator list, a second App with
  `contents: write`), treat their code as untrusted and do not use `@claude` on those PRs.
- **Prompt injection through issues and comments.** In a repo where strangers can open issues or
  comment, the queue ignores them as triggers (only `RAIL_ADMINS` can add `agent` or comment
  `@claude`), but once a task runs the agent reads the issue and its comments, and any file or page
  it fetches. Keep untrusted text out of agent issues (write the issue yourself; do not label a
  stranger's issue as is), restrict who can comment where you can (lock the conversation, limit
  interactions), and treat the agent as untrusted code: the controls above limit what a hijacked
  agent can merge, not what it tries.
- **Self-hosted runners on public repos.** GitHub recommends self-hosted runners only for private
  repositories: a fork's PR can run code on them. DesaRail's reusables refuse it — their first
  job fails if the repository is public and `RAIL_RUNS_ON` is not a GitHub-hosted label, so no job
  that runs PR code is ever scheduled there. Public repos run on GitHub-hosted runners. That first
  job runs on a GitHub-hosted runner when the event says the repo is public, and on `RAIL_RUNS_ON`
  otherwise: in a private repo, so it costs no hosted minutes, and on events with no repository in
  the payload (the queue's cron). It only runs DesaRail's code from the pinned commit, and it
  reads the visibility again by API and refuses if it cannot. So on a public repo with a
  self-hosted `RAIL_RUNS_ON`, the worst case is that this one trusted job runs on your runner and
  refuses.
- **Pin DesaRail by commit sha.** The reusables receive your secrets and `guards / guards` is your required
  check. Call them with `@<full commit sha>` of a release you reviewed, not `@v0`: whoever can move
  a tag controls both.
- **Admins' own mistakes.** An admin can label anything, remove `blocked`, merge a red PR by hand
  or bypass a ruleset. DesaRail records the reasons in comments; it does not stop admins.

## Reporting a vulnerability

Please use GitHub's private vulnerability reporting on this repository ("Security" tab →
"Report a vulnerability"). Do not open a public issue for security problems.
