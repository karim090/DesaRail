#!/usr/bin/env python3
"""The words DesaRail reads and writes in a repository: labels, label prefixes, task type names,
the "Depends on" and "Scenarios" words of an issue, the agent's branch names, the title of
its runs, the name of the unmetered provider and the cost artifact name. One loader for everything (queue, guards, red-green, publish, the agent's prompt,
doctor and the installer): two places that disagree on the branch name dispatch an issue twice.

Configured with ONE variable, RAIL_VOCABULARY: a JSON object with only the keys you change,
for example {"agent": "ai-task", "depends_on": "Blocked by"}. Unset = the defaults below. An
invalid value is an error, never a silent fallback to the defaults.

Usage: vocabulary.py --github-output <issue>   writes `branch`, `partial` (for that issue),
                                               `branch_prefix`, `partial_prefix`, `oauth_provider`
                                               and `cost_artifact_prefix` to $GITHUB_OUTPUT
       vocabulary.py --print                   prints the effective vocabulary as JSON
"""
import json
import os
import re
import sys
from dataclasses import dataclass, field, fields

TYPES = ("doc", "fix", "feature", "infra", "analysis", "rescue")
LABEL_KEYS = ("agent", "in_progress", "blocked", "paused", "bug")
PREFIX_KEYS = ("type_prefix", "area_prefix", "provider_prefix")
BRANCH_KEYS = ("branch_prefix", "partial_prefix")
_LABEL = re.compile(r"[^\s,][^,\n]{0,48}[^\s,]|[^\s,]")
_PREFIX = re.compile(r"[^\s,][^\s,]{0,30}")
_TYPE_NAME = re.compile(r"[A-Za-z0-9._-]{1,30}")
_WORDS = re.compile(r"[A-Za-zÀ-ÿ][A-Za-zÀ-ÿ ]{0,38}[A-Za-zÀ-ÿ]")
_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,60}")
_ARTIFACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}")
_TITLE = re.compile(r"[^\s\d][^\n\d]{0,38}")
_PROVIDER = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


class VocabularyError(ValueError):
    pass


@dataclass(frozen=True)
class Vocabulary:
    agent: str = "agent"
    in_progress: str = "in-progress"
    blocked: str = "blocked"
    paused: str = "paused"
    bug: str = "bug"
    type_prefix: str = "type:"
    area_prefix: str = "area:"
    provider_prefix: str = "provider:"
    # Internal type -> the name after type_prefix. Partial in RAIL_VOCABULARY: merged with these.
    types: dict = field(default_factory=lambda: {t: t for t in TYPES})
    depends_on: str = "Depends on"
    scenarios: str = "Scenarios"
    branch_prefix: str = "agent/issue-"
    partial_prefix: str = "agent-partial/issue-"
    cost_artifact_prefix: str = "desarail-cost-"
    # Title of an agent run = run_title + issue number. The agent wrapper's `run-name` builds it
    # from this same variable (templates/workflows/agent.yml); the queue attributes runs by it.
    run_title: str = "Agent #"
    # Name of the built-in provider that uses CLAUDE_CODE_OAUTH_TOKEN (RAIL_PROVIDERS, the
    # `provider:` label, RAIL_QUOTA_THRESHOLD_<NAME>...).
    oauth_provider: str = "oauth"

    def branch(self, issue):
        return f"{self.branch_prefix}{issue}"

    def partial(self, issue):
        return f"{self.partial_prefix}{issue}"

    def issue_of_branch(self, ref):
        """N of the agent's branch for issue N, or None. Pure."""
        m = re.fullmatch(re.escape(self.branch_prefix) + r"(\d+)", ref or "")
        return int(m.group(1)) if m else None

    def issue_of_run_title(self, title):
        """N of a run titled run_title + N, or None. Pure."""
        m = re.fullmatch(re.escape(self.run_title) + r"(\d+)", title or "")
        return int(m.group(1)) if m else None

    def type_label(self, task_type):
        return self.type_prefix + self.types[task_type]

    def type_of_label(self, label):
        """Internal type of a type label, or None (not a type label, or an unknown name). Pure."""
        if not label.startswith(self.type_prefix):
            return None
        name = label[len(self.type_prefix):]
        return next((t for t, n in self.types.items() if n == name), None)

    def as_dict(self):
        return {f.name: getattr(self, f.name) for f in fields(self)}


DEFAULT = Vocabulary()


def load(raw):
    """Vocabulary from the RAIL_VOCABULARY text ('' or None = defaults). Raises VocabularyError."""
    if raw is None or not raw.strip():
        return DEFAULT
    try:
        given = json.loads(raw)
    except ValueError as e:
        raise VocabularyError(f"RAIL_VOCABULARY is not valid JSON: {e}") from None
    if not isinstance(given, dict):
        raise VocabularyError("RAIL_VOCABULARY must be a JSON object")
    known = {f.name for f in fields(Vocabulary)}
    unknown = sorted(set(given) - known)
    if unknown:
        raise VocabularyError(f"RAIL_VOCABULARY has unknown keys {unknown}; known: {sorted(known)}")
    values = DEFAULT.as_dict()
    for key, value in given.items():
        if key == "types":
            if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
                raise VocabularyError("RAIL_VOCABULARY.types must map task types to names")
            bad = sorted(set(value) - set(TYPES))
            if bad:
                raise VocabularyError(f"RAIL_VOCABULARY.types: unknown task types {bad}; known: {list(TYPES)}")
            values["types"] = {**DEFAULT.types, **value}
        elif not isinstance(value, str):
            raise VocabularyError(f"RAIL_VOCABULARY.{key} must be a string")
        else:
            values[key] = value
    v = Vocabulary(**values)
    problem = _invalid(v)
    if problem:
        raise VocabularyError(f"RAIL_VOCABULARY: {problem}")
    return v


def _invalid(v):
    """Why the vocabulary is unusable, or None. Pure."""
    for key in LABEL_KEYS:
        if not _LABEL.fullmatch(getattr(v, key)):
            return f"{key} must be a label name (1-50 characters, no commas, no spaces at the ends)"
    labels = [getattr(v, k) for k in LABEL_KEYS]
    if len(set(labels)) != len(labels):
        return f"the labels {LABEL_KEYS} must all be different"
    for key in PREFIX_KEYS:
        if not _PREFIX.fullmatch(getattr(v, key)):
            return f"{key} must be 1-31 characters without spaces or commas"
    prefixes = [getattr(v, k) for k in PREFIX_KEYS]
    for a in prefixes:
        if any(b != a and b.startswith(a) for b in prefixes) or prefixes.count(a) > 1:
            return f"the prefixes {PREFIX_KEYS} must differ and none may start another"
        if any(label.startswith(a) for label in labels):
            return f"no label in {LABEL_KEYS} may start with a prefix ({a!r})"
    names = list(v.types.values())
    if not all(_TYPE_NAME.fullmatch(n) for n in names):
        return "type names must be 1-30 letters, digits, '.', '_' or '-'"
    if len(set(names)) != len(names):
        return "type names must all be different"
    for key in ("depends_on", "scenarios"):
        if not _WORDS.fullmatch(getattr(v, key)):
            return f"{key} must be words (letters and spaces, 2-40 characters)"
    for key in BRANCH_KEYS:
        b = getattr(v, key)
        if not _BRANCH.fullmatch(b) or "//" in b or ".." in b or b.endswith((".", "/.")):
            return f"{key} must be a branch name prefix (letters, digits, '.', '_', '-', '/')"
    if v.branch_prefix.startswith(v.partial_prefix) or v.partial_prefix.startswith(v.branch_prefix):
        return "branch_prefix and partial_prefix must differ and neither may start the other"
    if not _ARTIFACT.fullmatch(v.cost_artifact_prefix) or v.cost_artifact_prefix.startswith("transcript-"):
        return "cost_artifact_prefix must be letters, digits, '.', '_' or '-', not starting with transcript-"
    if not _TITLE.fullmatch(v.run_title):
        return "run_title must be 1-39 characters, no digits, not starting with a space"
    if not _PROVIDER.fullmatch(v.oauth_provider) or v.oauth_provider == "anthropic":
        return "oauth_provider must be lowercase letters, digits and '-', and not 'anthropic'"
    return None


def from_env(env=None):
    """Vocabulary from RAIL_VOCABULARY in the environment. Raises VocabularyError."""
    return load((os.environ if env is None else env).get("RAIL_VOCABULARY"))


def main(argv, env=os.environ):
    try:
        v = from_env(env)
    except VocabularyError as e:
        print(f"::error::{e}")
        return 1
    if argv[:1] == ["--print"]:
        print(json.dumps(v.as_dict(), ensure_ascii=False, indent=2))
        return 0
    if len(argv) == 2 and argv[0] == "--github-output" and argv[1].isdigit():
        with open(env["GITHUB_OUTPUT"], "a") as f:
            f.write(f"branch={v.branch(argv[1])}\npartial={v.partial(argv[1])}\n"
                    f"branch_prefix={v.branch_prefix}\npartial_prefix={v.partial_prefix}\n"
                    f"oauth_provider={v.oauth_provider}\ncost_artifact_prefix={v.cost_artifact_prefix}\n")
        return 0
    print("usage: vocabulary.py --print | --github-output <issue>", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
