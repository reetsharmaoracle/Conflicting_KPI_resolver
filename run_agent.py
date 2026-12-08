import argparse
import asyncio
import json
import logging
import os
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import yaml
from iat_agent.interfaces.interfaces import ConfigCrate, InputCrate
from iat_agent.pipelines.pipeline import IATAgentPipeline
from iat_evaluation.evaluators_hub.agent_metrics import AgentMetrics
from iat_evaluation.interfaces.agents import AgentConfig
from iat_rag_ingestion.components.loaders.method.local_loader import LocalStorageLoader
from iat_rag_ingestion.config.config_manager import LocalStorageConfig
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage

from compare_metrics import format_comparison
from metric_evidence import DATA_DIR, SOURCE_FILES, EvidenceSnapshot
from reconciliation_workflow import ReconciliationRun


async def ingest_sources(data_dir):
    """Load one request's original files with IAT's local ingestion connector."""
    config = LocalStorageConfig(type="LocalStorage", directory_path=str(data_dir), file_extensions=[".json", ".csv"])
    try:
        loader = LocalStorageLoader(config)
    except (FileNotFoundError, NotADirectoryError):
        return EvidenceSnapshot({})

    async def load(filename):
        try:
            document = await loader.load(data_dir / filename)
        except FileNotFoundError:
            return None
        return document.metadata["filename"], document.content

    documents = await asyncio.gather(*(load(filename) for filename in SOURCE_FILES))
    return EvidenceSnapshot(dict(item for item in documents if item is not None))


class LocalTrace(BaseCallbackHandler):
    """Adapt local model and tool events to the Evaluation SDK's span format."""

    run_inline = True

    def __init__(self):
        self.pending = {}
        self.spans = []

    def on_chat_model_start(self, serialized, messages, *, run_id, **kwargs):
        self.pending[run_id] = (perf_counter(), "llm")

    def on_llm_end(self, response, *, run_id, **kwargs):
        if run_id not in self.pending:
            return
        start, name = self.pending.pop(run_id)
        usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        for generations in response.generations:
            if not generations:
                continue
            message = getattr(generations[0], "message", None)
            for key, value in (getattr(message, "usage_metadata", None) or {}).items():
                if key in usage:
                    usage[key] += value
        self.spans.append({"operationName": name, "tags": {
            "langsmith.span.kind": "llm",
            "gen_ai.operation.name": "chat",
            "OtherSpanDuration": f"{(perf_counter() - start) * 1000:.3f}",
            **{f"gen_ai.usage.{key}": value for key, value in usage.items()},
        }})

    def on_tool_start(self, serialized, input_str, *, run_id, **kwargs):
        name = (serialized or {}).get("name") or kwargs.get("name") or "tool"
        self.pending[run_id] = (perf_counter(), name)

    def on_tool_end(self, output, *, run_id, **kwargs):
        self.finish_tool(run_id, getattr(output, "status", "success"))

    def on_tool_error(self, error, *, run_id, **kwargs):
        self.finish_tool(run_id, "error")

    def finish_tool(self, run_id, status):
        if run_id not in self.pending:
            return
        start, name = self.pending.pop(run_id)
        self.spans.append({"operationName": name, "tags": {
            "langsmith.span.kind": "tool",
            "gen_ai.operation.name": "execute_tool",
            "gen_ai.completion": "",
            "tool.status": status,
            "OtherSpanDuration": f"{(perf_counter() - start) * 1000:.3f}",
        }})

    def summarize(self, elapsed_ms):
        config = AgentConfig(
            agent_metrics=[
                {"name": name, "switch": True}
                for name in ("tool_calls", "no_of_llm_calls", "processing_time", "token_usage")
            ],
            rag_metrics=None,
        )
        spans = {
            "root_spans": [{"operationName": "metric_graph", "tags": {"OtherSpanDuration": f"{elapsed_ms:.3f}"}}],
            "child_spans": self.spans,
        }
        logger = logging.getLogger("iat-evaluation")
        metrics = {
            item["metric_name"]: item["metric_values"]
            for item in AgentMetrics(spans, config, logger).calculate_metrics()
        }
        return {
            "tool_calls": metrics["tool_calls"]["no_of_tool_calls"],
            "llm_calls": metrics["no_of_llm_calls"],
            "elapsed_ms": metrics["processing_time"]["agent_processing_time"],
            "token_usage": metrics["token_usage"],
        }


async def reconcile(question, data_dir=DATA_DIR, *, pair=None, dates=None):
    snapshot = await ingest_sources(data_dir)
    config_path = Path(__file__).with_name("agent_config.yaml")
    settings = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    model_override = os.getenv("IAT_METRICS_MODEL")
    if model_override:
        settings["llms"]["local_model"]["model_id"] = model_override
    config = ConfigCrate(**settings)
    session = ReconciliationRun(question, snapshot, pair=pair, dates=dates)
    for node in config.lambdas.values():
        node.config = session
    pipeline = await IATAgentPipeline.instantiate(config)
    logging.getLogger("iat-agent").setLevel(logging.WARNING)
    trace = LocalTrace()
    started = perf_counter()
    result = await pipeline.lowcode_pipeline_async(
        pipeline_input=InputCrate(
            pipeline_placeholders={"messages": [HumanMessage(content=question, id=uuid4().hex)]},
        ),
        predefined_runtime_graph_label="metric_graph",
        framework_config={"recursion_limit": 16, "callbacks": [trace]},
    )
    return {
        **result.output["report"],
        "ingested_sources": list(snapshot.documents),
        "run_metrics": trace.summarize((perf_counter() - started) * 1000),
    }


def format_report(report):
    if "evidence" in report:
        body = format_comparison(report["evidence"])
    else:
        body = report["message"]
    trace = [
        f"{index}. {entry['tool']} [{entry['via']}] - {entry['status']}"
        for index, entry in enumerate(report["workflow_trace"], start=1)
    ]
    metrics = report["run_metrics"]
    evaluation = f"IAT Evaluation measured {metrics['tool_calls']} tool calls and {metrics['llm_calls']} model calls in {metrics['elapsed_ms'] / 1000:.1f}s."
    return "\n".join([body, "", "IAT workflow trace", *trace, evaluation])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Ask the IAT metric comparison assistant a question.")
    parser.add_argument("question", nargs="?", default="Why do Finance and Growth show different active customer counts?")
    parser.add_argument("--data-dir", type=Path, default=DATA_DIR, help="Directory containing the three input files.")
    parser.add_argument("--json", action="store_true", help="Emit the verified report and workflow trace as JSON.")
    args = parser.parse_args()
    try:
        report = asyncio.run(reconcile(args.question, args.data_dir))
    except Exception as error:
        parser.exit(1, f"IAT comparison failed: {error}\n")
    print(json.dumps(report, indent=2) if args.json else format_report(report))
    if "evidence" not in report:
        raise SystemExit(2)
