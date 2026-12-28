# The incident report: when it needs the AI model at all, that one call is enough for both languages,
# and that the Arabic report never falls back to English words.
import json
import re
import time

import pytest

from common import db, llm
from common.llm import LLMError, LLMResponse
from doctor import report_ar, reporter
from doctor.reporter import facts, write_reports

ARABIC_ALLOWED = {"AgentMedic", "HTTP"}


def english_words(text: str) -> list[str]:
    return [w for w in re.findall(r"[A-Za-z][A-Za-z_]{2,}", text) if w not in ARABIC_ALLOWED]


def hyp(cause, confidence, evidence_for=(), evidence_against=(), fixes=()):
    return {"cause": cause, "affected_agents": ["hr"], "confidence": confidence, "evidence_for": list(evidence_for),
            "evidence_against": list(evidence_against),
            "proposed_fix": [{"action": a, "target": t} for a, t in fixes]}


RULES = [hyp("bad prompt deployed for hr", 0.8, ["active prompt v2 is not the last known-good v1"],
             fixes=[("rollback_prompt", "hr")]),
         hyp("LLM endpoint degraded", 0.05, [], ["agents on the same LLM are healthy: support"])]
OWN_WORDS = [hyp("The HR agent was told to skip its lookups", 0.8, ["every answer says 30 days"],
                 ["the database answers normally"], [("rollback_prompt", "hr")]),
             hyp("LLM endpoint degraded", 0.05)]
DONE = [{"action": "rollback_prompt", "target": "hr", "tier": "approval", "status": "done", "ts": time.time()}]
PASSED = [{"round": 1, "ok": True, "passes": 1, "live_symptoms": [],
           "probes": {"hr": "hr golden checks 4/4", "support": "support finished 2 real tasks"}}]


def incident_facts(source: str, hypotheses: list, status="resolved", why="", actions=DONE, verification=PASSED) -> dict:
    now = time.time()
    incident_id = db.execute(
        "INSERT INTO incidents(status, symptoms, opened_at, first_symptom_at, recovered_at) VALUES(?, ?, ?, ?, ?)",
        (status, json.dumps([{"type": "health_score_drop", "agent": "hr", "dependency": None, "value": 0.25,
                              "threshold": 0.75, "first_seen": now - 20, "evidence": ["golden checks score 0.25"]}]),
         now - 15, now - 20, now if status == "resolved" else None))
    row = db.query("SELECT * FROM incidents WHERE id = ?", (incident_id,))[0]
    board = {"hypotheses": hypotheses, "source": source, "threshold": 0.6}
    return facts(row, board, actions, verification, [], why)


@pytest.fixture
def model(monkeypatch):
    # The doctor's model: answers with `reply` and counts its calls.
    class Model:
        calls, reply = [], "{}"

        def __call__(self, name, messages, tools, agent):
            self.calls.append(messages)
            return LLMResponse(self.reply, [], 100, 50, name)
    fake = Model()
    fake.calls = []
    monkeypatch.setattr(llm, "_complete", fake)
    return fake


# ---------------------------------------------------------------- how many AI calls a report takes
def test_a_cause_found_by_the_rules_needs_no_ai_call_for_the_report(model):
    en, ar = write_reports(incident_facts("rules", RULES))
    assert model.calls == []
    assert "Root cause: bad prompt deployed for hr" in en and "found by the rules, no AI model needed" in en
    assert "**AI tokens AgentMedic used:** 0" in en
    assert "نشر تعليمات معيبة" in ar and english_words(ar) == []


def test_one_call_writes_both_languages_and_the_translations(model):
    model.reply = json.dumps({
        "summary_en": "HR made its answers up.", "summary_ar": "اختلق وكيل الموارد البشرية إجاباته.",
        "prevention_en": ["Test prompts first."], "prevention_ar": ["اختبار التعليمات أولًا."],
        "translated": {"1": "طُلب من الوكيل تجاهل البحث", "2": "كل إجابة تذكر 30 يومًا", "3": "قاعدة البيانات سليمة"}})
    en, ar = write_reports(incident_facts("llm", OWN_WORDS))
    assert len(model.calls) == 1
    assert "HR made its answers up." in en and "- Test prompts first." in en
    assert "اختلق وكيل الموارد البشرية إجاباته." in ar and "طُلب من الوكيل تجاهل البحث" in ar
    assert "كل إجابة تذكر 30 يومًا" in ar and "قاعدة البيانات سليمة" in ar
    assert english_words(ar) == []
    # Only text the fixed Arabic wording can't handle is sent for translation.
    sent = json.loads(model.calls[0][1]["content"])["texts"]
    assert list(sent.values()) == ["The HR agent was told to skip its lookups", "every answer says 30 days",
                                   "the database answers normally"]


def test_the_models_own_words_cannot_break_the_table(model):
    odd = [hyp("4xx | 5xx errors\nat the same time", 0.8, ["HTTP 503 | HTTP 404\nin one minute"]),
           hyp("LLM endpoint degraded", 0.05)]
    model.reply = json.dumps({"summary_en": "s", "summary_ar": "م", "prevention_en": ["p"], "prevention_ar": ["و"],
                              "translated": {"1": "أخطاء 4xx | 5xx\nمعًا", "2": "خطأ 503 | خطأ 404\nفي دقيقة"}})
    for report in write_reports(incident_facts("llm", odd)):
        rows = [line for line in report.splitlines() if line.startswith("| ") and "%" in line]
        assert [row.count("|") for row in rows] == [6, 6]


def test_a_single_tip_sent_as_plain_text_stays_one_tip(model):
    model.reply = json.dumps({"summary_en": "Done.", "summary_ar": "تم.", "prevention_en": "Test prompts first.",
                              "prevention_ar": "اختبار التعليمات أولًا."})
    en, ar = write_reports(incident_facts("llm", OWN_WORDS))
    assert "- Test prompts first." in en and "- اختبار التعليمات أولًا." in ar


@pytest.mark.parametrize("reply", ["", "Sorry, I can't do that.", '{"summary_en": "only half"}', '{"translated": 5}', "[]",
                                   '{"summary_en": ["x"], "summary_ar": 3, "prevention_en": 1, "prevention_ar": {}}'])
def test_an_unusable_reply_still_gives_two_complete_reports(model, reply):
    model.reply = reply
    en, ar = write_reports(incident_facts("llm", OWN_WORDS))
    assert "Root cause: The HR agent was told to skip its lookups" in en and "## Prevention" in en
    assert "تبيّن أن السبب الجذري" in ar and "## التوصيات الوقائية" in ar


def test_no_report_call_when_the_model_is_down_or_the_limit_is_reached(model, monkeypatch):
    monkeypatch.setattr(reporter.usage, "over_limit", lambda: True)
    write_reports(incident_facts("llm", OWN_WORDS))
    assert model.calls == []
    monkeypatch.setattr(reporter.usage, "over_limit", lambda: False)

    def down(*args):
        raise LLMError("503")
    monkeypatch.setattr(llm, "_complete", down)
    assert "## Summary" in write_reports(incident_facts("llm", OWN_WORDS))[0]


# ---------------------------------------------------------------- the reason for handing over, in both languages
@pytest.mark.parametrize("why, arabic", [
    ("Evidence is ambiguous: the best hypothesis ('x') is only 55% confident and needs 60%.", "55%"),
    ("The root cause ('x', 80%) has no safe automatic fix, so AgentMedic escalates instead of guessing.", "إصلاحًا"),
    ("The fix rollback_prompt(hr) was rejected, so the problem is still there.", "رُفض الإجراء"),
    ("The fix rebuild_index(knowledge_base) was not approved in time, so the problem is still there.", "الوقت المحدد"),
    ("Recovery could not be verified after 3 diagnosis loops.", "تعذّر التحقق"),
    ("AgentMedic ran into an internal error (KeyError) and stopped working on this incident.", "خطأ داخليًا"),
    ("AgentMedic was stopped while it was working on this incident.", "أُوقف"),
])
def test_every_reason_for_a_handover_is_explained_in_arabic(why, arabic):
    en, ar = write_reports(incident_facts("rules", RULES, "escalated", why, [], []))
    assert why in en and "Not reached." in en
    assert arabic in ar and english_words(ar) == []


def test_an_incident_without_any_diagnosis_can_be_reported():
    en, ar = write_reports(incident_facts("-", [], "escalated", "AgentMedic was stopped while it was working on this "
                                          "incident.", [], []))
    assert "not started" in en and english_words(ar) == []


@pytest.mark.parametrize("n, words", [(1, "جولة فحص ناجحة واحدة"), (2, "جولتي فحص ناجحتين"), (3, "3 جولات فحص ناجحة"),
                                      (11, "11 جولة فحص ناجحة")])
def test_arabic_counts_use_the_right_form(n, words):
    assert report_ar.rounds_ar(n) == words


def test_verification_lines_are_arabic():
    assert report_ar.verification_ar("hr golden checks 3/4 (failed: x); support finished 2 real tasks") == \
        "فحوص الصحة لوكيل الموارد البشرية: 3 من 4، أنجز وكيل خدمة العملاء مهمتين فعليتين بنجاح"
