# Conflicting KPI Definition Resolver

When two dashboards show different **Active Customers** totals, the assistant checks the descriptions and their exact definition versions, runs both definitions on the same sample, and shows which rules change each customer's inclusion. The bundled inputs are synthetic. Growth and Finance each claim their query is correct for their team's purpose. The report shows both positions and checks their sample SQL against their linked versions.

## Set up the project

You need Python 3.12, Ollama, and access to Oracle's internal Python package registry. Open `Metric-Comparison.code-workspace` in VS Code and run these commands in the project folder.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install --index-url "https://artifactory.oci.oraclecorp.com/api/pypi/global-release-pypi/simple" -r requirements.txt
```

Start Ollama and run `ollama list`. If `accord-qwen-16k:latest` is already listed, go to **Run the browser demo**. For a fresh setup, download the Qwen model below and select it in your PowerShell terminal. It uses the same Qwen weights as the workshop model and was verified with all three tools in this project.

```powershell
ollama pull hf.co/bartowski/Qwen2.5-3B-Instruct-GGUF:Q4_K_M
$env:IAT_METRICS_MODEL = 'hf.co/bartowski/Qwen2.5-3B-Instruct-GGUF:Q4_K_M'
```

Start the app from that same terminal. If you open a new terminal, set `IAT_METRICS_MODEL` again. You can also set it to the exact name of another installed Ollama model that supports tool calling.

## Run the browser demo

With Ollama running, start the service from the VS Code PowerShell terminal:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app:app --host 127.0.0.1 --port 8001
```

Open [the local app](http://127.0.0.1:8001) and select **Find discrepancies**. The scan checks dashboard pairs that reference the same KPI without making model calls. On the **Finance vs Growth** finding, select **Investigate**. Growth v2 counts **10** and Finance v1 counts **6**. Both use an inclusive 30-day window. Growth also counts four active trial accounts (`C002`, `C007`, `C012`, and `C015`). The report shows the affected customers and the exact definition versions. Open **Evidence and workflow** to see the checkpoint trace and measured run metrics.

## Compare rules over time

Open **Compare rules over time**, then select **Compare rule versions** with the default dates. The resolver picks the latest rule whose effective date is on or before each report date.

| Report date | Version in force | What it counts |
|---|---|---|
| November 30, 2026 | `v1` | Paid customers active within 30 days |
| December 7, 2026 | `v2` | Paid and trial customers active within 30 days |

For example, `C002` is a trial customer with recorded activity on November 29. It was within the 30-day window on both report dates. The earlier report excludes it under `v1`, and the later report counts it under `v2`. The report also separates customers who change because their activity timing changes. The date-based totals are 5 and 10. Each synthetic customer has one recorded activity date for this comparison.

**Find discrepancies** and **Investigate** apply the linked dashboard versions to the December 7, 2026 sample snapshot. **Compare rule versions** applies the version in force on each selected date. Both calculate days since activity from the same customer activity dates.

## Read a dashboard measure

The investigation report has three sections.

1. **Versioned metric definitions** shows the linked version and exact counting rules for each dashboard.
2. **Dashboard measure descriptions** shows what each dashboard says its number means and how the published description says it is calculated. A warning flags a disagreement with the linked rule.
3. **Exact rule and included sample records** names the rule behind the gap and lists every customer ID counted by each definition. Open **Customer record details** for the affected rows and select **Show all 15 customers** for every decision.

Open **Evidence and workflow** for the source references, team queries, and IAT trace.

## Why these four SDKs

| SDK | Job in this project |
|---|---|
| [Service](https://iip.oraclecorp.com/docs/iat/v26.10.0/libraries/service-sdk/getting_started/) | Registers `POST /scan` to find discrepancies and `POST /chat` to investigate a selected dashboard pair. The investigation endpoint also accepts a question for API clients. |
| [Ingestion](https://iip.oraclecorp.com/docs/iat/v26.10.0/libraries/ingestion-sdk/getting_started/) | Uses the SDK's local loader to read the two catalogs and sample CSV into a request-specific snapshot. Keeping the original bytes preserves exact versions and CSV line numbers. |
| [Agent](https://iip.oraclecorp.com/docs/iat/v26.10.0/libraries/agent-sdk/runtime/langgraph/) | Runs one ReAct agent with three tools and a conditional LangGraph path for missing checks. Each run has its own evidence context. |
| [Evaluation](https://iip.oraclecorp.com/docs/iat/v26.10.0/libraries/evaluation-sdk/core_components/) | Summarizes actual model and tool callbacks with `AgentMetrics` for call counts, elapsed graph time, and token use. The app supplies local events to this evaluator. The documented `EvaluationRunner` is an alternative for a deployment that sends traces to OCI APM. |

## IAT workflow

```mermaid
flowchart TD
    UI[Browser] --> S[Service SDK scan route]
    S --> I[Ingestion SDK loads source snapshot]
    I --> D[Deterministic comparison of compatible dashboard pairs]
    D --> F[Browser lists findings]
    F -->|Investigate a pair| C[Service SDK investigation route]
    C --> J[Ingestion SDK loads current sources]
    J --> A[Agent SDK runs one ReAct agent]
    A --> T[Resolve evidence, evaluate rows, verify discrepancy]
    T --> G{Verified or blocked?}
    G -->|Yes| P[Publish report or blocker]
    G -->|Agent ended early| R[Complete missing checks in graph]
    R --> P
    P --> E[Evaluation SDK summarizes local run events]
    E --> UI
```

| IAT tool | Input and output |
|---|---|
| `resolve_metric_evidence` | Resolves dashboard names and their exact linked versions. Compares the rules and checks each measure description. |
| `evaluate_sample_records` | Applies both rule sets to every row of the same sample and records both decisions with reasons. |
| `verify_sample_discrepancy` | Rebuilds the included sets, checks each supplied team query on the sample, and tries the smallest combinations of rule changes needed to flip each affected row. |

`agent_config.yaml` defines the ReAct agent, its tool access, and the `LANG_GRAPH_V2` workflow. If the agent ends its turn early, the graph completes the remaining checks and labels them `workflow_recovery`. A missing dashboard or version stops the comparison. Evaluation counts actual agent calls separately from the workflow's checks.

The verification step distinguishes two cases that a totals-only comparison misses. Different rules can leave every sample record unchanged. Equal totals can also hide different customer memberships. When two rules jointly determine a customer's inclusion, the report names both.

## Design tradeoffs

- **Three tools and one ReAct agent.** Finding and comparing versions share the same catalog, so one tool resolves all of that evidence. Evaluation and verification have distinct jobs. A second agent or supervisor would add model calls to an ordered workflow with three known steps.
- **Exact lookup by metric ID and version.** The descriptions carry version references. The Retrieval SDK would help a different version of this project discover relevant passages in a large, unlinked document collection. Similarity search could find a nearby version here and would still require an exact link check.
- **Deterministic calculation and verification.** Python applies the rules, independently checks the included sets, and tries rule changes against the affected records. The Evaluation SDK measures how the agent ran. Regression tests check correctness against known answers.
- **A small browser app and a local dataset.** The Service SDK provides a reusable endpoint, and a single HTML page renders the evidence. A database or hosted deployment would become useful with shared data access or many concurrent users.

[IAT conditional routing](https://iip.oraclecorp.com/docs/iat/v26.10.0/libraries/agent-sdk/how-to/build-conditional-routing/) · [IAT v26.10 release and compatibility notes](https://iip.oraclecorp.com/docs/iat/v26.10.0/overview/release_note/)

## Workshop walkthrough

| Finding to investigate | What to show |
|---|---|
| Finance vs Growth | Growth 10, Finance 6. Account eligibility explains the four additional trial accounts. Open the IAT workflow trace. |
| Growth vs Product | Growth 10, Product 3. `C002` requires both rule changes. `C005` is explained by the activity window alone. |
| Growth vs Growth Archive | Growth Archive's description says it counts trials, but its linked v1 excludes them. Growth Archive counts 6 and Growth counts 10. The sample calculation uses the linked versions and flags the conflict. |
| Finance vs Growth Archive | Both count 6. The scan still surfaces the Archive description conflict. |

```powershell
# Run the graph and inspect the evidence, trace and measured metrics.
.\.venv\Scripts\python.exe run_agent.py --json "Compare Finance and Growth."

# Run the automated checks without Ollama.
.\.venv\Scripts\python.exe -m unittest -v

# Check the calculation directly without a model.
.\.venv\Scripts\python.exe compare_metrics.py finance growth
```

Use `--data-dir <directory>` with `run_agent.py` to compare another set of the three source files.

## Input files

- `data/dashboard_measures.json` stores what each dashboard says it counts, its linked version, and the simulated team position and query filters. Open **Evidence and workflow** to see the generated SQL the verification step ran on the sample.
- `data/metric_definitions.json` stores distinct rule versions for the same KPI. Each version records when it takes effect, which account types qualify, and the inclusive activity window.
- `data/sample_customers.csv` holds one row per customer with an account type and a last activity date in `YYYY-MM-DD` format.

The description check supports wording such as “Count paid and trial customers whose last activity was 30 days ago or less.” Other wording is displayed and marked unverified. The report applies the linked definitions to the supplied records. Confirming live dashboard totals requires the live queries and data.

The v26.10 release notes specify Agent 2.6.x alongside Ingestion 3.0.6 for a shared environment. The workspace uses Agent 2.6.3 and pins all four SDKs in `requirements.txt`.
