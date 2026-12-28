# Benchmark: naive retry/restart baseline vs AgentMedic on every scenario.
#
#   python -m benchmark.run_benchmark --scripted         # scripted AI replies: free, same result every run
#   python -m benchmark.run_benchmark                    # all scenarios, both remediators (calls your AI model)
#   python -m benchmark.run_benchmark S7 S8              # only some scenarios
#   python -m benchmark.run_benchmark --timeout 150      # seconds each remediator gets per scenario
#   python -m benchmark.run_benchmark --only agentmedic  # rerun one side, keep the other side's last results
#
# A neutral judge decides recovery for both remediators the same way: every agent passes all its golden
# checks, no symptom of any kind is visible, and both are still true after every kind of request came up again.
# Results go to benchmark/results/ as a markdown table, a CSV, a JSON file and a chart.
import argparse
import csv
import json
import os
import threading
import time
from dataclasses import asdict, dataclass

from benchmark.naive_agent import NaiveRemediator
from chaos.faults import reset_all
from chaos.scenarios import SCENARIOS, _identified, _incidents_since, inject, truth
from common import db, registry, usage
from common.config import ROOT, get_config
from doctor.detectors import detect
from doctor.monitor import run_health_check, snapshot
from fleet.workload import TASKS

RESULTS = ROOT / "benchmark" / "results"
CLEANUP = {"close_circuit_breaker", "disable_fallback"}
SCRIPTED_DELAY_S = 0.15  # pretend each scripted AI reply takes this long, like a fast real model
CONFIRM_MAX_S = 600  # if the simulated work stalls, don't wait longer than this to confirm a recovery
RULE = ("Recovered means: every agent answers all its test questions correctly, no symptom is visible, and it stays "
        "that way until every kind of request has come up again.")


@dataclass
class Row:
    scenario: str
    faults: str
    remediator: str
    recovered: bool
    recover_s: float | None
    escalated: bool
    expected: str
    found: str
    correct_causes: int
    expected_causes: int
    actions: int
    wrong_actions: int
    doctor_tokens: int  # AI tokens the remediator spent: finding causes, testing agents, redoing work
    fault_seen: bool


# ---------------------------------------------------------------- the neutral judge
def no_symptoms() -> bool:
    return not detect(snapshot(time.time() - 15))


def judge_healthy(agents: list[str]) -> bool:
    # Looking for symptoms costs no AI calls, so the test questions are only asked when there are none.
    return (no_symptoms() and all(run_health_check(a, source="judge")["score"] >= 1.0 for a in agents)
            and no_symptoms())


def every_request_came_up(since: float) -> bool:
    # An agent gets a new task only when its last one has ended, so one task more than its list has means
    # that it went through every kind of task since then.
    started = {r["agent"]: r["n"] for r in db.query(
        "SELECT agent, COUNT(*) AS n FROM runs WHERE source = 'work' AND started_at >= ? GROUP BY agent", (since,))}
    return all(started.get(agent, 0) > len(tasks) for agent, tasks in TASKS.items())


def stays_healthy(since: float) -> bool:
    # A failure that only some requests trigger (F5) looks fixed whenever nobody asks for them.
    while time.time() < since + CONFIRM_MAX_S:
        if not no_symptoms():
            return False
        if every_request_came_up(since):
            return True
        time.sleep(2)
    return False


def action_cause(action: str, target: str) -> str | None:
    if action in ("open_circuit_breaker", "enable_fallback", "rebuild_index"):
        return target
    if action == "switch_model":
        return "llm"
    if action == "rollback_prompt":
        return f"prompt:{target}"
    if action in ("kill_run", "set_step_cap"):
        return f"loop:{target}"
    return None


def score_actions(rows: list[dict], expected: set[str], naive: bool) -> tuple[int, int]:
    done = [r for r in rows if '"done"' in (r["result"] or "") and not r["action"].startswith("undo:")
            and r["action"] not in CLEANUP]
    if naive:
        return len(done), len(done)
    wrong = sum(1 for r in done if (c := action_cause(r["action"], r["target"])) is not None and c not in expected)
    return len(done), wrong


# ---------------------------------------------------------------- one scenario, one remediator
class Switch:
    # The remediator thread calls whichever remediator is currently plugged in.
    def __init__(self):
        self.current = None

    def run(self, stop: threading.Event) -> None:
        while not stop.wait(get_config()["doctor"]["poll_interval_s"]):
            try:
                if self.current is not None:
                    self.current.tick()
            except Exception as e:  # keep the benchmark going
                print(f"[bench] remediator tick failed: {type(e).__name__}: {e}", flush=True)


def run_one(sid: str, remediator, label: str, timeout_s: float, settle_s: float) -> Row:
    expected, escalate = truth(sid)
    agents = list(registry.dependencies())
    reset_all()
    remediator.reset()
    time.sleep(settle_s)
    remediator.reset()
    t0 = time.time()
    inject(sid)
    remediator.reset()
    naive = isinstance(remediator, NaiveRemediator)
    seen_broken, recovered_at = False, None
    limit = t0 + (min(timeout_s, 90) if escalate else timeout_s)
    while time.time() < limit:
        if escalate:
            if not naive and any(i["status"] == "escalated" for i in _incidents_since(t0)):
                break
            time.sleep(3)
            continue
        if not judge_healthy(agents):
            seen_broken = True
        elif seen_broken:  # the time limit is for getting well, not for proving that it lasts
            healthy_since = time.time()
            if stays_healthy(healthy_since) and judge_healthy(agents):
                recovered_at = healthy_since
                break
        time.sleep(2)
    incs = [] if naive else _incidents_since(t0)
    # Only what was done within the time limit counts: the judge's last round may take longer.
    acts = db.query("SELECT action, target, result FROM actions_log WHERE ts >= ? AND ts <= ? AND "
                    + ("approved_by = 'naive baseline'" if naive else "incident_id IS NOT NULL"), (t0, limit))
    n_actions, wrong = score_actions(acts, expected, naive)
    found = set() if naive else _identified(incs)
    tokens = usage.by_group(t0)["incidents"]
    escalated = any(i["status"] == "escalated" for i in incs)
    row = Row(sid, " + ".join(SCENARIOS[sid]), label, recovered_at is not None,
              round(recovered_at - t0, 1) if recovered_at else None, escalated,
              "escalate" if escalate else ", ".join(sorted(expected)),
              ", ".join(sorted(found)) or ("escalated" if escalated else "-"),
              len(found & expected), len(expected), n_actions, wrong, tokens, seen_broken or escalate)
    print(f"[bench] {sid:<4} {label:<26} recovered={row.recovered} t={row.recover_s} found={row.found} "
          f"actions={n_actions} wrong={wrong}", flush=True)
    return row


# ---------------------------------------------------------------- the whole benchmark
def run(ids: list[str], timeout_s: float, settle_s: float, only: str | None = None) -> list[Row]:
    os.environ["AUTO_APPROVE"] = "1"
    from doctor.doctor import Doctor
    from doctor.monitor import run_health_forever
    from fleet.finance_agent import seed_golden_po
    from fleet.workload import run_forever as run_workload
    from run import start_services, stop_if_running, stop_services

    stop_if_running()
    db.init_db(reset=True)
    registry.seed_prompts()
    seed_golden_po()
    procs = start_services()
    reset_all()
    stop = threading.Event()
    switch = Switch()
    threads = [threading.Thread(target=run_workload, args=(stop,), daemon=True),
               threading.Thread(target=run_health_forever, args=(stop,), daemon=True),
               threading.Thread(target=switch.run, args=(stop,), daemon=True)]
    for t in threads:
        t.start()
    rows = []
    try:
        sides = (("AgentMedic", Doctor()), ("Naive retry + restart", NaiveRemediator()))
        for label, remediator in sides:
            if only and not label.lower().startswith(only):
                continue
            switch.current = remediator
            for sid in ids:
                rows.append(run_one(sid, remediator, label, timeout_s, settle_s))
            switch.current = None
    finally:
        stop.set()
        for t in threads:
            t.join(timeout=20)
        reset_all()
        stop_services(procs)
    return rows


def summary(rows: list[Row]) -> dict:
    out = {}
    for label in dict.fromkeys(r.remediator for r in rows):
        mine = [r for r in rows if r.remediator == label]
        fixable = [r for r in mine if r.expected != "escalate"]
        recovered = [r for r in fixable if r.recovered]
        esc = [r for r in mine if r.expected == "escalate"]
        out[label] = {
            "recovery_rate": round(len(recovered) / len(fixable), 2) if fixable else None,
            "mean_recover_s": round(sum(r.recover_s for r in recovered) / len(recovered), 1) if recovered else None,
            "root_cause_accuracy": (round(sum(r.correct_causes for r in fixable) / sum(r.expected_causes for r in fixable), 2)
                                    if fixable else None),
            "wrong_actions": sum(r.wrong_actions for r in mine),
            "correct_escalations": f"{sum(r.escalated and r.actions == 0 for r in esc)}/{len(esc)}",
            "doctor_tokens": sum(r.doctor_tokens for r in mine),
        }
    return out


def keep_other_side(rows: list[Row], only: str) -> tuple[list[Row], str]:
    # Reuse the other remediator's rows from the last full run (its code did not change).
    previous = json.loads((RESULTS / "benchmark.json").read_text(encoding="utf-8"))
    kept = [Row(**r) for r in previous["rows"] if not r["remediator"].lower().startswith(only)]
    note = (f"{', '.join(sorted({r.remediator for r in kept}))} results are from the previous full run "
            f"({previous.get('finished_at', 'an earlier run')}); only {only} was rerun.")
    ordered = [r for r in rows + kept if r.remediator == "AgentMedic"] + [r for r in rows + kept if r.remediator != "AgentMedic"]
    return ordered, note


def use_scripted_replies() -> None:
    # Swap the real AI model for the scripted replies the tests use. No key, no network, no cost.
    from common import llm
    from tests.fake_llm import scripted_complete
    llm._complete = lambda model, messages, tools, agent: scripted_complete(model, messages, tools, agent,
                                                                            SCRIPTED_DELAY_S)
    for name in ("FLEET_MODEL", "DOCTOR_MODEL", "BACKUP_MODEL"):
        os.environ[name] = f"scripted-{name.split('_')[0].lower()}"


def write_outputs(rows: list[Row], note: str = "", scripted: bool = False) -> dict:
    RESULTS.mkdir(parents=True, exist_ok=True)
    with open(RESULTS / "benchmark.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=list(asdict(rows[0])))
        w.writeheader()
        w.writerows(asdict(r) for r in rows)
    s = summary(rows)
    (RESULTS / "benchmark.json").write_text(json.dumps({"mode": "scripted" if scripted else "real", "summary": s,
                                                        "finished_at": time.strftime("%Y-%m-%d %H:%M"), "note": note,
                                                        "rows": [asdict(r) for r in rows]}, indent=2), encoding="utf-8")
    lines = ["# Benchmark: AgentMedic vs naive retry + restart", "",
             f"Mode: {'scripted AI replies' if scripted else 'real models'} · scenarios: {len(set(r.scenario for r in rows))}"
             + (f"  \n{note}" if note else ""), "", RULE, "",
             "| Remediator | Recovery rate | Mean time to recover | Root causes found | Wrong / unnecessary actions | "
             "Correct escalations (F10) | AI tokens per scenario |", "|---|---|---|---|---|---|---|"]
    for label, m in s.items():
        rate = f"{m['recovery_rate']:.0%}" if m["recovery_rate"] is not None else "-"
        mean = f"{m['mean_recover_s']} s" if m["mean_recover_s"] is not None else "-"
        acc = f"{m['root_cause_accuracy']:.0%}" if m["root_cause_accuracy"] is not None else "-"
        tokens = m["doctor_tokens"] / sum(r.remediator == label for r in rows)
        lines.append(f"| {label} | {rate} | {mean} | {acc} | {m['wrong_actions']} | {m['correct_escalations']} | {tokens:,.0f} |")
    if scripted:
        lines += ["", "Tokens are estimated from the length of the scripted messages, without the doctor's own AI model: "
                      "a scripted run has none, and it is only asked when the evidence is unclear (F10)."]
    lines += ["", "| Scenario | Faults | Remediator | Recovered | Time (s) | Expected | Found | Actions | Wrong | AI tokens |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r.scenario} | {r.faults} | {r.remediator} | {'yes' if r.recovered else 'escalated' if r.escalated else 'no'} | "
                     f"{r.recover_s or '-'} | {r.expected} | {r.found} | {r.actions} | {r.wrong_actions} | {r.doctor_tokens:,} |")
    (RESULTS / "benchmark.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return s


def main() -> None:
    ap = argparse.ArgumentParser(description="AgentMedic benchmark")
    ap.add_argument("scenarios", nargs="*")
    ap.add_argument("--timeout", type=float, default=150)
    ap.add_argument("--settle", type=float, default=10)
    ap.add_argument("--only", choices=["agentmedic", "naive"])
    ap.add_argument("--scripted", action="store_true", help="use scripted AI replies instead of your AI model")
    args = ap.parse_args()
    if args.scripted:
        use_scripted_replies()
    rows = run(args.scenarios or list(SCENARIOS), args.timeout, args.settle, args.only)
    note = ""
    if args.only:
        rows, note = keep_other_side(rows, args.only)
    write_outputs(rows, note, args.scripted)
    from benchmark.chart import draw
    draw(rows)


if __name__ == "__main__":
    main()
