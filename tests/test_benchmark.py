# Benchmark scoring, summary and outputs (no services needed).
import json

import pytest

from benchmark import chart, run_benchmark as rb
from benchmark.naive_agent import NaiveRemediator
from common import db, registry
from fleet.workload import TASKS


def row(scenario, remediator, recovered, t=None, expected="vendor_api", found="vendor_api", correct=1, total=1,
        actions=2, wrong=0, escalated=False):
    return rb.Row(scenario, "F1", remediator, recovered, t, escalated, expected, found, correct, total, actions,
                  wrong, 0, True)


def test_action_to_cause_mapping():
    assert rb.action_cause("open_circuit_breaker", "vendor_api") == "vendor_api"
    assert rb.action_cause("rollback_prompt", "hr") == "prompt:hr"
    assert rb.action_cause("set_step_cap", "procurement") == "loop:procurement"
    assert rb.action_cause("switch_model", "llm") == "llm"
    assert rb.action_cause("replay_run", "finance") is None


def test_doctor_actions_on_the_right_cause_are_not_wrong():
    acts = [{"action": "open_circuit_breaker", "target": "vendor_api", "result": '{"status": "done"}'},
            {"action": "replay_run", "target": "procurement", "result": '{"status": "done"}'},
            {"action": "close_circuit_breaker", "target": "vendor_api", "result": '{"status": "done"}'}]
    assert rb.score_actions(acts, {"vendor_api"}, naive=False) == (2, 0)


def test_doctor_action_on_another_cause_is_wrong():
    acts = [{"action": "rebuild_index", "target": "knowledge_base", "result": '{"status": "done"}'}]
    assert rb.score_actions(acts, {"vendor_api"}, naive=False) == (1, 1)


def test_every_naive_action_counts_as_unnecessary():
    acts = [{"action": "kill_run", "target": "procurement", "result": '{"status": "done"}'},
            {"action": "replay_run", "target": "procurement", "result": '{"status": "done"}'}]
    assert rb.score_actions(acts, {"vendor_api"}, naive=True) == (2, 2)


def test_summary_numbers():
    rows = [row("F1", "AgentMedic", True, 20.0), row("F2", "AgentMedic", True, 40.0),
            row("F10", "AgentMedic", False, expected="escalate", found="escalated", correct=0, total=0, actions=0,
                escalated=True),
            row("F1", "Naive retry + restart", False, found="-", correct=0, actions=4, wrong=4),
            row("F2", "Naive retry + restart", False, found="-", correct=0, actions=0, wrong=0)]
    s = rb.summary(rows)
    assert s["AgentMedic"]["recovery_rate"] == 1.0 and s["AgentMedic"]["mean_recover_s"] == 30.0
    assert s["AgentMedic"]["root_cause_accuracy"] == 1.0 and s["AgentMedic"]["correct_escalations"] == "1/1"
    assert s["Naive retry + restart"]["recovery_rate"] == 0.0
    assert s["Naive retry + restart"]["mean_recover_s"] is None
    assert s["Naive retry + restart"]["wrong_actions"] == 4


def test_outputs_and_chart_are_written(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "RESULTS", tmp_path)
    monkeypatch.setattr(chart, "OUT", tmp_path)
    rows = [row("F1", "AgentMedic", True, 20.0), row("F1", "Naive retry + restart", False, found="-", correct=0)]
    rb.write_outputs(rows)
    assert (tmp_path / "benchmark.csv").read_text().count("\n") == 3
    assert json.loads((tmp_path / "benchmark.json").read_text())["summary"]["AgentMedic"]["recovery_rate"] == 1.0
    text = (tmp_path / "benchmark.md").read_text()
    assert "| AgentMedic | 100% |" in text and rb.RULE in text
    png = chart.draw(rows)
    assert (tmp_path / "benchmark.png").stat().st_size > 10000 and png.endswith("benchmark.png")


def test_naive_only_sees_classic_symptoms_and_backs_off(monkeypatch):
    calls = []
    monkeypatch.setattr("benchmark.naive_agent.actions.execute", lambda a, t, i, approved_by=None: calls.append((a, t)))
    naive = NaiveRemediator(cooldown_s=60)
    monkeypatch.setattr(naive, "failing_agents", lambda: ["procurement"])
    naive.tick()
    naive.tick()
    assert calls == [("kill_run", "procurement"), ("replay_run", "procurement")]


def test_a_scripted_run_is_never_labelled_as_a_real_one(tmp_path, monkeypatch):
    monkeypatch.setattr(rb, "RESULTS", tmp_path)
    rows = [row("F1", "AgentMedic", True, 20.0)]
    rb.write_outputs(rows, scripted=True)
    text = (tmp_path / "benchmark.md").read_text()
    assert "Mode: scripted AI replies" in text and "Tokens are estimated" in text
    assert chart.mode_label(json.loads((tmp_path / "benchmark.json").read_text())["mode"]) == "scripted AI replies"
    rb.write_outputs(rows)
    text = (tmp_path / "benchmark.md").read_text()
    assert "Mode: real models" in text and "estimated" not in text
    assert chart.mode_label(json.loads((tmp_path / "benchmark.json").read_text())["mode"]) == "real models"


# ---------------------------------------------------------------- when the judge calls it recovered
class Clock:
    # Stands in for the time module, so that waiting takes no time.
    now = 1000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def scenario(monkeypatch):
    # Runs one scenario without services. sick(t) and wrong(t) say if the judge sees a symptom or gets a wrong
    # answer t seconds after the failure was switched on. Every kind of request comes up within 50 seconds.
    def run(sick, wrong=lambda t: False) -> rb.Row:
        clock = Clock()
        after = lambda: clock.now - 1000.0  # noqa: E731
        monkeypatch.setattr(rb, "time", clock)
        monkeypatch.setattr(rb, "reset_all", lambda: None)
        monkeypatch.setattr(rb, "inject", lambda sid: None)
        monkeypatch.setattr(rb, "run_health_check", lambda agent, source: {"score": 0.5 if wrong(after()) else 1.0})
        monkeypatch.setattr(rb, "detect", lambda snap: ["a symptom"] if sick(after()) else [])
        monkeypatch.setattr(rb, "every_request_came_up", lambda since: clock.now - since >= 50)
        return rb.run_one("F5", NaiveRemediator(), "Naive retry + restart", timeout_s=150, settle_s=0)
    return run


def test_a_recovery_counts_from_when_the_agents_were_well_again(scenario):
    row = scenario(lambda t: t < 20)
    assert row.recovered and row.recover_s == 20


def test_a_failure_that_keeps_coming_back_is_no_recovery(scenario):
    # The stuck order of F5: nobody asks for it for a while, and then it loops again.
    row = scenario(lambda t: t % 30 < 20)
    assert not row.recovered and row.recover_s is None and row.fault_seen


def test_a_relapse_starts_the_clock_again(scenario):
    assert scenario(lambda t: t < 20 or 40 <= t < 60).recover_s == 60


def test_answers_that_go_wrong_again_are_no_recovery(scenario):
    assert not scenario(lambda t: t < 20, wrong=lambda t: t > 40).recovered


def test_agents_that_get_well_just_in_time_can_still_prove_it(scenario):
    row = scenario(lambda t: t < 147)
    assert row.recovered and row.recover_s == 148


def test_a_stalled_fleet_does_not_block_the_benchmark(scenario, monkeypatch):
    monkeypatch.setattr(rb, "CONFIRM_MAX_S", 30)
    assert not scenario(lambda t: t < 20).recovered


def test_no_questions_are_asked_while_a_symptom_is_visible(scenario, monkeypatch):
    asked = []
    row = scenario(lambda t: t < 20 or t > 100, wrong=lambda t: asked.append(t))
    assert row.recovered and min(asked) >= 20
    assert len(asked) == 2 * len(registry.dependencies())  # once when the agents are well, once to confirm it


def test_a_symptom_that_shows_up_during_the_last_questions_counts(scenario):
    asked, both_rounds = [], 2 * len(registry.dependencies())
    row = scenario(lambda t: t < 20 or (len(asked) >= both_rounds and t < 100), wrong=lambda t: asked.append(t))
    assert row.recovered and row.recover_s == 100


def test_only_what_was_done_within_the_time_limit_counts(scenario):
    for ts in (999, 1000, 1149, 1151):  # the scenario runs from 1000 to 1150
        db.execute("INSERT INTO actions_log(action, target, result, approved_by, ts) "
                   "VALUES('kill_run', 'hr', '{\"status\": \"done\"}', 'naive baseline', ?)", (ts,))
    assert scenario(lambda t: True).actions == 2


def test_every_kind_of_request_has_to_be_finished_once():
    def add(agent: str, n: int, source: str = "work", started: float = 100) -> None:
        for i in range(n):
            db.execute("INSERT INTO runs(run_id, agent, status, started_at, source) VALUES(?, ?, 'ok', ?, ?)",
                       (f"{agent}-{source}-{started}-{i}", agent, started, source))
    for agent, tasks in TASKS.items():
        add(agent, len(tasks))
        add(agent, 5, source="judge")
        add(agent, 5, started=40)
    assert not rb.every_request_came_up(50)  # the last one of each may still be running
    for agent in TASKS:
        assert not rb.every_request_came_up(50)
        add(agent, 1, started=101)
    assert rb.every_request_came_up(50)
