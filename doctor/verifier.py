# VERIFY: proves recovery instead of trusting it.
# After a fix, every agent first has to answer all its golden questions correctly. In the rounds after that
# it only has to show it still works: a real task it finished since the last round is free proof, and one
# question per system is asked only if there was none. No symptom may show up in live traffic either.
# Recovered = several consecutive passing rounds.
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from typing import Callable

from common import db
from common.config import get_config
from doctor.detectors import LOOP_SYMPTOMS, detect, empty_result, error_answer
from doctor.monitor import run_health_check, snapshot


def working_tasks(agent: str, started_since: float, finished_since: float = 0) -> int:
    # Real tasks the agent did properly since then: free proof that it works. The run status is not enough
    # (an agent that answers "sorry, the system is down" also ends "ok"), so it must have used its tools,
    # none of them may have failed or come back empty, and what it produced must be usable.
    good = 0
    for run in db.query("SELECT r.run_id, p.valid FROM runs r LEFT JOIN purchase_orders p ON p.run_id = r.run_id "
                        "WHERE r.agent = ? AND r.source = 'work' AND r.status = 'ok' AND r.started_at >= ? "
                        "AND r.ended_at >= ?", (agent, started_since, finished_since)):
        spans = db.query("SELECT kind, output, error FROM spans WHERE run_id = ? AND kind IN ('tool', 'final')",
                         (run["run_id"],))
        tools = [s for s in spans if s["kind"] == "tool"]
        good += (bool(tools) and run["valid"] != 0
                 and not any(s["error"] or empty_result(s["output"]) for s in tools)
                 and not any(error_answer(s["output"]) for s in spans if s["kind"] == "final"))
    return good


def prove(agent: str, unproven: list[str] | None, fixed_at: float, last_round: float) -> tuple[bool, str, list[str]]:
    # One agent in one round -> (ok, what was seen, golden questions still to answer correctly).
    # unproven: None = nothing asked since the fix yet, a list = only these still have to pass.
    if unproven == []:
        done = working_tasks(agent, fixed_at, last_round)
        if done:
            return True, f"{agent} finished {done} real task{'s' if done > 1 else ''}", []
    r = run_health_check(agent, "verify", sample=unproven == [], only=unproven or None)
    ok = r["score"] >= get_config()["health"]["healthy_score"]
    detail = f"{agent} golden checks {r['passed']}/{r['total']}"
    if r["failed"]:
        detail += f" (failed: {'; '.join(r['failed'])})"
    return ok, detail, r["failed"]


def verify(agents: list[str], since: float, on_round: Callable[[dict], None]) -> tuple[bool, list[dict]]:
    cfg = get_config()["doctor"]
    if not agents:
        return False, []  # nothing was checked, so nothing is proven
    passes, stuck, history, last_round = 0, 0, [], since
    unproven: dict[str, list[str] | None] = dict.fromkeys(agents)
    with ThreadPoolExecutor(max_workers=len(agents), thread_name_prefix="verify") as pool:
        for rnd in range(1, cfg["verify_max_rounds"] + 1):
            started = time.time()
            # copy_context: the tokens stay booked under this incident (common/usage.py)
            checks = {a: pool.submit(copy_context().run, prove, a, unproven[a], since, last_round) for a in agents}
            results = {a: f.result() for a, f in checks.items()}
            live = [s for s in detect(snapshot(since, started_since=since)) if s.agent in agents]
            ok = all(r[0] for r in results.values()) and not live
            passes = passes + 1 if ok else 0
            entry = {"round": rnd, "ok": ok, "passes": passes, "probes": {a: r[1] for a, r in results.items()},
                     "live_symptoms": [s.describe() for s in live]}
            history.append(entry)
            on_round(entry)
            if passes >= cfg["verify_passes"]:
                return True, history
            # Waiting won't end a loop, and questions that keep failing won't fix themselves:
            # go back to diagnosis instead of paying for more of the same.
            still = {a: r[2] for a, r in results.items()}
            stuck = stuck + 1 if any(still.values()) and still == unproven else int(any(still.values()))
            if stuck >= cfg["verify_give_up_after"] or any(s.type in LOOP_SYMPTOMS for s in live):
                return False, history
            unproven, last_round = still, started
            time.sleep(cfg["verify_interval_s"])
    return False, history
