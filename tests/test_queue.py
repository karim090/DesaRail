"""Tests of the queue. Run: python3 tests/test_queue.py

Each one encodes an incident or a rule of the queue, not an implementation detail.
"""
import contextlib
import io
import json
import os
import re
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))  # -I runs leave it out
import words  # noqa: E402
from words import V, tr  # noqa: E402
sys.path.insert(0, os.path.join(ROOT, "actions", "queue"))
import agent_queue as q  # noqa: E402

DONE = ("closed", "completed")
ADMIN = "admin1"
BOT = "the-bot"
ADMINS = {ADMIN}
# Default branch rules that pass the preflight: guards is required.
GOOD_RULES = [{"type": "required_status_checks", "ruleset_id": 1, "parameters": {
    "required_status_checks": [{"context": "guards / guards"}]}}]


def lock_files(present):
    """gh_get for the lock files: `present` = names in .github/desarail/ of o/r, None = the
    API fails."""
    def get(path):
        if present is None:
            return None
        if path == "repos/o/r/contents/.github":
            return [{"name": "workflows", "type": "dir"}] + (
                [{"name": "desarail", "type": "dir"}] if present else [])
        if path == "repos/o/r/contents/.github/desarail":
            return [{"name": x, "type": "file"} for x in present]
        return None
    return get


def issue(n, body="", labels=(tr("agent"),), labeler=ADMIN):
    return {"number": n, "body": body, "labels": list(labels), "labeler": labeler}


class Dependencies(unittest.TestCase):
    def test_heading_format(self):
        # Heading and the #N on the following line.
        body = tr("## Brief\nx\n\n## Depends on\n#1 (state + MCP) merged.\n\n## What\n#9 no")
        self.assertEqual(q.dependencies(body), {1})

    def test_inline_format_several(self):
        self.assertEqual(q.dependencies(tr("Depends on: #3 and #7\nSee #4")), {3, 7})

    def test_dependency_on_another_repo_does_not_count_as_local(self):
        # An issue depending on other-repo#19 used to jam the queue looking for #19 of this
        # repo. Cross-repo dependencies are launched by hand.
        body = tr("## Depends on\n`acme/other-repo#19` (registry) and #2")
        self.assertEqual(q.dependencies(body), {2})

    def test_numbers_outside_depends_on_do_not_count(self):
        # Mentioning an issue does not make it a dependency: otherwise a passing reference
        # stops the queue forever.
        self.assertEqual(q.dependencies("See #4 and PR #5.\nCloses #2"), set())


class Choose(unittest.TestCase):
    def test_open_dependency_waits_even_with_a_lower_number(self):
        # Two dependent issues ran together from the same main and one had to be thrown away.
        # Labeling several at once has to respect the order, not the number.
        issues = [issue(4, tr("Depends on #6")), issue(6), issue(7)]
        self.assertEqual(q.choose(issues, {6: ("open", None)}, False, ADMINS), (6, "chosen"))

    def test_dependency_closed_not_completed_does_not_release(self):
        # Closed as "not planned" is not work in main: the child cannot start from there.
        issues = [issue(5, tr("Depends on #3"))]
        self.assertEqual(q.choose(issues, {3: ("closed", "not_planned")}, False, ADMINS)[0], None)
        self.assertEqual(q.choose(issues, {3: DONE}, False, ADMINS)[0], 5)

    def test_busy_does_not_dispatch(self):
        # One at a time per repo until the merge: that is what keeps an issue from being born
        # without the previous one.
        self.assertEqual(q.choose([issue(1)], {}, True, ADMINS), (None, "busy"))

    def test_label_by_someone_else_does_not_run(self):
        # The agent writes to third parties and pushes: only an admin launches it.
        self.assertEqual(q.choose([issue(1, labeler="someone")], {}, False, ADMINS)[0], None)

    def test_in_progress_and_blocked_are_not_relaunched(self):
        issues = [issue(1, labels=(tr("agent"), tr("in-progress"))),
                  issue(2, labels=(tr("agent"), tr("blocked"))), issue(3)]
        self.assertEqual(q.choose(issues, {}, False, ADMINS)[0], 3)

    def test_self_dependency_does_not_jam(self):
        self.assertEqual(q.choose([issue(2, tr("Depends on #2"))], {}, False, ADMINS)[0], 2)


class AdminsAndBot(unittest.TestCase):
    """Fix 1: the agent pushes and comments with the bot account. If the bot's own `agent` label
    counted, a prompt injection could make the agent queue (or unblock) work for itself."""

    def test_bot_label_never_dispatches_even_if_listed_as_admin(self):
        admins = q.allowed_labelers({"RAIL_ADMINS": f"{ADMIN},{BOT}", "RAIL_BOT": BOT})
        self.assertEqual(admins, {ADMIN})
        self.assertEqual(q.choose([issue(1, labeler=BOT)], {}, False, admins)[0], None)
        self.assertEqual(q.choose_many([issue(1, labeler=BOT)], {}, 3, admins), [])

    def test_non_admin_label_never_dispatches(self):
        admins = q.allowed_labelers({"RAIL_ADMINS": ADMIN, "RAIL_BOT": BOT})
        self.assertEqual(q.candidates([issue(1, labeler="drive-by"), issue(2, labeler=None)], {}, admins), [])

    def test_admin_label_dispatches_case_insensitively(self):
        admins = q.allowed_labelers({"RAIL_ADMINS": " Admin1 , other ", "RAIL_BOT": BOT})
        self.assertEqual(q.candidates([issue(1, labeler="admin1")], {}, admins), [1])

    def test_github_app_bot_and_other_bots_never_dispatch(self):
        # With a GitHub App the agent acts as `<slug>[bot]`; neither it nor any other bot account
        # (e.g. github-actions[bot]) may queue work unless a human listed it — and the agent's
        # own identity is removed even then.
        app = "my-rail[bot]"
        admins = q.allowed_labelers({"RAIL_ADMINS": f"{ADMIN},{app}", "RAIL_BOT": app})
        self.assertEqual(admins, {ADMIN})
        issues = [issue(1, labeler=app), issue(2, labeler="github-actions[bot]")]
        self.assertEqual(q.candidates(issues, {}, admins), [])

    def test_no_admins_dispatches_nothing(self):
        self.assertEqual(q.allowed_labelers({"RAIL_BOT": BOT}), set())
        self.assertEqual(q.candidates([issue(1)], {}, set()), [])

    def test_bot_labeled_issue_is_not_judged_for_shape_or_cycles(self):
        # The queue does not even comment on what the bot labeled: it is not a candidate.
        issues = [issue(1, tr("Depends on #2"), labeler=BOT), issue(2, tr("Depends on #1"), labeler=BOT)]
        self.assertEqual(q.stuck_dependencies(issues, {}, {ADMIN}), [])


class StuckDependencies(unittest.TestCase):
    """Two issues stayed labeled for days without running and without notice because of a
    `Depends on` cycle. What will never unblock itself is blocked and said."""

    def test_cycle_blocks_both_and_names_it(self):
        issues = [issue(1, tr("Depends on #2")), issue(2, tr("Depends on #1"))]
        stuck = q.stuck_dependencies(issues, {1: ("open", None), 2: ("open", None)}, ADMINS)
        self.assertEqual([n for n, _ in stuck], [1, 2])
        for _, text in stuck:
            self.assertIn("#1 → #2 → #1", text)

    def test_cycle_is_not_commented_on_the_next_pass(self):
        issues = [issue(1, tr("Depends on #2"), labels=(tr("agent"), tr("blocked"))),
                  issue(2, tr("Depends on #1"), labels=(tr("agent"), tr("blocked")))]
        self.assertEqual(q.stuck_dependencies(issues, {}, ADMINS), [])

    def test_cycle_with_one_blocked_blocks_the_other(self):
        # Removing `blocked` from only one without touching `Depends on` leaves it waiting.
        issues = [issue(1, tr("Depends on #2")), issue(2, tr("Depends on #1"), labels=(tr("agent"), tr("blocked")))]
        stuck = q.stuck_dependencies(issues, {}, ADMINS)
        self.assertEqual([n for n, _ in stuck], [1])
        self.assertIn("#1 → #2 → #1", stuck[0][1])

    def test_long_cycle_is_named_completely(self):
        issues = [issue(219, tr("Depends on #221")), issue(220, tr("Depends on #219")),
                  issue(221, tr("Depends on #220"))]
        stuck = q.stuck_dependencies(issues, {}, ADMINS)
        self.assertEqual([n for n, _ in stuck], [219, 220, 221])
        self.assertIn("#219 → #221 → #220 → #219", stuck[0][1])

    def test_not_planned_dependency_blocks(self):
        issues = [issue(3, tr("Depends on #4"))]
        stuck = q.stuck_dependencies(issues, {4: ("closed", "not_planned")}, ADMINS)
        self.assertEqual([n for n, _ in stuck], [3])
        self.assertIn("#4", stuck[0][1])
        self.assertIn("not planned", stuck[0][1])

    def test_chain_without_cycle_waits_silently(self):
        issues = [issue(5, tr("Depends on #6")), issue(6, tr("Depends on #7")), issue(7)]
        open_ = {5: ("open", None), 6: ("open", None), 7: ("open", None)}
        self.assertEqual(q.stuck_dependencies(issues, open_, ADMINS), [])
        self.assertEqual(q.choose(issues, open_, False, ADMINS), (7, "chosen"))

    def test_label_by_someone_else_is_not_commented(self):
        issues = [issue(1, tr("Depends on #2"), labeler="x"), issue(2, tr("Depends on #1"), labeler="x")]
        self.assertEqual(q.stuck_dependencies(issues, {}, ADMINS), [])


BLOCK_OK = ("## What changes\nThe queue notifies.\n\n## Out of scope\nNothing.\n\n"
            "## What I did NOT do\nSize: no limit.\n")


class PrBody(unittest.TestCase):
    def test_complete(self):
        self.assertEqual(q.pr_body_missing(BLOCK_OK), [])

    def test_missing_what_i_did_not_do(self):
        # The silent case: the agent narrows the scope and does not say so.
        body = "## What changes\nx\n\n## Out of scope\ny\n\nCloses #1"
        self.assertEqual(q.pr_body_missing(body), ['heading "What I did NOT do"'])

    def test_empty_heading_does_not_count(self):
        body = BLOCK_OK.replace("Size: no limit.", "")
        self.assertEqual(q.pr_body_missing(body), ['content under "What I did NOT do"'])

    def test_bold_counts(self):
        body = "**What changes**\nx\n**Out of scope**\ny\n**What I did NOT do**\nz"
        self.assertEqual(q.pr_body_missing(body), [])

    def test_empty_body(self):
        self.assertEqual(len(q.pr_body_missing(None)), 3)


class HasGuards(unittest.TestCase):
    def check(self, name, conclusion="success"):
        return {"name": name, "status": "completed", "conclusion": conclusion}

    def test_wrapper_check(self):
        self.assertTrue(q.has_guards([self.check("tests"), self.check("guards / guards")]))

    def test_without_check(self):
        self.assertFalse(q.has_guards([self.check("tests")]))
        self.assertFalse(q.has_guards([]))

    def test_similar_name_does_not_count(self):
        self.assertFalse(q.has_guards([self.check("guards-old"), self.check("safeguards / x")]))

    def test_red_falls_in_stuck(self):
        checks = [self.check("tests"), self.check("guards / guards", "failure")]
        self.assertEqual(q.stuck({}, checks, False), "red checks: guards / guards")


class Size(unittest.TestCase):
    def test_limits(self):
        self.assertIsNone(q.too_big(1200, 15))
        self.assertIn("1201", q.too_big(1201, 3))
        self.assertIn("16 files", q.too_big(10, 16))


class Orphaned(unittest.TestCase):
    def test_just_dispatched_is_not_orphaned(self):
        # The run takes a while to show up in the API (longer with Actions degraded): without a
        # grace period the next pass would block the issue it just launched.
        now = datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc)
        ago = lambda m: (now - timedelta(minutes=m)).isoformat().replace("+00:00", "Z")
        self.assertFalse(q.orphaned(ago(2), now))
        self.assertTrue(q.orphaned(ago(20), now))


def check(name, conclusion, status="completed"):
    return {"name": name, "status": status, "conclusion": conclusion}


class Stuck(unittest.TestCase):
    def test_red_pr_with_auto_merge_is_marked(self):
        # A red PR with auto-merge occupied a repo for 5 h with 13 issues behind it while the
        # queue only said `busy`. Red + everything finished = stuck.
        pr = {"mergeable_state": tr("blocked"), "auto_merge": {"merge_method": "squash"}}
        checks = [check("test", "failure"), check("test-api", "success"), check("build", "skipped")]
        self.assertEqual(q.stuck(pr, checks, True), "red checks: test")

    def test_running_checks_are_not_stuck(self):
        # A re-run or an `@claude` fix in progress: blocking it would be noise.
        pr = {"mergeable_state": tr("blocked"), "auto_merge": {}}
        checks = [check("test", "failure"), check("test", None, status="in_progress")]
        self.assertIsNone(q.stuck(pr, checks, True))

    def test_green_without_auto_merge_is_marked_unless_a_human_merges(self):
        # Auto-merge is enabled by the agent through the prompt; if it forgets, the green PR stays
        # open and jams anyway. With RAIL_AUTOMERGE=false waiting IS the design.
        pr = {"mergeable_state": "clean", "auto_merge": None}
        checks = [check("tests", "success")]
        self.assertIsNotNone(q.stuck(pr, checks, True))
        self.assertIsNone(q.stuck(pr, checks, False))

    def test_conflict_is_marked_even_without_checks(self):
        # With a conflict, pull_request builds no merge commit and checks may not run.
        self.assertEqual(q.stuck({"mergeable_state": "dirty"}, [], False), "conflict with main")


class Paused(unittest.TestCase):
    def test_paused_is_not_dispatched_and_is_not_blocked(self):
        # Most `blocked` labels in one repo turned out to be deliberate pauses: they are different.
        issues = [issue(1, labels=(tr("agent"), tr("paused"))), issue(2)]
        self.assertEqual(q.choose(issues, {}, False, ADMINS)[0], 2)


SCN = tr("## Scenarios\nGIVEN x WHEN y THEN z")


class Shape(unittest.TestCase):
    def test_well_formed(self):
        self.assertIsNone(q.shape({"number": 5, "title": "t", "body": SCN + tr("\n## Depends on\n#3")},
                                  {3: DONE}))

    def test_no_body_nor_scenarios_does_not_spend_a_run(self):
        # Runs that ended without a PR were the agent commenting "I was missing X".
        self.assertIn("body", q.shape({"number": 5, "title": "t", "body": " "}, {}))
        self.assertIn("scenarios", q.shape({"number": 5, "title": "t", "body": "do something"}, {}))
        self.assertIn("title", q.shape({"number": 5, "title": "", "body": SCN}, {}))

    def test_scenarios_as_heading(self):
        self.assertIsNone(q.shape({"number": 5, "title": "t", "body": tr("Scenarios:\n- something")}, {}))

    def test_invalid_depends_on(self):
        self.assertIsNone(q.shape({"number": 5, "title": "t", "body": SCN + tr("\n### Depends on\n\n_No response_")}, {}))
        # state_of without state = the issue does not exist
        missing = q.shape({"number": 5, "title": "t", "body": SCN + tr("\nDepends on #99")}, {99: (None, None)})
        self.assertIn("#99", missing)


# Fragment of a real `gh run view --log` of a usage-limit cut: the final result with the fields
# the real run carries.
LOG_CUT = (
    'claude\tRun Claude Code\t2026-10-14T21:00:31.1Z {"type":"result","subtype":"success",'
    '"is_error":true,"duration_ms":1062,"num_turns":1,"total_cost_usd":0}\n'
    'claude\tRun Claude Code\t2026-10-14T21:00:31.2Z ##[error]Claude result reported subtype '
    'success with is_error:true\n')
LOG_FAILURE = LOG_CUT.replace('"num_turns":1', '"num_turns":23').replace(
    '"total_cost_usd":0', '"total_cost_usd":1.7')
END = datetime(2026, 10, 14, 21, 0, 40, tzinfo=timezone.utc)


class Quota(unittest.TestCase):
    def test_real_cut_signature(self):
        self.assertTrue(q.is_cut(LOG_CUT))

    def test_agent_failure_is_not_a_cut(self):
        # it has turns and cost
        self.assertFalse(q.is_cut(LOG_FAILURE))
        self.assertFalse(q.is_cut('{"status":"rejected"} Error: tests failed'))

    def test_without_artifact_fallback_anchored_to_the_end_of_the_run(self):
        # The same run pauses at 21:01 and an hour later no longer: the reset does not depend on
        # `now`, otherwise the queue would stay paused every day.
        reset = q.quota_cut(LOG_CUT, END)
        self.assertEqual(reset, END + timedelta(hours=1))
        self.assertTrue(reset > datetime(2026, 10, 14, 21, 1, tzinfo=timezone.utc))
        self.assertFalse(reset > datetime(2026, 10, 14, 22, 1, tzinfo=timezone.utc))
        self.assertEqual(q.quota_cut(LOG_CUT, END), reset)

    def test_artifact_with_rate_limit_event(self):
        art = ('[{"type":"system"},{"type":"rate_limit_event","rate_limit_info":'
               '{"status":"rejected","resetsAt":1792000000}}]')
        self.assertEqual(q.quota_cut(LOG_CUT, END, art),
                         datetime.fromtimestamp(1792000000, timezone.utc))

    def test_normal_failure_is_not_quota(self):
        self.assertIsNone(q.quota_cut(LOG_FAILURE, END))


class DependenciesTemplate(unittest.TestCase):
    def test_format_rendered_by_the_template(self):
        # GitHub renders "### Depends on", an empty line and one #N per line
        self.assertEqual(q.dependencies(tr("### Depends on\n\n#199\n#200")), {199, 200})

    def test_template_stops_at_the_next_heading_or_text(self):
        self.assertEqual(q.dependencies(tr("### Depends on\n\n#199\n\n### Out\n#5")), {199})
        self.assertEqual(q.dependencies(tr("### Depends on\n\n_No response_\n#5")), set())

    def test_dash_list(self):
        self.assertEqual(q.dependencies(tr("- Depends on #199\n- Depends on #200")), {199, 200})


class Configuration(unittest.TestCase):
    def test_only_true_pauses(self):
        # Missing variable = default: an odd or empty value never leaves the queue idle.
        self.assertTrue(q.paused({"RAIL_PAUSED": "true"}))
        for v in (None, "", "false", "1", "yes"):
            self.assertFalse(q.paused({} if v is None else {"RAIL_PAUSED": v}))

    def test_orphan_grace(self):
        self.assertEqual(q.orphan_grace({}), timedelta(minutes=15))
        self.assertEqual(q.orphan_grace({"RAIL_ORPHAN_GRACE_MIN": "30"}), timedelta(minutes=30))
        for v in ("", "abc", "0", "-5"):
            self.assertEqual(q.orphan_grace({"RAIL_ORPHAN_GRACE_MIN": v}), timedelta(minutes=15))

    def test_orphaned_respects_grace(self):
        now = datetime(2026, 10, 5, 20, 0, tzinfo=timezone.utc)
        set_at = (now - timedelta(minutes=20)).isoformat().replace("+00:00", "Z")
        self.assertTrue(q.orphaned(set_at, now))
        self.assertFalse(q.orphaned(set_at, now, timedelta(minutes=30)))

    def test_automerge(self):
        self.assertTrue(q.automerge({}))
        self.assertTrue(q.automerge({"RAIL_AUTOMERGE": "true"}))
        self.assertFalse(q.automerge({"RAIL_AUTOMERGE": "false"}))
        self.assertFalse(q.automerge({"RAIL_AUTOMERGE": " False "}))

    def test_no_rescue(self):
        self.assertFalse(q.no_rescue({}))
        self.assertTrue(q.no_rescue({"RAIL_NO_RESCUE": "true"}))
        self.assertFalse(q.no_rescue({"RAIL_NO_RESCUE": "1"}))

    def test_pause_in_log(self):
        self.assertTrue(q.pause_in_log("x\nSUMMARY paused=true decision=queue paused dry_run=False"))
        self.assertFalse(q.pause_in_log("SUMMARY busy=False decision=chosen issue=3 paused=false dry_run=False"))
        self.assertIsNone(q.pause_in_log("no summary"))
        self.assertIsNone(q.pause_in_log(None))

    def test_turn_limit_cut(self):
        self.assertTrue(q.turn_limit_cut('[{"type":"result","subtype":"error_max_turns"}]'))
        self.assertFalse(q.turn_limit_cut('[{"type":"result","subtype":"success"}]'))
        self.assertFalse(q.turn_limit_cut("not json"))
        self.assertFalse(q.turn_limit_cut(None))


class TaskType(unittest.TestCase):
    def test_reads_the_type_from_the_label(self):
        self.assertEqual(q.type_of([tr("agent"), tr("type:doc")]), ("doc", None))

    def test_no_type_is_feature(self):
        self.assertEqual(q.type_of([tr("agent"), tr("bug")]), ("feature", None))

    def test_unknown_type_is_ignored(self):
        self.assertEqual(q.type_of([tr("type:other")]), ("feature", None))

    def test_two_types_is_a_shape_failure(self):
        task_type, reason = q.type_of([tr("type:doc"), tr("type:fix")])
        self.assertIsNone(task_type)
        self.assertIn("a single type", reason)

    def test_type_wins_over_general(self):
        env = {"RAIL_MODEL_DOC": "m-doc", "RAIL_MAX_TURNS_DOC": "12",
               "RAIL_MODEL": "m", "RAIL_MAX_TURNS": "40"}
        self.assertEqual(q.resolve("doc", env), ("m-doc", "12"))
        self.assertEqual(q.resolve("fix", env), ("m", "40"))

    def test_falls_back_to_general_then_nothing(self):
        self.assertEqual(q.resolve("feature", {"RAIL_MODEL": "m"}), ("m", ""))
        self.assertEqual(q.resolve("feature", {}), ("", ""))

    def test_empty_or_invalid_skips_a_level(self):
        env = {"RAIL_MODEL_DOC": " ", "RAIL_MODEL": "m",
               "RAIL_MAX_TURNS_DOC": "twelve", "RAIL_MAX_TURNS": "30"}
        self.assertEqual(q.resolve("doc", env), ("m", "30"))
        self.assertEqual(q.resolve("doc", {"RAIL_MAX_TURNS": "0"}), ("", ""))

    def test_vars_json_and_direct_env_wins(self):
        env = {"RAIL_VARS": '{"RAIL_MODEL_DOC": "m-doc", "RAIL_MODEL": "x", "N": 3}',
               "RAIL_MODEL": "direct"}
        r = q.rail_env(env)
        self.assertEqual(r["RAIL_MODEL_DOC"], "m-doc")
        self.assertEqual(r["RAIL_MODEL"], "direct")
        self.assertEqual(q.rail_env({"RAIL_VARS": "not json"}), {"RAIL_VARS": "not json"})


class Providers(unittest.TestCase):
    """Providers in order, jumping to the next one when one is exhausted."""

    NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)
    RESET = NOW + timedelta(hours=3)
    ALL = {"RAIL_KEY_MY_PROXY", "RAIL_KEY_ANTHROPIC", "CLAUDE_CODE_OAUTH_TOKEN"}
    PROXY = {"RAIL_PROVIDER_MY_PROXY_URL": "https://proxy.example"}

    def choose(self, env, secrets=ALL, exhausted=None, spend=None):
        spend = spend or {}
        return q.choose_provider(q.providers(env), env, secrets, exhausted or {},
                                 lambda p: spend.get(p, 0.0))

    def test_without_variable_built_ins_in_order(self):
        self.assertEqual(q.providers({}), ["anthropic", tr("oauth")])
        # A metered key without a cap is skipped, so the oauth token runs.
        name, notes, _ = self.choose({}, secrets={"ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"})
        self.assertEqual(name, tr("oauth"))
        self.assertTrue(any("anthropic" in n and "cap 0" in n for n in notes), notes)

    def test_exhausted_jumps_to_the_next(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), "RAIL_MONTHLY_CAP_USD_MY_PROXY": "10", **self.PROXY}
        name, _, _ = self.choose(env, exhausted={tr("oauth"): self.RESET})
        self.assertEqual(name, "my-proxy")

    def test_all_exhausted_pause_until_the_nearest_reset(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), "RAIL_MONTHLY_CAP_USD_MY_PROXY": "10", **self.PROXY}
        near = self.NOW + timedelta(hours=1)
        name, _, until = self.choose(env, exhausted={tr("oauth"): self.RESET, "my-proxy": near})
        self.assertEqual((name, until), (None, near))

    def test_without_cap_not_used_and_the_log_says_cap_0(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), **self.PROXY}
        name, notes, _ = self.choose(env, exhausted={tr("oauth"): self.RESET})
        self.assertIsNone(name)
        self.assertTrue(any("my-proxy" in n and "cap 0" in n for n in notes), notes)

    def test_spent_cap_is_skipped(self):
        env = {"RAIL_PROVIDERS": "anthropic", "RAIL_MONTHLY_CAP_USD_ANTHROPIC": "30"}
        self.assertIsNone(self.choose(env, spend={"anthropic": 30.5})[0])
        self.assertEqual(self.choose(env, spend={"anthropic": 29.5})[0], "anthropic")

    def test_unreadable_spend_is_not_used(self):
        # The safe direction is not to spend.
        env = {"RAIL_PROVIDERS": "anthropic", "RAIL_MONTHLY_CAP_USD_ANTHROPIC": "30"}
        name, notes, _ = q.choose_provider(["anthropic"], env, self.ALL, {}, lambda p: None)
        self.assertIsNone(name)
        self.assertTrue(any("spend" in n for n in notes))

    def test_without_secret_skipped_with_note(self):
        env = {"RAIL_PROVIDERS": tr("oauth,my-proxy"), "RAIL_MONTHLY_CAP_USD_MY_PROXY": "5", **self.PROXY}
        name, notes, _ = self.choose(env, secrets={"CLAUDE_CODE_OAUTH_TOKEN"}, exhausted={tr("oauth"): self.RESET})
        self.assertIsNone(name)
        self.assertTrue(any("my-proxy" in n and "RAIL_KEY_MY_PROXY" in n for n in notes), notes)

    def test_custom_without_url_is_skipped(self):
        env = {"RAIL_PROVIDERS": "my-proxy", "RAIL_MONTHLY_CAP_USD_MY_PROXY": "5"}
        self.assertIsNone(self.choose(env, secrets={"RAIL_KEY_MY_PROXY"})[0])

    def test_keys(self):
        self.assertEqual(q.key_for("anthropic", {"RAIL_KEY_ANTHROPIC", "ANTHROPIC_API_KEY"}), "RAIL_KEY_ANTHROPIC")
        self.assertEqual(q.key_for("anthropic", {"ANTHROPIC_API_KEY"}), "ANTHROPIC_API_KEY")
        self.assertEqual(q.key_for("my-proxy", {"RAIL_KEY_MY_PROXY"}), "RAIL_KEY_MY_PROXY")
        self.assertEqual(q.key_for(tr("oauth"), {"CLAUDE_CODE_OAUTH_TOKEN"}), "CLAUDE_CODE_OAUTH_TOKEN")
        self.assertIsNone(q.key_for(tr("oauth"), set()))
        # Unknown secrets: nothing metered, the unmetered one is assumed.
        self.assertIsNone(q.key_for("anthropic", None))
        self.assertEqual(q.key_for(tr("oauth"), None), "CLAUDE_CODE_OAUTH_TOKEN")

    def test_list_without_repeats_nor_odd_names(self):
        self.assertEqual(q.providers({"RAIL_PROVIDERS": " My-Proxy, my-proxy,,a b,x-y "}), ["my-proxy", "x-y"])
        self.assertEqual(q.providers({"RAIL_PROVIDERS": ",,"}), ["anthropic", tr("oauth")])

    def test_spend_comes_from_the_artifact_names(self):
        s = q.spend_from_artifacts([tr("desarail-cost-anthropic-1.5000-run-1"), tr("desarail-cost-anthropic-2.0000-run-2"),
                                    tr("desarail-cost-my-proxy-0.2500-run-3"), "transcript-issue-1-run-1"])
        self.assertEqual(s, {"anthropic": 3.5, "my-proxy": 0.25})
        self.assertIsNone(q.spend_from_artifacts([tr("desarail-cost-anthropic-na-run-1"),
                                                  tr("desarail-cost-anthropic-1.0000-run-2")])["anthropic"])

    def test_month_spend_counts_only_the_month_and_fails_closed(self):
        page = [{"artifacts": [
            {"name": tr("desarail-cost-anthropic-4.0000-run-1"), "created_at": "2026-10-02T10:00:00Z"},
            {"name": tr("desarail-cost-anthropic-9.0000-run-2"), "created_at": "2026-09-30T10:00:00Z"},
            {"name": tr("desarail-cost-anthropic-1.0000-run-3"), "created_at": "2026-10-03T10:00:00Z", "expired": True}]}]
        ok = lambda *_a, **_k: type("R", (), {"returncode": 0, "stdout": json.dumps(page)})()
        bad = lambda *_a, **_k: type("R", (), {"returncode": 1, "stdout": ""})()
        self.assertEqual(q.month_spend("o/r", self.NOW, run=ok), {"anthropic": 4.0})
        self.assertIsNone(q.month_spend("o/r", self.NOW, run=bad))

    def owner(self, spend, fail=(), repos=("app", "web"), token="tok", user_account=False):
        """owner_spend with a fake `gh`: {repo: anthropic USD this month}."""
        def run(cmd, capture_output=True, text=True, env=None):
            path = cmd[-1]
            self.assertEqual(env["GH_TOKEN"], "tok")      # reads with the owner's token
            R = lambda rc, out: type("R", (), {"returncode": rc, "stdout": json.dumps(out)})()
            if path.startswith("orgs/o/repos"):
                if user_account:
                    return R(1, "")
                return R(0, [[{"name": r} for r in repos] + [{"name": "old", "archived": True}]])
            if path.startswith("user/repos"):
                return R(0, [[{"name": r, "owner": {"login": "o"}} for r in repos]
                             + [{"name": "fork-of-someone", "owner": {"login": "someone"}}]])
            repo = path.split("/")[2]
            if repo in fail:
                return R(1, "")
            return R(0, [{"artifacts": [{"name": tr(f"desarail-cost-anthropic-{spend[repo]:.4f}-run-1"),
                                         "created_at": "2026-10-02T10:00:00Z"}]}])
        return q.owner_spend("o", self.NOW, token, run)

    def test_cap_sums_the_spend_of_every_repo_of_the_owner(self):
        env = {"RAIL_PROVIDERS": "anthropic", "RAIL_MONTHLY_CAP_USD_ANTHROPIC": "100"}
        for a, b, uses in ((60, 45, False), (30, 45, True)):
            total, failed = self.owner({"app": a, "web": b})
            self.assertEqual((total, failed), ({"anthropic": a + b}, []))
            name, notes, _ = q.choose_provider(["anthropic"], env, self.ALL, {},
                                               lambda p: total.get(p, 0.0))
            self.assertEqual(name, "anthropic" if uses else None)
            if not uses:
                self.assertTrue(any("105.00" in n and "owner" in n for n in notes), notes)

    def test_user_account_lists_its_own_repos(self):
        # The owner may be a user, not an organization: `orgs/` fails and the token's own repos
        # (filtered by owner) are summed instead of giving up.
        total, failed = self.owner({"app": 10, "web": 5}, user_account=True)
        self.assertEqual((total, failed), ({"anthropic": 15}, []))

    def test_one_repo_failing_is_named_and_spend_is_not_trusted(self):
        _, failed = self.owner({"app": 1}, fail=("web",))
        self.assertEqual(failed, ["web"])

    def test_without_token_or_repo_list_there_is_no_spend(self):
        self.assertIsNone(q.owner_spend("o", self.NOW, "", None)[0])
        bad = lambda *a, **k: type("R", (), {"returncode": 1, "stdout": ""})()
        total, failed = q.owner_spend("o", self.NOW, "tok", bad)
        self.assertEqual((total, len(failed)), (None, 1))

    def test_unreadable_artifact_in_one_repo_leaves_the_provider_none(self):
        total, _ = q.sum_spend({"a": {"anthropic": 5.0}, "b": {"anthropic": None}, "c": {"anthropic": 1.0}})
        self.assertIsNone(total["anthropic"])

    def test_new_month_starts_at_zero(self):
        page = [{"artifacts": [{"name": tr("desarail-cost-anthropic-99.0000-run-1"), "created_at": "2026-10-31T23:59:59Z"}]}]
        ok = lambda *_a, **_k: type("R", (), {"returncode": 0, "stdout": json.dumps(page)})()
        nov = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(q.month_spend("o/r", nov, run=ok), {})

    def test_provider_in_the_log_and_in_the_label(self):
        self.assertEqual(q.provider_in_log("x\nDESARAIL_PROVIDER=my-proxy\ny"), "my-proxy")
        self.assertEqual(q.provider_in_log("run without the line"), tr("oauth"))
        self.assertEqual(q.provider_of([tr("agent"), tr("provider:my-proxy")]), "my-proxy")
        self.assertIsNone(q.provider_of([tr("agent")]))

    def test_caps(self):
        self.assertIsNone(q.monthly_cap(tr("oauth"), {}))
        self.assertEqual(q.monthly_cap("anthropic", {}), 0.0)
        self.assertEqual(q.monthly_cap("anthropic", {"RAIL_MONTHLY_CAP_USD_ANTHROPIC": "abc"}), 0.0)
        self.assertEqual(q.monthly_cap("my-proxy", {"RAIL_MONTHLY_CAP_USD_MY_PROXY": "12.5"}), 12.5)


class QuotaThreshold(unittest.TestCase):
    """The unmetered provider up to 80 % of its quota; then the API, up to its cap or until the
    quota comes back."""

    NOW = datetime(2026, 10, 25, 12, 0, tzinfo=timezone.utc)
    ENV = {"RAIL_PROVIDERS": tr("oauth,anthropic"), "RAIL_MONTHLY_CAP_USD_ANTHROPIC": "50",
           tr("RAIL_QUOTA_THRESHOLD_OAUTH"): "0.8"}
    SECRETS = {"RAIL_KEY_ANTHROPIC", "CLAUDE_CODE_OAUTH_TOKEN"}

    def quota(self, h5, d7, reset5=timedelta(hours=2), reset7=timedelta(days=3)):
        return {"5h": (h5, self.NOW + reset5), "7d": (d7, self.NOW + reset7)}

    def choose(self, quota, env=ENV, spent=0.0, now=NOW):
        """What main() does: threshold -> exhausted -> choose_provider (unchanged)."""
        exhausted = {}
        until, line = q.exhausted_by_threshold(tr("oauth"), quota, q.quota_threshold(tr("oauth"), env), now)
        if q.quota_threshold(tr("oauth"), env) < 1 and until:
            exhausted[tr("oauth")] = until
        name, _, pause = q.choose_provider(q.providers(env), env, self.SECRETS, exhausted, lambda p: spent)
        return name, pause, line

    def test_5h_over_threshold_uses_the_api_and_the_log_says_until_when(self):
        name, _, line = self.choose(self.quota(0.83, 0.41))
        self.assertEqual(name, "anthropic")
        self.assertEqual(line, tr("quota oauth: 5h 0.83 / 7d 0.41 (threshold 0.8) => exhausted until 14:00Z"))

    def test_after_the_reset_back_to_oauth(self):
        name, _, line = self.choose(self.quota(0.83, 0.41), now=self.NOW + timedelta(hours=2, minutes=1))
        self.assertEqual(name, tr("oauth"))
        self.assertIn("available", line)

    def test_7d_over_threshold_exhausts_until_the_7d_reset(self):
        quota = self.quota(0.2, 0.85)
        until, _ = q.exhausted_by_threshold(tr("oauth"), quota, 0.8, self.NOW)
        self.assertEqual(until, self.NOW + timedelta(days=3))
        self.assertEqual(self.choose(quota)[0], "anthropic")

    def test_both_crossed_the_later_reset_wins(self):
        until, _ = q.exhausted_by_threshold(tr("oauth"), self.quota(0.9, 0.9), 0.8, self.NOW)
        self.assertEqual(until, self.NOW + timedelta(days=3))

    def test_api_at_its_cap_waits_and_does_not_go_back(self):
        name, pause, _ = self.choose(self.quota(0.83, 0.41), spent=50.0)
        self.assertEqual((name, pause), (None, self.NOW + timedelta(hours=2)))

    def test_without_readable_data_uses_oauth(self):
        name, _, line = self.choose(None)
        self.assertEqual(name, tr("oauth"))
        self.assertIn("not applied", line)
        for odd in ("", "not json", '{"a": 1}', json.dumps([{"type": "rate_limit_event"}])):
            self.assertIsNone(q.quota_from_execution(odd), odd)

    def test_without_variable_behaves_as_before(self):
        env = {k: v for k, v in self.ENV.items() if k != tr("RAIL_QUOTA_THRESHOLD_OAUTH")}
        self.assertEqual(self.choose(self.quota(0.95, 0.95), env=env)[0], tr("oauth"))
        for v in ("", "abc", "0", "-1", "1.5"):
            self.assertEqual(q.quota_threshold(tr("oauth"), {tr("RAIL_QUOTA_THRESHOLD_OAUTH"): v}), 1.0, v)
        self.assertEqual(q.quota_threshold("my-proxy", {"RAIL_QUOTA_THRESHOLD_MY_PROXY": "0.5"}), 0.5)

    def test_reads_the_last_rate_limit_event_of_the_transcript(self):
        reset = int((self.NOW + timedelta(hours=1)).timestamp())
        text = json.dumps([
            {"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
                "five_hour": {"utilization": 0.1, "resetsAt": reset}}}},
            {"type": "result", "total_cost_usd": 1},
            {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
                "five_hour": {"utilization": 0.83, "resetsAt": reset},
                "seven_day": {"utilization": 0.41, "resetsAt": reset * 1000}}}}])
        self.assertEqual(q.quota_from_execution(text),
                         {"5h": (0.83, self.NOW + timedelta(hours=1)),
                          "7d": (0.41, self.NOW + timedelta(hours=1))})

    def test_without_artifact_reads_the_multiline_log(self):
        reset = int((self.NOW + timedelta(hours=1)).timestamp())
        log = "\n".join(f"agent\tRun claude\t2026-10-25T10:00:00.0Z {l}" for l in (
            '"unifiedWindows": {', '"five_hour": {', '"utilization": 0.83,', f'"resetsAt": {reset}',
            '},', '"seven_day": {', '"utilization": 0.41', '}'))
        self.assertEqual(q.quota_from_log(log),
                         {"5h": (0.83, self.NOW + timedelta(hours=1)), "7d": (0.41, None)})
        self.assertIsNone(q.quota_from_log("nothing"))

    def test_provider_of_a_run_by_its_artifacts(self):
        self.assertEqual(q.provider_from_artifacts(["transcript-issue-1-run-9"]), tr("oauth"))
        self.assertEqual(q.provider_from_artifacts(
            ["transcript-issue-1-run-9", tr("desarail-cost-anthropic-1.2000-run-9")]), "anthropic")

    def test_owner_takes_the_last_run_of_that_provider(self):
        reset = int((self.NOW + timedelta(hours=1)).timestamp())
        transcript = json.dumps([{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": {
            "five_hour": {"utilization": 0.83, "resetsAt": reset}}}}])
        runs = {"a": [{"id": 1, "updated_at": "2026-10-25T11:00:00Z", "conclusion": "success"}],
                "b": [{"id": 2, "updated_at": "2026-10-25T11:30:00Z", "conclusion": "success"},
                      {"id": 3, "updated_at": "2026-10-25T11:50:00Z", "conclusion": "skipped"}]}
        arts = {1: ["transcript-issue-5-run-1"],                                        # oauth
                2: ["transcript-issue-6-run-2", tr("desarail-cost-anthropic-0.5000-run-2")]}  # newer, API

        def run(cmd, capture_output=True, text=True, env=None):
            self.assertEqual(env["GH_TOKEN"], "tok")
            R = lambda out: type("R", (), {"returncode": 0, "stdout": out})()
            path = cmd[-1]
            if path.startswith("orgs/o/repos"):
                return R(json.dumps([[{"name": "a"}, {"name": "b"}, {"name": "old", "archived": True}]]))
            if f"/workflows/{q.AGENT_WORKFLOW}/runs" in path:
                return R(json.dumps({"workflow_runs": runs.get(path.split("/")[2], [])}))
            if path.endswith("/artifacts?per_page=100"):
                return R(json.dumps({"artifacts": [{"name": n} for n in arts[int(path.split("/")[5])]]}))
            if cmd[1:3] == ["run", "download"]:
                self.assertEqual(cmd[3], "1")
                d = cmd[cmd.index("-D") + 1]
                with open(os.path.join(d, "claude-execution-output.json"), "w") as f:
                    f.write(transcript)
                return R("")
            self.fail(cmd)
        quota = q.owner_quota("o", "o/a", tr("oauth"), self.NOW, "tok", run)
        self.assertEqual(quota, {"5h": (0.83, self.NOW + timedelta(hours=1))})


class Parallel(unittest.TestCase):
    """Up to N issues at a time per repo, never skipping `Depends on`."""

    def test_two_of_three_without_dependencies(self):
        self.assertEqual(q.choose_many([issue(1), issue(2), issue(3)], {}, 2, ADMINS), [1, 2])

    def test_one_depending_on_an_open_one_is_not_dispatched(self):
        issues = [issue(1), issue(2, tr("Depends on #1"))]
        self.assertEqual(q.choose_many(issues, {1: ("open", None)}, 2, ADMINS), [1])

    def test_no_slot_no_dispatch(self):
        self.assertEqual(q.choose_many([issue(1)], {}, 0, ADMINS), [])

    def test_unset_or_invalid_is_one(self):
        for v in (None, "", "0", "-2", "x", "1.5"):
            self.assertEqual(q.parallel({} if v is None else {"RAIL_PARALLEL": v}), 1, v)
        self.assertEqual(q.parallel({"RAIL_PARALLEL": "3"}), 3)

    def test_with_one_chooses_as_always(self):
        issues = [issue(4), issue(2)]
        self.assertEqual(q.choose_many(issues, {}, 1, ADMINS), [q.choose(issues, {}, False, ADMINS)[0]])


class ParallelByArea(unittest.TestCase):
    """With parallel > 1, two issues touching the same code clash at merge time: one repo had
    35 rescues in 25 PRs in a week, almost always two issues on the same file. `area:<x>` says
    "not these two at once"; without the label nothing changes."""

    def test_two_of_the_same_area_do_not_go_together(self):
        issues = [issue(1, labels=(tr("agent"), tr("area:billing"))),
                  issue(2, labels=(tr("agent"), tr("area:billing"))),
                  issue(3, labels=(tr("agent"), tr("area:chat")))]
        self.assertEqual(q.choose_many(issues, {}, 3, ADMINS), [1, 3])

    def test_area_in_flight_lets_the_next_free_one_through(self):
        # The lowest one waits for its area; the slot is not lost: another one takes it.
        issues = [issue(2, labels=(tr("agent"), tr("area:billing"))), issue(5, labels=(tr("agent"),))]
        self.assertEqual(q.choose_many(issues, {}, 1, ADMINS, {"billing"}), [5])

    def test_two_areas_take_both(self):
        issues = [issue(1, labels=(tr("agent"), tr("area:clients"), tr("area:chat"))),
                  issue(2, labels=(tr("agent"), tr("area:chat")))]
        self.assertEqual(q.choose_many(issues, {}, 2, ADMINS), [1])

    def test_without_label_as_always(self):
        self.assertEqual(q.choose_many([issue(1), issue(2), issue(3)], {}, 2, ADMINS, {"billing"}), [1, 2])

    def test_empty_label_is_not_an_area(self):
        self.assertEqual(q.areas_of([tr("agent"), tr("area:"), tr("area:net"), tr("type:fix")]), {"net"})

    def test_rescue_uses_the_fix_model(self):
        # Rebasing or fixing a red check is fix work: without this the rescue ran on the feature
        # model even when the repo had moved fixes to a cheaper one.
        env = {"RAIL_MODEL": "big", "RAIL_MODEL_FIX": "small", "RAIL_MAX_TURNS_FIX": "30"}
        self.assertEqual(q.resolve("rescue", env), ("small", "30"))
        self.assertEqual(q.resolve("rescue", {**env, "RAIL_MODEL_RESCUE": "tiny"})[0], "tiny")
        self.assertEqual(q.resolve("feature", env), ("big", ""))


class Dispatch(unittest.TestCase):
    """A dispatch sending inputs that an older wrapper does not declare is rejected with 422, and
    the queue then blocked issues no agent had touched. An old wrapper must not stop the queue."""

    class Gh:
        def __init__(self, *answers):
            self.answers, self.calls = list(answers), []

        def __call__(self, args, **_):
            self.calls.append(args)
            rc, err = self.answers.pop(0)
            return type("R", (), {"returncode": rc, "stderr": err})()

    def test_old_wrapper_still_dispatches_with_issue(self):
        gh = self.Gh((1, 'could not create workflow dispatch event: HTTP 422: Unexpected inputs '
                         'provided: ["max_turns", "model", "type"]'), (0, ""))
        # Captured: printed, the test's `::warning::` became an Actions annotation on every pass.
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertIsNone(q.dispatch("o/r", 72, "feature", "", "", run=gh))
        self.assertEqual(gh.calls[1][-2:], ["-f", "issue=72"])
        self.assertIn("::warning::", out.getvalue())

    def test_other_error_is_not_hidden(self):
        gh = self.Gh((1, "HTTP 500"))
        self.assertEqual(q.dispatch("o/r", 72, "feature", "", "", run=gh), "HTTP 500")
        self.assertEqual(len(gh.calls), 1)

    def test_dispatches_the_agent_workflow_with_its_inputs(self):
        gh = self.Gh((0, ""))
        self.assertIsNone(q.dispatch("o/r", 5, "doc", "m", "40", run=gh))
        self.assertEqual(gh.calls[0][:4], ["gh", "workflow", "run", q.AGENT_WORKFLOW])
        self.assertIn("type=doc", gh.calls[0])


class Preflight(unittest.TestCase):
    """With auto-merge, GitHub merges as soon as the REQUIRED checks pass. If `guards` is not
    required, or the bot can bypass the rules, every guard is decoration: refuse to run."""

    def test_guards_required_passes(self):
        self.assertIsNone(q.preflight(GOOD_RULES, [], 42))

    def test_unreadable_rules_refuse(self):
        self.assertIn("could not read", q.preflight(None, [], 42))

    def test_guards_not_required_refuses(self):
        rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "tests"}]}}, {"type": "pull_request"}]
        self.assertIn("not a required status check", q.preflight(rules, [], 42))
        self.assertIn("not a required status check", q.preflight([], [], 42))

    def test_bot_as_bypass_actor_refuses(self):
        rs = {"id": 1, "name": "main", "bypass_actors": [{"actor_type": "User", "actor_id": 42}]}
        self.assertIn("bypass actor", q.preflight(GOOD_RULES, [rs], 42))
        other = {"id": 1, "bypass_actors": [{"actor_type": "User", "actor_id": 7},
                                            {"actor_type": "OrganizationAdmin", "actor_id": 42}]}
        self.assertIsNone(q.preflight(GOOD_RULES, [other], 42))

    def test_bot_whose_id_cannot_be_read_refuses(self):
        # RAIL_BOT set but its id unknown: the bypass check would be skipped silently.
        self.assertIn("RAIL_BOT", q.preflight(GOOD_RULES, [], False))
        self.assertIsNone(q.preflight(GOOD_RULES, [], None))

    def run_main(self, env, rules, locks=()):
        calls = []

        def gh(*args, check=True):
            calls.append(args)
            return ""
        base = {"GITHUB_REPOSITORY": "o/r", "RAIL_ADMINS": ADMIN, "RAIL_BOT": BOT}
        with unittest.mock.patch.object(q, "api", lambda p: [[]] if "issues" in p or "pulls" in p else [{"workflow_runs": []}]), \
                unittest.mock.patch.object(q, "gh", gh), \
                unittest.mock.patch.object(q, "notify"), \
                unittest.mock.patch.object(q, "previous_pause", lambda r, w: False), \
                unittest.mock.patch.object(q, "read_preflight", lambda r, b: (rules, [], 42)), \
                unittest.mock.patch.object(q, "gh_get", lock_files(locks)), \
                unittest.mock.patch.dict(os.environ, {**base, **env}, clear=True), \
                unittest.mock.patch.object(sys, "argv", ["agent_queue.py"]), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            q.main()
        return out.getvalue(), calls

    def test_refusal_touches_nothing(self):
        out, calls = self.run_main({}, None)
        self.assertIn("preflight refused", out)
        self.assertIn("SUMMARY paused=true", out)
        self.assertEqual(calls, [])

    def test_app_bot_as_integration_bypass_actor_refuses(self):
        # A GitHub App appears in rulesets as an Integration with the App id, not as a User.
        rs = {"name": "main", "bypass_actors": [{"actor_type": "Integration", "actor_id": 900}]}
        self.assertIn("bypass actor", q.preflight(GOOD_RULES, [rs], 42, 900))
        self.assertIsNone(q.preflight(GOOD_RULES, [rs], 42, 901))

    def test_unreadable_app_refuses_only_if_an_app_could_bypass(self):
        # A private App is 404 on apps/{slug}: refusing always would stop every queue using one.
        self.assertIsNone(q.preflight(GOOD_RULES, [{"bypass_actors": [
            {"actor_type": "RepositoryRole", "actor_id": 5}]}], 42, False))
        rs = {"bypass_actors": [{"actor_type": "Integration", "actor_id": 900}]}
        self.assertIn("GitHub App", q.preflight(GOOD_RULES, [rs], 42, False))

    def test_human_merge_skips_the_preflight(self):
        out, _ = self.run_main({"RAIL_AUTOMERGE": "false"}, None)
        self.assertNotIn("preflight refused", out)
        self.assertIn("SUMMARY busy=False", out)

    def test_no_automerge_file_skips_the_preflight_like_the_variable(self):
        # A repo without rulesets (private on Free) that relies on the file instead of
        # RAIL_AUTOMERGE=false must not be stopped by a check that only protects auto-merge.
        out, _ = self.run_main({}, None, locks=("no-automerge",))
        self.assertNotIn("preflight refused", out)
        self.assertIn("SUMMARY busy=False", out)


def run_main(test, issues, prs=(), runs=(), pr_state=None, checks=None, comments=None,
             env=None, artifacts=None, logs=None, dry=False, steps=None, deps=None, partials=(),
             labeler=ADMIN, locks=()):
    """Runs main() against a simulated API; returns (output, gh calls).

    prs: [(pr_number, issue)]; pr_state/checks: by PR number; steps: by run id;
    deps: what `repos/…/issues/N` returns for each `Depends on #N`; locks: files present in
    .github/desarail/ on the default branch, or None = the listing cannot be read."""
    calls = []
    pr_state, checks, comments = pr_state or {}, checks or {}, comments or {}
    steps = steps or {}
    agent_wf = (env or {}).get("RAIL_AGENT_WORKFLOW") or q.AGENT_WORKFLOW

    def pr_json(n):
        issue_n = next(i for k, i in prs if k == n)
        pr = {"number": n, "head": {"ref": tr(f"agent/issue-{issue_n}"), "sha": f"sha{n}"},
              "body": "", "auto_merge": {"x": 1}, "mergeable_state": "clean"}
        pr.update(pr_state.get(n, {}))
        return pr

    def api(path):
        calls.append(("api", path))
        if f"/workflows/{agent_wf}/runs" in path:
            return [{"workflow_runs": list(runs)}]
        m = re.search(r"/runs/(\d+)/jobs", path)
        if m:
            return [{"jobs": [{"steps": steps.get(int(m.group(1)), [])}]}]
        if "/pulls?" in path:
            return [[{"number": n, "head": {"ref": tr(f"agent/issue-{i}")}, "auto_merge": pr_json(n)["auto_merge"]}
                     for n, i in prs]]
        if "/issues?" in path:
            return [issues]
        if "check-runs" in path:
            n = int(re.search(r"commits/sha(\d+)/", path).group(1))
            return [{"check_runs": checks.get(n, [check("tests", "success")])}]
        m = re.search(r"/issues/(\d+)/comments", path)
        if m:
            return [comments.get(int(m.group(1)), [])]
        if "/events" in path:
            return [[{"event": "labeled", "label": {"name": x}, "created_at": "2026-10-21T10:00:00Z",
                      "actor": {"login": labeler}} for x in (tr("agent"), tr("in-progress"))]]
        return [[]]

    def gh(*args, check=True):
        calls.append(args)
        m = re.search(tr(r"/branches/(agent-partial/issue-(\d+))$"), args[1]) if args[:1] == ("api",) else None
        if m:
            if int(m.group(2)) in partials:
                return json.dumps({"name": m.group(1)})
            return json.dumps({"message": "Branch not found", "status": "404"})
        if args[:1] == ("api",) and "/issues/" in args[1]:
            return json.dumps((deps or {}).get(int(args[1].rsplit("/", 1)[1]), {}))
        if args[:1] == ("api",):
            return json.dumps(pr_json(int(args[1].rsplit("/", 1)[1])))
        if args[:2] == ("run", "view"):
            return (logs or {}).get(int(args[2]), "")
        return ""

    def dispatch(repo, n, task_type, model, max_turns, workflow=q.AGENT_WORKFLOW):
        calls.append(("workflow", "run", workflow, f"issue={n}", f"type={task_type}"))

    full_env = {"GITHUB_REPOSITORY": "o/r", "RAIL_PROVIDERS": tr("oauth"), "RAIL_PARALLEL": "3",
                "RAIL_ADMINS": ADMIN, "RAIL_BOT": BOT, **(env or {})}
    with unittest.mock.patch.object(q, "api", api), \
            unittest.mock.patch.object(q, "gh", gh), \
            unittest.mock.patch.object(q, "dispatch", dispatch), \
            unittest.mock.patch.object(q, "notify"), \
            unittest.mock.patch.object(q, "artifact_of", lambda r, i: (artifacts or {}).get(i)), \
            unittest.mock.patch.object(q, "previous_pause", lambda r, w: calls.append(("pause", w)) and False), \
            unittest.mock.patch.object(q, "read_preflight", lambda r, b: (GOOD_RULES, [], 42)), \
            unittest.mock.patch.object(q, "gh_get", lock_files(locks)), \
            unittest.mock.patch.object(q, "has_guards", lambda c: True), \
            unittest.mock.patch.dict(os.environ, full_env, clear=True), \
            unittest.mock.patch.object(sys, "argv", ["agent_queue.py"] + (["--dry-run"] if dry else [])), \
            contextlib.redirect_stdout(io.StringIO()) as out:
        q.main()
    return out.getvalue(), calls


def comments_on(calls, n):
    return [a[-1] for a in calls if a[:3] == ("issue", "comment", str(n))]


def dispatches(calls):
    return [a for a in calls if a[:2] == ("workflow", "run")]


def open_issue(n, *labels, body=""):
    return {"number": n, "title": f"t{n}", "body": body, "labels": [{"name": x} for x in labels]}


def good(n, *labels):
    # well formed: otherwise the shape rule blocks it before anything else
    return open_issue(n, *labels, body="GIVEN x WHEN y THEN z")


class StuckPrWithoutInProgress(unittest.TestCase):
    """A manual relaunch removed `blocked` with the PR still open and in conflict. The issue was
    left without `in-progress`, nobody judged the PR and the repo was busy for 11 h without
    notice. What occupies the repo has to be judgeable."""

    @staticmethod
    def pr(n, branch=None):
        return {"number": n, "head": {"ref": branch or tr(f"agent/issue-{n}")}}

    def test_judges_the_issue_without_in_progress(self):
        prs, open_ = [self.pr(61, tr("agent/issue-61"))], [open_issue(61, tr("agent"))]
        self.assertEqual(q.prs_to_judge(prs, open_), prs)

    def test_does_not_judge_blocked_nor_paused(self):
        prs = [self.pr(1), self.pr(2)]
        open_ = [open_issue(1, tr("agent"), tr("blocked")), open_issue(2, tr("agent"), tr("paused"))]
        self.assertEqual(q.prs_to_judge(prs, open_), [])

    def test_pr_with_closed_issue_is_warned_and_not_judged(self):
        prs, open_ = [self.pr(9), self.pr(5, "agent/other")], [open_issue(1, tr("agent"))]
        self.assertEqual(q.prs_to_judge(prs, open_), [])
        self.assertEqual(q.prs_without_issue(prs, open_), [prs[0]])

    def judge(self, labels, state, issue_open=True, env=None):
        issues = [good(61, *labels)] if issue_open else []
        return run_main(self, issues, prs=[(64, 61)], pr_state={64: state},
                        env={"RAIL_PARALLEL": "1", **(env or {})})

    def test_issue_with_its_pr_open_is_not_dispatched_again(self):
        # With free slots, an issue whose PR is open but lost `in-progress` was a candidate
        # again: a second agent on the same branch.
        _, calls = run_main(self, [good(61, tr("agent"))], prs=[(64, 61)], env={"RAIL_PARALLEL": "3"})
        self.assertEqual(dispatches(calls), [])

    HUMAN = {"RAIL_NO_RESCUE": "true", "RAIL_AUTOMERGE": "false"}

    def test_conflict_without_in_progress_ends_blocked(self):
        # Where a human merges and nothing is rescued, a conflict still ends in `blocked`.
        out, calls = self.judge([tr("agent")], {"mergeable_state": "dirty"}, env=self.HUMAN)
        self.assertIn("PR #64 stuck (conflict with main)", out)
        self.assertTrue(any("conflict with main" in c for c in comments_on(calls, 61)))

    def test_green_does_not_block(self):
        _, calls = self.judge([tr("agent")], {"mergeable_state": "clean", "auto_merge": {"x": 1}})
        self.assertFalse(any(a[:2] == ("issue", "comment") for a in calls))

    def test_green_without_auto_merge_is_stuck(self):
        for labels in ([tr("agent"), tr("type:feature")], [tr("agent")]):
            out, _ = self.judge(labels, {"mergeable_state": "clean", "auto_merge": None})
            self.assertIn("green checks but no auto-merge (the agent did not enable it)", out)

    def test_green_without_auto_merge_is_fine_when_a_human_merges(self):
        out, calls = self.judge([tr("agent")], {"mergeable_state": "clean", "auto_merge": None}, env=self.HUMAN)
        self.assertNotIn("stuck", out)
        self.assertIn("SUMMARY busy=True", out)

    def test_already_blocked_does_not_repeat_the_comment(self):
        _, calls = self.judge([tr("agent"), tr("blocked")], {"mergeable_state": "dirty"}, env=self.HUMAN)
        self.assertFalse(any(a[:2] == ("issue", "comment") for a in calls))

    def test_closed_issue_warns_and_stays_busy(self):
        out, _ = run_main(self, [], prs=[(64, 61)], pr_state={64: {"mergeable_state": "dirty"}},
                          env={"RAIL_PARALLEL": "1"})
        self.assertIn("::warning::PR #64", out)
        self.assertIn("SUMMARY busy=True", out)


class ParallelByIssue(unittest.TestCase):
    """With RAIL_PARALLEL > 1 there is almost always a live run. Every PR, every `in-progress`
    and every cut is judged by the run of ITS issue; what cannot be attributed is not judged. A
    PR in conflict or red is rescued while every rescue pushes something, up to
    RAIL_MAX_RESCUES, before blocking it."""

    BEFORE = "2026-10-21T10:00:00Z"

    @staticmethod
    def run_(id, title, status="in_progress", conclusion=None):
        return {"id": id, "display_title": title, "status": status, "conclusion": conclusion,
                "updated_at": "2026-10-21T11:00:00Z"}

    def no_effects(self, calls):
        self.assertEqual([a for a in calls if a[:2] in (("issue", "comment"), ("issue", "edit"),
                                                        ("workflow", "run"))], [])

    # --- area ---------------------------------------------------------------------------
    def test_area_in_flight_does_not_dispatch_another_of_the_same(self):
        out, calls = run_main(
            self, [good(1, tr("agent"), tr("in-progress"), tr("area:billing")),
                   good(2, tr("agent"), tr("area:billing")), good(3, tr("agent"), tr("area:net"))],
            runs=[self.run_(9, tr("Agent #1"))])
        self.assertEqual([d[3] for d in dispatches(calls)], ["issue=3"])
        self.assertIn("#2: waits, its area is already in flight (billing)", out)

    def test_open_pr_also_occupies_its_area(self):
        out, calls = run_main(
            self, [good(1, tr("agent"), tr("in-progress"), tr("area:billing")), good(2, tr("agent"), tr("area:billing"))],
            prs=[(300, 1)])
        self.assertEqual(dispatches(calls), [])
        self.assertIn("decision=area busy", out)

    # --- admins -------------------------------------------------------------------------
    def test_bot_labeled_issue_is_ignored_end_to_end(self):
        # Fix 1 through main(): the labeler comes from the `labeled` event; the bot never counts.
        out, calls = run_main(self, [good(5, tr("agent"))], labeler=BOT)
        self.assertEqual(dispatches(calls), [])
        self.assertIn("not in RAIL_ADMINS", out)
        self.assertIn("decision=no candidates", out)
        out, calls = run_main(self, [good(5, tr("agent"))], labeler=ADMIN)
        self.assertEqual([d[3] for d in dispatches(calls)], ["issue=5"])

    # --- wrapper file names -------------------------------------------------------------
    def test_workflow_names_default_to_the_template_files(self):
        # Adopters who set nothing must keep working exactly as before v0.1.1.
        out, calls = run_main(self, [good(5, tr("agent"))])
        self.assertEqual([d[2] for d in dispatches(calls)], ["agent.yml"])
        self.assertIn(("pause", "queue.yml"), calls)

    def test_renamed_wrappers_are_dispatched_and_read(self):
        # DesaRail's own repo: agent.yml/queue.yml there are the reusables, which cannot be
        # dispatched; the queue must use the wrappers for dispatching AND for reading runs.
        env = {"RAIL_AGENT_WORKFLOW": "rail-agent.yml", "RAIL_QUEUE_WORKFLOW": "rail-queue.yml"}
        out, calls = run_main(self, [good(5, tr("agent"))], env=env)
        self.assertEqual([d[2] for d in dispatches(calls)], ["rail-agent.yml"])
        self.assertIn(("pause", "rail-queue.yml"), calls)
        paths = [c[1] for c in calls if c[0] == "api"]
        self.assertTrue(any("/workflows/rail-agent.yml/runs" in p for p in paths))
        self.assertFalse(any("/workflows/agent.yml/" in p for p in paths))

    def test_renamed_agent_runs_still_occupy_the_repo(self):
        # If runs were still read from agent.yml, a live run would be invisible and the queue
        # would dispatch a second agent on top of it.
        env = {"RAIL_AGENT_WORKFLOW": "rail-agent.yml"}
        live = {"id": 9, "status": "in_progress", "display_title": tr("Agent #4"),
                "created_at": "2026-10-21T09:00:00Z", "updated_at": "2026-10-21T09:00:00Z"}
        out, calls = run_main(self, [good(4, tr("agent"), tr("in-progress")), good(5, tr("agent"))],
                              runs=[live], env={**env, "RAIL_PARALLEL": "1"})
        self.assertEqual(dispatches(calls), [])

    def test_bad_workflow_name_dispatches_nothing(self):
        # It goes into API paths and `gh workflow run`: a path or a non-yml value is refused loudly.
        out, calls = run_main(self, [good(5, tr("agent"))], env={"RAIL_AGENT_WORKFLOW": "../x.yml"})
        self.assertEqual(dispatches(calls), [])
        self.assertIn("decision=bad workflow name", out)

    def test_workflow_file_accepts_only_bare_yml_names(self):
        self.assertEqual(q.workflow_file({}, "K", "agent.yml"), "agent.yml")
        self.assertEqual(q.workflow_file({"K": " rail-agent.yaml "}, "K", "agent.yml"), "rail-agent.yaml")
        for bad in ("../x.yml", "dir/x.yml", "x.sh", ".yml", "x.yml?per_page=1"):
            self.assertIsNone(q.workflow_file({"K": bad}, "K", "agent.yml"), bad)

    # --- attribution --------------------------------------------------------------------
    def test_issue_of_run_reads_the_title(self):
        self.assertEqual(q.issue_of_run(self.run_(1, tr("Agent #186"))), 186)
        for title in ("Agent", tr("Agent #"), "fix: something", "", None, tr("Agent #12 and more")):
            self.assertIsNone(q.issue_of_run(self.run_(1, title)), title)

    def test_attribute_separates_issues_and_unattributed(self):
        runs = [self.run_(1, tr("Agent #1")), self.run_(2, "Agent"), self.run_(3, tr("Agent #3"))]
        self.assertEqual(q.attribute(runs), ({1, 3}, 1))

    def test_in_doubt_with_an_unattributed_live_run(self):
        self.assertTrue(q.in_doubt(5, {5}, 0))
        self.assertTrue(q.in_doubt(5, set(), 1))
        self.assertFalse(q.in_doubt(5, {6}, 0))

    # --- stuck PR -----------------------------------------------------------------------
    def test_conflict_with_a_live_run_of_another_issue_is_rescued(self):
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #189"))], pr_state={300: {"mergeable_state": "dirty"}})
        (d,) = dispatches(calls)
        self.assertIn("issue=186", d)
        self.assertIn("type=rescue", d)
        (c,) = comments_on(calls, 186)
        self.assertIn("PR #300 in conflict with main: relaunching the agent to rebase", c)
        self.assertNotIn("=> blocked", out)

    def test_with_a_live_run_of_the_same_issue_it_is_not_judged(self):
        _, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #186"))], pr_state={300: {"mergeable_state": "dirty"}})
        self.no_effects(calls)

    def test_already_rescued_with_the_same_sha_ends_blocked(self):
        before = {"body": q.rescue_mark(300, "sha300") + "\nPR #300 in conflict",
                  "created_at": "2026-10-21T09:00:00Z"}
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #189"))], comments={186: [before]},
            pr_state={300: {"mergeable_state": "dirty"}})
        self.assertEqual(dispatches(calls), [])
        self.assertIn("PR #300 stuck (conflict with main)", out)
        self.assertTrue(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "186")))

    def test_just_rescued_waits_for_the_run_to_appear(self):
        recent = {"body": q.rescue_mark(300, "sha300"),
                  "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
        _, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            comments={186: [recent]}, pr_state={300: {"mergeable_state": "dirty"}})
        self.no_effects(calls)

    def test_rescues_respect_parallel(self):
        # Three rescues together rebase on the same main and the first one to merge puts the
        # other two back in conflict: with parallel 1, one at a time.
        open_ = [open_issue(n, tr("agent"), tr("in-progress")) for n in (186, 187, 188)]
        prs = [(300, 186), (301, 187), (302, 188)]
        dirty = {n: {"mergeable_state": "dirty"} for n, _ in prs}
        out, calls = run_main(self, open_, prs=prs, pr_state=dirty, env={"RAIL_PARALLEL": "1"})
        self.assertEqual(len(dispatches(calls)), 1)
        self.assertEqual(out.count("no free slot to rescue it"), 2)
        self.assertNotIn("=> blocked", out)
        # With a live run (of another issue) the only slot is taken: none.
        _, calls = run_main(self, open_, prs=prs, pr_state=dirty, env={"RAIL_PARALLEL": "1"},
                            runs=[self.run_(9, tr("Agent #189"))])
        self.assertEqual(dispatches(calls), [])

    def test_rescue_that_pushed_and_is_still_stuck_is_rescued_again(self):
        # Batches touching the same files: the rebased PR clashes with the next one merged.
        before = {"body": q.rescue_mark(300, "sha-old"), "created_at": "2026-10-21T09:00:00Z"}
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #189"))], comments={186: [before]},
            pr_state={300: {"mergeable_state": "dirty"}})
        (d,) = dispatches(calls)
        self.assertIn("type=rescue", d)
        (c,) = comments_on(calls, 186)
        self.assertIn("Rescue 2 of 3", c)
        self.assertNotIn("=> blocked", out)

    def test_rescue_limit_ends_blocked_even_if_each_one_pushed(self):
        # The limit stops the spend on a PR that never converges even if the agent always pushes.
        before = [{"body": q.rescue_mark(300, f"sha-{i}"), "created_at": "2026-10-21T09:00:00Z"}
                  for i in range(3)]
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #189"))], comments={186: before},
            pr_state={300: {"mergeable_state": "dirty"}})
        self.assertEqual(dispatches(calls), [])
        self.assertIn("3 rescues and still stuck", out)
        self.assertTrue(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "186")))

    def test_max_rescues(self):
        self.assertEqual(q.max_rescues({}), 3)
        self.assertEqual(q.max_rescues({"RAIL_MAX_RESCUES": "5"}), 5)
        for bad in ("", "0", "-1", "two", "2.5"):
            self.assertEqual(q.max_rescues({"RAIL_MAX_RESCUES": bad}), 3, bad)

    def test_red_without_previous_rescue_is_rescued(self):
        _, calls = run_main(
            self, [open_issue(188, tr("agent"), tr("in-progress"))], prs=[(301, 188)],
            runs=[self.run_(9, tr("Agent #189"))], checks={301: [check("tests", "failure")]})
        (d,) = dispatches(calls)
        self.assertIn("issue=188", d)
        self.assertIn("type=rescue", d)
        self.assertIn("red checks", comments_on(calls, 188)[0])

    def test_red_from_guards_is_not_rescued(self):
        # Size, touched tests, protected paths or red→green: rebasing does not fix any of them.
        for name in ("guards", "guards / guards", "guards / red-green"):
            out, calls = run_main(
                self, [open_issue(188, tr("agent"), tr("in-progress"))], prs=[(301, 188)],
                checks={301: [check(name, "failure")]})
            self.assertEqual(dispatches(calls), [], name)
            self.assertIn(f"stuck (red checks: {name})", out)

    def test_no_rescue_waits_for_a_human(self):
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, tr("Agent #189"))], env={"RAIL_NO_RESCUE": "true"},
            pr_state={300: {"mergeable_state": "dirty"}})
        self.assertEqual(dispatches(calls), [])
        self.assertIn("PR #300 stuck (conflict with main)", out)

    def test_green_without_auto_merge_is_not_rescued(self):
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            pr_state={300: {"auto_merge": None}})
        self.assertEqual(dispatches(calls), [])
        self.assertIn("no auto-merge", out)

    def test_with_parallel_one_it_also_rescues(self):
        _, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)], env={"RAIL_PARALLEL": "1"},
            pr_state={300: {"mergeable_state": "dirty"}})
        self.assertEqual(len(dispatches(calls)), 1)

    def test_dry_run_neither_dispatches_nor_comments(self):
        out, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)], dry=True,
            pr_state={300: {"mergeable_state": "dirty"}})
        self.no_effects(calls)
        self.assertIn("rescue", out)

    # --- unattributed ---------------------------------------------------------------------
    def test_unattributed_live_run_judges_no_pr(self):
        _, calls = run_main(
            self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
            runs=[self.run_(9, "Agent")], pr_state={300: {"mergeable_state": "dirty"}})
        self.no_effects(calls)

    def test_unattributed_live_run_judges_no_orphan(self):
        _, calls = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))], runs=[self.run_(9, "Agent")])
        self.no_effects(calls)

    # --- orphaned in-progress -------------------------------------------------------------
    def test_orphan_is_blocked_even_if_another_issue_runs(self):
        out, calls = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))],
                              runs=[self.run_(9, tr("Agent #194"))])
        self.assertIn("#193: in-progress without a run nor an open PR => blocked", out)
        self.assertTrue(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "193")))

    def test_orphan_with_its_live_run_waits(self):
        _, calls = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))],
                            runs=[self.run_(9, tr("Agent #193"))])
        self.no_effects(calls)

    def test_turn_limit_belongs_to_the_run_of_that_issue(self):
        limit = json.dumps([{"type": "result", "subtype": "error_max_turns"}])
        runs = [self.run_(9, tr("Agent #195")),
                self.run_(8, tr("Agent #194"), "completed", "failure"),
                self.run_(7, tr("Agent #193"), "completed", "success")]
        out, _ = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))], runs=runs, artifacts={8: limit})
        self.assertIn("#193: in-progress without a run nor an open PR => blocked", out)
        self.assertNotIn("turn limit", out)

    def test_turn_limit_of_its_own_issue_counts(self):
        limit = json.dumps([{"type": "result", "subtype": "error_max_turns"}])
        runs = [self.run_(9, tr("Agent #195")), self.run_(8, tr("Agent #193"), "completed", "failure")]
        out, _ = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))], runs=runs, artifacts={8: limit})
        self.assertIn("#193: run cut by the turn limit => blocked", out)

    CUT = tr('{"is_error": true} {"num_turns": 1} {"total_cost_usd": 0} DESARAIL_PROVIDER=oauth')

    def test_quota_cut_of_another_issue_does_not_relaunch_this_one(self):
        runs = [self.run_(9, tr("Agent #195")), self.run_(8, tr("Agent #194"), "completed", "failure")]
        out, _ = run_main(self, [open_issue(193, tr("agent"), tr("in-progress"))], runs=runs, logs={8: self.CUT})
        self.assertIn("#193: in-progress without a run nor an open PR => blocked", out)
        self.assertNotIn("usage limit", out)

    def test_quota_cut_of_its_own_issue_relaunches_it(self):
        runs = [self.run_(9, tr("Agent #195")), self.run_(8, tr("Agent #193"), "completed", "failure")]
        out, calls = run_main(self, [good(193, tr("agent"), tr("in-progress"))], runs=runs, logs={8: self.CUT})
        self.assertIn("#193: run cut by the usage limit", out)
        self.assertFalse(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "193")))

    # --- dead runner ------------------------------------------------------------------------
    # Observed: job `failure`, the agent step with a null conclusion, no `result` nor artifact.
    # It used to read as "ended without a PR".
    AGENT_DIED = [{"name": "Run actions/checkout@v4", "conclusion": "success"},
                  {"name": "Run anthropics/claude-code-action@v1", "conclusion": None}]
    AGENT_ENDED = [{"name": "Run anthropics/claude-code-action@v1", "conclusion": "success"}]
    RESULT = json.dumps([{"type": "result", "subtype": "success"}])

    def scenarios(self, n):
        # well formed: otherwise, once released, the shape rule blocks it
        return good(n, tr("agent"), tr("in-progress"))

    def test_infra_cut_pure(self):
        failed = self.run_(8, tr("Agent #205"), "completed", "failure")
        self.assertTrue(q.infra_cut(failed, self.AGENT_DIED, None))
        # without the step in view the artifact decides: no `result` (or no artifact) = cut
        self.assertTrue(q.infra_cut(failed, [], None))
        self.assertFalse(q.infra_cut(failed, [], self.RESULT))
        # the agent finished (or the job timeout cut it: `cancelled`): not infra
        self.assertFalse(q.infra_cut(failed, self.AGENT_ENDED, None))
        self.assertFalse(q.infra_cut(
            failed, [{"name": "Run anthropics/claude-code-action@v1", "conclusion": "cancelled"}], None))
        fine = self.run_(8, tr("Agent #205"), "completed", "success")
        self.assertFalse(q.infra_cut(fine, self.AGENT_DIED, None))

    def test_dead_runner_is_relaunched_in_the_same_pass(self):
        runs = [self.run_(70707, tr("Agent #205"), "completed", "failure")]
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              steps={70707: self.AGENT_DIED})
        self.assertNotIn("=> blocked", out)
        self.assertFalse(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "205")))
        self.assertTrue(any(tr("in-progress") in a for a in calls
                            if a[:3] == ("issue", "edit", "205") and "--remove-label" in a))
        (c,) = comments_on(calls, 205)
        self.assertIn("70707", c)
        self.assertIn(q.infra_mark(70707), c)
        (d,) = dispatches(calls)
        self.assertIn("issue=205", d)

    def test_dead_runner_twice_in_a_row_ends_blocked(self):
        runs = [self.run_(20, tr("Agent #205"), "completed", "failure"),
                self.run_(10, tr("Agent #205"), "completed", "failure")]
        before = {"body": "relaunched\n" + q.infra_mark(10), "created_at": self.BEFORE}
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              steps={20: self.AGENT_DIED, 10: self.AGENT_DIED}, comments={205: [before]})
        self.assertIn("=> blocked", out)
        self.assertTrue(any(tr("blocked") in a for a in calls if a[:3] == ("issue", "edit", "205")))
        (c,) = comments_on(calls, 205)
        self.assertIn("the runner died twice in a row (runs 10 and 20)", c)
        self.assertEqual(dispatches(calls), [])

    def test_dead_runner_after_a_normal_run_is_relaunched_again(self):
        # the old mark is from a cut two runs ago: not consecutive
        runs = [self.run_(30, tr("Agent #205"), "completed", "failure"),
                self.run_(20, tr("Agent #205"), "completed", "success"),
                self.run_(10, tr("Agent #205"), "completed", "failure")]
        before = {"body": q.infra_mark(10), "created_at": self.BEFORE}
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              steps={30: self.AGENT_DIED}, comments={205: [before]})
        self.assertNotIn("=> blocked", out)
        self.assertEqual(len(dispatches(calls)), 1)

    # --- cut with work in progress (agent-partial/issue-N) ----------------------------------
    def test_timeout_with_partial_branch_is_relaunched_to_continue(self):
        # Runs cut at the job timeout with the work done ended `blocked`, and the relaunch
        # started from scratch.
        runs = [self.run_(8, tr("Agent #205"), "completed", "cancelled")]
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              partials={205})
        self.assertNotIn("=> blocked", out)
        (c,) = comments_on(calls, 205)
        self.assertIn(tr("agent-partial/issue-205"), c)
        self.assertIn(q.partial_mark(8), c)
        (d,) = dispatches(calls)
        self.assertIn("issue=205", d)

    def test_timeout_without_partial_branch_is_blocked(self):
        # Nothing saved means nothing to continue from: relaunching would repeat the same cut.
        runs = [self.run_(8, tr("Agent #205"), "completed", "cancelled")]
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"})
        self.assertIn("#205: in-progress without a run nor an open PR => blocked", out)
        self.assertEqual(dispatches(calls), [])

    def test_two_cuts_in_a_row_with_partial_end_blocked(self):
        # A continuation that is cut too: the issue is bigger than the timeout.
        runs = [self.run_(20, tr("Agent #205"), "completed", "cancelled"),
                self.run_(10, tr("Agent #205"), "completed", "cancelled")]
        before = {"body": q.partial_mark(10), "created_at": self.BEFORE}
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              partials={205}, comments={205: [before]})
        self.assertIn("cut twice in a row with work in progress => blocked", out)
        self.assertEqual(dispatches(calls), [])

    def test_agent_that_stopped_without_pr_is_blocked(self):
        runs = [self.run_(8, tr("Agent #205"), "completed", "failure")]
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              steps={8: self.AGENT_ENDED}, artifacts={8: self.RESULT})
        self.assertIn("#205: in-progress without a run nor an open PR => blocked", out)
        self.assertEqual(dispatches(calls), [])

    def test_dead_runner_in_dry_run_touches_nothing(self):
        runs = [self.run_(8, tr("Agent #205"), "completed", "failure")]
        out, calls = run_main(self, [self.scenarios(205)], runs=runs, env={"RAIL_PARALLEL": "1"},
                              steps={8: self.AGENT_DIED}, dry=True)
        self.assertIn("runner", out)
        self.no_effects(calls)

    # --- paused -----------------------------------------------------------------------------
    def test_paused_in_progress_without_run_is_not_touched(self):
        # A human paused it with `in-progress` set and the queue still blocked and commented it.
        # A pause belongs to a human: the queue writes nothing.
        out, calls = run_main(self, [open_issue(235, tr("agent"), tr("in-progress"), tr("paused"))])
        self.assertNotIn("#235", out)
        self.no_effects(calls)

    def test_paused_in_progress_does_not_occupy_the_repo(self):
        # Without a run nor a PR nothing is in flight: if it took the slot, with parallel 1 the
        # repo would stay "busy" silently for as long as the pause lasts.
        out, calls = run_main(self, [open_issue(235, tr("agent"), tr("in-progress"), tr("paused")), good(236, tr("agent"))],
                              env={"RAIL_PARALLEL": "1"})
        self.assertIn("SUMMARY busy=False", out)
        self.assertEqual([d[3] for d in dispatches(calls)], ["issue=236"])

    # --- Depends on a PR --------------------------------------------------------------------
    def test_depends_on_a_merged_pr_does_not_block_and_warns(self):
        # "Depends on #219 (closed) and the migrations system of #255"; #255 was a merged PR
        # (no state_reason) and the issue stayed `blocked`.
        body = tr("GIVEN x WHEN y THEN z\nDepends on #219 (closed) and the migrations system of #255")
        deps = {219: {"state": "closed", "state_reason": "completed"},
                255: {"state": "closed", "state_reason": None, "pull_request": {"merged_at": "x"}}}
        out, calls = run_main(self, [open_issue(259, tr("agent"), body=body)], deps=deps)
        self.assertIn(tr('::warning::#259: "Depends on" names #255, which is a PR'), out)
        self.assertNotIn("=> blocked", out)
        self.assertEqual([d[3] for d in dispatches(calls)], ["issue=259"])

    def test_depends_on_a_pr_does_not_release_an_open_issue(self):
        # Ignoring the PR must not hide the real issue on the same line.
        body = tr("GIVEN x WHEN y THEN z\nDepends on #219 and #255")
        deps = {219: {"state": "open", "state_reason": None},
                255: {"state": "open", "state_reason": None, "pull_request": {}}}
        out, calls = run_main(self, [open_issue(259, tr("agent"), body=body)], deps=deps)
        self.assertIn("decision=no candidates", out)
        self.assertEqual(dispatches(calls), [])


class LockFiles(unittest.TestCase):
    """A variable can be missing or misspelled (RAIL_AUTOMERGE=flase merges everything). A file
    on the default branch, which only a reviewed PR adds or removes (the guards reject agent PRs
    touching .github/), turns auto-merge and rescues off whatever the variables say."""

    def test_only_a_listing_without_the_file_means_off(self):
        self.assertEqual(q.read_locks("o/r", lock_files(())), {"no-automerge": "off", "no-rescue": "off"})
        self.assertEqual(q.read_locks("o/r", lock_files(("no-rescue",))),
                         {"no-automerge": "off", "no-rescue": "on"})
        # An API failure is not "no file": fail closed.
        self.assertEqual(set(q.read_locks("o/r", lock_files(None)).values()), {"unreadable"})
        dir_unreadable = lambda path: [{"name": "desarail", "type": "dir"}] if path.endswith(".github") else None  # noqa: E731
        self.assertEqual(set(q.read_locks("o/r", dir_unreadable).values()), {"unreadable"})
        self.assertTrue(q.locked({"no-automerge": "unreadable"}, "no-automerge"))

    def test_green_pr_without_auto_merge_waits_for_a_human(self):
        # Without the file this PR is "stuck: the agent did not enable auto-merge" and blocked.
        out, calls = run_main(self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
                              pr_state={300: {"auto_merge": None}}, locks=("no-automerge",))
        self.assertNotIn("stuck", out)
        self.assertEqual(comments_on(calls, 186), [])

    def test_auto_merge_already_on_is_disabled(self):
        # Enabled before the file was added (or by hand): the file means no PR merges on its own.
        disable = ("pr", "merge", "300", "-R", "o/r", "--disable-auto")
        _, calls = run_main(self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
                            locks=("no-automerge",))
        self.assertIn(disable, calls)
        _, calls = run_main(self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)])
        self.assertNotIn(disable, calls)

    def test_no_rescue_file_blocks_instead_of_rescuing(self):
        for locks in (("no-rescue",), None):  # None: unreadable counts as present
            out, calls = run_main(self, [open_issue(186, tr("agent"), tr("in-progress"))], prs=[(300, 186)],
                                  pr_state={300: {"mergeable_state": "dirty"}}, locks=locks)
            self.assertEqual(dispatches(calls), [], locks)
            self.assertIn("PR #300 stuck (conflict with main) => blocked", out)


class Wiring(unittest.TestCase):
    """The queue, the agent workflow and its template must agree on names: they drifted apart
    once and every dispatch failed with 422."""

    def read(self, *path):
        with open(os.path.join(ROOT, *path), encoding="utf-8") as f:
            return f.read()

    def test_agent_workflow_knows_every_type(self):
        yml = self.read(".github", "workflows", "agent.yml")
        for t in q.TYPES:
            self.assertRegex(yml, rf"['\"]{t}['\"]", t)

    def test_agent_template_titles_the_run_with_its_issue_and_declares_the_inputs(self):
        # The queue attributes runs by this title (issue_of_run). Quoted: without quotes YAML
        # reads the " #" of 'Agent #{0}' as a comment, the expression is left open and GitHub
        # rejects the workflow (422 on every dispatch).
        # The title comes from the same RAIL_VOCABULARY the queue reads; the template's fallback
        # (variable unset or without run_title) must be the loader's default, or the queue stops
        # recognising every run of a repo that never set the variable.
        yml = self.read("templates", "workflows", "agent.yml")
        expr = ("run-name: \"${{ inputs.issue && format('{0}{1}', fromJSON(vars.RAIL_VOCABULARY || '{}')"
                ".run_title || '%s', inputs.issue) || '' }}\"" % words.D.run_title)
        self.assertIn(expr, yml)
        given = json.loads(os.environ.get("RAIL_VOCABULARY") or "{}").get("run_title")
        title = f"{given or words.D.run_title}{7}"  # what that expression evaluates to for issue 7
        self.assertEqual(q.issue_of_run({"display_title": title, "name": "Agent"}), 7)
        for name in ("issue", "type", "model", "max_turns"):
            self.assertRegex(yml, rf"(?m)^\s+{name}:\s*$", name)

    def test_queue_template_listens_to_the_agent_workflow(self):
        yml = self.read("templates", "workflows", "queue.yml")
        self.assertIn("workflows: [Agent]", yml)
        self.assertIn("name: Agent", self.read("templates", "workflows", "agent.yml"))


if __name__ == "__main__":
    unittest.main()
