# Diagnosis: the hypothesis board and the safety rules that decide when the doctor may act.
import json
import time

import pytest

from common import llm, registry
from common.config import get_config
from doctor import diagnoser
from doctor.correlator import Candidate
from doctor.diagnoser import Board, Fix, Hypothesis, apply_guards, diagnose, root_causes
from tests.conftest import candidate, symptom

MIXED = {"total": 6, "4xx": 2, "5xx": 3, "other": 1}
ONLY_5XX = {"total": 3, "4xx": 0, "5xx": 3, "other": 0}


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr(diagnoser, "read_state", lambda dep: {"service": dep, "status": "up"})


def board_of(*hyps) -> Board:
    return Board(hypotheses=list(hyps), source="llm")


def hyp(cause, conf, target="vendor_api", action="open_circuit_breaker") -> Hypothesis:
    return Hypothesis(cause=cause, affected_agents=["procurement"], confidence=conf,
                      proposed_fix=[Fix(action=action, target=target)] if target else [])


# ---------------------------------------------------------------- rule board
def test_f1_outage_confirmed_by_health_endpoint_is_root_cause():
    board = diagnose([candidate(status="down", errors=ONLY_5XX)], time.time() - 30)
    causes = root_causes(board)
    assert [h.cause for h in causes] == ["vendor_api outage (status=down)"]
    assert causes[0].confidence == 0.9
    assert {f.action for f in causes[0].proposed_fix} == {"open_circuit_breaker", "enable_fallback"}


def test_f1_keeps_rejected_alternatives_on_the_board():
    board = diagnose([candidate(status="down", errors=ONLY_5XX)], time.time() - 30)
    causes = [h.cause for h in board.hypotheses]
    assert "LLM endpoint degraded" in causes
    assert "bad prompt deployed for procurement" in causes
    assert len(board.hypotheses) >= 2


def test_f10_mixed_errors_and_healthy_endpoint_give_no_root_cause():
    board = diagnose([candidate(status="up", errors=MIXED)], time.time() - 30)
    assert root_causes(board) == []
    causes = {h.cause for h in board.hypotheses}
    assert "procurement tool sending bad requests to vendor_api" in causes


def test_f10_without_any_404s_still_no_root_cause():
    board = diagnose([candidate(status="up", errors=ONLY_5XX)], time.time() - 30)
    assert root_causes(board) == []
    assert max(h.confidence for h in board.hypotheses) <= 0.55


def test_f10_only_404s_still_no_root_cause():
    board = diagnose([candidate(status="up", errors={"total": 3, "4xx": 3, "5xx": 0, "other": 0})],
                     time.time() - 30)
    assert root_causes(board) == []


# ---------------------------------------------------------------- safety rules on any board
def test_guard_caps_confident_outage_when_health_says_up():
    out = apply_guards(board_of(hyp("Intermittent 503 outage", 0.95)), [candidate(status="up", errors=ONLY_5XX)])
    assert out.hypotheses[0].confidence == 0.55
    assert any("safety rule" in e for e in out.hypotheses[0].evidence_against)


@pytest.mark.parametrize("wording", [
    "vendor_api outage", "Intermittent 503 blip on get_quotes path", "Partial degradation", "Something odd",
])
def test_guard_does_not_depend_on_wording(wording):
    out = apply_guards(board_of(hyp(wording, 0.8)), [candidate(status="up", errors=ONLY_5XX)])
    assert root_causes(out) == []


@pytest.mark.parametrize("loose_target", ["vendor_api.get_quotes", "Vendor API", "the vendor_api service"])
def test_guard_understands_loose_target_names(loose_target):
    out = apply_guards(board_of(hyp("outage", 0.9, target=loose_target)), [candidate(status="up")])
    h = out.hypotheses[0]
    assert h.confidence == 0.55
    assert h.proposed_fix == []
    assert any("dropped open_circuit_breaker(vendor_api)" in e for e in h.evidence_against)


def test_guard_caps_when_errors_are_mixed_even_if_health_is_down():
    out = apply_guards(board_of(hyp("outage", 0.9)), [candidate(status="down", errors=MIXED)])
    assert out.hypotheses[0].confidence == 0.55


def test_guard_leaves_real_outage_alone():
    out = apply_guards(board_of(hyp("outage", 0.9)), [candidate(status="down", errors=ONLY_5XX)])
    assert out.hypotheses[0].confidence == 0.9


def test_guard_ignores_hypotheses_without_a_service_fix():
    out = apply_guards(board_of(hyp("tool sends bad names", 0.7, target=None)), [candidate(status="up")])
    assert out.hypotheses[0].confidence == 0.7


def test_guard_reads_health_for_services_not_in_candidates(monkeypatch):
    monkeypatch.setattr(diagnoser, "read_state", lambda dep: {"service": dep, "status": "up"})
    out = apply_guards(board_of(hyp("hr db problem", 0.9, target="hr_db")), [candidate(status="down")])
    assert out.hypotheses[0].confidence == 0.55


# ---------------------------------------------------------------- real-mode (LLM) board
def fake_llm(monkeypatch, replies):
    replies = iter(replies)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: llm.LLMResponse(next(replies), [], 100, 50, "fake"))


def always_ask_the_model(monkeypatch):
    monkeypatch.setitem(get_config()["doctor"], "use_llm", "always")


def llm_json(*hyps):
    return json.dumps({"hypotheses": [
        {"cause": c, "affected_agents": ["procurement"], "evidence_for": [], "evidence_against": [],
         "confidence": conf, "proposed_fix": [{"action": "open_circuit_breaker", "target": "vendor_api"}]}
        for c, conf in hyps]})


def test_llm_board_is_used_and_still_guarded(monkeypatch):
    fake_llm(monkeypatch, [llm_json(("Intermittent outage", 0.6), ("noise", 0.2))])
    board = diagnose([candidate(status="up", errors=ONLY_5XX)], time.time() - 30)
    assert board.source == "llm"
    assert root_causes(board) == []


def test_llm_board_with_one_hypothesis_is_retried(monkeypatch):
    always_ask_the_model(monkeypatch)
    fake_llm(monkeypatch, [llm_json(("only one", 0.9)), llm_json(("outage", 0.9), ("other", 0.1))])
    board = diagnose([candidate(status="down", errors=ONLY_5XX)], time.time() - 30)
    assert board.source == "llm"
    assert [h.cause for h in root_causes(board)] == ["outage"]


def test_invalid_llm_replies_fall_back_to_rules(monkeypatch):
    always_ask_the_model(monkeypatch)
    fake_llm(monkeypatch, ["not json at all", '{"hypotheses": [{"cause": "x", "confidence": 7}]}'])
    board = diagnose([candidate(status="down", errors=ONLY_5XX)], time.time() - 30)
    assert board.source == "rules (LLM fallback)"
    assert root_causes(board)[0].cause == "vendor_api outage (status=down)"


def test_llm_error_falls_back_to_rules(monkeypatch):

    def boom(*a, **k):
        raise llm.LLMError("429 rate limited")
    monkeypatch.setattr(llm, "chat", boom)
    board = diagnose([candidate(status="up", errors=MIXED)], time.time() - 30)
    assert board.source == "rules (LLM fallback)"
    assert root_causes(board) == []


# ---------------------------------------------------------------- the model is only asked when it can help
OUTAGE = {"status": "down", "errors": ONLY_5XX}
UNCLEAR = {"status": "up", "errors": MIXED}
RULE_FIXES = [("open_circuit_breaker", "vendor_api"), ("enable_fallback", "vendor_api")]


@pytest.mark.parametrize("mode, evidence, tried, asked", [
    ("when_unclear", OUTAGE, [], False),                                   # the health endpoint proves it
    ("when_unclear", UNCLEAR, [], True),                                   # nobody can prove anything
    ("when_unclear", OUTAGE, RULE_FIXES, True),                            # the proven fixes did not help
    ("when_unclear", OUTAGE, [("switch_model", "llm")], False),            # something else was tried, this was not
    ("always", OUTAGE, [], True),
    ("never", UNCLEAR, [], False),
])
def test_when_the_model_is_asked(monkeypatch, mode, evidence, tried, asked):
    monkeypatch.setitem(get_config()["doctor"], "use_llm", mode)
    fake_llm(monkeypatch, [llm_json(("outage", 0.9), ("other", 0.1))])
    board = diagnose([candidate(**evidence)], time.time() - 30, tried)
    assert (board.source == "llm") is asked


def test_one_unexplained_symptom_among_proven_ones_is_enough_to_ask(monkeypatch):
    fake_llm(monkeypatch, [llm_json(("outage", 0.9), ("other", 0.1))])
    hr = Candidate("agent:hr", "agent", ["hr"], [], [symptom("health_score_drop", "hr", None, 0.25, 0.75)], None)
    assert diagnose([candidate(**OUTAGE), hr], time.time() - 30).source == "llm"


def test_failures_of_an_agent_that_uses_the_broken_service_are_explained_by_it(monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("the model was asked"))
    failing = Candidate("agent:procurement", "agent", ["procurement"], [],
                        [symptom("run_failure_rate", "procurement", None, 0.8, 0.5)], None)
    assert diagnose([candidate(**OUTAGE), failing], time.time() - 30).source == "rules"


def test_the_model_is_not_asked_beyond_the_token_limit(monkeypatch):
    monkeypatch.setattr(diagnoser.usage, "over_limit", lambda: True)
    monkeypatch.setattr(llm, "chat", lambda *a, **k: pytest.fail("the model was asked"))
    assert diagnose([candidate(**UNCLEAR)], time.time() - 30).source == "rules (LLM fallback)"


def test_the_brief_for_the_model_has_the_facts_and_no_raw_timestamps():
    cands = [candidate(**OUTAGE)]
    brief = diagnoser.evidence_brief(cands, diagnoser.agent_context(["procurement"], time.time() - 30))
    data = json.loads(brief)
    assert data["symptom_groups"][0]["service_says"] == {"status": "down", "data_integrity": "ok"}
    assert data["symptom_groups"][0]["errors"] == ONLY_5XX
    assert data["agents"]["procurement"]["prompt"] == "v1, the last known-good version"
    assert str(int(time.time()))[:6] not in brief


# ---------------------------------------------------------------- names as a model writes them
@pytest.mark.parametrize("written, agents", [
    (["HR agent"], ["hr"]), (["hr", "HR", "the hr-agent"], ["hr"]), (["Finance Agent", "procurement"], ["finance", "procurement"]),
    (["three agents", "everyone", "supporting staff"], []), ([], []),
])
def test_agent_names_are_understood_and_unknown_ones_dropped(written, agents):
    assert diagnoser.canonical_agents(written) == agents


@pytest.mark.parametrize("written, target", [("HR agent", "hr"), ("hr_db.get_leave_balance", "hr_db"), ("LLM", "llm"),
                                             ("knowledge base", "knowledge_base"), ("three", "three")])
def test_targets_match_whole_words_only(written, target):
    assert diagnoser.canonical_target(written) == target


# ---------------------------------------------------------------- a new prompt is not guilty by itself
def deploy(agent: str) -> None:
    registry.activate(agent, registry.add_version(agent, "a harmless rewording"))


def test_a_harmless_new_prompt_is_not_blamed_for_an_outage():
    deploy("procurement")
    board = diagnose([candidate(**OUTAGE)], time.time() - 30)
    assert [h.cause for h in root_causes(board)] == ["vendor_api outage (status=down)"]
    prompt = next(h for h in board.hypotheses if "bad prompt" in h.cause)
    assert prompt.confidence == 0.3 and "not at its own answers" in prompt.evidence_against[0]


def test_a_new_prompt_is_blamed_when_the_agent_itself_misbehaves():
    deploy("hr")
    guessing = Candidate("agent:hr", "agent", ["hr"], [], [symptom("answers_without_tools", "hr", None, 1.0, 0.5)], None)
    assert [h.cause for h in root_causes(diagnose([guessing], time.time() - 30))] == ["bad prompt deployed for hr"]
