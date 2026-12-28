# Where the AI tokens go (common/usage.py), the hourly limit, and the places that save tokens
# in the fleet itself: shorter tool results and less simulated traffic when nothing happens.
import contextvars
import json
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from common import db, llm, usage
from common.config import get_config
from fleet import workload
from fleet.base_agent import ASKED_AGAIN, BaseAgent, Tool, ToolError, for_model


def ask() -> None:
    llm.chat([{"role": "user", "content": "How many leave days does E002 have left?"}], agent="hr")


def spend(tokens: int, purpose: str = "work", ago_s: float = 0) -> None:
    db.execute("INSERT INTO llm_usage(ts, purpose, agent, model, tokens_in, tokens_out) VALUES(?, ?, 'hr', 'm', ?, 0)",
               (time.time() - ago_s, purpose, tokens))


# ---------------------------------------------------------------- the ledger
def test_every_call_is_booked_under_what_it_was_for():
    ask()
    with usage.purpose("incident", 7):
        ask()
        with usage.purpose("verify"):  # the incident carries over from the outer block
            ask()
    ask()
    rows = db.query("SELECT purpose, incident_id FROM llm_usage ORDER BY id")
    assert [(r["purpose"], r["incident_id"]) for r in rows] == [
        ("work", None), ("incident", 7), ("verify", 7), ("work", None)]
    assert set(usage.for_incident(7)) == {"incident", "verify"}


def test_purpose_follows_work_into_a_thread_pool():
    with ThreadPoolExecutor() as pool, usage.purpose("verify", 3):
        pool.submit(contextvars.copy_context().run, ask).result()
    assert db.query("SELECT purpose, incident_id FROM llm_usage") == [{"purpose": "verify", "incident_id": 3}]


def test_report_adds_up_and_leaves_the_benchmark_judge_out():
    assert usage.report(0) == "No AI calls yet."
    spend(600), spend(300, "schedule"), spend(100, "verify"), spend(5000, "judge")
    assert usage.by_group(0) == {"tasks": 600, "tests": 300, "incidents": 100}
    text = usage.report(0)
    assert text.startswith("1,000 AI tokens")
    assert "60%" in text and "checking that a fix worked" in text and "judge" not in text


def test_a_purpose_from_another_version_does_not_break_the_report():
    spend(50, "something_old")
    assert "something_old" in usage.report(0)


def test_run_command_prints_the_last_hour(capsys):
    import run
    spend(1234), spend(9999, ago_s=7200)
    assert run.show_tokens() == 0
    assert "The last hour: 1,234 AI tokens" in capsys.readouterr().out


# ---------------------------------------------------------------- the hourly limit
def test_limit_counts_only_the_last_hour(monkeypatch):
    spend(900), spend(900, ago_s=4000)
    assert not usage.over_limit()  # no limit set
    monkeypatch.setitem(get_config()["llm"], "max_tokens_per_hour", 1000)
    assert not usage.over_limit()
    spend(100)
    assert usage.over_limit()


@pytest.mark.parametrize("limit, tasks_run", [(None, True), (1, False)])
def test_workload_stops_sending_tasks_at_the_limit(monkeypatch, limit, tasks_run):
    spend(10)
    monkeypatch.setitem(get_config()["llm"], "max_tokens_per_hour", limit)
    sent, stop = [], threading.Event()
    monkeypatch.setattr(workload, "warm_cache", lambda: None)
    monkeypatch.setattr(workload, "_run_one", lambda agent, task: sent.append(task))
    monkeypatch.setattr(workload, "pace", lambda started: 0.04)
    thread = threading.Thread(target=workload.run_forever, args=(stop,))
    thread.start()
    time.sleep(0.3)
    stop.set()
    thread.join(5)
    assert bool(sent) is tasks_run


# ---------------------------------------------------------------- simulated traffic
def test_traffic_slows_down_only_when_nothing_has_happened_for_a_while():
    cfg, now = get_config()["workload"], time.time()
    long_ago = now - cfg["idle_after_s"] - 60
    assert workload.pace(now) == cfg["interval_s"]              # just started
    assert workload.pace(long_ago) == cfg["idle_interval_s"]    # quiet for minutes
    db.set_control("doctor.reset_at", now)                      # somebody starts a failure test
    assert workload.pace(long_ago) == cfg["interval_s"]
    db.set_control("doctor.reset_at", 0)
    incident = db.execute("INSERT INTO incidents(status, opened_at) VALUES('open', ?)", (long_ago,))
    assert workload.pace(long_ago) == cfg["interval_s"]
    db.execute("UPDATE incidents SET status = 'resolved', resolved_at = ? WHERE id = ?", (long_ago, incident))
    assert workload.pace(long_ago) == cfg["idle_interval_s"]
    db.execute("INSERT INTO spans(run_id, agent, kind, error, ts) VALUES('r', 'hr', 'tool', 'HTTP 503', ?)", (now,))
    assert workload.pace(long_ago) == cfg["interval_s"]         # one error is enough to look closer


# ---------------------------------------------------------------- what the model reads
def test_model_reads_only_the_useful_part_of_a_search_result():
    found = {"query": "remote work", "results": [
        {"id": "hr-3", "title": "Remote work", "snippet": "2 days a week", "score": 4.0},
        {"id": "hr-1", "title": "Working hours", "snippet": "9 to 5", "score": 2.1},
        {"id": "sup-9", "title": "Refunds", "snippet": "14 days", "score": 0.4}]}
    seen = json.loads(for_model(found))
    assert [r["title"] for r in seen["results"]] == ["Remote work", "Working hours"]
    assert set(seen["results"][0]) == {"title", "snippet"} and "query" not in seen
    assert len(found["results"]) == 3  # the trace still gets everything


def test_other_tool_results_reach_the_model_unchanged():
    for result in ({"employee_id": "E002", "leave_balance_days": 21}, {"error": "HTTP 503"}, {"results": []},
                   {"results": [{"title": "t", "snippet": "", "score": 0.0}]}):
        seen = json.loads(for_model(result))
        assert seen.get("leave_balance_days") == result.get("leave_balance_days")
        assert seen.get("error") == result.get("error")
        assert len(seen.get("results", [])) == len(result.get("results", []))


def tool_results_read(monkeypatch, calls: list[dict], results: list) -> list:
    # An agent whose model makes these tool calls one after the other and then answers
    # -> what the model got to read for each of them.
    to_make, to_return, read = iter(calls), iter(results), []

    def model(name, messages, tools, agent):
        read[:] = [m["content"] for m in messages if m["role"] == "tool"]
        arguments = next(to_make, None)
        return llm.LLMResponse("done") if arguments is None else llm.LLMResponse(None, [llm.ToolCall("1", "look_up", arguments)])

    def look_up(**arguments):
        result = next(to_return)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(llm, "_complete", model)
    agent = BaseAgent()
    agent.name, agent.tools = "hr", {"look_up": Tool(look_up, {})}
    assert agent.run("question")["status"] == "ok"
    return [content if content == ASKED_AGAIN else json.loads(content) for content in read]


def test_a_model_that_asks_again_is_told_that_it_has_the_answer(monkeypatch):
    a, b = {"id": "E002"}, {"id": "E003"}
    assert tool_results_read(monkeypatch, [a, b, a, b], [{"days": 21}, {"days": 4}] * 2) == [
        {"days": 21}, {"days": 4}, ASKED_AGAIN, ASKED_AGAIN]


@pytest.mark.parametrize("last_reply", [llm.LLMResponse("21 days"),
                                        llm.LLMResponse("21 days", [llm.ToolCall("1", "look_up", {"id": "E002"})])])
def test_a_model_that_keeps_asking_gets_one_request_without_tools(monkeypatch, last_reply):
    # Seen with a small real model: 50 identical calls and 150,000 tokens for one question. It also ignored
    # being told, 17 times in a row, so there has to be an end that does not depend on the model.
    requests = []

    def stuck_model(name, messages, tools, agent):
        requests.append((messages, tools))
        return llm.LLMResponse(None, [llm.ToolCall("1", "look_up", {"id": "E002"})]) if tools else last_reply
    monkeypatch.setattr(llm, "_complete", stuck_model)
    agent = BaseAgent()
    agent.name, agent.tools = "hr", {"look_up": Tool(lambda id: {"leave_balance_days": 21}, {"name": "look_up"})}
    result = agent.run("How many days does E002 have left?")
    assert (result["status"], result["answer"]) == ("ok", "21 days")
    assert [bool(tools) for _, tools in requests] == [True, True, True, False]
    last = requests[-1][0]
    assert [m["role"] for m in last] == ["system", "user"]  # none of its own calls left to copy
    assert last[1]["content"].endswith("How many days does E002 have left?")
    assert '{"leave_balance_days":21}' in last[1]["content"]


@pytest.mark.parametrize("calls, results", [
    ([{"id": "E002"}, {"id": "E003"}], [{"days": 21}, {"days": 21}]),            # another question
    ([{"id": "E002"}] * 2, [{"days": 21}, {"days": 20}]),                        # another answer
    ([{"id": "E002"}] * 2, [{"status": "pending"}] * 2),                         # trying again makes sense
    ([{"id": "E002"}] * 3, [ToolError("HTTP 503"), ToolError("HTTP 503"), {"days": 21}]),
])
def test_everything_else_is_read_in_full(monkeypatch, calls, results):
    expected = [{"error": str(r)} if isinstance(r, Exception) else r for r in results]
    assert tool_results_read(monkeypatch, calls, results) == expected


# ---------------------------------------------------------------- databases from older versions
def test_an_old_database_gets_the_new_columns(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    with sqlite3.connect(path) as old:
        old.executescript("""
            CREATE TABLE runs (run_id TEXT PRIMARY KEY, agent TEXT, task TEXT, status TEXT, total_tokens INTEGER,
                               total_steps INTEGER, started_at REAL, ended_at REAL);
            CREATE TABLE health_checks (id INTEGER PRIMARY KEY, agent TEXT, score REAL, details TEXT, ts REAL);
            CREATE TABLE incidents (id INTEGER PRIMARY KEY, status TEXT, symptoms TEXT, hypotheses TEXT, actions TEXT,
                                    root_causes TEXT, opened_at REAL, resolved_at REAL, report_md TEXT, report_md_ar TEXT);
            INSERT INTO runs(run_id, agent, status, started_at) VALUES('r1', 'hr', 'ok', 1);""")
    monkeypatch.setattr(db, "db_path", lambda: path)
    db.init_db()
    db.init_db()  # a second start must not try to add them again
    assert db.query("SELECT source FROM runs") == [{"source": "work"}]
    assert db.query("SELECT prompt_version, model, full FROM health_checks") == []
    assert db.query("SELECT tokens, first_symptom_at FROM incidents") == []
    ask()
    assert usage.by_group(0)["tasks"] > 0
