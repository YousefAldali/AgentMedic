# Token ledger: every AI call and what it was for, so you can see where the tokens go.
#
# Code that calls the model says what it is doing with `with usage.purpose("verify"):`. common/llm.py
# writes one row per call. Work started in a thread pool keeps its purpose if it is submitted
# through contextvars.copy_context().run (see doctor/verifier.py).
#
#   python run.py --tokens      # the last hour, grouped by purpose
import time
from contextlib import contextmanager
from contextvars import ContextVar

from common import db
from common.config import get_config

# purpose -> (group, plain description)
PURPOSES = {
    "work": ("tasks", "requests the agents work on"),
    "schedule": ("tests", "regular test questions"),
    "change": ("tests", "full tests (new prompt or model, or hourly)"),
    "incident": ("incidents", "testing the other agents during an incident"),
    "verify": ("incidents", "checking that a fix worked"),
    "replay": ("incidents", "redoing failed tasks"),
    "diagnose": ("incidents", "finding the cause"),
    "report": ("incidents", "writing the report"),
    "judge": ("benchmark", "the benchmark's own checks"),
}
GROUPS = {"tasks": "Agents' tasks", "tests": "Test questions", "incidents": "Fixing problems"}

_doing: ContextVar[tuple[str, int | None]] = ContextVar("doing", default=("work", None))


@contextmanager
def purpose(name: str, incident_id: int | None = None):
    # Everything inside is booked under this purpose. The incident carries over from the outer block.
    token = _doing.set((name, incident_id if incident_id is not None else _doing.get()[1]))
    try:
        yield
    finally:
        _doing.reset(token)


def current_purpose() -> str:
    return _doing.get()[0]


def record(agent: str, model: str, tokens_in: int, tokens_out: int) -> None:
    name, incident_id = _doing.get()
    db.execute("INSERT INTO llm_usage(ts, purpose, incident_id, agent, model, tokens_in, tokens_out) "
               "VALUES(?, ?, ?, ?, ?, ?, ?)", (time.time(), name, incident_id, agent, model, tokens_in, tokens_out))


def by_purpose(since: float) -> list[dict]:
    return db.query("SELECT purpose, COUNT(*) AS calls, SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, "
                    "SUM(tokens_in + tokens_out) AS total FROM llm_usage WHERE ts >= ? GROUP BY purpose "
                    "ORDER BY total DESC", (since,))


def details(name: str) -> tuple[str, str]:
    # (group, description) of a purpose. A name this version doesn't know (old database) counts as work.
    return PURPOSES.get(name, ("tasks", name))


def by_group(since: float) -> dict[str, int]:
    out = dict.fromkeys(GROUPS, 0)
    for r in by_purpose(since):
        group = details(r["purpose"])[0]
        if group in out:  # the benchmark's own checks are not part of running AgentMedic
            out[group] += r["total"]
    return out


def report(since: float) -> str:
    # The same numbers as a small text table, for the terminal.
    rows, groups = by_purpose(since), by_group(since)
    total = sum(groups.values())
    if not total:
        return "No AI calls yet."
    lines = [f"{total:,} AI tokens"]
    for key, name in GROUPS.items():
        lines.append(f"  {name:<46}{groups[key]:>12,}  {groups[key] / total:>4.0%}")
        lines += [f"    {details(r['purpose'])[1]:<44}{r['total']:>12,}        {r['calls']:,} calls"
                  for r in rows if details(r["purpose"])[0] == key]
    return "\n".join(lines)


def for_incident(incident_id: int) -> dict[str, int]:
    # What the doctor itself spent on one incident, per purpose.
    return {r["purpose"]: r["total"] for r in db.query(
        "SELECT purpose, SUM(tokens_in + tokens_out) AS total FROM llm_usage WHERE incident_id = ? "
        "GROUP BY purpose ORDER BY total DESC", (incident_id,))}


def over_limit() -> bool:
    # True once the last hour used more than llm.max_tokens_per_hour. The simulated workload and the
    # regular test questions then pause, and the doctor keeps protecting the fleet with its rules.
    limit = get_config()["llm"].get("max_tokens_per_hour")
    return bool(limit) and sum(by_group(time.time() - 3600).values()) >= limit
