# Setup

From an empty repo to the first agent PR. Do the steps in order: several of them close a hole that
the next one relies on.

## Before you start

- **No cluster needed.** GitHub-hosted runners (`ubuntu-latest`, the default) are enough.
  Self-hosted runners on Kubernetes (ARC) are optional; see the end of this page.
- **Self-hosted runners only for private repos.** GitHub recommends using self-hosted runners
  only with private repositories, because forks of a public repository can run dangerous code on
  your runner machine by opening a pull request that executes it in a workflow
  ([GitHub Docs: secure use reference](https://docs.github.com/en/actions/reference/security/secure-use),
  [adding self-hosted runners](https://docs.github.com/en/actions/how-tos/manage-runners/self-hosted-runners/add-runners)).
  In a **public** repo leave `RAIL_RUNS_ON` unset. The reusables enforce this: their first job
  runs on a GitHub-hosted runner and fails if the repository is public and `RAIL_RUNS_ON` is not a
  GitHub-hosted label, before anything runs on your infrastructure.
- **Required checks need a plan that has them.** The guards only stop a PR when `main` is
  protected and `guards / guards` is a required check (section 6). GitHub Free has no rulesets on
  private repositories (creating one answers 403 "Upgrade to GitHub Pro or make this repository
  public"); see "Private repo on GitHub Free" in section 6
  ([GitHub Docs: converting branch protections to rulesets](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-rulesets/converting-branch-protections-to-rulesets),
  [managing a branch protection rule](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/managing-protected-branches/managing-a-branch-protection-rule)).
  Without them the guards still run and report, but they warn and do not stop anything; the
  installer says so, and the queue refuses to dispatch with auto-merge on while `guards / guards` is not a
  required check on `main`.
- **Quota.** With a subscription credential (`CLAUDE_CODE_OAUTH_TOKEN`), the queue's runs consume
  the same usage windows (5-hour and weekly) as your own interactive use of that subscription.
- **Your own identity and credentials.** DesaRail ships no credentials and there is no shared
  DesaRail App. Each adopter (a person or an organization) registers their own GitHub App (or, as
  an alternative, a machine user with a token) and brings their own model credential (sections 1–3).
- **No clone or fork needed.** Your repo calls `uses: karim090/DesaRail/...@<full commit sha>` and
  you copy the wrappers from `templates/`. Fork only if you want to modify DesaRail.

> **Hard precondition: a protected `main` with required checks.** The agent's identity has `contents: write`.
> Without branch protection or a ruleset on `main` that requires a pull request and the `guards / guards`
> check, the agent can push straight to `main` or merge its own PR, and the guards are only advice.
> Do not add the `agent` label to anything before section 6 is in place, or, on a private repo on
> GitHub Free, before `RAIL_AUTOMERGE=false` is set (section 6 says what that leaves open).

## Quick install

`scripts/install.py` and `scripts/doctor.py` automate the manual steps below, which stay the
reference path:

- **`install.py`** writes the wrappers and the issue template into your clone (you commit and push
  them), creates the labels and the variables, and prints every change it makes. It never reads
  or sets a secret. The ruleset on `main` (`guards / guards` and `guards / red-green` required) is
  created only once `guards` is on the default branch: a required check that never ran blocks
  every PR. So the usual flow is to run it, push `.github/`, let `guards` run once on a PR, and run
  it again. `--dry-run` prints what it would do.
- **`doctor.py`** prints an ok / missing / unverified / info list, using the same preflight the
  queue runs before dispatching. Read-only.

Run both from a clone of the **target** repository, with `gh` logged in as one of its admins:

```bash
git clone https://github.com/karim090/DesaRail ~/DesaRail          # once, anywhere
cd <your-repo-clone>
python3 ~/DesaRail/scripts/install.py --ref <DesaRail release sha> --bot <app-slug>[bot]
#   add --no-automerge on a private repo on GitHub Free (section 6), --admins a,b to list admins
python3 ~/DesaRail/scripts/doctor.py <owner>/<repo>
```

`<DesaRail release sha>` is the full commit sha of the latest release's tag (section 8).

## 1. The agent's identity: your own GitHub App

Everything the agent does — pushes, PRs, comments — is done by an identity that is not you.
By default that identity is **your own GitHub App**. No new account is needed.

Why a separate identity:

- The queue only accepts the `agent` label when a login in `RAIL_ADMINS` added it, and never
  when `RAIL_BOT` did, even if it is listed as an admin. Same for `@claude` comments. The agent
  cannot queue, unblock or wake itself up.
- The guards judge every PR whose author (or pusher) is `RAIL_BOT`, whatever branch it comes from.
- With your own token, the agent's PRs would look like yours.

There is **no shared public DesaRail App**: tokens are minted with your App's private key, so each
adopter (a person or an organization) registers their own, and an App is never shared between
owners — the "the bot never counts as an admin" rule and `RAIL_ADMINS` depend on that.

**Step by step**

1. **Sign in to GitHub first**, then open the registration form with the permissions pre-filled
   (GitHub's "register a GitHub App using URL parameters"). If the link sends you through the
   login page, the redirect keeps only the first parameter and the permissions come back empty:
   open the link again once signed in. Replace `<your-app-name>` with a name of your choice
   (app names are global):

   - Personal account:
     `https://github.com/settings/apps/new?name=<your-app-name>&description=DesaRail%20agent&url=https://github.com/karim090/DesaRail&public=false&webhook_active=false&contents=write&issues=write&pull_requests=write&metadata=read&checks=read&actions=read`
   - Organization: the same parameters on
     `https://github.com/organizations/<ORG>/settings/apps/new?...`

2. **Check the form before creating it.** Repository permissions: Contents, Issues and Pull
   requests **Read and write**; Metadata, Checks and Actions **Read-only**; **Workflows: No
   access**; everything else No access. Webhook inactive; "Only on this account". If any of
   them is not pre-filled, set it by hand.
3. Create it, then **install it only on the repos that use DesaRail** ("Only select repositories").
   To add a repo to an App that is already installed: Settings → Applications → Installed GitHub
   Apps → your App → **Configure** → "Only select repositories" → add the repo → **Save**. For an
   organization it is the same path under the organization's Settings. The permissions do not
   change, and nothing needs to be re-created.
4. On the App's page, copy the **Client ID** and **generate a private key** (a `.pem` file).
5. In each repo (or the organization):
   - variable `RAIL_APP_CLIENT_ID` = the Client ID;
   - secret `RAIL_APP_PRIVATE_KEY` = the full contents of the `.pem`;
   - variable `RAIL_BOT` = `<app-slug>[bot]` (the slug is in the App's URL).

   Set secrets from the terminal, so their values never go through a web form, a chat or your
   shell history:

   ```bash
   gh secret set RAIL_APP_PRIVATE_KEY -R <owner>/<repo> < path/to/your-app.private-key.pem
   gh secret set CLAUDE_CODE_OAUTH_TOKEN -R <owner>/<repo>    # prompts for the value
   gh variable set RAIL_APP_CLIENT_ID -R <owner>/<repo> --body <client-id>
   gh variable set RAIL_BOT -R <owner>/<repo> --body '<app-slug>[bot]'
   gh secret list -R <owner>/<repo>                           # names only, to check
   ```
6. Delete the `.pem` from your disk once it is stored. It is the most sensitive secret of the
   setup (see `SECURITY.md`).

**How the one-hour token is handled.** An App installation token lives one hour, and agent runs
can last longer: a run that pushed at minute 70 with the token it started with lost the finished
work. So the agent only **commits**; after it finishes, the workflow mints a **new** token and
pushes the branch, opens the PR and enables auto-merge (see `docs/run-contract.md`). Saving partial
work on an interruption also uses a fresh token. Each token is requested with only contents,
issues and pull-requests write and checks/actions read — never workflows — even if the App was
given more.

**Manual test of "no workflows" (do it once).** Pushing a change under `.github/workflows/` with
an App token must fail:

```bash
# APP_TOKEN: an installation token of your App, for example minted by actions/create-github-app-token
# in a throwaway workflow_dispatch job that runs these same commands
git clone https://x-access-token:<APP_TOKEN>@github.com/<owner>/<repo>.git /tmp/probe
cd /tmp/probe && git checkout -b agent/probe
mkdir -p .github/workflows && printf 'name: probe\non: workflow_dispatch\njobs: {}\n' > .github/workflows/probe.yml
git add . && git commit -m probe && git push origin agent/probe
# expected: rejected (refusing to allow a GitHub App to create or update workflow ... without `workflows` permission)
```

If that push succeeds, the App has the Workflows permission: remove it on the App's settings page.

Do **not** add the App as a bypass actor ("Integration") of any ruleset: the queue's preflight
refuses to dispatch when it is one, because the App could then merge around the required checks.

## 2. Alternative: a bot machine user and a personal token (`AGENT_GH_TOKEN`)

If you cannot use an App, a separate GitHub user ("machine user") works too. When the secret
`AGENT_GH_TOKEN` is set it **wins** over the App. Set `RAIL_BOT` to the machine user's login and
give it write access to the repos it works on, nothing more.

Each adopter creates their own machine user; it is never shared. GitHub's Terms of Service allow a
person to keep no more than one free machine account in addition to their free personal account;
a human creates it, accepts the terms and is responsible for it, and it is used only for
automated tasks; accounts registered by bots or automated methods are not allowed
([GitHub Terms of Service](https://docs.github.com/en/site-policy/github-terms/github-terms-of-service),
[types of GitHub accounts](https://docs.github.com/en/get-started/learning-about-github/types-of-github-accounts)).
It needs its own e-mail address.

The token must let the machine user push branches, open PRs and comment, and must **not** let it
push anything under `.github/workflows/`. Which kind of token works depends on who owns the repo.
A fine-grained token is tied to one resource owner and only reaches repositories owned by that
owner (the machine user itself, or an organization it is a member of); working on a repo where
the user is only a collaborator is listed by GitHub as a current gap of fine-grained tokens, for
which classic tokens are the fallback
([GitHub Docs: managing your personal access tokens](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens),
checked 2026-12; GitHub says these gaps may close, so re-check). Two paths:

**A. Repo in an organization (a free organization works).** Make the machine user a member with
write access to the repos it works on. Logged in as it, create a **fine-grained** token with the
organization as resource owner: only those repos; **Contents**, **Pull requests**, **Issues**:
read and write (Metadata: read is implied); **no Workflows permission**; an expiry.

**B. Repo owned by a personal account.** The machine user can only be a collaborator there, so a
fine-grained token does not reach it. Use a **classic** token with the `repo` scope and
**without** the `workflow` scope: pushes that touch `.github/workflows/` are rejected without that
scope ([GitHub Docs: scopes for OAuth apps](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/scopes-for-oauth-apps)).
`repo` covers every repository the machine user can reach, so give it access to nothing else.

Store it as the secret `AGENT_GH_TOKEN`. Run the same manual test as for the App, with this token:
the push under `.github/workflows/` must be rejected.

## 3. Model credential

Set one (or more) of `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` (generated with
`claude setup-token`), or `RAIL_KEY_<NAME>` with `RAIL_PROVIDER_<NAME>_URL`. See the README's
"Model credentials". Metered credentials are only used with a monthly cap
(`RAIL_MONTHLY_CAP_USD_<NAME>` > 0); the cap is summed over every repo readable by
`RAIL_SPEND_TOKEN` (a read-only token with Actions: read on those repos). Without that token, or
if reading a repo fails, metered providers are not used. Check your plan's terms for automated use.

## 4. Copy the wrappers

From this repo:

| Copy | To |
|---|---|
| `templates/workflows/agent.yml` | `.github/workflows/agent.yml` (keep `name: Agent`) |
| `templates/workflows/queue.yml` | `.github/workflows/queue.yml` |
| `templates/workflows/guards.yml` | `.github/workflows/guards.yml` |
| `templates/ISSUE_TEMPLATE/agent.yml` | `.github/ISSUE_TEMPLATE/agent.yml` |

Replace `@v0` with the full commit sha of the DesaRail release you reviewed (section 8).

If you give the agent or queue wrapper another file name, set `RAIL_AGENT_WORKFLOW` /
`RAIL_QUEUE_WORKFLOW` to it (section 7): the queue dispatches the agent wrapper and reads both by
file name. Keep `name: Agent` in the agent wrapper whatever the file is called. The guards
wrapper can have any name. DesaRail's own repo does this: there `agent.yml`, `queue.yml` and
`guards.yml` are the reusables, so its wrappers are `rail-*.yml`.

Add a `CLAUDE.md` at the root that says how to install dependencies and run the tests. If the
agent needs extra setup (browsers, system packages), put it in `.github/desarail/prepare.sh`;
it runs before the agent with Python 3.12 available, and a failure there does not stop the run.
It has no git credential: if it needs a private dependency, give it its own.

Create the labels `agent`, `in-progress`, `blocked`, `paused` and `bug` (and `type:*`, `area:*`
if you use them).

## 5. Protect what the agent must not change

Two barriers. The code guard holds everywhere; rulesets stop the push earlier where available.

**First barrier: push rulesets (where your plan supports them).** A push ruleset can block pushes
that touch given paths, with bypass only for humans: block `.github/**`, `**/CLAUDE.md`,
`**/AGENTS.md`, `.claude/**` and `**/CODEOWNERS` for everyone except your admins. Push rulesets
apply to private and internal repositories, and which plans include them has changed over time —
verify in your own account's settings. A branch ruleset that restricts updates and deletions of
`main` and of tags (bypass: admins only) also keeps the bot off them.

**The barrier that always holds: the `guards / guards` check.** It rejects any bot PR that changes those
paths (plus your `RAIL_PROTECTED_PATHS`), whatever the plan. See [guards.md](guards.md).

**CODEOWNERS.** If you use it, list your admins as owners of `/.github/`, `CLAUDE.md`,
`AGENTS.md`, `/.claude/` and `CODEOWNERS` itself, and enable "require review from code owners"
in the ruleset. CODEOWNERS is itself a protected path: a PR that edits it is rejected by the guard.

## 6. Protect `main` and require the checks (precondition)

Create a branch ruleset on `main`: require a pull request, require status checks — your tests,
`guards / guards` and `guards / red-green` — and allow auto-merge in the repo settings.

Until then, keep `RAIL_AUTOMERGE=false` (or no `agent` labels at all): the queue will not
dispatch with auto-merge on while `guards / guards` is not required.

Add each check to the ruleset **only after you have seen it run once on a PR**. A required check
that never reports blocks every PR forever, with no error anywhere.

### Private repo on GitHub Free

Free has no rulesets on private repositories, so this section cannot be done there. Three options:

| Setup | Auto-merge | What it costs you |
|---|---|---|
| Private repo on Free, `RAIL_AUTOMERGE=false` (**default for this case**; `install.py --no-automerge`) | off | Every agent PR waits for a human. The guards run and comment on each PR but block nothing: read them before merging. Nothing stops the agent's identity from pushing to `main` except the prompt and your review of the result, so watch `main`'s history. |
| GitHub Pro (USD 4/month at the time of writing; check github.com/pricing) | on | Rulesets on private repos: follow this section as written. |
| Public repo, GitHub-hosted runners (`ubuntu-latest`) | on | Rulesets on Free. Self-hosted runners are refused on public repos (see the top of this page). Needs the `pull_request_target` policy below. |

`scripts/doctor.py` shows this case as `info` (not an error) when `RAIL_AUTOMERGE=false`.

### Public repo: allow `pull_request_target` for the guards

GitHub blocks `pull_request_target` on public repositories by default
([GitHub Docs](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target)).
Without an Actions policy that allows it, the guards wrapper ends in `startup_failure` on every
PR ("GitHub restricts `pull_request_target` on public repositories by default") and its checks
never report. Allow it for the guards wrapper only: Settings → Actions → **Policies** → new
policy, restrict events, targeted at that workflow path. Or with the API (repository admin):

```bash
gh api -X POST -H "X-GitHub-Api-Version: 2026-03-10" repos/<owner>/<repo>/actions/policies --input - <<'JSON'
{"name": "desarail-guards", "enforcement": "active",
 "conditions": {"workflow_path": {"include": [".github/workflows/guards.yml"], "exclude": []}},
 "rules": [{"type": "restrict_action_events", "parameters": {"allowed_events": ["pull_request_target"]}}]}
JSON
```

Use your guards wrapper's path in `include`. Scoping it to that one file matters: the rule lists
the events *allowed*, so a policy for the whole repo could block the queue's and your CI's events.
The guards are built for this event: they read the PR through the API and run its tests (the
red→green check) only on PRs authored or pushed by `RAIL_BOT`, never code from forks.
Private repositories are not affected.

`guards` runs on `pull_request_target`: GitHub uses the workflow file from the base branch, so a
PR cannot change the guard that judges it.

## 7. Variables

Repository or organization **variables** (Settings → Secrets and variables → Actions → Variables).
The reusables read the caller's `vars`, so each repo can override an organization value.
Empty or invalid = default; nothing defaults to "paused".

| Variable | Default | Meaning |
|---|---|---|
| `RAIL_ADMINS` | (empty) | Comma-separated logins, no spaces, that may add `agent` and comment `@claude`. **Empty = nothing is dispatched.** |
| `RAIL_APP_CLIENT_ID` | (empty) | Client ID of your GitHub App (the agent's default identity). |
| `RAIL_BOT` | (empty) | The agent's login: `<app-slug>[bot]` with an App, the machine user's login with a PAT. Never counts as an admin, even if listed. |
| `RAIL_REVIEWER` | (empty) | Login mentioned on PRs that wait for a human. |
| `RAIL_PAUSED` | `false` | `true` = the queue dispatches nothing and touches no labels. |
| `RAIL_AUTOMERGE` | `true` | `false` = agent PRs wait for a human instead of enabling auto-merge. The file `.github/desarail/no-automerge` does the same whatever this says (below). |
| `RAIL_AGENT_WORKFLOW` | `agent.yml` | File name of your agent wrapper in `.github/workflows/`, if you named it differently. The queue dispatches it and reads its runs. Bare `.yml`/`.yaml` name only. Keep the workflow's `name: Agent`. |
| `RAIL_QUEUE_WORKFLOW` | `queue.yml` | File name of your queue wrapper, if you named it differently (the queue reads its own previous runs). |
| `RAIL_NO_RESCUE` | `false` | `true` = stuck PRs wait for a human instead of being rescued. So does the file `.github/desarail/no-rescue`. |
| `RAIL_ORPHAN_GRACE_MIN` | `15` | Minutes before an `in-progress` issue with no run and no PR is declared orphaned. |
| `RAIL_MAX_RESCUES` | `3` | Automatic rescues per PR. |
| `RAIL_MODEL`, `RAIL_MODEL_<TYPE>` | (none) | `--model`, per task type (`type:*` label; none = `feature`). |
| `RAIL_MAX_TURNS`, `RAIL_MAX_TURNS_<TYPE>` | (none) | `--max-turns`, per task type. |
| `RAIL_PARALLEL` | `1` | Issues in flight at once per repo. Never two sharing an `area:*` label. |
| `RAIL_PROVIDERS` | built-ins with a secret, `anthropic,oauth` | Order in which providers are tried. |
| `RAIL_MONTHLY_CAP_USD_<NAME>` | `0` | Monthly USD cap of a metered provider; `0` or unset = not used. |
| `RAIL_QUOTA_THRESHOLD_<NAME>` | `1` | 0–1: treat a provider as exhausted when its last reported usage window reaches this fraction. |
| `RAIL_PROVIDER_<NAME>_MODEL` | (none) | Model override for that provider. |
| `RAIL_PROVIDER_<NAME>_URL` | (none) | Anthropic-compatible base URL of a custom provider. |
| `RAIL_TIMEOUT_MIN` | `45` | Agent job timeout. |
| `RAIL_PROMPT_EXTRA` | (empty) | Text appended to the agent prompt. |
| `RAIL_RUNS_ON` | `ubuntu-latest` | Runner label (for example an ARC scale set name). |
| `RAIL_PROTECTED_PATHS` | (empty) | Comma-separated globs added to the built-in protected paths. |
| `RAIL_TEST_COMMAND` | (empty) | Command for red → green, with `{files}` replaced by the PR's test files. Empty = bug PRs are "not verified" and wait for a human. |
| `RAIL_RED_EXIT_CODES` | (empty) | Comma-separated exit codes that count as "red" (for pytest: `1`). Empty = any non-zero. |
| `RAIL_VOCABULARY` | (empty = the defaults) | JSON with the words you change: labels, task type names, issue headings, branch and artifact names, run title. See below. |

`<NAME>` is the provider name upper-cased with `-` turned into `_`.

**Locks that do not depend on a variable.** A variable can be deleted or misspelled
(`RAIL_AUTOMERGE=flase` leaves auto-merge on). For a repo where a human must merge every PR,
commit an empty file to the default branch:

- `.github/desarail/no-automerge`: publish never enables auto-merge, the queue disables it on
  agent PRs that already had it and skips the auto-merge preflight, as with
  `RAIL_AUTOMERGE=false`.
- `.github/desarail/no-rescue`: stuck PRs are blocked for a human instead of rescued.

They are read from the default branch through the API, never from the agent's workspace. A
read that fails counts as present. The guards reject agent PRs that touch `.github/`, so the
agent cannot remove them through a PR. The files only switch things off: deleting one gives the
decision back to the variable. `scripts/doctor.py` shows both.

**Your own words (`RAIL_VOCABULARY`).** One JSON object with only the keys you change; every
DesaRail script (queue, guards, red-green, publish, the agent's prompt, doctor, install) reads it
through the same loader. Example, for a repo that already has its own labels and branches:

```json
{"agent": "ai-task", "in_progress": "ai-working", "type_prefix": "kind:",
 "types": {"analysis": "research"}, "depends_on": "Blocked by",
 "branch_prefix": "bot/issue-", "run_title": "Bot #"}
```

Keys and defaults: `agent`, `in_progress`, `blocked`, `paused`, `bug` (labels); `type_prefix`
(`type:`), `area_prefix` (`area:`), `provider_prefix` (`provider:`); `types` (internal type →
name after `type_prefix`; only the ones you rename); `depends_on`, `scenarios` (issue headings);
`branch_prefix` (`agent/issue-`), `partial_prefix` (`agent-partial/issue-`);
`cost_artifact_prefix` (`desarail-cost-`); `run_title` (`Agent #`); `oauth_provider` (`oauth`:
the name of the built-in `CLAUDE_CODE_OAUTH_TOKEN` provider in `RAIL_PROVIDERS`, the provider
label and `RAIL_QUOTA_THRESHOLD_<NAME>`).

- An invalid value (bad JSON, a misspelled key, two labels equal, one branch prefix starting the
  other...) stops the queue, the guards and the agent with an error. It never falls back to
  the defaults: a queue looking for `agent` on issues labeled `ai-task` would dispatch nothing
  and say nothing.
- `run_title` is read by your agent wrapper's `run-name` too. Copy `run-name` from
  `templates/workflows/agent.yml` (wrappers from v0.1.4 or older do not read it); `doctor.py`
  flags a wrapper that does not.
- `scripts/doctor.py` prints the effective vocabulary and where it comes from; `install.py`
  creates the labels and the issue template in your words. Set the variable before running it.
- Changing a word on a repo with work in flight: open issues, branches and PRs keep the old
  names, and the queue stops seeing them. Change it with the queue paused and nothing in flight.

**Secrets:** `RAIL_APP_PRIVATE_KEY` (the App's private key) **or** `AGENT_GH_TOKEN` (machine-user token; wins if set) — one of them is required; `ANTHROPIC_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN`,
`RAIL_KEY_<NAME>`, `RAIL_SPEND_TOKEN`, `RAIL_NOTIFY_WEBHOOK` (optional URL; the queue POSTs JSON
`{"title","message","repository","issue"}` when it blocks something; a failed notification never
stops the queue). The wrappers pass them with `secrets: inherit`.

## 8. Pin your dependencies

- **DesaRail by full commit sha.** The templates say `@v0`; replace it with the full sha of the
  release you reviewed: the commit of the latest tag on
  [Releases](https://github.com/karim090/DesaRail/releases), for example
  `gh api repos/karim090/DesaRail/commits/v0.1.1 --jq .sha` (works for any tag). The reusables receive your secrets (`secrets: inherit`) and `guards / guards` is
  your required check: whoever can move a tag controls both. Inside a run, the reusables load
  DesaRail's composite actions from the same commit as the reusable itself
  (`job.workflow_sha`), never from a tag.
- `anthropics/claude-code-action`: pinned by commit sha here. Its `v1` tag moves with its main
  branch, so a pin by tag can change under you.
- Every other action in the reusables is pinned by sha with the tag in a comment.

## 9. First run

1. Open an issue with the "Task for the agent" template: a brief, at least one
   GIVEN / WHEN / THEN scenario, what is out of scope.
2. As an admin, add `agent`. The `Queue` workflow runs, labels it `in-progress` and dispatches
   `Agent`.
3. The agent commits on `agent/issue-N` and writes the PR body; the workflow pushes the branch and
   opens the PR. `guards / guards` (and, for `bug`, `guards / red-green`) run.
4. Green + auto-merge → merged → the issue closes → the queue picks the next one.

Debug with `gh workflow run queue.yml -f dry_run=true` (or the file name in
`RAIL_QUEUE_WORKFLOW`, for example `gh workflow run rail-queue.yml -f dry_run=true`): the queue
prints its decision (a summary line) without touching labels or dispatching.

## Self-hosted on Kubernetes with ARC

One ephemeral pod per job, starting from a bare k3s (or any Kubernetes) cluster: install Actions
Runner Controller, create a runner scale set that uses DesaRail's runner image, and set
`RAIL_RUNS_ON` to the scale set's name. Step by step in
[`image/README.md`](../image/README.md#self-hosted-on-kubernetes-with-arc-one-pod-per-job).
`ubuntu-latest` stays the default: you can switch any time by setting or clearing `RAIL_RUNS_ON`.
