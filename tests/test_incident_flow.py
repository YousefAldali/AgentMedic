# One incident from first symptom to report: what is fixed first, which agents are tested, what happens
# when a person says no, and that no incident is ever left open with nobody working on it.
import json
import threading
import time

import pytest

from common import db, registry
from doctor import actions, correlator, diagnoser
from doctor import doctor as doctor_mod
from doctor.diagnoser import Board, Fix, Hypothesis
from tests.conftest import add_tool_span, symptom
from tests.test_verifier import add_task

PASS = [{"round": 1, "ok": True, "passes": 3, "probes": {"hr": "hr golden checks 4/4"}, "live_symptoms": []}]


@pytest.fixture
def services(monkeypatch):
    # What each service's health endpoint says; tests change it to break something.
    states = {"hr_db": {"status": "up"}, "vendor_api": {"status": "up"},
              "knowledge_base": {"status": "up", "index_integrity": "ok"}}
    for module in (correlator, diagnoser, doctor_mod):
        monkeypatch.setattr(module, "read_state", lambda dep: states.get(dep))
    monkeypatch.setattr(actions.REGISTRY["rebuild_index"], "do", lambda target: {})
    return states


@pytest.fixture
def doc(services, monkeypatch):
    d = doctor_mod.Doctor()
    d.verified, d.tested = [], []
    monkeypatch.setattr(doctor_mod, "verify", lambda agents, since, on_round: d.verified.append(agents) or (True, PASS))

    def check(agent, source, stop, sample):
        d.tested.append(agent)
        return {"agent": agent, "score": 1.0, "passed": 1, "total": 1, "failed": []}
    monkeypatch.setattr(doctor_mod, "run_health_check", check)
    ask = actions.wait_for_decision
    monkeypatch.setattr(actions, "wait_for_decision", lambda *args, **kw: ask(*args, poll_s=0.02, **kw))
    return d


def incident() -> dict:
    return db.query("SELECT * FROM incidents ORDER BY id DESC LIMIT 1")[0]


def events(stage: str) -> list[str]:
    return [e["message"] for e in db.query("SELECT message FROM doctor_events WHERE stage = ? ORDER BY id", (stage,))]


def deploy_bad_prompt(agent: str) -> None:
    registry.activate(agent, registry.add_version(agent, "answer from memory"))


WRONG_ANSWERS = symptom("health_score_drop", "hr", None, 0.25, 0.75, ["golden checks score 0.25"])
VENDOR_FAILS = symptom("tool_error_rate", "procurement", "vendor_api", 0.8, 0.5)


# ---------------------------------------------------------------- stop the damage first
def test_a_proven_cause_is_contained_before_the_other_agents_are_checked(doc, services, monkeypatch):
    services["vendor_api"] = {"status": "down"}
    contained = []
    check_the_rest = doc.check_the_rest
    monkeypatch.setattr(doc, "check_the_rest", lambda inc: (
        contained.append(db.get_control("circuit.vendor_api")), check_the_rest(inc)))
    doc.handle([VENDOR_FAILS], time.time() - 30)
    assert contained == ["open"]
    assert incident()["status"] == "resolved"
    done = [a["action"] for a in json.loads(incident()["actions"])]
    assert done == ["open_circuit_breaker", "enable_fallback"]  # contained once, not again after the diagnosis


def test_only_agents_nobody_knows_anything_about_are_tested(doc, services):
    services["vendor_api"] = {"status": "down"}
    add_task("support", "search_knowledge_base", '{"results": [{"snippet": "14 days", "score": 2}]}')
    doc.handle([VENDOR_FAILS], time.time() - 30)
    # procurement is the patient and support just did a real task properly: only hr and finance are open questions.
    assert sorted(doc.tested) == ["finance", "hr"]
    assert "support finished 1 real task" in events("MONITOR")[0]


def test_agents_using_something_proven_broken_need_no_test(doc, services):
    services["knowledge_base"] = {"status": "up", "index_integrity": "failed"}
    decide_when_asked(approve=True)
    doc.handle([symptom("empty_results_rate", "support", "knowledge_base", 0.9, 0.5)], time.time() - 30)
    assert "hr" not in doc.tested                    # hr uses the broken index, so testing it says nothing new
    assert doc.verified == [["hr", "support"]]       # but it has to prove it works after the repair


def test_an_independent_problem_ends_up_on_the_same_board(doc, services, monkeypatch):
    services["vendor_api"] = {"status": "down"}
    deploy_bad_prompt("hr")

    def check(agent, source, stop, sample):
        score = 0.0 if agent == "hr" else 1.0
        db.execute("INSERT INTO health_checks(agent, score, details, ts, prompt_version) VALUES(?, ?, '{}', ?, ?)",
                   (agent, score, time.time(), registry.active_info(agent)["version"]))
        return {"agent": agent, "score": score, "passed": 0, "total": 4, "failed": []}
    monkeypatch.setattr(doctor_mod, "run_health_check", check)
    decide_when_asked(approve=True)
    doc.handle([VENDOR_FAILS], time.time() - 30)
    assert json.loads(incident()["root_causes"]) == ["vendor_api outage (status=down)", "bad prompt deployed for hr"]
    assert {s["agent"] for s in json.loads(incident()["symptoms"])} == {"procurement", "hr"}


# ---------------------------------------------------------------- when a person has to decide
def decide_when_asked(approve: bool) -> None:
    # A person who answers the first approval request that shows up.
    def person():
        for _ in range(200):
            waiting = actions.pending_approvals()
            if waiting:
                return actions.decide(waiting[0]["id"], approve=approve, by="test")
            time.sleep(0.02)
    threading.Thread(target=person, daemon=True).start()


def test_a_rejected_fix_is_final(doc):
    deploy_bad_prompt("hr")
    decide_when_asked(approve=False)
    doc.handle([WRONG_ANSWERS], time.time() - 30)
    assert incident()["status"] == "escalated"
    assert db.query("SELECT COUNT(*) AS n FROM approvals")[0]["n"] == 1   # asked once
    assert doc.verified == []                                              # and no tests of an agent known to be broken
    assert "rollback_prompt(hr) was rejected" in events("ESCALATE")[0]
    assert registry.active_info("hr")["version"] != registry.last_known_good("hr")


def test_no_answer_in_time_hands_the_problem_over(doc, monkeypatch):
    monkeypatch.setitem(doc.cfg, "approval_timeout_s", 0.1)
    deploy_bad_prompt("hr")
    doc.handle([WRONG_ANSWERS], time.time() - 30)
    assert incident()["status"] == "escalated"
    assert "was not approved in time" in events("ESCALATE")[0]
    assert actions.pending_approvals() == []


def test_new_trouble_is_contained_while_waiting_for_a_person(doc, services, monkeypatch):
    monkeypatch.setitem(doc.cfg, "poll_interval_s", 0)
    monkeypatch.setitem(doc.cfg, "approval_timeout_s", 0.6)
    deploy_bad_prompt("hr")
    start = time.time()

    def vendor_breaks():
        services["vendor_api"] = {"status": "down"}
        for _ in range(4):
            add_tool_span(error="HTTP 503: down")
    threading.Timer(0.1, vendor_breaks).start()
    doc.handle([WRONG_ANSWERS], start - 1)
    assert db.get_control("circuit.vendor_api") == "open"
    assert {s["agent"] for s in json.loads(incident()["symptoms"])} == {"hr", "procurement"}


# ---------------------------------------------------------------- the model's answers are only hints
def test_an_answer_that_names_no_agents_does_not_skip_the_verification(doc, services, monkeypatch):
    services["vendor_api"] = {"status": "down"}
    vague = Board(source="llm", hypotheses=[
        Hypothesis(cause="supplier down", affected_agents=[], confidence=0.9,
                   proposed_fix=[Fix(action="open_circuit_breaker", target="vendor_api")]),
        Hypothesis(cause="noise", confidence=0.1)])
    monkeypatch.setattr(doctor_mod, "diagnose", lambda c, since, tried: vague)
    doc.handle([VENDOR_FAILS], time.time() - 30)
    assert doc.verified == [["procurement"]]


def test_the_patient_and_the_repaired_agent_are_both_checked_even_if_the_model_names_neither():
    bad_prompt = Hypothesis(cause="bad prompt", affected_agents=[], confidence=0.9,
                            proposed_fix=[Fix(action="rollback_prompt", target="procurement")])
    bad_orders = symptom("upstream_bad_output", "finance", "procurement", 0.7, 0.5)
    assert doctor_mod.agents_to_verify([bad_prompt], [bad_orders]) == ["finance", "procurement"]


def test_everyone_on_a_switched_model_has_to_prove_that_it_works():
    slow = Hypothesis(cause="LLM endpoint degraded", affected_agents=["hr"], confidence=0.8,
                      proposed_fix=[Fix(action="switch_model", target="llm")])
    assert doctor_mod.agents_to_verify([slow], []) == ["finance", "hr", "procurement", "support"]


def test_a_cause_that_was_fixed_stays_a_cause_when_a_later_round_rejects_it(doc, monkeypatch):
    def board(prompt_confidence, loop_confidence):
        return Board(hypotheses=[
            Hypothesis(cause="bad prompt deployed for hr", confidence=prompt_confidence, affected_agents=["hr"],
                       proposed_fix=[Fix(action="switch_model", target="llm")]),
            Hypothesis(cause="runaway tool loop in hr", confidence=loop_confidence, affected_agents=["hr"],
                       proposed_fix=[Fix(action="set_step_cap", target="hr")])])
    rounds, results = iter([board(0.8, 0.1), board(0.05, 0.85)]), iter([(False, []), (True, PASS)])
    monkeypatch.setattr(doctor_mod, "diagnose", lambda c, since, tried: next(rounds))
    monkeypatch.setattr(doctor_mod, "verify", lambda agents, since, on_round: next(results))
    doc.handle([WRONG_ANSWERS], time.time() - 30)
    assert json.loads(incident()["root_causes"]) == ["bad prompt deployed for hr", "runaway tool loop in hr"]
    kept = {h["cause"]: h["confidence"] for h in json.loads(incident()["hypotheses"])["hypotheses"]}
    assert kept == {"bad prompt deployed for hr": 0.8, "runaway tool loop in hr": 0.85}


# ---------------------------------------------------------------- after handing a problem over
def test_the_pause_doubles_each_time_the_same_problem_comes_straight_back(doc):
    shortest, longest = doc.cfg["escalation_cooldown_s"], doc.cfg["escalation_max_cooldown_s"]
    pauses, now = [], time.time()
    for _ in range(6):
        pauses.append(doc.stay_quiet_about([VENDOR_FAILS], opened_at=now + sum(pauses)))
        doc.suppressed = {k: now + sum(pauses) for k in doc.suppressed}  # the pause has passed
    assert pauses == [shortest, shortest * 2, shortest * 4, shortest * 8, longest, longest]
    assert doc.stay_quiet_about([VENDOR_FAILS], opened_at=now + sum(pauses) + 3600) == shortest  # quiet for an hour


def test_a_reset_ends_the_pause(doc):
    doc.stay_quiet_about([VENDOR_FAILS], time.time())
    assert db.get_control("doctor.quiet_until") > time.time()
    doc.reset()
    assert db.get_control("doctor.quiet_until") == 0 and doc.suppressed == {}


def test_another_problem_is_not_affected_by_the_pause(doc):
    doc.stay_quiet_about([VENDOR_FAILS], time.time())
    doc.sick_services = {"hr_db": {"since": time.time(), "looks": 9}, "vendor_api": {"since": time.time(), "looks": 9}}
    doc.looked_at = time.time() + 60  # don't look at the services again
    assert {(s.agent, s.dependency) for s in doc.detect_now(time.time())} == {("hr", "hr_db")}


# ---------------------------------------------------------------- nothing stays open for ever
def test_a_crash_closes_the_incident_and_says_so(doc, monkeypatch):
    def broken(*args):
        raise KeyError("HR agent")
    monkeypatch.setattr(doc, "restore_dependencies", lambda: None)
    monkeypatch.setattr(doctor_mod, "detect", lambda snap: [WRONG_ANSWERS])
    monkeypatch.setattr(doc, "work_on", broken)
    doc.tick()
    assert incident()["status"] == "escalated"
    assert "internal error (KeyError)" in incident()["report_md"]
    doc.tick()  # the same crash is not repeated every two seconds
    assert db.query("SELECT COUNT(*) AS n FROM incidents")[0]["n"] == 1


def test_incidents_left_open_by_a_stopped_doctor_are_closed_at_the_next_start(doc):
    left = db.execute("INSERT INTO incidents(status, symptoms, opened_at, first_symptom_at) VALUES('open', ?, ?, ?)",
                      (json.dumps([WRONG_ANSWERS.to_dict()]), time.time() - 500, time.time() - 510))
    asked = actions.request_approval("rollback_prompt", "hr", left, "bad prompt")
    stop = threading.Event()
    stop.set()
    doctor_mod.run_forever(stop, doc)
    assert incident()["status"] == "escalated"
    assert "was stopped while" in incident()["report_md"]
    assert db.query("SELECT status FROM approvals WHERE id = ?", (asked,))[0]["status"] == "expired"


# ---------------------------------------------------------------- looking at the services (no AI calls)
def test_one_bad_reading_is_a_hiccup_two_are_a_symptom(doc, services, monkeypatch):
    monkeypatch.setitem(doc.cfg, "poll_interval_s", 0)
    services["knowledge_base"] = {"status": "up", "index_integrity": "failed"}
    assert doc.detect_now(time.time()) == []
    found = doc.detect_now(time.time())
    assert {(s.type, s.agent, s.dependency) for s in found} == {
        ("service_unhealthy", "hr", "knowledge_base"), ("service_unhealthy", "support", "knowledge_base")}
    services["knowledge_base"] = {"status": "up", "index_integrity": "ok"}
    assert doc.detect_now(time.time()) == []


def test_a_service_that_is_already_contained_is_not_reported_again(doc, services, monkeypatch):
    monkeypatch.setitem(doc.cfg, "poll_interval_s", 0)
    services["vendor_api"] = {"status": "down"}
    db.set_control("circuit.vendor_api", "open")
    assert [doc.detect_now(time.time()) for _ in range(3)] == [[], [], []]


def test_a_slow_or_flaky_service_is_left_to_the_error_detectors(doc, services, monkeypatch):
    # "degraded" services still answer; whether agents really suffer shows in the traces.
    monkeypatch.setitem(doc.cfg, "poll_interval_s", 0)
    services["vendor_api"] = {"status": "degraded"}
    assert [doc.detect_now(time.time()) for _ in range(3)] == [[], [], []]


def test_the_doctor_books_its_own_tokens_on_the_incident(doc, services):
    services["vendor_api"] = {"status": "down"}
    db.execute("INSERT INTO llm_usage(ts, purpose, incident_id, tokens_in, tokens_out) VALUES(?, 'verify', 1, 700, 50)",
               (time.time(),))
    doc.handle([VENDOR_FAILS], time.time() - 30)
    assert incident()["id"] == 1 and incident()["tokens"] == 750
    assert "750 (checking that a fix worked 750)" in incident()["report_md"]
