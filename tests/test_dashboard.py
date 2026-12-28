# The dashboard renders with and without data, shows approvals, and the Approve button works.
import json
import time

import pytest
from streamlit.testing.v1 import AppTest

from common import db
from common.config import ROOT
from dashboard import data
from doctor.actions import request_approval


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(data, "read_state", lambda name: {"service": name, "status": "up"})
    monkeypatch.setattr(data, "active_faults", lambda: [])


def app() -> AppTest:
    return AppTest.from_file(str(ROOT / "dashboard" / "app.py"), default_timeout=30).run()


def add_incident(status="resolved") -> int:
    board = {"hypotheses": [
        {"cause": "vendor_api outage (status=down)", "affected_agents": ["procurement"], "evidence_for": ["503"],
         "evidence_against": [], "confidence": 0.9,
         "proposed_fix": [{"action": "open_circuit_breaker", "target": "vendor_api"}]},
        {"cause": "LLM endpoint degraded", "affected_agents": ["procurement"], "evidence_for": [],
         "evidence_against": ["hr is healthy"], "confidence": 0.05, "proposed_fix": []}],
        "source": "rules", "tokens": 0}
    now = time.time()
    return db.execute(
        "INSERT INTO incidents(status, symptoms, hypotheses, actions, root_causes, opened_at, first_symptom_at, "
        "recovered_at, report_md, report_md_ar) VALUES(?, ?, ?, '[]', ?, ?, ?, ?, ?, ?)",
        (status, json.dumps([{"agent": "procurement"}]), json.dumps(board), json.dumps(["vendor_api outage"]),
         now - 10, now - 15, now if status == "resolved" else None, "# Incident #1\n\nDone.", "# حادثة #1\n\nتم."))


def html_text(at) -> str:
    return " ".join(m.value for m in at.markdown)


def test_empty_dashboard_renders():
    at = app()
    assert not at.exception
    assert "Agents healthy" in html_text(at)
    assert "All quiet" in html_text(at)
    assert any("No incidents yet" in i.value for i in at.info)


def test_incident_shows_board_metrics_and_both_reports():
    add_incident()
    at = app()
    assert not at.exception
    page = html_text(at)
    assert "Time to notice</div><div class='v'>5.0s" in page
    assert "Time to fix</div><div class='v'>15.0s" in page
    assert "Supplier system outage (status=down)" in page and "90%" in page
    assert "INCIDENT #1 TIMELINE" in page and "Recovery verified" in page
    assert [t.label for t in at.tabs][-2:] == ["English", "العربية"]


@pytest.mark.parametrize("control, hint", [
    ({}, "4/4</div><div class='hint'>answering correctly"),
    # Correct answers from saved prices while the supplier is down: not healthy yet, but not wrong either.
    ({"fallback.vendor_api": True}, "3/4</div><div class='hint'>1 recovering"),
])
def test_healthy_tile_says_what_the_others_are_doing(control, hint):
    for key, value in control.items():
        db.set_control(key, value)
    assert f"Agents healthy</div><div class='v'>{hint}" in html_text(app())


def test_hypothesis_rows_mark_root_cause_and_rejected():
    rows = data.hypothesis_rows(data.incident(add_incident()))
    assert rows[0]["Verdict"] == "root cause" and rows[1]["Verdict"] == "rejected"


def test_approve_button_approves_the_pending_action():
    incident_id = add_incident(status="open")
    approval_id = request_approval("rollback_prompt", "hr", incident_id, "bad prompt deployed for hr")
    at = app()
    assert "Approve <code>rollback_prompt(hr)</code>?" in html_text(at)
    next(b for b in at.button if b.label == "Approve").click().run()
    row = db.query("SELECT status, decided_by FROM approvals WHERE id = ?", (approval_id,))[0]
    assert row == {"status": "approved", "decided_by": "dashboard"}


def test_reject_button_rejects():
    approval_id = request_approval("rebuild_index", "knowledge_base", add_incident(status="open"), "x")
    at = app()
    next(b for b in at.button if b.label == "Reject").click().run()
    assert db.query("SELECT status FROM approvals WHERE id = ?", (approval_id,))[0]["status"] == "rejected"


def test_agent_with_failing_health_is_red():
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('hr', 0.0, '{}', ?)", (time.time(),))
    cards = {c["agent"]: c for c in data.agent_cards()}
    assert cards["hr"]["status"] == "red"
    assert cards["finance"]["status"] == "green"


def test_doctor_steps_show_waiting_for_approval():
    incident_id = add_incident(status="open")
    for stage in ("DETECT", "DIAGNOSE", "TREAT"):
        db.execute("INSERT INTO doctor_events(incident_id, stage, message, ts) VALUES(?, ?, 'x', ?)",
                   (incident_id, stage, time.time()))
    request_approval("rollback_prompt", "hr", incident_id, "bad prompt")
    steps = {s["key"]: s for s in data.doctor_steps(incident_id)["steps"]}
    assert steps["DETECT"]["done"] and steps["DIAGNOSE"]["done"]
    assert not steps["TREAT"]["done"] and steps["TREAT"]["current"]
    assert data.doctor_steps(incident_id)["waiting_approval"]


def test_timeline_points_are_in_order():
    points = data.timeline(add_incident())
    assert [p["label"] for p in points][0] == "First symptom"
    assert points[-1]["label"] == "Recovery verified"
    assert [p["t"] for p in points] == sorted(p["t"] for p in points)


# ---------------------------------------------------------------- why the doctor handed a problem over
@pytest.mark.parametrize("message, shown", [
    ("The fix rollback_prompt(hr) was rejected, so the problem is still there.", "The fix was rejected"),
    ("The fix rebuild_index(knowledge_base) was not approved in time, so", "Nobody approved the fix in time"),
    ("The root cause ('x', 80%) has no safe automatic fix, so", "there is no safe automatic fix"),
    ("Evidence is ambiguous: the best hypothesis ('x') is only 55% confident", "The evidence was unclear"),
])
def test_banner_gives_the_real_reason_for_a_handover(message, shown):
    incident_id = add_incident(status="escalated")
    db.execute("UPDATE incidents SET resolved_at = ? WHERE id = ?", (time.time(), incident_id))
    db.execute("INSERT INTO doctor_events(incident_id, stage, message, ts) VALUES(?, 'ESCALATE', ?, ?)",
               (incident_id, message, time.time()))
    page = html_text(app())
    assert page.count(shown) == 2  # in the banner and in the doctor panel
    assert "Handed to a person" in page and "Waiting for a person" in page
    assert ("The evidence was unclear" in page) is (shown == "The evidence was unclear")


def handed_over(minutes_ago: float) -> None:
    db.execute("UPDATE incidents SET resolved_at = ? WHERE id = ?",
               (time.time() - 60 * minutes_ago, add_incident(status="escalated")))


def failing_quotes() -> None:
    for _ in range(4):
        db.execute("INSERT INTO spans(run_id, agent, step, kind, tool_name, error, latency_ms, ts) "
                   "VALUES('r', 'procurement', 1, 'tool', 'get_quotes', 'HTTP 503', 5, ?)", (time.time(),))


def test_a_reset_ends_a_handover_on_the_page():
    # The banner asks for a reset. After it, the page kept asking for up to 10 minutes.
    handed_over(minutes_ago=1)
    assert "Handed to a person" in html_text(app())
    db.set_control("doctor.reset_at", time.time())
    page = html_text(app())
    assert "Handed to a person" not in page
    assert "Everything is working" in page and "All quiet" in page


def test_an_unsolved_problem_stays_on_the_page_until_the_agents_work_again():
    handed_over(minutes_ago=30)
    assert "Everything is working" in html_text(app())
    failing_quotes()
    page = html_text(app())
    assert "Handed to a person" in page and "Everything is working" not in page


def test_the_page_never_says_all_is_well_while_an_agent_fails():
    failing_quotes()
    page = html_text(app())
    assert "Everything is working" not in page
    assert "Something looks wrong" in page and "Not working as it should: Purchasing" in page


# ---------------------------------------------------------------- AI tokens
def spend(purpose: str, tokens: int, ago_s: float = 40) -> None:
    db.execute("INSERT INTO llm_usage(ts, purpose, agent, model, tokens_in, tokens_out) VALUES(?, ?, 'hr', 'm', ?, 0)",
               (time.time() - ago_s, purpose, tokens))


def test_tokens_are_shown_by_what_they_were_for():
    assert "No AI calls in the last hour" in html_text(app())
    spend("work", 60_000), spend("schedule", 15_000), spend("change", 15_000), spend("verify", 10_000), spend("judge", 999)
    at = app()
    assert not at.exception
    page = html_text(at)
    assert "<b>100.0K</b> tokens" in page
    assert "Fixing problems: 10,000 tokens (10%)" in page
    assert "Agents&#x27; tasks 60%, Test questions 30%, Fixing problems 10%" in page


def test_reaching_the_token_limit_is_explained(monkeypatch):
    from common.config import get_config
    monkeypatch.setitem(get_config()["llm"], "max_tokens_per_hour", 50_000)
    spend("work", 60_000)
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('hr', 1.0, '{}', ?)", (time.time(),))
    page = html_text(app())
    assert "of the 50.0K limit" in page and "limit reached" in page
    assert "paused: hourly token limit reached" in page


def test_incident_timeline_says_what_the_doctor_used():
    db.execute("UPDATE incidents SET tokens = 4326 WHERE id = ?", (add_incident(),))
    assert "THE DOCTOR USED 4,326 AI TOKENS" in html_text(app())


# ---------------------------------------------------------------- live numbers
def add_run(source: str, ago_s: float = 40) -> None:
    db.execute("INSERT INTO runs(run_id, agent, status, started_at, ended_at, source) VALUES(?, 'hr', 'ok', ?, ?, ?)",
               (f"{source}{time.time_ns()}", time.time() - ago_s, time.time() - ago_s, source))


def test_test_questions_are_not_counted_as_tasks():
    add_run("work"), add_run("schedule"), add_run("verify")
    spend("work", 70), spend("schedule", 30)
    trend = data.trends()
    assert sum(trend["tasks"]) == 1 and sum(trend["tokens"]) == 100


def test_countdown_follows_the_real_plan():
    assert data.health_rounds()["last"] is None
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('hr', 1.0, '{}', ?)", (time.time() - 60,))
    db.set_control("health.round", {"next": time.time() + 400, "every": 480})
    rounds = data.health_rounds()
    assert rounds["every"] == 480 and 398 <= rounds["next_in"] <= 400
    assert (rounds["passed"], rounds["total"], rounds["paused"]) == (1, 1, False)


def test_office_view_knows_when_a_fix_was_confirmed():
    assert data.office_state()["recovered_at"] is None
    add_incident()
    state = data.office_state()
    assert state["now"] - state["recovered_at"] < 5


def test_office_view_waits_with_the_patient_until_the_quiet_time_is_over():
    incident_id = add_incident(status="escalated")
    db.execute("INSERT INTO doctor_events(incident_id, stage, message, ts) VALUES(?, 'REPORT', 'x', ?)",
               (incident_id, time.time() - 60))
    db.set_control("doctor.quiet_until", time.time() + 200)
    doctor = data.office_state()["doctor"]
    assert doctor["stage"] == "ESCALATE" and doctor["target"] == "procurement"
    assert "for 199 s" in doctor["message"] or "for 200 s" in doctor["message"]
    db.set_control("doctor.quiet_until", 0)  # everything was reset
    assert data.office_state()["doctor"]["stage"] == "IDLE"


def test_active_failures_are_drawn_as_one_element(monkeypatch):
    # As separate lines, a finished failure stayed in the sidebar when the list got shorter.
    monkeypatch.setattr(data, "active_faults", lambda: ["vendor_api: down", "llm: slow"])
    found = [c.value for c in app().sidebar.caption if "Active failures" in c.value]
    assert found == ["Active failures\n\n- Supplier system: down\n- AI model: slow"]


def slow_calls(agent: str, seconds_ago: float) -> None:
    for _ in range(3):
        db.execute("INSERT INTO spans(run_id, agent, step, kind, latency_ms, ts) VALUES('r', ?, 1, 'llm', 9000, ?)",
                   (agent, time.time() - seconds_ago))


def card(agent: str) -> dict:
    return next(c for c in data.agent_cards() if c["agent"] == agent)


def test_a_reset_or_a_verified_fix_clears_old_problems_from_the_cards():
    slow_calls("finance", seconds_ago=5)
    assert card("finance")["status"] == "red"
    db.set_control("doctor.reset_at", time.time() - 4)
    assert card("finance")["status"] == "green"
    slow_calls("finance", seconds_ago=0)
    # These calls ended after the reset, but they started before it.
    assert card("finance")["status"] == "green"
    db.set_control("doctor.reset_at", 0)
    assert card("finance")["status"] == "red"
    add_incident()  # recovered just now
    assert card("finance")["status"] == "green"


def test_a_bad_score_from_before_a_reset_is_not_shown():
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('hr', 0.5, '{}', ?)", (time.time() - 5,))
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('support', 1.0, '{}', ?)", (time.time() - 5,))
    assert card("hr")["health"] == 0.5 and data.health_rounds()["total"] == 2
    db.set_control("doctor.reset_at", time.time())
    assert card("hr")["health"] is None and card("hr")["status"] == "green"
    assert card("support")["health"] == 1.0  # nothing says that a good score changed
    assert (data.health_rounds()["passed"], data.health_rounds()["total"]) == (1, 1)


def test_a_score_of_a_prompt_that_was_rolled_back_is_not_shown():
    for version, score in ((1, 1.0), (2, 0.0)):
        db.execute("INSERT INTO health_checks(agent, score, details, ts, prompt_version) VALUES('hr', ?, '{}', ?, ?)",
                   (score, time.time(), version))
    assert card("hr")["health"] == 1.0  # version 1 is the active one
