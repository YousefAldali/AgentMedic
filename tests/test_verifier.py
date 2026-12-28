# Proving that a fix worked, with as few AI calls as possible: which real tasks count as proof, which
# questions are asked again, and when to stop trying.
import json
import time

import pytest

from common import db, usage
from common.config import get_config
from doctor import verifier
from doctor.detectors import detect
from doctor.monitor import snapshot
from doctor.verifier import verify, working_tasks
from tests.conftest import add_tool_span, symptom


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setitem(get_config()["doctor"], "verify_interval_s", 0)


def add_task(agent="hr", tool="get_leave_balance", output='{"leave_balance_days": 21}', error=None, answer="21 days",
             source="work", status="ok", started_ago=1.0, run_id=None) -> str:
    run_id = run_id or f"r{time.time_ns()}"
    now = time.time()
    db.execute("INSERT INTO runs(run_id, agent, task, status, started_at, ended_at, source) VALUES(?, ?, 'x', ?, ?, ?, ?)",
               (run_id, agent, status, now - started_ago, now, source))
    if tool:
        add_tool_span(agent, tool, error=error, run_id=run_id, output=output)
    db.execute("INSERT INTO spans(run_id, agent, kind, output, ts) VALUES(?, ?, 'final', ?, ?)",
               (run_id, agent, answer, now))
    return run_id


# ---------------------------------------------------------------- real tasks as free proof
def test_a_real_task_done_properly_is_proof():
    add_task()
    assert working_tasks("hr", time.time() - 10) == 1
    assert working_tasks("support", time.time() - 10) == 0


@pytest.mark.parametrize("why, task", [
    ("it never looked anything up", {"tool": None}),
    ("its tool failed", {"error": "HTTP 503"}),
    ("the search found nothing", {"tool": "search_knowledge_base", "output": '{"results": []}'}),
    ("it only answered that it could not check", {"agent": "finance", "answer": '{"decision": "error"}'}),
    ("it started before the fix", {"started_ago": 60}),
    ("it was a test question", {"source": "verify"}),
    ("it failed", {"status": "failed"}),
])
def test_what_is_not_proof(why, task):
    add_task(**task)
    assert working_tasks(task.get("agent", "hr"), time.time() - 10) == 0, why


def test_an_unusable_purchase_order_is_not_proof():
    good, bad = (add_task("procurement", "get_quotes", '{"quotes": [1]}') for _ in range(2))
    for run_id, valid in ((good, 1), (bad, 0)):
        db.execute("INSERT INTO purchase_orders(po_id, run_id, valid, ts) VALUES(?, ?, ?, ?)",
                   (run_id, run_id, valid, time.time()))
    assert working_tasks("procurement", time.time() - 10) == 1


# ---------------------------------------------------------------- verification rounds
class Questions:
    # Stands in for run_health_check: remembers what was asked, and answers from a script of failed questions.
    def __init__(self, monkeypatch, *failed_per_check):
        self.script, self.asked = list(failed_per_check), []
        monkeypatch.setattr(verifier, "run_health_check", self)

    def __call__(self, agent, source, sample=False, only=None):
        self.asked.append("one per system" if sample else only or "all")
        failed = self.script.pop(0) if self.script else []
        return {"agent": agent, "score": 1 - len(failed) / 4, "passed": 4 - len(failed), "total": 4, "failed": failed}


def run_verify(agents=("hr",)):
    return verify(list(agents), time.time() - 5, lambda entry: None)


def test_all_questions_once_then_only_a_sign_of_life(monkeypatch):
    questions = Questions(monkeypatch)
    recovered, rounds = run_verify()
    assert recovered and len(rounds) == get_config()["doctor"]["verify_passes"]
    assert questions.asked == ["all", "one per system", "one per system"]


def test_real_tasks_replace_the_later_questions(monkeypatch):
    questions = Questions(monkeypatch)
    real_check = verifier.run_health_check
    monkeypatch.setattr(verifier, "run_health_check", lambda *a, **k: (real_check(*a, **k), add_task())[0])
    monkeypatch.setitem(get_config()["doctor"], "verify_passes", 2)
    recovered, rounds = run_verify()
    assert recovered and questions.asked == ["all"]
    assert rounds[1]["probes"]["hr"] == "hr finished 1 real task"


def test_only_failed_questions_are_asked_again(monkeypatch):
    questions = Questions(monkeypatch, ["a", "b"], ["b"])
    recovered, rounds = run_verify()
    assert recovered and [r["ok"] for r in rounds] == [False, False, True, True, True]
    assert questions.asked == ["all", ["a", "b"], ["b"], "one per system", "one per system"]


def test_gives_up_when_the_same_questions_keep_failing(monkeypatch):
    questions = Questions(monkeypatch, *[["a"]] * 8)
    recovered, rounds = run_verify()
    assert not recovered
    assert len(rounds) == get_config()["doctor"]["verify_give_up_after"] == len(questions.asked)


def test_does_not_wait_for_a_loop_to_end(monkeypatch):
    Questions(monkeypatch)
    monkeypatch.setattr(verifier, "detect", lambda snap: [symptom("repeated_call_loop", "hr", None, 9, 5)])
    recovered, rounds = run_verify()
    assert not recovered and len(rounds) == 1


def test_trouble_in_live_traffic_beats_perfect_answers(monkeypatch):
    Questions(monkeypatch)
    monkeypatch.setattr(verifier, "detect", lambda snap: [symptom("tool_error_rate", "hr", "hr_db")])
    recovered, rounds = run_verify()
    assert not recovered and len(rounds) == get_config()["doctor"]["verify_max_rounds"]


def test_the_questions_are_booked_on_the_incident(monkeypatch):
    def check(agent, source, sample, only):
        with usage.purpose(source):
            usage.record(agent, "m", 100, 0)
        return {"agent": agent, "score": 1.0, "passed": 4, "total": 4, "failed": []}
    monkeypatch.setattr(verifier, "run_health_check", check)
    with usage.purpose("incident", 5):
        run_verify(["hr", "support"])
    assert usage.for_incident(5) == {"verify": 600}  # 2 agents, 3 rounds


def test_checking_nobody_proves_nothing():
    assert run_verify([]) == (False, [])


# ---------------------------------------------------------------- calls that were already running
def test_a_call_that_began_before_the_fix_is_not_held_against_it():
    fixed_at = time.time() - 2
    for started_ago, seconds in ((8, 7), (9, 8), (1.5, 1)):  # two slow calls from before the fix, one normal one
        db.execute("INSERT INTO spans(run_id, agent, kind, latency_ms, ts) VALUES('r', 'hr', 'llm', ?, ?)",
                   (seconds * 1000, time.time() - started_ago + seconds))
    assert [s.type for s in detect(snapshot(fixed_at))] == ["latency_high"]
    assert detect(snapshot(fixed_at, started_since=fixed_at)) == []


def test_the_benchmark_judges_calls_are_ignored():
    start = time.time() - 1
    db.execute("INSERT INTO runs(run_id, agent, status, started_at, source) VALUES('j', 'hr', 'failed', ?, 'judge')",
               (time.time(),))
    for _ in range(4):
        add_tool_span("hr", "get_leave_balance", error="HTTP 503", run_id="j")
    assert detect(snapshot(start)) == []


# ---------------------------------------------------------------- an agent that makes its answers up
def test_answers_without_tools_are_noticed_without_asking_anything():
    start = time.time() - 5
    for _ in range(3):
        add_task(tool=None, answer="Every employee has 30 days of leave per year.")
    found = detect(snapshot(start))
    assert [(s.type, s.agent, s.value) for s in found] == [("answers_without_tools", "hr", 1.0)]
    assert json.loads(json.dumps(found[0].to_dict()))["evidence"] == [
        "3/3 answers were given without looking anything up"]


def test_agents_that_look_things_up_are_left_alone():
    start = time.time() - 5
    for tool in ("get_leave_balance", "get_leave_balance", None):
        add_task(tool=tool)
    assert detect(snapshot(start)) == []
