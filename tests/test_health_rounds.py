# Test questions cost AI calls. These tests check when they are asked, how many, and that a cheaper
# round still catches a broken agent.
import json
import threading
import time
from types import SimpleNamespace

import pytest

from common import db, registry
from doctor import monitor
from doctor.detectors import detect
from doctor.monitor import golden_set, run_health_check, sample_questions, snapshot, untested_change


class FakeAgent:
    # Answers every golden question correctly, except the ones in `wrong` (question -> how often it is wrong).
    def __init__(self, name: str, wrong: dict | None = None):
        self.name, self.wrong, self.asked = name, dict(wrong or {}), []

    def run(self, task: str) -> dict:
        self.asked.append(task)
        if self.wrong.get(task, 0) > 0:
            self.wrong[task] -= 1
            return {"status": "ok", "answer": "no idea"}
        return {"status": "ok", "answer": "21, 9, 2 or 10 days"}


@pytest.fixture
def hr(monkeypatch):
    agent = FakeAgent("hr")
    monkeypatch.setattr("fleet.workload.build_fleet", lambda: {"hr": agent})
    monkeypatch.setattr(monitor, "_turn", monitor.defaultdict(int))
    return agent


def always_wrong(agent: FakeAgent, *questions: str) -> None:
    agent.wrong = dict.fromkeys(questions, 99)


QUESTIONS = [c["question"] for c in golden_set("hr")]


# ---------------------------------------------------------------- how many questions
@pytest.mark.parametrize("agent", ["hr", "procurement", "finance", "support"])
def test_every_question_says_which_system_it_tests(agent):
    uses = registry.dependencies()[agent]
    assert {c["uses"] for c in golden_set(agent)} == {d for d in uses if d != "llm"}


def test_a_regular_round_asks_one_question_per_system(hr):
    result = run_health_check("hr", sample=True)
    assert result["score"] == 1.0 and len(hr.asked) == 2  # one for the HR database, one for the knowledge base
    assert db.query("SELECT full FROM health_checks") == [{"full": 0}]


def test_a_few_rounds_cover_every_question(hr):
    asked = {c["question"] for _ in range(2) for c in sample_questions("hr")}
    assert asked == set(QUESTIONS)


def test_a_wrong_answer_in_a_sample_brings_in_all_questions(hr):
    always_wrong(hr, *QUESTIONS)
    result = run_health_check("hr", sample=True)
    assert set(hr.asked) == set(QUESTIONS)
    assert (result["score"], result["total"]) == (0.0, 4)


def test_one_slip_gets_a_second_chance(hr):
    hr.wrong = {QUESTIONS[0]: 1}
    assert run_health_check("hr")["score"] == 1.0
    assert hr.asked.count(QUESTIONS[0]) == 2


def test_a_real_fault_fails_the_second_chance_too(hr):
    always_wrong(hr, QUESTIONS[0])
    result = run_health_check("hr")
    assert result["score"] == 0.75 and result["failed"] == [QUESTIONS[0]]


def test_no_second_chance_when_checking_a_fix(hr):
    hr.wrong = {QUESTIONS[0]: 1}
    assert run_health_check("hr", "verify")["passed"] == 3
    assert len(hr.asked) == 4


def test_asking_only_the_failed_questions_again_still_counts_the_others(hr):
    result = run_health_check("hr", "verify", only=[QUESTIONS[1]])
    assert hr.asked == [QUESTIONS[1]]
    assert (result["passed"], result["total"]) == (4, 4)


def test_a_round_is_called_off_when_the_doctor_takes_over_the_agent(hr):
    db.execute("INSERT INTO incidents(status, symptoms) VALUES('open', ?)", (json.dumps([{"agent": "hr"}]),))
    assert run_health_check("hr") is None
    assert hr.asked == [] and db.query("SELECT * FROM health_checks") == []
    assert run_health_check("hr", "verify")["score"] == 1.0  # the doctor's own checks still run


# ---------------------------------------------------------------- when to test
def test_a_new_prompt_or_model_needs_a_full_test(hr, monkeypatch):
    assert untested_change("hr")
    run_health_check("hr", sample=True)
    assert untested_change("hr")  # a sample is not enough
    run_health_check("hr", "change")
    assert not untested_change("hr")
    registry.activate("hr", registry.add_version("hr", "new instructions"))
    assert untested_change("hr")
    run_health_check("hr", "change")
    monkeypatch.setenv("FLEET_MODEL", "another-model")
    assert untested_change("hr")


def test_the_doctors_own_model_switch_is_not_an_untested_change(hr):
    run_health_check("hr", "change")
    db.set_control("llm.route_to_backup", True)
    db.execute("INSERT INTO incidents(status, symptoms) VALUES('open', '[]')")
    assert not untested_change("hr")


def test_a_score_from_the_old_prompt_says_nothing_about_the_new_one(hr):
    always_wrong(hr, *QUESTIONS)
    start = time.time() - 1
    run_health_check("hr")
    assert [s.type for s in detect(snapshot(start))] == ["health_score_drop"]
    registry.activate("hr", registry.add_version("hr", "fixed instructions"))
    assert detect(snapshot(start)) == []


def test_the_benchmark_judge_is_no_evidence_for_the_doctor(hr):
    always_wrong(hr, *QUESTIONS)
    start = time.time() - 1
    run_health_check("hr", "judge")
    assert detect(snapshot(start)) == []
    assert untested_change("hr")


# ---------------------------------------------------------------- the schedule, on a fake clock
class FakeClock:
    # Stands in for both `time` and the stop event: waiting moves the clock instead of taking real time.
    def __init__(self, seconds: float, events: dict | None = None):
        self.start = self.now = 1_000_000.0
        self.until, self.events = self.start + seconds, dict(events or {})

    def time(self) -> float:
        return self.now

    def wait(self, seconds: float) -> bool:
        self.now += seconds
        for at in [e for e in self.events if self.start + e <= self.now]:
            self.events.pop(at)(self.now)
        return self.is_set()

    def is_set(self) -> bool:
        return self.now >= self.until


def run_schedule(monkeypatch, clock: FakeClock, score: float = 1.0) -> list[tuple[str, bool, float]]:
    # Runs the schedule for one agent -> every test it asked for: (source, only a sample, when).
    asked = []

    def check(agent, source, stop, sample):
        asked.append((source, sample, clock.now))
        save_score(score, clock.now)
        return {"agent": agent, "score": score, "passed": 1, "total": 1, "failed": []}
    monkeypatch.setattr("fleet.workload.build_fleet", lambda: {"hr": None})
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=clock.time))
    monkeypatch.setattr(monitor, "run_health_check", check)
    monitor.run_health_forever(clock)
    return asked


def save_score(score: float, ts: float) -> None:
    db.execute("INSERT INTO health_checks(agent, score, details, ts) VALUES('hr', ?, '{}', ?)", (score, ts))


def gaps_between_rounds(monkeypatch, minutes: float, events: dict | None = None, score: float = 1.0) -> list[int]:
    # The seconds between hr's regular rounds.
    clock = FakeClock(minutes * 60, events)
    save_score(1.0, clock.start)
    monkeypatch.setattr(monitor, "untested_change", lambda agent: False)
    rounds = [clock.start] + [ts for source, _, ts in run_schedule(monkeypatch, clock, score) if source == "schedule"]
    return [round(b - a) for a, b in zip(rounds, rounds[1:])]


def close(found: list[int], expected: list[int]) -> bool:
    return len(found) == len(expected) and all(abs(f - e) <= 6 for f, e in zip(found, expected))


def test_rounds_get_rarer_while_everyone_passes(monkeypatch):
    assert close(gaps_between_rounds(monkeypatch, 60), [120, 240, 480, 480, 480, 480, 480, 480])


def test_rounds_stay_frequent_while_an_agent_fails(monkeypatch):
    assert close(gaps_between_rounds(monkeypatch, 11, score=0.5), [120, 120, 120, 120, 120])


def test_an_incident_brings_the_frequent_rounds_back(monkeypatch):
    def incident(now):
        db.execute("INSERT INTO incidents(status, opened_at, resolved_at) VALUES('resolved', ?, ?)", (now, now))
    # Rounds at 2, 6 and 14 minutes. The incident at 16 minutes brings the next one forward from 22 to 18.
    assert close(gaps_between_rounds(monkeypatch, 32, {960: incident}), [120, 240, 480, 240, 240, 480])


def test_regular_rounds_pause_at_the_token_limit_but_new_prompts_are_tested(monkeypatch):
    monkeypatch.setattr(monitor.usage, "over_limit", lambda: True)
    assert gaps_between_rounds(monkeypatch, 30) == []
    changed = iter([True])
    monkeypatch.setattr(monitor, "untested_change", lambda agent: next(changed, False))
    assert [(source, sample) for source, sample, _ in run_schedule(monkeypatch, FakeClock(60))] == [("change", False)]


def test_a_crashing_check_is_not_started_over_and_over(monkeypatch):
    calls = []

    def crash(agent, source, stop, sample):
        calls.append(source)
        raise RuntimeError("bug in a golden file")
    clock = FakeClock(60)
    monkeypatch.setattr("fleet.workload.build_fleet", lambda: {"hr": None})
    monkeypatch.setattr(monitor, "time", SimpleNamespace(time=clock.time))
    monkeypatch.setattr(monitor, "run_health_check", crash)
    monitor.run_health_forever(clock)
    assert calls == ["change"]


def test_shutdown_stops_a_round_between_two_questions(hr):
    stop = threading.Event()
    real_run = hr.run
    hr.run = lambda task: (stop.set(), real_run(task))[1]
    assert run_health_check("hr", stop=stop) is None
    assert len(hr.asked) == 1


def test_an_agent_that_failed_before_a_reset_is_tested_again_at_once(monkeypatch):
    # Otherwise the dashboard would not know how it is doing until the next round, minutes later.
    monkeypatch.setattr(monitor, "untested_change", lambda agent: False)
    clock = FakeClock(60)
    save_score(0.5, clock.start - 10)
    assert run_schedule(monkeypatch, clock) == []  # nothing was reset: the next regular round is soon enough
    db.set_control("doctor.reset_at", clock.start - 5)
    asked = run_schedule(monkeypatch, FakeClock(60))
    assert [(source, sample) for source, sample, _ in asked] == [("schedule", True)]
