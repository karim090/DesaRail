# Runner image

`image/Dockerfile` is the official GitHub Actions runner image plus:

- `gh` (the queue, the guards and the agent all call it),
- `node` (the official runner image lacks it; `ubuntu-latest` has it),
- Playwright's headless Chromium in `/opt/pw-browsers`, so the agent can check a web UI in a
  real browser. Repos that use Playwright must pin the same version as `PLAYWRIGHT_VERSION`.

Everything is pinned: the base image by digest, `gh` and `node` by version and sha256. Bump them
together. GitHub stops accepting old runner versions roughly a month after each release: if jobs
sit in "Waiting for a runner" while runner pods start and die, bump the base image.

You do **not** need this image to use DesaRail. With `RAIL_RUNS_ON` unset everything runs on
`ubuntu-latest`. The image is for self-hosted runners.

## Build

`.github/workflows/image.yml` builds it on every pull request that touches `image/` and pushes
`ghcr.io/<owner>/desarail/runner:<sha>` (and `:<tag>` on release tags) from `main`.
Locally:

```bash
docker build -t desarail-runner image/
```

Use it by digest (`image@sha256:…`), not by a moving tag.

## Self-hosted on Kubernetes with ARC (one pod per job)

[Actions Runner Controller](https://github.com/actions/actions-runner-controller) (ARC), in
"runner scale set" mode, creates one **ephemeral** pod per job and deletes it when the job ends.
That gives every agent run, every queue pass and every guard check its own clean pod. The steps
below follow the public ARC quickstart and work on a bare k3s cluster with Helm installed.

### 1. Install the controller

```bash
helm install arc \
  --namespace arc-systems --create-namespace \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set-controller
```

### 2. Credentials for the scale set

ARC needs to register runners. Per the ARC docs, a GitHub App is the recommended way; a
classic PAT also works for a quick start. Store it as a Kubernetes secret in the runners'
namespace:

```bash
kubectl create namespace arc-runners
# GitHub App (recommended by ARC):
kubectl create secret generic arc-github -n arc-runners \
  --from-literal=github_app_id=<app id> \
  --from-literal=github_app_installation_id=<installation id> \
  --from-file=github_app_private_key=<path to the app's private key .pem>
```

This credential is ARC's, for registering runners. It is unrelated to the bot's `AGENT_GH_TOKEN`
and must not be reused for it.

### 3. Install a runner scale set with this image

`values.yaml`:

```yaml
githubConfigUrl: https://github.com/<owner>/<repo>   # or https://github.com/<org> for every repo of an org
githubConfigSecret: arc-github
minRunners: 0          # idle runners kept warm; 0 = a pod appears only when a job is assigned
maxRunners: 3          # hard cap of concurrent jobs: size it to the node's memory (see below)
template:
  spec:
    containers:
      - name: runner
        image: ghcr.io/<owner>/desarail/runner@sha256:<digest>
        command: ["/home/runner/run.sh"]
```

```bash
helm install desarail-runners \
  --namespace arc-runners \
  -f values.yaml \
  oci://ghcr.io/actions/actions-runner-controller-charts/gha-runner-scale-set
```

The scale set's name defaults to the Helm release name (`desarail-runners` here). That is the
label jobs target.

### 4. Point DesaRail at it

Set the repository (or organization) variable `RAIL_RUNS_ON=desarail-runners`. The agent, queue
and guards reusables run every job on it (the first job checks that the repository is private;
on a public repo it refuses). With a private repo and this variable set, no job uses a
GitHub-hosted runner.

```bash
kubectl get autoscalingrunnersets -n arc-runners
kubectl get pods -n arc-runners -w     # one pod per job, gone when the job ends
```

### Sizing and isolation

- `maxRunners` is bounded by node memory, not by CPU. Measure the peak memory of a real agent run
  with UI tests before raising it (as a reference, runs with browser tests peaked a bit over 1 GB).
- Runners are unprivileged. Do not add a privileged docker-in-docker scale set to the same label
  the agent uses: the agent can only change workflows if you give it that permission, but the
  label it runs on is where its code executes.
- Restrict the runners' egress with a NetworkPolicy (DNS + internet only, nothing in the cluster
  or LAN). See `SECURITY.md` for what stays open.
- Ephemeral pods mean nothing survives a run. DesaRail saves interrupted work to the branch
  `agent-partial/issue-N` (see `docs/run-contract.md`).
