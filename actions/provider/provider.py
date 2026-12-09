#!/usr/bin/env python3
"""Provider of one agent run: which credential, URL and model it runs with.

- Dispatched by the queue: the issue's `provider:<name>` label decides (set by agent_queue.py).
  If that provider no longer has its secret, fall back to the first available one.
- `@claude` comment: the first of RAIL_PROVIDERS with a secret and a cap other than 0 (it does
  not look at exhaustion or spend: the queue does that when dispatching).
- Model: RAIL_PROVIDER_<SUFFIX>_MODEL > the queue's (RAIL_MODEL[_<TYPE>]) > RAIL_MODEL.
- Comments on the issue which provider and model it ran with, and prints
  `DESARAIL_PROVIDER=<name>` in the log (the queue reads it to know whom a usage-limit cut
  exhausted).

Outputs through GITHUB_OUTPUT (provider, model) and GITHUB_ENV (RAIL_OAUTH_TOKEN, RAIL_API_KEY,
ANTHROPIC_BASE_URL). Tests: tests/test_provider.py.
"""
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "queue"))
import agent_queue as q  # noqa: E402

# Anthropic-format endpoints of the built-ins (RAIL_PROVIDER_<SUFFIX>_URL overrides them).
FIXED_URL = {"anthropic": "https://api.anthropic.com"}


def choose(env, secrets, label=None):
    """(provider, notes): the label's one if usable; otherwise the first of the list. Pure."""
    notes = []
    if label:
        reason = q.available(label, env, secrets)
        if not reason:
            return label, notes
        notes.append(f"{label} (label): {reason}")
    for p in q.providers(env):
        reason = q.available(p, env, secrets)
        if not reason:
            return p, notes
        notes.append(f"{p}: {reason}")
    return None, notes


def credential(name, env, secret_values):
    """What to export to run with `name`. Pure.

    Returns (oauth, api_key, base_url, secret_used); what does not apply is empty.
    """
    secret = q.key_for(name, set(secret_values))
    value = secret_values.get(secret, "")
    if name == q.DEFAULT_UNMETERED:
        return value, "", "", secret
    return "", value, q.base_url_for(name, env) or FIXED_URL.get(name, ""), secret


def model_of(name, env, from_queue):
    """`--model`: the provider's, else the queue's, else RAIL_MODEL ("" = no flag). Pure."""
    for v in (env.get(f"RAIL_PROVIDER_{q.suffix(name)}_MODEL"), from_queue, env.get("RAIL_MODEL")):
        if (v or "").strip():
            return v.strip()
    return ""


def main():
    e = os.environ
    env = q.rail_env({"RAIL_VARS": e.get("RAIL_VARS", "")})
    values = {k: v for k, v in json.loads(e["RAIL_SECRETS_JSON"]).items() if isinstance(v, str) and v}
    issue = (e.get("RAIL_ISSUE") or "").strip()

    label = None
    if e.get("RAIL_BY_QUEUE") == "true" and issue:
        r = subprocess.run(["gh", "issue", "view", issue, "--json", "labels", "--jq", ".labels[].name"],
                           capture_output=True, text=True)
        label = q.provider_of(r.stdout.split()) if r.returncode == 0 else None
    name, notes = choose(env, set(values), label)
    for n in notes:
        print(f"provider {n}")
    if not name:
        sys.exit("no provider of RAIL_PROVIDERS has a usable secret (see above): the run cannot start")

    oauth, api_key, base_url, secret = credential(name, env, values)
    model = model_of(name, env, e.get("RAIL_QUEUE_MODEL"))
    print(f"DESARAIL_PROVIDER={name}")
    print(f"provider {name}: secret {secret}" + (f", URL {base_url}" if base_url else "")
          + f", model {model or '(action default)'}")

    for v in (oauth, api_key):
        if v:
            print(f"::add-mask::{v}")
    with open(e["GITHUB_ENV"], "a") as f:
        f.write(f"RAIL_OAUTH_TOKEN={oauth}\nRAIL_API_KEY={api_key}\n")
        if base_url:
            f.write(f"ANTHROPIC_BASE_URL={base_url}\n")
    with open(e["GITHUB_OUTPUT"], "a") as f:
        f.write(f"provider={name}\nmodel={model}\n")

    if issue:  # a failed comment never stops the run
        subprocess.run(["gh", "issue", "comment", issue, "--body",
                        f"Running with provider `{name}`, model `{model or 'action default'}`."],
                       capture_output=True, text=True)


if __name__ == "__main__":
    main()
