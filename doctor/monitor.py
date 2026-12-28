# MONITOR: reads everything the fleet recorded in a time window,
# and runs the golden health checks.
import json
import re
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field

from common import db, llm, registry, usage
from common.config import ROOT, get_config


@dataclass
class Snapshot:
    since: float
    now: float
    tool_spans: list[dict]
    llm_spans: list[dict]
    error_spans: list[dict]
    runs: list[dict]
    health: list[dict] = field(default_factory=list)
    purchase_orders: list[dict] = field(default_factory=list)


# The benchmark judge's own checks are not evidence the doctor may use.
NOT_JUDGE = "run_id NOT IN (SELECT run_id FROM runs WHERE source = 'judge')"
NOT_JUDGE_CHECK = "details NOT LIKE '%\"source\": \"judge\"%'"


def snapshot(since: float, started_since: float = 0) -> Snapshot:
    # started_since: leave out calls that were already running then. A call that began before a fix and ends
    # after it still shows the old problem, and one slow or failed straggler would look like a failed fix.
    calls = f"ts >= ? AND ts - COALESCE(latency_ms, 0) / 1000.0 >= ? AND {NOT_JUDGE} ORDER BY ts"
    window = (since, started_since)
    return Snapshot(
        since=since,
        now=time.time(),
        tool_spans=db.query(
            "SELECT run_id, agent, tool_name, input, output, error, latency_ms, ts FROM spans "
            f"WHERE kind = 'tool' AND {calls}", window),
        llm_spans=db.query(
            "SELECT run_id, agent, latency_ms, tokens_in, tokens_out, model, ts FROM spans "
            f"WHERE kind = 'llm' AND {calls}", window),
        error_spans=db.query(f"SELECT run_id, agent, error, ts FROM spans WHERE kind = 'error' AND {calls}", window),
        runs=db.query(
            "SELECT run_id, agent, status, total_tokens, total_steps, started_at, ended_at FROM runs "
            "WHERE started_at >= ? AND status != 'running' AND source != 'judge'", (since,)),
        # A score measured on a prompt that is no longer active says nothing about the agent now.
        health=db.query("SELECT h.agent, h.score, h.ts FROM health_checks h "
                        "LEFT JOIN prompts p ON p.agent = h.agent AND p.is_active = 1 "
                        f"WHERE h.ts >= ? AND h.{NOT_JUDGE_CHECK} "
                        "AND (h.prompt_version IS NULL OR h.prompt_version = p.version) ORDER BY h.ts", (since,)),
        purchase_orders=db.query(
            "SELECT po_id, valid, ts FROM purchase_orders WHERE ts >= ? AND run_id != 'seed' ORDER BY ts",
            (since,)),
    )


# ---------------------------------------------------------- golden health checks
# A few questions per agent with known correct answers (fleet/golden/<agent>.json).
# They catch silent failures: nothing errors, but the answers are wrong.
# Score = fraction passed. Every question costs AI calls, so all of them are only asked when it matters:
#   - regular rounds ask one question per system the agent uses ("uses" in the file), taking turns
#   - a new prompt or model gets every question at once, instead of waiting for the next round
#   - one wrong answer in a sample brings in all the other questions
GOLDEN_DIR = ROOT / "fleet" / "golden"


def golden_set(agent: str) -> list[dict]:
    path = GOLDEN_DIR / f"{agent}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def _json_field(data, path: str):
    for key in path.split("."):
        data = data.get(key) if isinstance(data, dict) else None
    return data


def check_answer(answer: str | None, expect: dict) -> bool:
    text = answer or ""
    low = text.lower()
    if "contains" in expect and not all(s.lower() in low for s in expect["contains"]):
        return False
    if "any" in expect and not any(s.lower() in low for s in expect["any"]):
        return False
    if "regex" in expect and not re.search(expect["regex"], text, re.IGNORECASE):
        return False
    if "json" in expect:
        try:
            data = json.loads(text[text.find("{"):text.rfind("}") + 1])
        except ValueError:
            return False
        for path, want in expect["json"].items():
            got = _json_field(data, path)
            if isinstance(want, (int, float)) and not isinstance(want, bool):
                try:
                    if abs(float(got) - want) > 0.01:
                        return False
                except (TypeError, ValueError):
                    return False
            elif str(got).strip().lower() != str(want).strip().lower():
                return False
    return True


REGULAR = ("schedule", "change")  # checks from run_health_forever, not from the doctor or the benchmark
_turn: dict[tuple, int] = defaultdict(int)


def sample_questions(agent: str) -> list[dict]:
    # One question per system the agent uses, a different one each time, so a few rounds cover them all.
    by_system: dict[str | None, list[dict]] = {}
    for case in golden_set(agent):
        by_system.setdefault(case.get("uses"), []).append(case)
    picked = []
    for system, cases in by_system.items():
        picked.append(cases[_turn[agent, system] % len(cases)])
        _turn[agent, system] += 1
    return picked


def current_setup(agent: str) -> tuple[int | None, str]:
    # What decides how an agent answers: its prompt version and the model it runs on.
    return registry.active_info(agent)["version"], llm.pick_model("fleet")[0]


def run_health_check(agent: str, source: str = "schedule", stop: threading.Event | None = None,
                     sample: bool = False, only: list[str] | None = None) -> dict | None:
    # sample: ask one question per system instead of all. only: ask just these questions again (the others
    # passed a moment ago). Returns None (and saves nothing) if it is called off halfway, so a half-finished
    # check never shows up as a fake low score.
    from fleet.workload import build_fleet
    runner = build_fleet()[agent]
    version, model = current_setup(agent)
    every = golden_set(agent)
    cases = sample_questions(agent) if sample else [c for c in every if only is None or c["question"] in only]
    results: dict[str, dict] = {}

    def called_off() -> bool:
        # The system is shutting down, or an incident opened and the doctor now tests this agent itself.
        return (stop is not None and stop.is_set()) or (source in REGULAR and agent in being_treated())

    def ask(batch: list[dict]) -> None:
        for case in batch:
            if called_off():
                return
            run = runner.run(case["question"])
            results[case["question"]] = {
                "question": case["question"], "answer": (run["answer"] or "")[:200],
                "passed": run["status"] == "ok" and check_answer(run["answer"], case["expect"])}

    def failed() -> list[str]:
        return [q for q, r in results.items() if not r["passed"]]

    with usage.purpose(source):
        ask(cases)
        if sample and failed():
            ask([c for c in every if c["question"] not in results])
        # A single slip gets a second chance before it can open an incident; a real fault fails again.
        if source in (*REGULAR, "incident") and len(failed()) == 1:
            ask([c for c in every if c["question"] in failed()])
    if called_off():
        return None
    total = len(every) if only is not None else len(results)
    passed = total - len(failed())
    score = passed / total if total else 1.0
    db.execute("INSERT INTO health_checks(agent, score, details, ts, prompt_version, model, full) "
               "VALUES(?, ?, ?, ?, ?, ?, ?)",
               (agent, score, json.dumps({"source": source, "results": list(results.values())}, ensure_ascii=False),
                time.time(), version, model, int(len(results) == len(every))))
    return {"agent": agent, "score": score, "passed": passed, "total": total, "failed": failed()}


def untested_change(agent: str) -> bool:
    # True if the agent runs a prompt or model that never went through all its golden questions.
    # Old checks are pruned after an hour, so everything is also tested in full about once an hour.
    # During an incident only a new prompt counts: a new model is the doctor's own fix, and it verifies that itself.
    treating = bool(db.query("SELECT 1 FROM incidents WHERE status = 'open' LIMIT 1"))
    return not db.query("SELECT 1 FROM health_checks WHERE agent = ? AND prompt_version IS ? AND (model = ? OR ?) "
                        f"AND full = 1 AND {NOT_JUDGE_CHECK} LIMIT 1", (agent, *current_setup(agent), treating))


def latest_score(agent: str) -> float | None:
    # The score of the agent's last test. None if that says nothing about it now: it was never tested, the
    # tested prompt is no longer active, or it failed before everything was reset.
    rows = db.query("SELECT score, ts FROM health_checks WHERE agent = ? AND (prompt_version IS NULL OR "
                    f"prompt_version = ?) AND {NOT_JUDGE_CHECK} ORDER BY id DESC LIMIT 1",
                    (agent, registry.active_info(agent)["version"]))
    if not rows or (rows[0]["score"] < 1 and rows[0]["ts"] < db.get_control("doctor.reset_at", 0)):
        return None
    return rows[0]["score"]


def being_treated() -> set[str]:
    # Agents in an open incident. The doctor is testing those itself.
    return {s["agent"] for inc in db.query("SELECT symptoms FROM incidents WHERE status = 'open'")
            for s in json.loads(inc["symptoms"] or "[]")}


def run_health_forever(stop: threading.Event) -> None:
    from fleet.workload import build_fleet
    cfg = get_config()["health"]
    agents = list(build_fleet())
    crashed: set[tuple] = set()  # setups whose check crashed, so it is not started again every 2 seconds

    def check(agent: str, source: str) -> bool:
        setup = (agent, *current_setup(agent))
        try:
            r = run_health_check(agent, source, stop, sample=source == "schedule")
        except Exception as e:  # a broken check must never stop the others
            crashed.add(setup)
            print(f"[health] {agent:<11} check crashed: {type(e).__name__}: {e}", flush=True)
            return False
        if r is None:  # called off
            return False
        why = "  (full test)" if source == "change" else ""
        failed = f"  failed: {'; '.join(r['failed'])}" if r["failed"] else ""
        print(f"[health] {agent:<11} score {r['score']:.2f} ({r['passed']}/{r['total']}){why}{failed}", flush=True)
        return r["score"] >= cfg["healthy_score"]

    def check_changes() -> None:
        for agent in agents:
            if stop.is_set() or agent in being_treated() or (agent, *current_setup(agent)) in crashed:
                continue
            if untested_change(agent):
                check(agent, "change")
            elif latest_score(agent) is None:  # failed before a reset: see if it works now
                check(agent, "schedule")

    def plan(wait_s: float) -> float:
        db.set_control("health.round", {"next": time.time() + wait_s, "every": wait_s})  # the dashboard's countdown
        return time.time() + wait_s

    stop.wait(cfg["first_run_after_s"])
    every = cfg["interval_s"]
    next_round = plan(every)
    while not stop.is_set():
        try:
            check_changes()
            if every > cfg["interval_s"] and db.query("SELECT 1 FROM incidents WHERE opened_at >= ? LIMIT 1",
                                                      (next_round - every,)):
                every = cfg["interval_s"]  # something went wrong since the last round: test more often again
                next_round = plan(every)
            if time.time() >= next_round and not usage.over_limit():
                clean = not being_treated()
                for agent in agents:
                    check_changes()
                    if not stop.is_set() and agent not in being_treated():
                        clean = check(agent, "schedule") and clean
                every = min(every * 2, cfg["max_interval_s"]) if clean else cfg["interval_s"]
                next_round = plan(every)
        except Exception as e:  # a hiccup (e.g. a locked database) must never end the health checks
            print(f"[health] skipped a turn: {type(e).__name__}: {e}", flush=True)
        stop.wait(cfg["watch_changes_every_s"])
