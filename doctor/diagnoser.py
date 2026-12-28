# DIAGNOSE: builds the hypothesis board.
# The rules go first: when they have direct proof for every symptom, that board is used and no AI call is
# made (the model could not overrule the proof anyway, see add_proof_floor). Only unclear evidence goes to
# the doctor LLM, which returns strict JSON, validated with pydantic (one retry). If it fails twice, the
# rule-based board is used. config.yaml: doctor.use_llm.
# Either way the board keeps competing hypotheses with evidence for and against.
import json
import re
import time

from pydantic import BaseModel, Field, ValidationError

from common import db, llm, registry, usage
from common.config import get_config
from doctor.actions import REGISTRY
from doctor.correlator import Candidate, read_state
from doctor.detectors import LOOP_SYMPTOMS
from doctor.monitor import latest_score


class Fix(BaseModel):
    action: str
    target: str


class Hypothesis(BaseModel):
    cause: str
    affected_agents: list[str] = []
    evidence_for: list[str] = []
    evidence_against: list[str] = []
    confidence: float = Field(ge=0, le=1)
    proposed_fix: list[Fix] = []


class Board(BaseModel):
    hypotheses: list[Hypothesis] = Field(min_length=1)
    source: str = "rules"
    tokens: int = 0


SERVICE_FAILING = {"down", "erroring", "unreachable", "degraded"}

SYSTEM_PROMPT = (
    "You are the diagnosis stage of AgentMedic, a reliability agent for a fleet of enterprise AI agents. "
    "You get symptoms grouped by what they point at, what each service's own health endpoint says, and facts "
    "about each agent. List 2 to 4 competing root causes, each with evidence for and against (at most 3 short "
    "items each) and a confidence from 0 to 1. Lower a confidence only when there is evidence against it. "
    "Several independent faults can be true at once. Never trust an agent's own description of its success. "
    "proposed_fix may only use: "
    + ", ".join(f"{a.name}({a.on})" for a in REGISTRY.values() if a.on) + ". "
    "Reply with ONLY a JSON object: "
    '{"hypotheses": [{"cause": str, "affected_agents": [str], "evidence_for": [str], '
    '"evidence_against": [str], "confidence": float, "proposed_fix": [{"action": str, "target": str}]}]}'
)


def agent_context(agents: list[str], since: float) -> dict:
    ctx = {}
    for a in agents:
        stats = db.query(
            "SELECT COUNT(*) AS calls, COALESCE(AVG(latency_ms), 0) AS avg_ms FROM spans "
            "WHERE kind = 'llm' AND agent = ? AND ts >= ?", (a, since))[0]
        errors = db.query(
            "SELECT COUNT(*) AS n FROM spans WHERE kind = 'error' AND agent = ? AND ts >= ?",
            (a, since))[0]["n"]
        prompt = registry.active_info(a)
        ctx[a] = {"llm": {"calls": stats["calls"], "errors": errors, "avg_ms": round(stats["avg_ms"])},
                  "prompt": {"active": prompt["version"], "last_known_good": registry.last_known_good(a),
                             "deployed_at": prompt["created_at"]},
                  "health_score": latest_score(a)}
    return ctx


def _service_hypotheses(c: Candidate, evidence: list[str]) -> list[Hypothesis]:
    hyps = []
    status = c.state.get("status")
    integrity = c.state.get("data_integrity") or c.state.get("index_integrity")
    confirmed = status in SERVICE_FAILING or integrity == "failed"
    evidence.append(f"{c.dependency} health endpoint reports status={status}"
                    + (f", integrity={integrity}" if integrity else ""))
    against = [] if confirmed else [f"{c.dependency} health endpoint reports the service healthy"]
    if c.healthy_agents:
        against.append(f"other agents using {c.dependency} are healthy: {', '.join(c.healthy_agents)}")
    err = c.errors or {"total": 0, "4xx": 0, "5xx": 0, "other": 0}
    if err["5xx"]:
        evidence.append(f"{err['5xx']} of {err['total']} errors are 5xx server errors")
    if err["4xx"]:
        against.append(f"{err['4xx']} of {err['total']} errors are 4xx (requests the service rejected), "
                       "which an outage does not cause")
    # The health endpoint is the strongest evidence. Without it, errors alone can
    # never push an outage hypothesis to the action threshold.
    share_5xx = err["5xx"] / err["total"] if err["total"] else 0
    confidence = 0.9 if confirmed else round(min(0.55, 0.25 + 0.3 * share_5xx), 2)
    if status in SERVICE_FAILING:
        cause = f"{c.dependency} outage (status={status})"
        fix = [Fix(action="open_circuit_breaker", target=c.dependency),
               Fix(action="enable_fallback", target=c.dependency)]
    elif integrity == "failed":
        cause = f"{c.dependency} is serving corrupted data (integrity check failed)"
        fix = ([Fix(action="rebuild_index", target=c.dependency)] if c.dependency == "knowledge_base" else
               [Fix(action="open_circuit_breaker", target=c.dependency),
                Fix(action="enable_fallback", target=c.dependency)])
    else:
        cause, fix = f"{c.dependency} outage (status={status})", []
    hyps.append(Hypothesis(cause=cause, affected_agents=c.agents, evidence_for=evidence,
                           evidence_against=against, confidence=confidence, proposed_fix=fix))
    if err["4xx"]:
        share_4xx = err["4xx"] / err["total"]
        bad_against = []
        if err["5xx"]:
            bad_against.append(f"{err['5xx']} errors are 5xx server errors, which bad requests do not explain")
        if confirmed:
            bad_against.append(f"{c.dependency} health endpoint confirms a real failure (status={status})")
        hyps.append(Hypothesis(
            cause=f"{', '.join(c.agents)} tool sending bad requests to {c.dependency}",
            affected_agents=c.agents,
            evidence_for=[f"{err['4xx']} of {err['total']} errors are 4xx: the service rejected the requests"]
            + [e for s in c.symptoms for e in s.evidence if "HTTP 4" in e][:1],
            evidence_against=bad_against,
            confidence=round(min(0.55, 0.25 + 0.3 * share_4xx), 2),
            proposed_fix=[]))
    return hyps


def rule_board(candidates: list[Candidate], ctx: dict) -> Board:
    hyps = []
    affected = sorted({a for c in candidates for a in c.agents})
    upstream = sorted({c.dependency for c in candidates if c.kind == "cascade"})
    first_symptom = min((s.first_seen for c in candidates for s in c.symptoms), default=time.time())
    for c in candidates:
        evidence = [s.describe() for s in c.symptoms] + [e for s in c.symptoms for e in s.evidence[:2]]
        types = {s.type for s in c.symptoms}
        if c.state is not None:
            hyps += _service_hypotheses(c, evidence)
        elif c.dependency == "llm":
            hyps.append(Hypothesis(
                cause="LLM endpoint degraded", affected_agents=c.agents, evidence_for=evidence,
                evidence_against=[f"agents on the same LLM are healthy: {', '.join(c.healthy_agents)}"]
                if c.healthy_agents else [],
                confidence=0.8 if c.kind == "shared" else 0.5,
                proposed_fix=[Fix(action="switch_model", target="llm")]))
        elif c.kind == "cascade":
            hyps.append(Hypothesis(
                cause=f"cascade: {c.dependency} is producing invalid output that {', '.join(c.agents)} consumes",
                affected_agents=sorted(set(c.agents) | {c.dependency}), evidence_for=evidence,
                evidence_against=[], confidence=0.8,
                proposed_fix=[Fix(action="replay_run", target=c.dependency)]
                + [Fix(action="replay_run", target=a) for a in c.agents]))
        else:
            agent = c.agents[0]
            if types & LOOP_SYMPTOMS:
                hyps.append(Hypothesis(
                    cause=f"runaway tool loop in {agent}", affected_agents=[agent],
                    evidence_for=[e for e in evidence if any(k in e for k in ("loop", "token", "called", "used"))],
                    confidence=0.85,
                    proposed_fix=[Fix(action="set_step_cap", target=agent), Fix(action="kill_run", target=agent)]))
            if types - LOOP_SYMPTOMS:
                hyps.append(Hypothesis(
                    cause=f"{agent} gives wrong answers or fails without a dependency error",
                    affected_agents=[agent],
                    evidence_for=[e for e in evidence if "loop" not in e and "token" not in e],
                    confidence=0.4))

    if not any(c.dependency == "llm" for c in candidates):
        against = [f"{a}: {ctx[a]['llm']['calls']} LLM calls, {ctx[a]['llm']['errors']} LLM errors, "
                   f"avg {ctx[a]['llm']['avg_ms']} ms - responding normally" for a in affected if a in ctx]
        healthy = [a for a in registry.dependencies() if a not in affected]
        if healthy:
            against.append(f"other agents on the same LLM are healthy: {', '.join(healthy)}")
        hyps.append(Hypothesis(cause="LLM endpoint degraded", affected_agents=affected,
                               evidence_against=against, confidence=0.05,
                               proposed_fix=[Fix(action="switch_model", target="llm")]))

    misbehaving = {a for c in candidates if c.kind == "agent" for a in c.agents} | set(upstream)
    for a in sorted(set(affected) | set(upstream)):
        p = ctx[a]["prompt"]
        good = p["active"] == p["last_known_good"]
        evidence_for, evidence_against = [], []
        if not good:
            evidence_for.append(f"active prompt v{p['active']} is not the last known-good v{p['last_known_good']}")
            if p.get("deployed_at"):
                evidence_for.append(f"v{p['active']} went live {first_symptom - p['deployed_at']:.0f} s "
                                    "before the first symptom")
            if a in upstream:
                evidence_for.append(f"{a}'s output is what the downstream agents fail on")
        if good:
            evidence_against.append(f"active prompt v{p['active']} is the last known-good version")
        elif a not in misbehaving:
            evidence_against.append(f"{a}'s symptoms point at a system it uses, not at its own answers")
        # Work that consumers of this agent's output could not finish is redone after the rollback.
        consumers = [] if good else [d for d, ups in registry.upstream().items() if a in ups]
        hyps.append(Hypothesis(
            cause=f"bad prompt deployed for {a}", affected_agents=[a],
            evidence_for=evidence_for, evidence_against=evidence_against,
            confidence=0.05 if good else 0.8 if a in misbehaving else 0.3,
            proposed_fix=[Fix(action="rollback_prompt", target=a)]
            + ([Fix(action="replay_run", target=x) for x in [a, *consumers]] if consumers else [])))

    hyps.sort(key=lambda h: -h.confidence)
    return Board(hypotheses=hyps, source="rules")


def cause_ids(h: Hypothesis) -> set[str]:
    # Turns a hypothesis into the root-cause ids used for scoring, based on what its fix touches.
    ids = set()
    for f in h.proposed_fix:
        if f.action in ("open_circuit_breaker", "enable_fallback", "rebuild_index"):
            ids.add(f.target)
        elif f.action == "switch_model":
            ids.add("llm")
        elif f.action == "rollback_prompt":
            ids.add(f"prompt:{f.target}")
        elif f.action in ("kill_run", "set_step_cap"):
            ids.add(f"loop:{f.target}")
    return ids


def _extract_json(text: str) -> str:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in reply")
    return text[start:end + 1]


def evidence_brief(candidates: list[Candidate], ctx: dict) -> str:
    # The facts for the doctor's model, as short text. Raw timestamps become "since N s", and fields that
    # say nothing (or say it twice) are left out.
    now = time.time()
    groups = []
    for c in candidates:
        group = {"points_at": c.dependency, "kind": c.kind,
                 "symptoms": [f"{s.describe()}, since {now - s.first_seen:.0f} s: {'; '.join(s.evidence[:2])}"
                              for s in c.symptoms]}
        if c.state:
            group["service_says"] = {k: v for k, v in c.state.items()
                                     if k in ("status", "data_integrity", "index_integrity", "error")}
        if c.errors and c.errors["total"]:
            group["errors"] = c.errors
        if c.healthy_agents:
            group["healthy_users"] = c.healthy_agents
        groups.append(group)
    agents = {}
    for a, facts in ctx.items():
        p = facts["prompt"]
        prompt = f"v{p['active']}, the last known-good version"
        if p["active"] != p["last_known_good"]:
            prompt = f"v{p['active']}, not known good (last known good: v{p['last_known_good']})"
            if p.get("deployed_at"):
                prompt += f", live for {now - p['deployed_at']:.0f} s"
        agents[a] = {"llm": facts["llm"], "prompt": prompt, "test_score": facts["health_score"]}
    return json.dumps({"symptom_groups": groups, "agents": agents}, ensure_ascii=False, separators=(",", ":"),
                      default=str)


def llm_board(candidates: list[Candidate], ctx: dict) -> Board | None:
    messages = [{"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": evidence_brief(candidates, ctx)}]
    tokens = 0
    for _ in range(2):
        resp = llm.chat(messages, agent="doctor", role="doctor")
        tokens += resp.tokens_in + resp.tokens_out
        try:
            data = json.loads(_extract_json(resp.content or ""))
            data.pop("source", None)
            data.pop("tokens", None)
            board = Board(**data, source="llm", tokens=tokens)
            if len(board.hypotheses) < 2:
                raise ValueError("keep at least 2 hypotheses")
            board.hypotheses.sort(key=lambda h: -h.confidence)
            return board
        except (ValueError, ValidationError) as e:
            messages += [{"role": "assistant", "content": resp.content or ""},
                         {"role": "user", "content": f"That reply was invalid ({e}). "
                                                     "Reply with ONLY the JSON object."}]
    return None


GUARD_CAP = 0.55


def known_targets() -> set[str]:
    cfg = get_config()
    return set(cfg["services"]) | set(registry.dependencies()) | {"llm"}


def _find_name(text: str, known: set[str]) -> str | None:
    # The known name inside a loose one: "vendor_api.get_quotes" -> vendor_api, "HR agent" -> hr.
    # Whole words only, so "three" is not hr.
    flat = text.strip().lower().replace(" ", "_").replace("-", "_")
    if flat in known:
        return flat
    for name in sorted(known, key=len, reverse=True):
        if re.search(rf"(?<![a-z0-9]){re.escape(name)}(?![a-z0-9])", flat):
            return name
    return None


def canonical_target(target: str) -> str:
    # Maps loose names from the LLM ("vendor_api.get_quotes", "Vendor API") to a real target.
    return _find_name(target, known_targets()) or target


def canonical_agents(names: list[str]) -> list[str]:
    # The same for agents. Names that are not agents are dropped.
    found = (_find_name(n, set(registry.dependencies())) for n in names)
    return sorted({n for n in found if n})


def _state(target: str, by_dep: dict) -> dict:
    c = by_dep.get(target)
    return (c.state if c else None) or read_state(target) or {}


def evidence_for_fix(fix: Fix, candidates: list[Candidate], by_dep: dict) -> str | None:
    # Every fix needs matching evidence. Returns why a fix is NOT supported, or None if it is.
    a, t = fix.action, fix.target
    symptoms = [s for c in candidates for s in c.symptoms]
    if a in ("kill_run", "set_step_cap"):
        if not any(s.agent == t and s.type in LOOP_SYMPTOMS for s in symptoms):
            return f"no loop or token spike was detected for {t}"
    elif a == "rollback_prompt":
        info = registry.active_info(t)
        if info["version"] is None or info["version"] == registry.last_known_good(t):
            return f"{t}'s active prompt is already the last known-good version"
    elif a == "switch_model":
        if not any(s.dependency == "llm" for s in symptoms):
            return "no LLM latency or LLM errors were detected"
    elif a in ("open_circuit_breaker", "enable_fallback"):
        state = _state(t, by_dep)
        integrity = state.get("data_integrity") or state.get("index_integrity")
        if state.get("status") not in SERVICE_FAILING and integrity != "failed":
            return f"{t}'s health endpoint does not report a failure"
    elif a == "rebuild_index":
        if _state(t, by_dep).get("index_integrity") != "failed":
            return f"{t}'s index integrity check did not fail"
    elif a in ("close_circuit_breaker", "disable_fallback"):
        if db.get_control(f"circuit.{t}") != "open":
            return f"{t}'s circuit breaker is not open"
    return None


def apply_guards(board: Board, candidates: list[Candidate]) -> Board:
    # Safety rules in code, applied after every diagnosis (LLM or rules), because an LLM's
    # confidence numbers are not precise enough to decide on their own whether to act.
    # A hypothesis whose fix touches a service is capped below the action threshold when
    #   - that service's health endpoint says it is healthy, or
    #   - its errors are a mix of bad requests (4xx) and server failures (5xx).
    # The cap is keyed on the fix target, not on how the hypothesis is worded.
    by_dep = {c.dependency: c for c in candidates}
    services = get_config()["services"]
    cascades = {a for c in candidates if c.kind == "cascade" for a in c.agents + [c.dependency]}
    for h in board.hypotheses:
        h.affected_agents = canonical_agents(h.affected_agents)
        for fix in h.proposed_fix:
            fix.target = canonical_target(fix.target)
        touched = sorted({f.target for f in h.proposed_fix if f.target in services})
        kept = []
        for fix in h.proposed_fix:
            why_not = evidence_for_fix(fix, candidates, by_dep)
            if why_not:
                h.evidence_against.append(f"safety rule: dropped {fix.action}({fix.target}): {why_not}")
            else:
                kept.append(fix)
        # A replay only makes sense next to a real fix, or to clean up after a cascade.
        has_real_fix = any(f.action != "replay_run" for f in kept)
        for fix in [f for f in kept if f.action == "replay_run"]:
            if not has_real_fix and fix.target not in cascades:
                kept.remove(fix)
                h.evidence_against.append(f"safety rule: dropped replay_run({fix.target}): nothing was fixed to replay after")
        h.proposed_fix = kept
        for target in touched:
            c = by_dep.get(target)
            state = (c.state if c else None) or read_state(target) or {}
            status = state.get("status")
            integrity = state.get("data_integrity") or state.get("index_integrity") or "ok"
            healthy = status == "up" and integrity == "ok"
            err = (c.errors if c else None) or {}
            mixed = err.get("4xx", 0) > 0 and err.get("5xx", 0) > 0
            if (healthy or mixed) and h.confidence > GUARD_CAP:
                why = (f"{target} health endpoint reports it healthy" if healthy else
                       f"{target} errors are mixed ({err['4xx']} bad requests, {err['5xx']} server errors)")
                h.evidence_against.append(f"safety rule: {why}, so confidence is capped at {GUARD_CAP:.0%}")
                h.confidence = GUARD_CAP
    board.hypotheses.sort(key=lambda h: -h.confidence)
    return board


def broken_parts(causes: list[Hypothesis]) -> set[str]:
    # What the confirmed causes say is broken: services, "llm", or agents (bad prompt, loop).
    return {i.split(":")[-1] for h in causes for i in cause_ids(h)}


def unexplained(candidates: list[Candidate], causes: list[Hypothesis]) -> list[Candidate]:
    # Symptom groups that no confirmed cause accounts for. An agent's own symptoms are explained if the
    # agent itself or something it depends on is known to be broken.
    broken, deps = broken_parts(causes), registry.dependencies()
    return [c for c in candidates if c.dependency not in broken
            and not (c.kind == "agent" and broken & {c.agents[0], *deps.get(c.agents[0], [])})]


def _context_for(candidates: list[Candidate], since: float) -> dict:
    return agent_context(sorted({a for c in candidates for a in c.agents}
                                | {c.dependency for c in candidates if c.kind == "cascade"}), since)


def diagnose_by_rules(candidates: list[Candidate], since: float) -> Board:
    return apply_guards(rule_board(candidates, _context_for(candidates, since)), candidates)


def diagnose(candidates: list[Candidate], since: float, tried: list[tuple[str, str]] = ()) -> Board:
    # tried: fixes that were applied and did not bring recovery. If the rules have nothing else to offer,
    # their proof was not the whole story, and the model is asked after all.
    rules = diagnose_by_rules(candidates, since)
    causes, mode = root_causes(rules), get_config()["doctor"]["use_llm"]
    out_of_ideas = bool(tried) and {(f.action, f.target) for h in causes for f in h.proposed_fix} <= set(tried)
    if mode == "never" or (mode == "when_unclear" and not unexplained(candidates, causes) and not out_of_ideas):
        return rules
    ctx = _context_for(candidates, since)
    board = None
    if not usage.over_limit():
        try:
            with usage.purpose("diagnose"):
                board = llm_board(candidates, ctx)
        except llm.LLMError:
            pass
    if board is None:
        rules.source = "rules (LLM fallback)"
        return rules
    return apply_guards(add_proof_floor(board, rule_board(candidates, ctx)), candidates)


def add_proof_floor(board: Board, rules: Board) -> Board:
    # When the rules have direct proof of a cause (health endpoint says down, the same call
    # repeated N times, a new prompt + failing golden checks, every agent slow), the LLM
    # can't talk it below the action threshold: the rule's hypothesis is added to the board.
    # The safety caps in apply_guards still apply afterwards.
    threshold = get_config()["doctor"]["confidence_threshold"]
    covered = {i for h in board.hypotheses if h.confidence >= threshold for i in cause_ids(h)}
    for h in rules.hypotheses:
        ids = cause_ids(h)
        if h.confidence >= threshold and ids and not ids <= covered:
            h.cause = f"{h.cause} (direct proof from the rules)"
            board.hypotheses.append(h)
            covered |= ids
    board.hypotheses.sort(key=lambda h: -h.confidence)
    return board


def root_causes(board: Board) -> list[Hypothesis]:
    threshold = get_config()["doctor"]["confidence_threshold"]
    return [h for h in board.hypotheses if h.confidence >= threshold]
