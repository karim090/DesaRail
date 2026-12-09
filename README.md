# DesaRail

Turn GitHub issues into pull requests written by Claude Code, with the safety rails in code.

An admin adds the `agent` label to an issue. A queue (a GitHub Actions workflow) picks it when the
repo is free and its dependencies are merged, dispatches a headless Claude Code run
([`anthropics/claude-code-action`](https://github.com/anthropics/claude-code-action)) under your
own GitHub App's identity; the agent commits, and the workflow pushes and opens a PR with `Closes #N`. Required checks — your tests plus DesaRail's
guards — decide whether it merges on its own or waits for a human.

```
issue + label `agent` (added by a login in RAIL_ADMINS)
  → queue.yml  (wrapper in your repo) → DesaRail queue    → picks the next issue
  → agent.yml  (wrapper in your repo) → DesaRail agent    → claude-code-action, as your App
  → branch agent/issue-N → PR "Closes #N"
  → required checks: your tests + `guards / guards` + `guards / red-green` → auto-merge, or a human reviews
  → merge → issue closes → the queue dispatches the next one
```

Before you start:

- **No cluster needed.** GitHub-hosted runners are enough; self-hosted runners on Kubernetes (ARC)
  are optional, and only for private repositories (DesaRail refuses them on public repos).
- **Which plan, which setup.** The guards stop a PR only when a ruleset on `main` requires them,
  and GitHub Free has no rulesets on private repositories (the API answers 403). Pick one:
  - **Private repo on Free (the documented default there):** `RAIL_AUTOMERGE=false`
    (`install.py --no-automerge`). Every agent PR waits for a human; the guards report on each PR
    but block nothing, so whoever merges reads them.
  - **GitHub Pro** (USD 4/month at the time of writing; check github.com/pricing): rulesets on
    private repos, so auto-merge can stay on.
  - **Public repo** with GitHub-hosted runners (`ubuntu-latest`): rulesets on Free, auto-merge can
    stay on. Self-hosted runners are not allowed there. GitHub blocks `pull_request_target` on
    public repos by default, so the guards wrapper needs an Actions policy that allows it
    (`docs/setup.md`, section 6).
- **Quota.** With a subscription credential, the queue's runs consume the same usage windows
  (5-hour and weekly) as your own use of that subscription.
- **Your own identity and credentials.** DesaRail ships no credentials and there is no shared
  DesaRail App: you register your own GitHub App (or use a machine user with a token) and bring
  your own model credential. Nothing to clone: call it with `uses:` and copy the wrappers.

It is a thin layer over `claude-code-action`. What it adds:

- **A queue** per repo: one run at a time (or `RAIL_PARALLEL`, never two issues sharing an
  `area:*` label), `Depends on #N` honoured only when the dependency is closed as completed,
  dependency cycles and dead dependencies reported instead of waiting forever, orphaned runs
  detected, quota cuts told apart from failures, interrupted runs resumed once from a partial-work
  branch, stuck PRs rescued a bounded number of times, then `blocked` with a comment.
- **A run contract**: fixed branch names, partial work saved on interruption, no background tasks
  in headless mode, a mandatory PR body ("What changes", "Out of scope", "What I did NOT do").
- **Guards** as a required check that the agent cannot edit: no deleting or weakening existing
  tests, no added `skip`/`only`/`xfail`, no changes to `.github/`, `CLAUDE.md`, `AGENTS.md`,
  `.claude/` or `CODEOWNERS`, size limits, and the PR body block.
- **Red → green** for bugs: the new test is run against the base commit (must fail) and against
  the PR (must pass), by the workflow, not by the agent's word.
- **A separate agent identity** (your GitHub App by default) that is never trusted as an admin:
  the agent cannot queue, unblock or wake itself up. It never holds a token that can change
  workflows, and the push happens with a freshly minted token, so long runs do not lose their work.
- **A runner image** and instructions for one ephemeral pod per job on Kubernetes (ARC).

Rules live in code, not in the prompt: an agent sometimes reports "tests pass" without running
them, or "fixes" a test by deleting it.

## Quick start

1. Read [`docs/setup.md`](docs/setup.md) and register your GitHub App (or `scripts/install.py` for
   the repo side).
2. Copy `templates/workflows/*.yml` to `.github/workflows/` and `templates/ISSUE_TEMPLATE/agent.yml`
   to `.github/ISSUE_TEMPLATE/` in your repo, replacing `@v0` with the full commit sha of the latest
   tag on [Releases](https://github.com/karim090/DesaRail/releases)
   (`gh api repos/karim090/DesaRail/commits/<tag> --jq .sha`). Or let `scripts/install.py` do it
   (see `docs/setup.md`, "Quick install").
3. Set the secrets and variables (at least `RAIL_APP_CLIENT_ID` + `RAIL_APP_PRIVATE_KEY`, or
   `AGENT_GH_TOKEN`; one model credential; `RAIL_ADMINS`; `RAIL_BOT`).
4. Add a `CLAUDE.md` that says how to run your tests.
5. Open an issue with the template, add the `agent` label, and watch the `Queue` and `Agent` runs.
6. After `guards / guards` and `guards / red-green` have run once, make them required checks in a ruleset on `main`.

Everything runs on `ubuntu-latest` by default. Self-hosted runners are optional
([`image/README.md`](image/README.md)).

## Agent identity

| Option | Configure | Notes |
|---|---|---|
| Your own GitHub App (default) | variable `RAIL_APP_CLIENT_ID`, secret `RAIL_APP_PRIVATE_KEY`, `RAIL_BOT=<app-slug>[bot]` | No extra account. Tokens last one hour; DesaRail mints a fresh one for the push. |
| A machine user's token | secret `AGENT_GH_TOKEN`, `RAIL_BOT=<login>` | Wins over the App when set. One machine user per adopter, per GitHub's terms. |

Either way: no Workflows permission, installed or granted only on the repos that use DesaRail.
Step by step in [`docs/setup.md`](docs/setup.md).

## Model credentials

DesaRail passes one of these to `claude-code-action`; it supports both:

| Secret | What it is |
|---|---|
| `ANTHROPIC_API_KEY` | An Anthropic API key, billed per use. Used only with a monthly cap (`RAIL_MONTHLY_CAP_USD_ANTHROPIC`). |
| `CLAUDE_CODE_OAUTH_TOKEN` | A Claude Code OAuth token, generated with `claude setup-token`. |
| `RAIL_KEY_<NAME>` + `RAIL_PROVIDER_<NAME>_URL` | Any other Anthropic-compatible endpoint, billed per use, with its own monthly cap. |

`RAIL_PROVIDERS` sets the order in which configured credentials are tried. Check the terms of
your own plan or agreement for automated and CI use of whichever credential you choose; DesaRail
does not decide that for you.

## Layout

| Path | What |
|---|---|
| `.github/workflows/agent.yml` | Reusable: the agent job |
| `.github/workflows/queue.yml` | Reusable: one pass of the queue |
| `.github/workflows/guards.yml` | Reusable: guards and red → green (on `pull_request_target`) |
| `actions/queue`, `actions/guards`, `actions/provider` | Composite actions with the Python logic (stdlib only) |
| `templates/` | What each consuming repo copies |
| `image/` | Runner image for self-hosted runners |
| `tests/` | Unit tests; the queue and guard actions run them before acting |
| `docs/` | [setup](docs/setup.md) · [run contract](docs/run-contract.md) · [guards](docs/guards.md) · [pitfalls](docs/pitfalls.md) |

Pin what you consume. The templates say `@v0`; replace it with the **full commit sha** of the
release you reviewed: the reusables receive your secrets and `guards / guards` is your required check, so
whoever can move a tag controls both. Inside a run, DesaRail loads its composite actions from the
same commit as the reusable, never from a tag. Keep `claude-code-action` pinned by commit sha too,
as this repo does (its major tag moves).

Security model and what is **not** covered: [`SECURITY.md`](SECURITY.md).

## Contributing

CI runs the unit tests and `scripts/check_clean.sh` (generic hygiene patterns + gitleaks).
Maintainers also run a private layer of that check locally before publishing.

## Author

Karim Brizuela — karim090@gmail.com. Security reports go through GitHub's private
vulnerability reporting instead (see [`SECURITY.md`](SECURITY.md)).

## License

MIT. See [`LICENSE`](LICENSE).
