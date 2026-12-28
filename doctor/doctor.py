# The doctor's state machine:
# MONITOR -> DETECT -> contain what is already proven -> CORRELATE -> DIAGNOSE -> TREAT -> VERIFY -> REPORT
# If verification fails it diagnoses again with the new evidence (max_diagnose_loops),
# then escalates to a human. Every stage writes to doctor_events for the dashboard.
#
#   python -m doctor.doctor     # run the doctor on its own (services + fleet must be running)
import json
import threading
import time
import traceback
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field

import httpx

from common import db, registry, usage
from common.config import env, get_config, service_url
from doctor import actions, report_ar
from doctor.correlator import correlate, read_state
from doctor.detectors import Symptom, detect
from doctor.diagnoser import (Board, Hypothesis, broken_parts, diagnose, diagnose_by_rules, root_causes,
                              unexplained)
from doctor.monitor import run_health_check, snapshot
from doctor.reporter import facts, write_reports
from doctor.verifier import verify, working_tasks

REFUSED = ("rejected", "not approved in time")


def event(incident_id: int | None, stage: str, message: str) -> None:
    db.execute("INSERT INTO doctor_events(incident_id, stage, message, ts) VALUES(?, ?, ?, ?)",
               (incident_id, stage, message, time.time()))
    print(f"[doctor] {stage:<9} {message}", flush=True)


@dataclass
class Incident:
    id: int
    opened_at: float
    since: float                   # only evidence from here on counts (moves up to the last fix that did not help)
    symptoms: list[Symptom]        # everything seen since it opened
    to_explain: list[Symptom]      # what the diagnosis has to explain: all of it at first, later only what is left
    done: list[dict] = field(default_factory=list)   # every fix tried, with its result
    over: threading.Event = field(default_factory=threading.Event)   # stops test questions that are still running


class Doctor:
    def __init__(self):
        self.cfg = get_config()["doctor"]
        self.check_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="health")
        self.last_reset = db.get_control("doctor.reset_at", 0)
        self.reset()

    def reset(self) -> None:
        # Forget past incidents (used between benchmark scenarios).
        self.watch_from = time.time()              # calls that started earlier belong to a problem already dealt with
        self.suppressed: dict[tuple, float] = {}   # problems a human has, and until when to stay quiet
        self.handovers: dict[tuple, int] = {}      # how many times in a row each of them was handed over
        self.sick_services: dict[str, dict] = {}   # services whose own health endpoint reports a failure
        self.looked_at = 0.0
        db.set_control("doctor.quiet_until", 0)

    # ------------------------------------------------------------ watching
    def look_at_services(self) -> None:
        # Asks every service's own health endpoint, which costs no AI calls. A service behind an open breaker is
        # already contained; restore_dependencies watches that one.
        if time.time() - self.looked_at < self.cfg["poll_interval_s"]:
            return
        self.looked_at = time.time()
        for dep in get_config()["services"]:
            state = {} if db.get_control(f"circuit.{dep}") == "open" else read_state(dep) or {}
            integrity = state.get("data_integrity") or state.get("index_integrity")
            if state.get("status") in ("down", "erroring", "unreachable") or integrity == "failed":
                self.sick_services.setdefault(dep, {"since": time.time(), "looks": 0})["looks"] += 1
            else:
                self.sick_services.pop(dep, None)

    def service_symptoms(self) -> list[Symptom]:
        # One bad reading can be a hiccup; two in a row are a symptom for every agent that uses the service.
        need = self.cfg["service_bad_looks"]
        return [Symptom("service_unhealthy", agent, dep, sick["looks"], need, sick["since"],
                        [f"{dep} reported a failure {sick['looks']} times in a row"])
                for dep, sick in self.sick_services.items() if sick["looks"] >= need
                for agent, uses in registry.dependencies().items() if dep in uses]

    def detect_now(self, since: float) -> list[Symptom]:
        self.look_at_services()
        now = time.time()
        return [s for s in self.service_symptoms() + detect(snapshot(since, started_since=self.watch_from))
                if self.suppressed.get((s.agent, s.dependency), 0) < now]

    def tick(self) -> None:
        reset_at = db.get_control("doctor.reset_at", 0)
        if reset_at > self.last_reset:
            self.last_reset = reset_at
            self.reset()
        self.restore_dependencies()
        since = max(time.time() - self.cfg["window_s"], self.watch_from)
        symptoms = self.detect_now(since)
        if symptoms:
            try:
                self.handle(symptoms, since)
            except Exception as e:  # never leave an incident "open" with nobody working on it
                traceback.print_exc()
                self.stay_quiet_about(symptoms, time.time())
                self.close_open_incidents(f"AgentMedic ran into an internal error ({type(e).__name__}) and "
                                          "stopped working on this incident.")
            self.watch_from = time.time()

    # ------------------------------------------------------------ one incident, from first symptom to report
    def handle(self, symptoms: list[Symptom], since: float) -> None:
        now, first = time.time(), min(s.first_seen for s in symptoms)
        incident_id = db.execute(
            "INSERT INTO incidents(status, symptoms, opened_at, first_symptom_at) VALUES('open', ?, ?, ?)",
            (json.dumps([s.to_dict() for s in symptoms]), now, first))
        inc = Incident(incident_id, now, since, list(symptoms), list(symptoms))
        try:
            with usage.purpose("incident", inc.id):
                event(inc.id, "DETECT", f"{len(symptoms)} symptom(s): " + "; ".join(s.describe() for s in symptoms))
                self.contain(inc)
                self.check_the_rest(inc)
                board, verification, escalation_reason = self.work_on(inc)
        finally:
            inc.over.set()
        now, recovered = time.time(), not escalation_reason
        db.execute("UPDATE incidents SET status = ?, resolved_at = ?, recovered_at = ? WHERE id = ?",
                   ("resolved" if recovered else "escalated", now, now if recovered else None, inc.id))
        if recovered:
            for s in inc.symptoms:
                self.handovers.pop((s.agent, s.dependency), None)
            event(inc.id, "VERIFY", f"recovered in {now - first:.1f} s from first symptom")
        else:
            pause = self.stay_quiet_about(inc.symptoms, inc.opened_at)
            event(inc.id, "ESCALATE", f"{escalation_reason} Handing over to a human; the same problem won't "
                                      f"reopen an incident for {pause:.0f} s.")
        self.report(inc.id, board, inc.done, verification, escalation_reason)

    def contain(self, inc: Incident) -> None:
        # Causes the rules can already prove get their automatic fixes at once, before anything slower. These
        # fixes are safe and can be undone, users are waiting, and a looping agent burns tokens at every step.
        for h in self.proven_causes(inc):
            fixes = [f for f in h.proposed_fix if actions.tier_of(f.action) == actions.AUTO and f.action != "replay_run"
                     and not already_done(inc.done, f.action, f.target)]
            if fixes:
                event(inc.id, "DIAGNOSE", f"[{h.confidence:.0%}] {h.cause} - already proven, containing it now")
            for f in fixes:
                self.treat(inc, f.action, f.target)

    def proven_causes(self, inc: Incident) -> list[Hypothesis]:
        return root_causes(diagnose_by_rules(correlate(inc.to_explain, inc.since), inc.since))

    def add_new_symptoms(self, inc: Incident, since: float | None = None) -> bool:
        # Puts symptoms that showed up in the meantime on the incident. True if there were any.
        def new_to(symptoms: list[Symptom], found: list[Symptom]) -> list[Symptom]:
            known = {(s.type, s.agent, s.dependency) for s in symptoms}
            return [s for s in found if (s.type, s.agent, s.dependency) not in known]

        extra = new_to(inc.to_explain, self.detect_now(since or inc.since))
        if extra:
            inc.to_explain += extra
            inc.symptoms += new_to(inc.symptoms, extra)
            event(inc.id, "DETECT", f"{len(extra)} more symptom(s): " + "; ".join(s.describe() for s in extra))
            db.execute("UPDATE incidents SET symptoms = ? WHERE id = ?",
                       (json.dumps([s.to_dict() for s in inc.symptoms]), inc.id))
        return bool(extra)

    def check_the_rest(self, inc: Incident) -> None:
        # Something is wrong somewhere. Make sure the agents that look fine really are, so an independent
        # problem (e.g. a bad prompt) ends up on the same board. Only pays for what is not known yet:
        #   - an agent that uses something already proven broken needs no test
        #   - an agent that did a real task properly since the trouble began has shown that it works
        #   - the others answer one golden question per system they use, all at the same time
        uses, broken = registry.dependencies(), broken_parts(self.proven_causes(inc))
        began = min(s.first_seen for s in inc.symptoms)
        seen, waiting = [], {}
        for agent in uses.keys() - {s.agent for s in inc.symptoms}:
            if broken & set(uses[agent]):
                continue
            tasks = working_tasks(agent, began)
            if tasks:
                seen.append(f"{agent} finished {tasks} real task{'s' if tasks > 1 else ''}")
            else:
                waiting[agent] = self.check_pool.submit(copy_context().run, run_health_check, agent, "incident",
                                                        inc.over, True)
        deadline = time.time() + self.cfg["on_demand_checks_s"]
        while waiting and time.time() < deadline:
            wait(waiting.values(), timeout=1, return_when=FIRST_COMPLETED)
            if self.add_new_symptoms(inc):
                broken = broken_parts(self.proven_causes(inc))
            for agent, check in list(waiting.items()):
                if check.done():
                    result = None if check.exception() else check.result()
                    seen.append(f"{agent} {result['score']:.2f}" if result else f"{agent} (check failed)")
                if check.done() or broken & set(uses[agent]):
                    del waiting[agent]
        seen += [f"{agent} (still running)" for agent in waiting]
        if seen:
            event(inc.id, "MONITOR", "checked the agents that looked fine: " + ", ".join(sorted(seen)))

    def work_on(self, inc: Incident) -> tuple[Board, list[dict], str]:
        # Diagnose, fix and verify until everything works again or a human has to take over.
        # Returns the last board, the verification rounds and why it escalated ("" = recovered).
        verification: list[dict] = []
        confirmed: list[Hypothesis] = []  # from every round, so a later one never erases an earlier one
        failed = 0
        while True:
            board, causes = self.find_causes(inc, confirmed, helped=not failed)
            if not causes:
                top = board.hypotheses[0]
                event(inc.id, "DIAGNOSE", "no hypothesis is confident enough to act on")
                return board, verification, (
                    f"Evidence is ambiguous: the best hypothesis ('{top.cause}') is only {top.confidence:.0%} "
                    f"confident and needs {self.cfg['confidence_threshold']:.0%}. No safe action fits, so "
                    "AgentMedic escalates instead of guessing.")
            fixes = list(dict.fromkeys((f.action, f.target) for h in causes for f in h.proposed_fix))
            if not any(actions.tier_of(a) in (actions.AUTO, actions.APPROVAL) for a, _ in fixes):
                event(inc.id, "DIAGNOSE", "no allowed action fits the root cause")
                return board, verification, (
                    f"The root cause ('{causes[0].cause}', {causes[0].confidence:.0%}) has no safe automatic fix, "
                    "so AgentMedic escalates instead of guessing.")
            for name, target in order_fixes(fixes):
                if name == "replay_run" and refused(inc.done):
                    continue  # the cause is still there, so the work would only fail again
                why = next(h.cause for h in causes if (name, target) in {(f.action, f.target) for f in h.proposed_fix})
                self.treat(inc, name, target, why)
            if refused(inc.done):
                # A person said no (or nobody answered). Asking again or testing a broken agent changes nothing.
                fix = refused(inc.done)[0]
                return board, verification, (f"The fix {fix['action']}({fix['target']}) was {fix['status']}, so the "
                                             "problem is still there.")
            if self.add_new_symptoms(inc) and unexplained(correlate(inc.to_explain, inc.since), causes):
                continue  # something else broke while the fixes were applied

            # A repaired service (e.g. a rebuilt index) goes back to live data now, if real
            # test requests succeed, instead of staying on backup data while we verify.
            self.restore_dependencies()
            fix_time = time.time()
            recovered, rounds = verify(agents_to_verify(causes, inc.symptoms), fix_time, lambda r: event(
                inc.id, "VERIFY", f"round {r['round']}: {'pass' if r['ok'] else 'fail'} "
                f"({r['passes']}/{self.cfg['verify_passes']}) " + "; ".join(r["probes"].values())
                + (f" | live: {'; '.join(r['live_symptoms'])}" if r["live_symptoms"] else "")))
            verification += rounds
            if recovered:
                return board, verification, ""
            failed += 1
            if failed >= self.cfg["max_diagnose_loops"]:
                return board, verification, f"Recovery could not be verified after {failed} diagnosis loops."
            event(inc.id, "DIAGNOSE", f"not recovered after loop {failed}, diagnosing again with new evidence")
            inc.since = self.watch_from = fix_time
            inc.to_explain = self.detect_now(fix_time) or inc.to_explain

    def find_causes(self, inc: Incident, confirmed: list[Hypothesis], helped: bool) -> tuple[Board, list[Hypothesis]]:
        candidates = correlate(inc.to_explain, inc.since)
        for c in candidates:
            state = f", health endpoint: {c.state.get('status')}" if c.state else ""
            healthy = f", healthy users: {', '.join(c.healthy_agents)}" if c.healthy_agents else ""
            event(inc.id, "CORRELATE",
                  f"{c.dependency} -> {c.kind} candidate, agents {', '.join(c.agents)}{state}{healthy}")
        tried = [] if helped else [(a["action"], a["target"]) for a in inc.done if a["status"] == "done"]
        board = diagnose(candidates, inc.since, tried)
        causes = root_causes(board)
        for h in board.hypotheses:
            verdict = "ROOT CAUSE" if h in causes else "inconclusive" if h.confidence >= 0.3 else "rejected"
            why = h.evidence_against[0] if h.evidence_against and h not in causes else (h.evidence_for or [""])[0]
            event(inc.id, "DIAGNOSE", f"[{h.confidence:.0%}] {h.cause} - {verdict}. {why}")
        for h in causes:
            if h.cause not in {c.cause for c in confirmed}:
                confirmed.append(h.model_copy(deep=True))
        for h in confirmed:
            if h.cause not in {c.cause for c in causes}:
                # Fixed by now, so this round found nothing or rejected it. It was still a cause of this incident.
                earlier = h.model_copy(deep=True)
                earlier.evidence_for = ["confirmed and fixed in an earlier diagnosis round"] + earlier.evidence_for
                board.hypotheses = [x for x in board.hypotheses if x.cause != h.cause] + [earlier]
        board.hypotheses.sort(key=lambda h: -h.confidence)
        db.execute("UPDATE incidents SET hypotheses = ?, root_causes = ? WHERE id = ?",
                   (board.model_dump_json(), json.dumps([h.cause for h in confirmed]), inc.id))
        return board, causes

    def treat(self, inc: Incident, name: str, target: str, why: str = "") -> None:
        # Runs one fix (once per incident). Approval-tier fixes wait for a human first.
        if already_done(inc.done, name, target):
            return
        approved_by, refusal = None, None
        if actions.tier_of(name) == actions.APPROVAL and env("AUTO_APPROVE", "0") != "1":
            approval_id = actions.request_approval(name, target, inc.id, why)
            event(inc.id, "TREAT", f"{name}({target}) [approval] -> waiting for a human to approve "
                  f"(#{approval_id}; dashboard, or: python -m doctor.approvals approve {approval_id})")
            decision = actions.wait_for_decision(approval_id, self.cfg["approval_timeout_s"],
                                                 every_s=self.cfg["poll_interval_s"],
                                                 while_waiting=lambda: self.watch_while_waiting(inc))
            approved_by = decision["decided_by"]
            if decision["status"] != "approved":
                refusal = "rejected" if decision["status"] == "rejected" else "not approved in time"
        if refusal:
            result = {"action": name, "target": target, "tier": actions.APPROVAL, "status": refusal}
        else:
            result = actions.execute(name, target, inc.id, approved_by=approved_by)
        result["ts"] = time.time()
        inc.done.append(result)
        event(inc.id, "TREAT", f"{name}({target}) [{result['tier']}] -> {result['status']}"
              + (f": {result['detail']}" if result.get("detail") else ""))
        db.execute("UPDATE incidents SET actions = ? WHERE id = ?", (json.dumps(inc.done, default=str), inc.id))

    def watch_while_waiting(self, inc: Incident) -> None:
        # Keep the rest of the fleet covered while a human decides: bring recovered services back to live
        # data, and contain anything new that breaks instead of leaving it until the human is back.
        self.restore_dependencies()
        if self.add_new_symptoms(inc, max(inc.since, time.time() - self.cfg["window_s"])):
            self.contain(inc)

    def stay_quiet_about(self, symptoms: list[Symptom], opened_at: float) -> float:
        # After handing a problem over, don't open it again for a while. The pause doubles every time the same
        # problem comes straight back, so an unsolved problem doesn't cost a new investigation every 2 minutes.
        now, shortest = time.time(), self.cfg["escalation_cooldown_s"]
        keys, pause = {(s.agent, s.dependency) for s in symptoms}, shortest
        for key in keys:
            came_back = opened_at - self.suppressed.get(key, 0) < shortest
            self.handovers[key] = self.handovers.get(key, 0) + 1 if came_back else 1
            pause = max(pause, shortest * 2 ** (self.handovers[key] - 1))
        pause = min(pause, self.cfg["escalation_max_cooldown_s"])
        self.suppressed.update(dict.fromkeys(keys, now + pause))
        db.set_control("doctor.quiet_until", now + pause)
        return pause

    def close_open_incidents(self, reason: str) -> None:
        # Hands incidents that nobody is working on any more to a human.
        for row in db.query("SELECT id, actions, hypotheses, opened_at FROM incidents WHERE status = 'open'"):
            last = db.query("SELECT MAX(ts) AS ts FROM doctor_events WHERE incident_id = ?", (row["id"],))[0]["ts"]
            db.execute("UPDATE incidents SET status = 'escalated', resolved_at = ? WHERE id = ?",
                       (last or row["opened_at"], row["id"]))
            actions.expire_approvals(row["id"])
            event(row["id"], "ESCALATE", f"{reason} Handing over to a human.")
            board = Board.model_validate_json(row["hypotheses"]) if row["hypotheses"] else None
            self.report(row["id"], board, json.loads(row["actions"] or "[]"), [], reason)

    def report(self, incident_id: int, board, done_actions: list[dict], verification: list[dict],
               escalation_reason: str = "") -> None:
        incident = db.query("SELECT * FROM incidents WHERE id = ?", (incident_id,))[0]
        board_dict = board.model_dump() if board else {"hypotheses": [], "source": "-"}
        board_dict["threshold"] = self.cfg["confidence_threshold"]
        follow_up = []
        for dep in get_config()["services"]:
            if db.get_control(f"circuit.{dep}") == "open":
                state = read_state(dep) or {}
                cached = bool(db.get_control(f"fallback.{dep}"))
                follow_up.append((f"{dep} is still {state.get('status', 'unknown')}; its circuit breaker stays "
                                  f"open{' and agents are served cached data' if cached else ''}. "
                                  f"The doctor closes it automatically once {dep} is healthy.",
                                  report_ar.follow_up_breaker(dep, state.get("status"), cached)))
        if db.get_control("llm.route_to_backup"):
            follow_up.append(("Fleet LLM calls still go to the backup model. Switch back once the primary "
                              "model's latency is normal again.", report_ar.follow_up_backup_model()))
        for agent in registry.dependencies():
            cap = db.get_control(f"agent.{agent}.max_steps")
            if cap is not None:
                follow_up.append((f"{agent} runs are capped at {cap} steps to contain the loop. A human should "
                                  "fix what makes the tool loop, then lift the cap.",
                                  report_ar.follow_up_step_cap(agent, cap)))
        with usage.purpose("report", incident_id):
            en, ar = write_reports(facts(incident, board_dict, done_actions, verification, follow_up,
                                         escalation_reason))
        db.execute("UPDATE incidents SET report_md = ?, report_md_ar = ?, tokens = ? WHERE id = ?",
                   (en, ar, sum(usage.for_incident(incident_id).values()), incident_id))
        event(incident_id, "REPORT", f"incident #{incident_id} report written (EN + AR)")

    def restore_dependencies(self) -> None:
        # Half-open check: once a dependency with an open breaker reports healthy again,
        # close the breaker and stop serving cached data.
        for dep in get_config()["services"]:
            if db.get_control(f"circuit.{dep}") != "open":
                continue
            state = read_state(dep) or {}
            integrity = state.get("data_integrity") or state.get("index_integrity") or "ok"
            if state.get("status") != "up" or integrity != "ok":
                continue
            if not self.trial_requests(dep):
                continue
            rows = db.query("SELECT incident_id FROM actions_log WHERE target = ? AND action = 'open_circuit_breaker' "
                            "ORDER BY id DESC LIMIT 1", (dep,))
            incident_id = rows[0]["incident_id"] if rows else None
            actions.execute("close_circuit_breaker", dep, incident_id)
            if db.get_control(f"fallback.{dep}"):
                actions.execute("disable_fallback", dep, incident_id)
            event(incident_id, "RESTORE", f"{dep} passed {self.cfg['half_open_requests']} real test requests: "
                                          "circuit breaker closed, live data restored")

    def trial_requests(self, dep: str) -> bool:
        # Half-open check: the health endpoint can be wrong, so send a few real requests
        # and only trust the dependency again if every one of them succeeds.
        url = service_url(dep) + get_config()["services"][dep]["probe"]
        for _ in range(self.cfg["half_open_requests"]):
            try:
                if httpx.get(url, timeout=3).status_code >= 400:
                    return False
            except httpx.HTTPError:
                return False
        return True


def already_done(done: list[dict], name: str, target: str) -> bool:
    # Done, or refused by a human: either way there is no point in trying it again in the same incident.
    return any(a["action"] == name and a["target"] == target and a["status"] in ("done", *REFUSED) for a in done)


def refused(done: list[dict]) -> list[dict]:
    return [a for a in done if a["status"] in REFUSED]


def agents_to_verify(causes: list[Hypothesis], symptoms: list[Symptom]) -> list[str]:
    # Who has to prove that it works again: every agent that had a symptom, every agent a cause says it hurt,
    # every agent that was fixed itself, and everyone using a system or model that was fixed (a new model can
    # break an agent that was fine). The lists from the doctor's model are only hints: they can be empty.
    uses, broken = registry.dependencies(), broken_parts(causes)
    named = {s.agent for s in symptoms} | {a for h in causes for a in h.affected_agents} | broken
    return sorted(a for a in uses if a in named or (broken - set(uses)) & set(uses[a]))


def order_fixes(fixes: list[tuple[str, str]]) -> list[tuple[str, str]]:
    # Automatic fixes first (contain the damage now), then the ones that need a human,
    # and replays last, once their cause is fixed.
    def rank(fix):
        if fix[0] == "replay_run":
            return 2
        return 1 if actions.tier_of(fix[0]) == actions.APPROVAL else 0
    return sorted(fixes, key=rank)


def run_forever(stop: threading.Event, doc: "Doctor | None" = None) -> None:
    doc = doc or Doctor()
    try:
        doc.close_open_incidents("AgentMedic was stopped while it was working on this incident.")
    except Exception:  # an old incident must never keep the doctor from starting
        traceback.print_exc()
    interval = doc.cfg["poll_interval_s"]
    print(f"[doctor] watching the fleet every {interval} s", flush=True)
    while not stop.wait(interval):
        try:
            doc.tick()
        except Exception:
            traceback.print_exc()


if __name__ == "__main__":
    stop_event = threading.Event()
    try:
        run_forever(stop_event)
    except KeyboardInterrupt:
        stop_event.set()
