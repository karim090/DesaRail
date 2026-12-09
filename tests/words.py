"""The suite runs under any vocabulary (RAIL_VOCABULARY, see actions/vocabulary). Fixtures are
written in the default words; tr() turns them into the active ones. CI runs everything three
times: the defaults, the shape of a migrated repo and a profile where every word differs.

A hard-coded word in DesaRail makes a test fail under the other profiles: the fixture says
tr("agent"), the code still writes "agent".
"""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "actions", "vocabulary"))
import vocabulary  # noqa: E402

V = vocabulary.from_env()
D = vocabulary.DEFAULT

# The shape of a repo migrated from an older rail: the same keys changed (labels, type prefix,
# two renamed types, provider prefix, both issue headings, both branch prefixes, a two-level
# partial prefix outside the work branch's namespace, cost prefix, run title, the unmetered
# provider) and the same ones kept (`bug`, `area:`). The real words of a given repo are not
# public: run the suite with them before a release (RAIL_VOCABULARY="$(cat <your file>)").
SAME_SHAPE = ('{"agent":"queued","in_progress":"working","blocked":"held","paused":"parked",'
              '"type_prefix":"task:","provider_prefix":"via:",'
              '"types":{"analysis":"study","rescue":"recovery"},'
              '"depends_on":"Waits for","scenarios":"Examples","branch_prefix":"bot/issue-",'
              '"partial_prefix":"wip/partial/issue-","cost_artifact_prefix":"bot-cost-",'
              '"run_title":"Bot #","oauth_provider":"subscription"}')
# Every word different from the defaults: also catches what SAME_SHAPE keeps equal.
ALL_DIFFERENT = ('{"agent":"go","in_progress":"busy","blocked":"stop","paused":"hold","bug":"defect",'
                 '"type_prefix":"kind/","area_prefix":"zone/","provider_prefix":"by/",'
                 '"types":{"doc":"docs","fix":"repair","feature":"feat","infra":"ops",'
                 '"analysis":"probe","rescue":"salvage"},'
                 '"depends_on":"Needs","scenarios":"Checks","branch_prefix":"bots/rail-",'
                 '"partial_prefix":"bots-wip/rail-","cost_artifact_prefix":"railcost-",'
                 '"run_title":"Run for #","oauth_provider":"max-plan"}')
PROFILES = {"default": "", "same-shape": SAME_SHAPE, "all-different": ALL_DIFFERENT}

_LABELS = {getattr(D, k): getattr(V, k) for k in vocabulary.LABEL_KEYS}
_TYPE_NAMES = {D.types[t]: V.types[t] for t in vocabulary.TYPES}
_RULES = [
    (re.compile(re.escape(D.partial_prefix)), lambda m: V.partial_prefix),
    (re.compile(re.escape(D.branch_prefix)), lambda m: V.branch_prefix),
    (re.compile(re.escape(D.cost_artifact_prefix)), lambda m: V.cost_artifact_prefix),
    (re.compile(re.escape(D.run_title)), lambda m: V.run_title),
    (re.compile(r"\b" + re.escape(D.type_prefix) + r"([A-Za-z0-9._-]*)"),
     lambda m: V.type_prefix + _TYPE_NAMES.get(m.group(1), m.group(1))),
    (re.compile(r"\b" + re.escape(D.area_prefix)), lambda m: V.area_prefix),
    (re.compile(r"\b" + re.escape(D.provider_prefix)), lambda m: V.provider_prefix),
    (re.compile(re.escape(D.depends_on)), lambda m: V.depends_on),
    (re.compile(re.escape(D.depends_on.lower())), lambda m: V.depends_on.lower()),
    (re.compile(re.escape(D.scenarios)), lambda m: V.scenarios),
    (re.compile(r"\b" + re.escape(D.oauth_provider) + r"\b"), lambda m: V.oauth_provider),
    (re.compile(r"(?<=_)" + re.escape(D.oauth_provider.upper()) + r"\b"),
     lambda m: V.oauth_provider.upper().replace("-", "_")),
    # A label alone or between backticks (messages name them `like this`).
    (re.compile(r"`(" + "|".join(map(re.escape, _LABELS)) + r")`"), lambda m: f"`{_LABELS[m.group(1)]}`"),
]


def tr(s):
    """s, written with the default words, in the active vocabulary."""
    if s in _LABELS:
        return _LABELS[s]
    for pattern, repl in _RULES:
        s = pattern.sub(repl, s)
    return s


if __name__ == "__main__":  # CI: RAIL_VOCABULARY="$(python3 tests/words.py same-shape)"
    print(PROFILES[sys.argv[1]])
