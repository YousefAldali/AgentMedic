# Benchmark: AgentMedic vs naive retry + restart

Mode: scripted AI replies · scenarios: 11  
Each scenario ran in its own fresh copy of the project, all at the same time.

Recovered means: every agent answers all its test questions correctly, no symptom is visible, and it stays that way until every kind of request has come up again.

| Remediator | Recovery rate | Mean time to recover | Root causes found | Wrong / unnecessary actions | Correct escalations (F10) | AI tokens per scenario |
|---|---|---|---|---|---|---|
| AgentMedic | 100% | 19.6 s | 100% | 0 | 1/1 | 5,854 |
| Naive retry + restart | 0% | - | 0% | 136 | 0/1 | 483 |

Tokens are estimated from the length of the scripted messages, without the doctor's own AI model: a scripted run has none, and it is only asked when the evidence is unclear (F10).

| Scenario | Faults | Remediator | Recovered | Time (s) | Expected | Found | Actions | Wrong | AI tokens |
|---|---|---|---|---|---|---|---|---|---|
| F1 | F1 | AgentMedic | yes | 9.7 | vendor_api | vendor_api | 2 | 0 | 4,241 |
| F2 | F2 | AgentMedic | yes | 23.2 | prompt:hr | prompt:hr | 1 | 0 | 2,838 |
| F3 | F3 | AgentMedic | yes | 7.8 | knowledge_base | knowledge_base | 1 | 0 | 6,496 |
| F4 | F4 | AgentMedic | yes | 31.0 | llm | llm | 1 | 0 | 10,338 |
| F5 | F5 | AgentMedic | yes | 31.5 | loop:procurement | loop:procurement | 2 | 0 | 3,645 |
| F6 | F6 | AgentMedic | yes | 10.7 | prompt:procurement | prompt:procurement | 3 | 0 | 4,200 |
| F10 | F10 | AgentMedic | escalated | - | escalate | escalated | 0 | 0 | 0 |
| S7 | F1 + F2 | AgentMedic | yes | 7.1 | prompt:hr, vendor_api | prompt:hr, vendor_api | 3 | 0 | 5,080 |
| S8 | F4 + F3 | AgentMedic | yes | 35.0 | knowledge_base, llm | knowledge_base, llm | 2 | 0 | 12,972 |
| S9 | F6 + F5 | AgentMedic | yes | 33.2 | loop:procurement, prompt:procurement | loop:procurement, prompt:procurement | 5 | 0 | 6,955 |
| S10 | F1 + F2 + F3 | AgentMedic | yes | 7.1 | knowledge_base, prompt:hr, vendor_api | knowledge_base, prompt:hr, vendor_api | 4 | 0 | 7,632 |
| F1 | F1 | Naive retry + restart | no | - | vendor_api | - | 16 | 16 | 0 |
| F2 | F2 | Naive retry + restart | no | - | prompt:hr | - | 0 | 0 | 0 |
| F3 | F3 | Naive retry + restart | no | - | knowledge_base | - | 0 | 0 | 0 |
| F4 | F4 | Naive retry + restart | no | - | llm | - | 39 | 39 | 2,847 |
| F5 | F5 | Naive retry + restart | no | - | loop:procurement | - | 0 | 0 | 0 |
| F6 | F6 | Naive retry + restart | no | - | prompt:procurement | - | 0 | 0 | 0 |
| F10 | F10 | Naive retry + restart | no | - | escalate | - | 10 | 10 | 0 |
| S7 | F1 + F2 | Naive retry + restart | no | - | prompt:hr, vendor_api | - | 16 | 16 | 0 |
| S8 | F4 + F3 | Naive retry + restart | no | - | knowledge_base, llm | - | 39 | 39 | 2,471 |
| S9 | F6 + F5 | Naive retry + restart | no | - | loop:procurement, prompt:procurement | - | 0 | 0 | 0 |
| S10 | F1 + F2 + F3 | Naive retry + restart | no | - | knowledge_base, prompt:hr, vendor_api | - | 16 | 16 | 0 |
