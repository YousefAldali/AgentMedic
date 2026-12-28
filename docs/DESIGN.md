# AgentMedic: design decisions

The simplest option that keeps the demo reliable, chosen at each step.

- **Extra small modules** not in the original file list: `common/config.py` (loads `config.yaml` + `.env`),
  `services/chaos.py` (shared fault switch). The tests replace the AI model with scripted replies (`tests/fake_llm.py`).
- **`control` table** in SQLite holds runtime switches (LLM chaos, route-to-backup, per-agent step cap and
  token budget). Chaos and the doctor run in other processes, so agents read these on every run.
- **"down" fault** returns HTTP 503 immediately instead of killing the process, so it can be switched back instantly.
- **`/admin/state` is never affected by chaos** and reports health the way a real health endpoint would.
  `/admin/chaos` exists only for the demo chaos panel; the doctor must not read it.
- **Knowledge base search** is plain TF-IDF in pure Python with light Arabic normalization
  (diacritics, alef/yaa/taa marbuta forms, the "ال" prefix).
- **Run status is the agent's own view.** A run where every tool call failed but the agent replied
  "could not get quotes" is still `ok`. The doctor has to look at spans and health checks, not trust this.
- **Rules first, the LLM only when the evidence is unclear** (`doctor.use_llm`). Detection is plain rules on the
  traces, and the rules also diagnose. When they have direct proof of a cause for every symptom, that is the
  diagnosis. Otherwise the doctor LLM gets a summary of the evidence (strict JSON, validated, one retry). It is also
  asked when a fix did not help and the rules have nothing else to try. If the LLM fails, the rule-based board is used.
- **The doctor asks the services too.** Every 2 s it reads each service's own health endpoint. Two bad readings in a
  row are a symptom for every agent that uses the service, so an outage is noticed before many tasks fail on it.
- **Answering without looking anything up is a symptom.** Every agent has to use a tool before it can know the answer,
  so one that mostly answers without tools is guessing, even when nothing errors.
- **Circuit breaker + cache.** Every tool goes through `call_dependency`, which caches the last good
  response. The workload warms the quote cache at startup so a fallback always has data.
- **Breaker closes by itself.** When a dependency with an open breaker reports healthy again,
  the doctor closes the breaker and turns the fallback off (logged as RESTORE).
- **`run.py` clears leftover faults and breakers** at startup so every run begins healthy.
- **Escalation instead of guessing.** Without confirmation from a health endpoint, tool errors alone can
  never push an outage hypothesis to the 60% action threshold. Mixed 4xx/5xx errors add a competing
  "bad requests" hypothesis. After escalating, the same problem does not reopen an incident for 120 s. The pause
  doubles (up to 30 minutes) every time the same problem comes straight back.
- **Safety rules in code after every diagnosis** (LLM or rules): a hypothesis whose fix touches a service is
  capped at 55% when that service's health endpoint says it is healthy or its errors mix 4xx and 5xx.
  The cap is keyed on the fix target, not on the wording. If the root cause has no allowed action,
  the doctor escalates at once.
- **Half-open check before closing a breaker:** 5 real requests to the service must all succeed;
  the health endpoint alone is not trusted.
- **F10 is deterministic:** the flaky vendor fails every 2nd request and the tool garbles every 3rd call,
  and the vendor API rejects unknown items before any backend fault, so both error types always appear.
- **Purchase order store:** Procurement saves every PO it drafts for a real task (malformed ones marked invalid) in
  `purchase_orders`; Finance reads them. This is the cascade path for fault F6. Test questions leave no PO behind.
- **Golden checks use simple matchers** (regex, keywords, JSON fields), no LLM judge: free, fast, and the same
  every run. A shut-down mid-check saves nothing, so it never shows up as a fake low score.
- **Knowledge base search returns the best-matching paragraph first, then the rest of the short document**,
  so answers are not cut off at the wrong paragraph.
- **Workload:** every agent gets one new task every 6 s (staggered), so each agent's traffic stays the same
  as more agents are added. After 5 quiet minutes it slows down to one every 20 s, and it speeds up again at the
  first error, failure test or incident.
- **Contain first, investigate second.** Causes the rules can already prove get their automatic fixes before
  anything slower happens. These fixes are safe and can be undone, and a looping agent burns tokens at every step.
- **On a new incident the doctor checks the rest of the fleet too** (waiting at most 20 s), so problems that only show
  up in answers (a bad prompt) land on the same hypothesis board as the ones that show up as errors.
- **Fix order:** automatic fixes first (contain the damage), then approval-tier fixes (the doctor waits for a
  human, up to 5 minutes, and keeps watching the other agents), then replays of failed work once the cause is fixed.
  If the human says no or nobody answers, the incident is handed over at once instead of asking again.
- **Only evidence from after the fix proves the fix.** A slow or failing call that was already running when the fix
  went in ends later and would look like a failed fix, so calls count by when they started.
- **F5 (runaway loop)** is a quote job that never finishes for one item (printers): the agent keeps asking.
  The doctor kills the running loops and caps steps and tokens; a human still has to fix the vendor job.
- **F6 (cascade)** is a bad procurement prompt that writes wrong PO totals. Invoices bill the real amount, so
  Finance can't match them. Replay regenerates the bad POs under the same PO ids, then re-runs Finance.
- **Bad prompts are deployed as new prompt versions** (`data/bad_prompts.json`), so the doctor sees "v2 went
  live N s before the first symptom" and can roll back to the last known-good version.
- **Scenario checker** (`chaos/scenarios.py check`) approves approval-tier actions automatically and counts a
  scenario as passed when every incident is resolved and the root causes the doctor acted on match the ground
  truth exactly (F10: escalated with no action).
- **The benchmark's judge waits for every kind of request.** Both sides count as recovered only if every test question
  is answered correctly, no symptom is visible, and it stays that way until every kind of request has come up again.
  Two good rounds in a row were not enough: with F5, monitoring that had done nothing counted as recovered, because
  printers are only asked for every 30 seconds.
- **Every fix needs matching evidence** (checked in code after every diagnosis): step caps and kills only with
  a detected loop or token spike, prompt rollback only if the prompt really changed, model switch only with LLM
  symptoms, circuit breaker only if the health endpoint reports a failure, index rebuild only if the index
  check failed, replays only next to a real fix or after a cascade. Dropped fixes are listed on the board.
- **Proof floor:** when the rules have direct proof of a cause (health endpoint down, the same call repeated
  5+ times, a new prompt plus failing golden checks, every agent slow), the LLM cannot talk it below the action
  threshold; the rule's hypothesis is added to the board. The 55% safety caps still apply afterwards.
- **Backup data is only good data:** empty search results, pending answers or records with missing values
  are never cached. After a repair, the doctor tests the service with real requests and returns to live data
  before verifying.
- **Real models are well behaved:** for F5 the stuck quote answers "retry required", so a real model keeps
  calling (11 times in our test); with a plain "still pending" it sensibly gave up after 2-3 tries.
- **The live office animates in the browser** from a small JSON feed (`dashboard/status_api.py`, port 8104),
  so the animation never restarts when the rest of the dashboard refreshes. Where the doctor walks comes from
  its latest real event: the first agent or system named in it.
- **The dashboard's plain names are hand-written tables** (`dashboard/names.py`: agents, systems, symptoms, fixes).
  A new agent or system works everywhere else from `config.yaml` alone, but shows up on the dashboard under its
  technical id until a plain name is added there.

## Saving tokens

Every AI call is written to a ledger with what it was for (`common/usage.py`). See where the tokens go on the dashboard
or with `python run.py --tokens`. What keeps the number down:

- **Test questions are sampled.** A regular round asks one golden question per system an agent uses, taking turns, and
  the gap between rounds doubles from 2 up to 8 minutes while everyone passes. One wrong answer brings in all the
  other questions, and any problem brings the short gap back.
- **A full test when it matters.** A new prompt or model gets every golden question within seconds, which also finds a
  bad update sooner than waiting for the next round. Otherwise every agent gets a full test about once an hour.
- **Real work is free proof.** An agent that finished a real task since the trouble began does not have to answer test
  questions to show that it works. An "ok" status is not enough: it must have used its tools, none of them may have
  failed or come back empty, and what it produced must be valid.
- **After a fix, only what failed is asked again.** Every affected agent answers all its golden questions once. If the
  same ones fail 3 times in a row, the doctor diagnoses again instead of asking on.
- **No AI call for what the rules know.** A cause found by the rules gets its report from fixed sentences in both
  languages. When the LLM did the diagnosis, one call writes the summary and translates what it said in its own words.
- **Models read less than the traces keep.** Agents only get search results that score at least half of the best one,
  without ids and scores. The doctor LLM gets short sentences instead of raw records.
- **A model cannot get stuck on an answer it already has.** Small models sometimes repeat a call whose result they
  already read. With a local 4B model, one purchasing question got stuck in 7 of 9 tries, once with 50 identical calls
  and 171,000 tokens. Now the second identical call is answered with "you already have this, write your answer". That
  was nearly always enough, but not every time: one invoice question ignored it 17 times in a row. So the third
  identical call ends the search: the model gets everything it looked up as plain text, followed by the task, with no
  tools left to call. Errors and "still pending" do not count, because trying again makes sense there (F5 depends on
  it).
- **An optional limit:** at `llm.max_tokens_per_hour` the simulated traffic and the regular test questions pause, and
  the doctor keeps protecting the fleet with its rules.

## Ideas from other projects

Only ideas, no code was copied:

- [Dunetrace](https://github.com/dunetrace/dunetrace): free checks on every run, AI-based checks only on a sample, and
  treating an answer without tools as a warning sign.
- [K8sGPT](https://github.com/k8sgpt-ai/k8sgpt): plain rules find the problem first, the AI model comes in after that.
- [HolmesGPT](https://github.com/HolmesGPT/holmesgpt) and [Headroom](https://github.com/headroomlabs-ai/headroom):
  shorten what the tools return before the model reads it.
- [LiteLLM](https://github.com/BerriAI/litellm): record what every call costs, and allow a budget.
- [LoopBuster](https://github.com/liuchunwei732-cmyk/loopbuster) and
  [Circuit Breaker](https://github.com/MonetiseBG/circuit-breaker): stop a looping agent first and ask questions later,
  and do not let a model repeat a call it already has the answer to.
