# REPORT: incident report in English and Arabic (markdown).
# The facts (timeline, symptoms, hypotheses, actions, verification) always come from recorded data.
# When the rules found the cause, everything has a fixed sentence in both languages and no AI call is made.
# When the doctor LLM did the diagnosis, one call writes the summary and the prevention tips and translates
# what the model said in its own words. If that call fails, the fixed sentences are used.
#
#   python -m doctor.reporter          # print the latest report (English)
#   python -m doctor.reporter --ar     # print it in Arabic
import json
import sys
from datetime import datetime

from common import db, llm, usage
from doctor import report_ar

PREVENTION = {
    "open_circuit_breaker": (
        "Keep a circuit breaker on every external dependency so outages fail fast instead of causing retry storms.",
        "إبقاء قاطع دائرة على كل خدمة خارجية حتى يتوقف الطلب بسرعة عند العطل بدل تكرار المحاولات."),
    "rollback_prompt": (
        "Run the golden health checks before any prompt change goes live, and roll back automatically if they fail.",
        "تشغيل فحوص الصحة المرجعية قبل نشر أي تغيير في التعليمات، والتراجع تلقائيًا عند فشلها."),
    "rebuild_index": (
        "Verify the search index after every rebuild with known queries, and alert on empty results.",
        "التحقق من فهرس البحث بعد كل إعادة بناء باستعلامات معروفة، والتنبيه عند ظهور نتائج فارغة."),
    "switch_model": (
        "Keep a warm backup model and alert on LLM latency per model, not only per agent.",
        "إبقاء نموذج احتياطي جاهز ومراقبة زمن استجابة كل نموذج على حدة."),
    "set_step_cap": (
        "Give every agent a default step cap and token budget, and alert on repeated identical tool calls.",
        "تحديد سقف افتراضي للخطوات والرموز لكل وكيل، والتنبيه عند تكرار نفس الاستدعاء."),
    "replay_run": (
        "Validate upstream output (e.g. PO totals) before downstream agents consume it.",
        "التحقق من مخرجات الوكيل السابق (مثل إجمالي أمر الشراء) قبل أن يستخدمها الوكيل التالي."),
    "enable_fallback": (
        "Keep a warm cache of the last good data and alert when it is older than an agreed limit.",
        "الاحتفاظ بنسخة مخزنة من آخر بيانات سليمة والتنبيه عند تجاوزها العمر المسموح."),
}


def _t(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%H:%M:%S") if ts else "-"


def _secs(a: float | None, b: float | None) -> str:
    return f"{b - a:.1f} s" if a and b else "-"


def facts(incident: dict, board: dict, actions: list[dict], verification: list[dict],
          follow_up: list[tuple[str, str]], escalation_reason: str = "") -> dict:
    causes = [h for h in board["hypotheses"] if h["confidence"] >= board["threshold"]]
    return {
        "id": incident["id"], "status": incident["status"],
        "first_symptom_at": incident["first_symptom_at"], "opened_at": incident["opened_at"],
        "recovered_at": incident["recovered_at"], "symptoms": json.loads(incident["symptoms"]),
        "hypotheses": board["hypotheses"], "board_source": board["source"], "root_causes": causes,
        "actions": actions, "verification": verification, "follow_up": follow_up,
        "agents": sorted({s["agent"] for s in json.loads(incident["symptoms"])}),
        "escalation_reason": escalation_reason,
    }


def _template_text(f: dict, translated: dict) -> dict:
    causes = ", ".join(h["cause"] for h in f["root_causes"]) or "no confirmed cause"
    acts = ", ".join(f"{a['action']}({a['target']})" for a in f["actions"] if a["status"] == "done") or "none"
    acts_ar = "، ".join(report_ar.action_ar(a) for a in f["actions"] if a["status"] == "done") or "لا شيء"
    agents = ", ".join(f["agents"]) or "-"
    agents_ar = " و".join(report_ar.name(a) for a in f["agents"]) or "-"
    causes_ar = report_ar.causes_sentence([report_ar.cause_ar(h, translated) for h in f["root_causes"]])
    passes = sum(1 for v in f["verification"] if v["ok"])
    ok = f["status"] == "resolved"
    if ok:
        summary_en = (f"Agents affected: {agents}. Root cause: {causes}. AgentMedic applied {acts} "
                      f"and verified recovery with {passes} passing check round{'s' if passes != 1 else ''}.")
        summary_ar = (f"تأثر {agents_ar}. {causes_ar} نفّذ AgentMedic الإجراءات التالية: "
                      f"{acts_ar}، ثم تحقّق من تعافي النظام عبر {report_ar.rounds_ar(passes)}.")
    else:
        summary_en = (f"Agents affected: {agents}. {f['escalation_reason']} Actions taken: {acts}. "
                      "The incident was escalated to a human.")
        summary_ar = (f"تأثر {agents_ar}. {report_ar.escalation_ar(f['escalation_reason'])} "
                      f"الإجراءات المنفذة: {acts_ar}. أُحيلت الحادثة إلى فريق بشري لمراجعتها.")
    prev = [PREVENTION[a["action"]] for a in f["actions"] if a["action"] in PREVENTION and a["status"] == "done"]
    if not ok:
        prev.append(("A human should check the affected systems' real error rates and the agents' tool "
                     "requests, then add a detector for this pattern.",
                     "ينبغي أن يراجع أحد أعضاء الفريق نسب الأخطاء الفعلية في الأنظمة المتأثرة وطلبات أدوات الوكلاء، "
                     "ثم تُضاف قاعدة اكتشاف لهذا النمط."))
    prev = list(dict.fromkeys(prev)) or [("Review the fault and add a detector rule for it.",
                                          "مراجعة العطل وإضافة قاعدة اكتشاف خاصة به.")]
    return {"summary_en": summary_en, "summary_ar": summary_ar,
            "prevention_en": [p[0] for p in prev], "prevention_ar": [p[1] for p in prev]}


PROMPT = (
    "Write the texts for this incident report, based only on the facts given. Reply with ONLY a JSON object: "
    '{"summary_en": str, "summary_ar": str, "prevention_en": [str], "prevention_ar": [str], '
    '"translated": {"1": str, ...}}. '
    "Keep the summary to 2-3 sentences and give 1 to 3 short prevention tips. The _ar fields are in Arabic. "
    "translated: every numbered text in clear Modern Standard Arabic. Keep numbers, percentages and technical "
    "identifiers (like vendor_api, HTTP 503) as they are.")


def _brief(f: dict) -> dict:
    # The incident in a few lines: enough for a summary, without the raw data the report prints anyway.
    causes = {h["cause"] for h in f["root_causes"]}
    return {
        "status": f["status"], "why_escalated": f["escalation_reason"],
        "symptoms": [f"{s['agent']}: {s['type']} {'; '.join(s['evidence'][:1])}" for s in f["symptoms"][:6]],
        "root_causes": [h["cause"] for h in f["root_causes"]],
        "not_confirmed": [f"{h['cause']} ({h['confidence']:.0%})" for h in f["hypotheses"] if h["cause"] not in causes][:3],
        "actions": [f"{a['action']}({a['target']}): {a['status']}" for a in f["actions"]],
        "check_rounds_passed": sum(1 for v in f["verification"] if v["ok"]),
    }


def _own_words(f: dict) -> dict[str, str]:
    # Causes and evidence the model phrased itself, numbered, as far as the Arabic report shows them.
    # The fixed patterns in report_ar.py can't translate those.
    texts = []
    for h in f["hypotheses"]:
        shown = h["evidence_for"][:report_ar.EVIDENCE_SHOWN] + h["evidence_against"][:report_ar.EVIDENCE_SHOWN]
        texts += [h["cause"]] if not report_ar.has_fixed_wording(h["cause"]) else []
        texts += [e for e in shown if report_ar.evidence_ar(e, {}) is None]
    return {str(i): t for i, t in enumerate(dict.fromkeys(texts), 1)}


def _model_text(f: dict) -> tuple[dict | None, dict]:
    # Returns the texts of the report (None if the reply is unusable) and {English: Arabic} translations.
    texts = _own_words(f)
    try:
        resp = llm.chat([{"role": "system", "content": PROMPT},
                         {"role": "user", "content": json.dumps({"facts": _brief(f), "texts": texts},
                                                                ensure_ascii=False, separators=(",", ":"))}],
                        agent="doctor", role="doctor")
        reply = resp.content or ""
        data = json.loads(reply[reply.find("{"):reply.rfind("}") + 1])
        arabic = data.get("translated") if isinstance(data.get("translated"), dict) else {}
    except (llm.LLMError, ValueError):
        return None, {}
    translated = {texts[k]: v for k, v in arabic.items() if k in texts and isinstance(v, str) and v}
    for k in ("prevention_en", "prevention_ar"):  # a single tip sometimes comes back as plain text, not a list
        tips = [data[k]] if isinstance(data.get(k), str) else data.get(k)
        data[k] = [t for t in tips if isinstance(t, str) and t] if isinstance(tips, list) else []
    complete = (all(isinstance(data.get(k), str) and data[k] for k in ("summary_en", "summary_ar"))
                and data["prevention_en"] and data["prevention_ar"])
    return (data if complete else None), translated


SOURCE = {"rules": "found by the rules, no AI model needed", "llm": "AI model, checked by the rules",
          "rules (LLM fallback)": "found by the rules, the AI model could not be used", "-": "not started"}


def _tokens(f: dict) -> str:
    spent = ", ".join(f"{usage.details(p)[1]} {n:,}" for p, n in f["tokens"].items())
    return f"{sum(f['tokens'].values()):,}" + (f" ({spent})" if spent else "")


def _render(f: dict, text: dict) -> str:
    status = {"resolved": "Resolved", "escalated": "Escalated"}.get(f["status"], f["status"])
    lines = [
        f"# Incident #{f['id']}",
        "",
        f"**Status:** {status}  ",
        f"**Time to detect:** {_secs(f['first_symptom_at'], f['opened_at'])} · "
        f"**Time to recover:** {_secs(f['first_symptom_at'], f['recovered_at'])}  ",
        f"**AI tokens AgentMedic used:** {_tokens(f)}",
        "",
        "## Summary",
        text["summary_en"],
        "",
        "## Timeline",
        f"- {_t(f['first_symptom_at'])} first symptom recorded",
        f"- {_t(f['opened_at'])} incident opened",
    ]
    lines += [f"- {_t(a.get('ts'))} action: `{a['action']}` → `{a['target']}` ({a['status']})" for a in f["actions"]]
    if f["recovered_at"]:
        lines.append(f"- {_t(f['recovered_at'])} recovery verified")
    lines += ["", "## Symptoms"]
    lines += [f"- {s['agent']}: `{s['type']}`" + (f" ({s['dependency']})" if s["dependency"] else "")
              + f" = {s['value']} — {'; '.join(s['evidence'][:2])}" for s in f["symptoms"]]
    lines += ["", f"## Hypotheses considered ({SOURCE.get(f['board_source'], f['board_source'])})", "",
              "| Cause | Confidence | Verdict | Evidence for | Evidence against |", "|---|---|---|---|---|"]
    causes = {h["cause"] for h in f["root_causes"]}
    for h in f["hypotheses"]:
        verdict = "root cause" if h["cause"] in causes else "inconclusive" if h["confidence"] >= 0.3 else "rejected"
        cell = report_ar.table_cell
        lines.append(f"| {cell([h['cause']])} | {h['confidence']:.0%} | {verdict} | {cell(h['evidence_for'])} | "
                     f"{cell(h['evidence_against'])} |")
    lines += ["", "## Actions taken", ""]
    if f["actions"]:
        lines += ["| Action | Target | Tier | Result |", "|---|---|---|---|"]
        lines += [f"| `{a['action']}` | {a['target']} | {a['tier']} | {a['status']} |" for a in f["actions"]]
    else:
        lines.append("None. The root cause has no safe automatic fix." if f["root_causes"] else
                     "None. No hypothesis was confident enough for a safe action.")
    lines += ["", "## Verification"]
    for v in f["verification"]:
        detail = "; ".join(v["probes"].values())
        if v["live_symptoms"]:
            detail += f" | live symptoms: {'; '.join(v['live_symptoms'])}"
        lines.append(f"- Round {v['round']}: **{'pass' if v['ok'] else 'fail'}** · {detail}")
    if not f["verification"]:
        lines.append("Not reached.")
    if f["follow_up"]:
        lines += ["", "## Current state and follow-up"] + [f"- {en}" for en, _ in f["follow_up"]]
    lines += ["", "## Prevention"] + [f"- {x}" for x in text["prevention_en"]]
    return "\n".join(lines) + "\n"


def write_reports(f: dict) -> tuple[str, str]:
    text, translated = _model_text(f) if f["board_source"] == "llm" and not usage.over_limit() else (None, {})
    text = text or _template_text(f, translated)
    f["tokens"] = usage.for_incident(f["id"])  # read last, so the report's own call is included
    return _render(f, text), report_ar.render(f, text, translated)


if __name__ == "__main__":
    col = "report_md_ar" if "--ar" in sys.argv else "report_md"
    rows = db.query(f"SELECT {col} AS r FROM incidents WHERE {col} IS NOT NULL ORDER BY id DESC LIMIT 1")
    print(rows[0]["r"] if rows else "No incident reports yet.")
