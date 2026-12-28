# AgentMedic

**An AI agent that keeps other AI agents running.**

Companies now use AI agents for everyday work like HR requests, purchasing and finance. These agents often fail
without any error: a request gets lost, a record is saved with the wrong numbers, a task gets stuck, or an agent
retries the same thing for hours. Normal monitoring only checks that the system is on, not that the agent is doing
the right thing.

AgentMedic watches a fleet of AI agents and the systems they depend on. When something goes wrong, it finds the
cause, fixes it safely, proves the fix worked, and writes a short incident report in English and Arabic.

Built for the HUMAIN Future AI Builders Hackathon (Challenge 1: agentic recovery of a failing system).

## How it works

1. **Watch and detect.** AgentMedic records every step each agent takes and regularly asks each agent questions it
   already knows the answers to. Simple rules flag errors, slowness, loops, wrong or made-up answers and bad data
   passed between agents.
2. **Diagnose and fix safely.** It lists the possible causes, weighs the evidence for and against each one, and can
   find several causes at once. Rules go first, and the AI model is only asked when the evidence is unclear. Safe fixes
   run automatically, risky fixes wait for a person to approve, and deleting or changing data is never allowed. If it
   isn't sure, it hands the problem to a person instead of guessing.
3. **Verify and report.** Every affected agent has to answer the known questions correctly again and keep working
   several times in a row. Then it writes an incident report in English and Arabic.

## Screenshots

Two failures at once: the supplier system goes down and a bad update reaches the HR agent. The doctor finds both
causes, fixes what is safe on its own, and asks a person before the risky fix:

![During the incident](docs/dashboard.png)

After approval: the fixes are checked and the report is written. Purchasing keeps working on saved backup prices
until the supplier system is back:

![After recovery](docs/dashboard_recovered.png)

## What makes it different

- Fixes problems on a live system instead of only analysing them afterwards.
- Handles several failures at the same time and explains why it rejected the other causes.
- Catches silent failures, where nothing errors but the answers are wrong.
- Fixes the root cause (for example, undoing a bad update) instead of just restarting.
- Never deletes data, asks before risky fixes, and escalates when the evidence is unclear.
- Counts every AI token it uses and what for, and spends them only where they help.

## Results

Tested on 11 failure scenarios, including 2 and 3 failures at once, against classic "retry and restart" monitoring:

| | AgentMedic | Retry and restart |
|---|---|---|
| Recovered | 100% | 0% |
| Root causes found | 100% | 0% |
| Wrong actions | 0 | 136 |
| Average time to recover | 19.6 s | never |

The 100% is for the 10 failures that can be fixed. In the 11th the evidence is unclear on purpose, and AgentMedic
correctly hands it to a person. A recovery only counts if it lasts until every kind of request has come up again.

These runs used scripted AI replies, so every run behaves the same and the comparison is fair. Details:
[benchmark/results/benchmark.md](benchmark/results/benchmark.md)

To run it yourself for free (no AI key needed, takes about 45 minutes):

```bash
.venv/bin/python -m benchmark.run_benchmark --scripted
```

Leave out `--scripted` to run it on your own AI model instead (this costs money and the numbers will vary).

## Token use

AI tokens cost money, so AgentMedic only spends them where simple rules can't do the job:

| Tokens used | First version | Now |
|---|---|---|
| By the doctor for one incident (average of the 11 scenarios) | 27,000 | 7,700 |
| By test questions in 20 quiet minutes | 91,000 | 17,000 |
| By the sample agents in 20 quiet minutes | 528,000 | 228,000 |

Both versions were measured the same way, with scripted AI replies and a real token counter. The benchmark file only
estimates tokens from the length of the text, so its numbers are lower. To see where your own tokens go, look at the
dashboard or run:

```bash
.venv/bin/python run.py --tokens
```

To set a limit, use `llm.max_tokens_per_hour` in `config.yaml`. With `doctor.use_llm: never` the doctor works with its
rules only.

## Quick start

Needs Python 3.11 or newer and an AI model that supports tool calling. Use whichever provider you have.

```bash
git clone https://github.com/YousefAldali/AgentMedic.git
cd AgentMedic
uv venv .venv
uv pip install -p .venv -r requirements.txt
cp .env.example .env              # then pick your AI provider and model (see below)
.venv/bin/python run.py --check --api   # checks the setup and the AI model
.venv/bin/python run.py --reset   # starts the agents, the doctor and the dashboard
```

Open http://localhost:8501, pick a failure under **Test a failure** in the sidebar and click **Start this failure**.
The sample agents keep calling your AI model while AgentMedic runs, so stop it (Ctrl+C) when you are done.

### Choosing an AI provider

Set `LLM_PROVIDER` in `.env` and add your key and model name:

| Provider | `LLM_PROVIDER` | Key needed |
|---|---|---|
| OpenAI | `openai` | yes |
| Google Gemini | `gemini` | yes |
| Groq | `groq` | yes |
| Mistral | `mistral` | yes |
| OpenRouter (many models behind one key) | `openrouter` | yes |
| DeepSeek | `deepseek` | yes |
| Together AI | `together` | yes |
| xAI | `xai` | yes |
| Azure OpenAI (also set `LLM_BASE_URL` to your endpoint) | `azure` | yes |
| Ollama, on your own computer | `ollama` | no, free |
| LM Studio, on your own computer | `lmstudio` | no, free |
| Anything else that speaks the OpenAI API | leave empty, set `LLM_BASE_URL` | depends |

For example, to try it for free with [Ollama](https://ollama.com):

```bash
LLM_PROVIDER=ollama
FLEET_MODEL=llama3.1
```

A laptop answers more slowly than a cloud provider. Set `workload.interval_s` to 15 and `doctor.latency_high_ms` to
20000 in `config.yaml`, or the doctor will take your model's normal speed for a failure.

`DOCTOR_MODEL` (the model the doctor thinks with) and `BACKUP_MODEL` (used when the main model is slow) are
optional and fall back to `FLEET_MODEL`.

Run the tests with (no API key needed: the tests use scripted AI replies):

```bash
uv pip install -p .venv -r requirements-dev.txt
.venv/bin/python -m pytest -q
```

## Project structure

```
fleet/       the AI agents (HR, procurement, finance, support) and their health checks
doctor/      AgentMedic: detect, diagnose, fix, verify, report
services/    the systems the agents depend on, with switches to break them on purpose
chaos/       failure scenarios for testing
dashboard/   the live dashboard (style.css for the look, names.py for the plain names it shows)
benchmark/   comparison with retry-and-restart monitoring
tests/       automated tests
data/        sample company data: employees, supplier prices, prompts, and the HR and support
             policies in English and Arabic (data/kb/) that the knowledge base searches
```

To give the agents your own policies, add Markdown files to `data/kb/`. The knowledge base reads them when it starts.

More: [design decisions](docs/DESIGN.md), including how it saves tokens and which open-source projects gave it ideas

## License

MIT. See [LICENSE](LICENSE).
