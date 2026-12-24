import pytest

from tooler.tools.extra import _common
from tooler.tools.extra import se_llm_process as mod

TOOLS = [mod.Commit_Message_Writer_Tool, mod.User_Story_Writer_Tool, mod.Test_Case_Designer_Tool]

DIFF = """diff --git a/src/auth/login.py b/src/auth/login.py
index 1111111..2222222 100644
--- a/src/auth/login.py
+++ b/src/auth/login.py
@@ -1,6 +1,6 @@
 import db
--- an old SQL-style comment line
-def login_user(name, password):
+def sign_in(name, password):
     user = db.find(name)
+    if not user.active:
+        raise InactiveUser(name)
     return user.check(password)
diff --git a/src/auth/new_helper.py b/src/auth/new_helper.py
new file mode 100644
--- /dev/null
+++ b/src/auth/new_helper.py
@@ -0,0 +1,2 @@
+def helper():
+    return 1
diff --git a/src/auth/old.py b/src/auth/old.py
deleted file mode 100644
--- a/src/auth/old.py
+++ /dev/null
@@ -1,1 +0,0 @@
-x = 1
diff --git a/src/auth/a.py b/src/auth/b.py
similarity index 100%
rename from src/auth/a.py
rename to src/auth/b.py
"""


@pytest.fixture(autouse=True)
def _clean():
    _common.clear_cache()
    yield


@pytest.mark.parametrize("cls", TOOLS)
def test_cards(cls):
    tool = cls()
    assert tool.tool_name == cls.__name__
    assert tool.tool_category in _common.CATEGORIES and tool.tool_category == "Software engineering"
    assert cls.load_with_all is False and cls.require_llm_engine is True
    assert tool.demo_commands and all(d["command"].startswith("execution = tool.execute(") for d in tool.demo_commands)
    assert cls(model_string="gpt-4o-mini").model_string == "gpt-4o-mini"


# --------------------------------------------------------------------------- commit messages
def test_summarize_diff():
    summary = mod.summarize_diff(DIFF)
    files = {f["path"]: f for f in summary["files"]}
    assert summary["files_changed"] == 4
    assert files["src/auth/login.py"] == {"path": "src/auth/login.py", "status": "modified", "added": 3,
                                          "removed": 2}
    assert files["src/auth/new_helper.py"]["status"] == "added"
    assert files["src/auth/old.py"]["status"] == "deleted" and files["src/auth/old.py"]["removed"] == 1
    assert files["src/auth/b.py"]["status"] == "renamed" and files["src/auth/b.py"]["old_path"] == "src/auth/a.py"
    assert summary["removed_public_definitions"] == ["login_user (src/auth/login.py)"]
    assert summary["suggested_scope"] == "auth"
    assert mod.summarize_diff("diff --git a/README.md b/README.md\n@@ -1 +1 @@\n-a\n+b\n")["suggested_type"] == "docs"


def _draft(**kw):
    values = dict(type="fix", scope="Auth", subject="Added a check for inactive users.",
                  body="Inactive users could still sign in because login never looked at the active flag, which "
                       "let suspended accounts keep using the service.\n\n- rename login_user to sign_in\n"
                       "Closes #1",
                  breaking=False, breaking_description="",
                  alternative_headers=["feat(auth): reject inactive users at sign-in.", "not a header", "fix: x"])
    values.update(kw)
    return mod.CommitDraft(**values)


def test_commit_happy_path(fake_engine):
    engine = fake_engine(lambda text, fmt, img: _draft())
    out = mod.Commit_Message_Writer_Tool().execute(diff=DIFF, issues="closes #42, PROJ-7", breaking="no")
    assert out["header"] == "fix(auth): add a check for inactive users"
    lines = out["message"].split("\n")
    assert lines[1] == "" and max(len(line) for line in lines) <= 72
    assert lines[-2:] == ["Closes #42", "Refs: PROJ-7"]
    assert "Closes #1" not in out["message"]  # footers in the body are dropped
    assert out["alternative_headers"] == ["feat(auth): reject inactive users at sign-in", "fix: x"]
    assert out["checks"]["header_valid"] and not out["checks"]["problems"] and not out["checks"]["retried"]
    assert out["diff_summary"]["lines_added"] == 5
    assert "4 file(s) changed" in engine.calls[0]["text"] and "login_user" in engine.calls[0]["text"]


def test_commit_breaking_and_warning(fake_engine):
    fake_engine(lambda text, fmt, img: _draft(breaking=True, breaking_description="login_user is now sign_in; "
                                                                                  "update callers."))
    out = mod.Commit_Message_Writer_Tool().execute(diff=DIFF)
    assert out["header"].startswith("fix(auth)!: ") and out["breaking"] is True
    assert "BREAKING CHANGE: login_user is now sign_in; update callers." in out["message"]
    fake_engine(lambda text, fmt, img: _draft())
    out = mod.Commit_Message_Writer_Tool().execute(diff=DIFF)
    assert any("not marked breaking" in w for w in out["warnings"])


def test_commit_retry_then_local_shortening(fake_engine):
    long_subject = "add a very long subject line that keeps going and going well past the seventy two column limit"
    replies = iter([_draft(subject=long_subject), _draft(subject="reject inactive users at sign-in")])
    engine = fake_engine(lambda text, fmt, img: next(replies))
    out = mod.Commit_Message_Writer_Tool().execute(description="Reject inactive users. Fixes #9")
    assert len(engine.calls) == 2 and "at most 72" in engine.calls[1]["text"]
    assert out["header"] == "fix(auth): reject inactive users at sign-in" and out["checks"]["retried"]
    assert out["message"].endswith("Fixes #9")

    fake_engine(lambda text, fmt, img: _draft(subject=long_subject))
    out = mod.Commit_Message_Writer_Tool().execute(description="x y", commit_type="feat", scope="api")
    assert out["header"].startswith("feat(api): add a very long") and len(out["header"]) <= 72
    assert any("shortened" in w for w in out["warnings"])


def test_check_message_and_helpers():
    assert mod.check_message("feat(api): add endpoint\n\nbody") == []
    problems = mod.check_message("Feature: Added thing.\nno blank line")
    assert any("does not match" in p for p in problems) and any("blank line" in p for p in problems)
    assert any("imperative" in p for p in mod.check_message("fix: updated parser"))
    assert mod.normalize_subject("feat: Fixes README typo.") == "fix README typo"
    assert mod.normalize_scope(" User Profile ") == "user-profile" and mod.normalize_scope("none") == ""
    lines, rejected = mod.issue_footers(["#3", "resolves 12", "see the wiki"])
    assert lines == ["Resolves #12", "Refs: #3"] and rejected == ["see the wiki"]


def test_commit_errors(fake_engine):
    tool = mod.Commit_Message_Writer_Tool()
    assert "error" in tool.execute()
    assert "commit_type" in tool.execute(description="x", commit_type="feature")["error"]
    assert "breaking" in tool.execute(description="x", breaking="maybe")["error"]
    assert "at most" in tool.execute(diff="+x\n" * 400_000)["error"]
    fake_engine(lambda text, fmt, img: "I cannot help with that.")
    assert "structured answer" in tool.execute(description="x")["error"]

    def boom(text, fmt, img):
        raise RuntimeError("quota")
    fake_engine(boom)
    assert "model call failed" in tool.execute(description="x")["error"]


# --------------------------------------------------------------------------- user stories
REQUIREMENTS = ("Student Attendance Management System. Teachers mark each student present, absent or late for every "
                "class session. Students view their attendance percentage. Parents are notified when their child is "
                "absent. Administrators manage classes and export monthly reports.")


def _story(sid, role="Teacher", goal="mark attendance for my class", benefit="absences are recorded the same day",
           criteria=1, points=3, deps=(), epic="Attendance"):
    ac = [mod.AcceptanceCriterion(given="Given a class session is open", when="I mark a student absent",
                                  then="the student is shown as absent")] * criteria
    return mod.StoryDraft(id=sid, epic=epic, role=role, goal=goal, benefit=benefit, acceptance_criteria=ac,
                          priority="Must", story_points=points, dependencies=list(deps))


def _nfr(category):
    return mod.NonFunctionalRequirement(category=category, requirement=f"{category} requirement",
                                        measure="verified in review")


def test_user_stories_happy_path(fake_engine):
    backlog = mod.Backlog(
        stories=[_story("US-01", role="an Administrator", goal="I want to manage classes", benefit="to keep rosters "
                        "current", epic="Setup"),
                 _story("US-02", points=4, deps=["US-01", "US-99"]),
                 _story("US-02", role="parent", goal="a notification when my child is absent",
                        benefit="I can follow up", deps=["US-02"], epic="Notifications")],
        non_functional_requirements=[_nfr(c) for c in ("security", "performance", "usability", "privacy")],
        open_questions=[mod.OpenQuestion(question="What does 'late' mean?", why_it_matters="affects percentages",
                                         related_stories=["US-02"])],
        assumptions=["One teacher per session."])
    engine = fake_engine(lambda text, fmt, img: backlog)
    out = mod.User_Story_Writer_Tool().execute(requirements=REQUIREMENTS, roles="teacher, parent", max_stories="5")
    assert len(engine.calls) == 1 and "teacher, parent" in engine.calls[0]["text"]
    stories = {s["id"]: s for group in out["epics"] for s in group["stories"]}
    assert stories["US-01"]["story"] == ("As an administrator, I want to manage classes, so that I can keep "
                                         "rosters current.")
    assert stories["US-02"]["story"].startswith("As a teacher, I want to mark attendance") and \
        stories["US-02"]["points"] == 5 and stories["US-02"]["depends_on"] == ["US-01"]
    assert stories["US-03"]["acceptance_criteria"] == [
        "Given a class session is open, when I mark a student absent, then the student is shown as absent"]
    assert out["roles"] == {"administrator": ["US-01"], "teacher": ["US-02"], "parent": ["US-03"]}
    assert [g["epic"] for g in out["epics"]] == ["Setup", "Attendance", "Notifications"]
    assert set(out["non_functional_requirements"]) == {"security", "performance", "usability", "privacy"}
    assert out["summary"] == {"stories": 3, "epics": 3, "total_points": 11, "by_priority": {"Must": 3}}
    assert out["checks"]["template_ok"] == 3 and any("US-99" in f for f in out["checks"]["fixes"])


def test_user_stories_repair(fake_engine):
    first = mod.Backlog(stories=[_story("US-01"), _story("US-02", criteria=0)],
                        non_functional_requirements=[_nfr("security"), _nfr("performance"), _nfr("usability")],
                        open_questions=[], assumptions=[])
    repair = mod.BacklogRepair(stories=[_story("US-02", goal="to correct a mark", benefit="records stay accurate")],
                               non_functional_requirements=[_nfr("privacy")])
    engine = fake_engine(lambda text, fmt, img: first if fmt is mod.Backlog else repair)
    out = mod.User_Story_Writer_Tool().execute(requirements=REQUIREMENTS)
    assert len(engine.calls) == 2 and "no complete Given/When/Then" in engine.calls[1]["text"]
    assert "privacy" in engine.calls[1]["text"] and out["checks"]["repaired"]
    assert out["checks"]["invalid_stories"] == [] and "privacy" in out["non_functional_requirements"]
    assert "correct a mark" in out["epics"][0]["stories"][1]["story"]


def test_user_stories_errors(fake_engine):
    tool = mod.User_Story_Writer_Tool()
    assert "error" in tool.execute()
    assert "too short" in tool.execute(requirements="attendance app")["error"]
    assert "at most" in tool.execute(requirements="word " * 7000)["error"]
    fake_engine(lambda text, fmt, img: "")
    assert "structured answer" in tool.execute(requirements=REQUIREMENTS)["error"]


# --------------------------------------------------------------------------- test case design
def _case(cid, age, expected="returns 12.50", covers=("EP2",), technique="boundary_value", negative=False):
    return mod.TestCaseDraft(id=cid, title=f"age {age}", technique=technique, covers=list(covers), preconditions="",
                             inputs=[mod.InputValue(name="age", value=str(age))], expected_result=expected,
                             priority="high", negative=negative)


def _design(cases):
    return mod.TestDesign(
        techniques_used=["boundary_value"],
        parameters=[mod.TestParameter(name="age", type="integer", constraints="13..64 is an adult", minimum=13,
                                      maximum=64, step=None, range_applies_to="value")],
        partitions=[mod.Partition(id="EP1", parameter="age", valid=False, description="below 13", representative="5"),
                    mod.Partition(id="EP2", parameter="age", valid=True, description="13..64", representative="30")],
        decision_conditions=[], decision_rules=[], states=[], initial_state="", transitions=[], pairwise_factors=[],
        test_cases=cases, assumptions=["Ages are whole years."])


def test_test_cases_boundary_with_gap_repair(fake_engine):
    first = _design([_case("TC-01", 12, "raises ValueError", ["EP1"], negative=True), _case("TC-02", 13),
                     _case("TC-03", 64)])
    extra = mod.ExtraCases(test_cases=[_case("TC-04", 65, "Unspecified: assume ValueError", ["EP1"], negative=True)])
    engine = fake_engine(lambda text, fmt, img: first if fmt is mod.TestDesign else extra)
    out = mod.Test_Case_Designer_Tool().execute(spec="ticket_price(age: int): adults 13-64 pay 12.50", technique="BVA",
                                                max_cases="4")
    assert len(engine.calls) == 2 and "age=65" in engine.calls[1]["text"]
    assert out["technique"] == "boundary_value"
    assert out["analysis"]["boundaries"] == [{"parameter": "age", "valid_range": "13..64",
                                              "test_values": [12, 13, 64, 65], "missing": []}]
    assert out["coverage"]["gaps_remaining"] == [] and out["coverage"]["cases_added_to_close_gaps"] == 1
    assert out["test_cases"][0] == {"id": "TC-01", "title": "age 12", "technique": "boundary_value",
                                    "inputs": {"age": "12"}, "expected_result": "raises ValueError",
                                    "priority": "high", "covers": ["EP1"], "negative": True}
    assert out["markdown_table"].startswith("| ID | Technique |") and "| TC-04 |" in out["markdown_table"]
    assert any("TC-04" in w for w in out["warnings"])


def test_decision_state_and_pairwise_reports():
    conditions = [mod.DecisionCondition(name="member", values=["Y", "N"]),
                  mod.DecisionCondition(name="coupon", values=["Y", "N"])]
    rules = [mod.DecisionRule(id="R1", condition_values=["Y", "-"], action="10% off"),
             mod.DecisionRule(id="R2", condition_values=["Y", "Y"], action="20% off")]
    report = mod.decision_table_report(conditions, rules, {"r1"})
    assert report["missing_combinations"] == ["member=N, coupon=Y", "member=N, coupon=N"]
    assert report["conflicts"] and report["uncovered_rules"] == ["R2"]

    transitions = [mod.StateTransition(id="T1", from_state="Active", event="3 failures", to_state="Locked"),
                   mod.StateTransition(id="T2", from_state="Locked", event="admin unlock", to_state="Active")]
    state = mod.state_model_report(["Active", "Locked", "Closed"], "Active", transitions, [], {"t1"})
    assert state["unreachable_states"] == ["Closed"] and state["uncovered_transitions"][0].startswith("T2")

    factors = [mod.PairwiseFactor(name="browser", levels=["Chrome", "Firefox"]),
               mod.PairwiseFactor(name="os", levels=["Windows", "Linux"])]
    case = mod.TestCaseDraft(id="TC-01", title="t", technique="pairwise", covers=[], preconditions="",
                             inputs=[mod.InputValue(name="Browser", value="chrome"),
                                     mod.InputValue(name="OS", value="Windows")],
                             expected_result="page loads", priority="medium", negative=False)
    pairs = mod.pairwise_report(factors, [case])
    assert pairs["pairs"] == 4 and pairs["covered_pairs"] == 1 and pairs["missing_count"] == 3


def test_test_case_errors(fake_engine):
    tool = mod.Test_Case_Designer_Tool()
    assert "error" in tool.execute()
    assert "technique" in tool.execute(spec="x", technique="fuzzing")["error"]
    assert "at most" in tool.execute(spec="x" * 20_001)["error"]
    assert tool._technique("State Machine") == "state_transition" and tool._technique("") == "auto"
    fake_engine(lambda text, fmt, img: "refused")
    assert "structured answer" in tool.execute(spec="def f(x: int) -> int")["error"]
