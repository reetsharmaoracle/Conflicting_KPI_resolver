from threading import RLock

from iat_agent.lambdas.lambda_type import LambdaFunction

from metric_evidence import (
    EvidenceError,
    compare_definitions,
    compare_effective_definitions,
    evaluate_sample,
    resolve_measures,
    verify_discrepancy,
)


STEPS = (
    "resolve_metric_evidence",
    "evaluate_sample_records",
    "verify_sample_discrepancy",
)


class ReconciliationRun:
    """One request's evidence, shared only by the nodes and tools for that run."""

    def __init__(self, question, data_dir, pair=None, dates=None):
        self.question = question
        self.pair = pair
        self.dates = dates
        self.data_dir = data_dir
        self.trace = []
        self.error = None
        self.definitions = None
        self.records = None
        self.evidence = None
        self.receipts = {}
        self.lock = RLock()

    def execute(self, step, via):
        with self.lock:
            if step in self.receipts:
                return self.receipts[step]
            if self.error is not None:
                return self.error
            expected = STEPS[len(self.receipts)]
            if step != expected:
                return {"status": "prerequisite_required", "next_tool": expected}
            try:
                receipt = getattr(self, step)()
            except EvidenceError as error:
                self.error = {"status": error.status, "message": str(error)}
                self.trace.append({"tool": step, "via": via, "status": error.status})
                return self.error
            self.receipts[step] = {"status": "ok", **receipt}
            if len(self.receipts) < len(STEPS):
                self.receipts[step]["next_tool"] = STEPS[len(self.receipts)]
            self.trace.append({"tool": step, "via": via, "status": "ok"})
            return self.receipts[step]

    def resolve_metric_evidence(self):
        if self.dates is not None:
            self.definitions = compare_effective_definitions(self.data_dir, self.dates)
        else:
            measures = resolve_measures(self.data_dir, question=self.question, pair=self.pair)
            self.definitions = compare_definitions(self.data_dir, measures)
        return {
            "rule_differences": self.definitions["rule_differences"],
            "description_checks": {
                side: self.definitions[f"{side}_dashboard"]["description_check"]["status"]
                for side in ("left", "right")
            },
        }

    def evaluate_sample_records(self):
        self.records = evaluate_sample(self.data_dir, self.definitions)
        return {"sample_size": len(self.records)}

    def verify_sample_discrepancy(self):
        self.evidence = verify_discrepancy(self.definitions, self.records)
        return {
            key: self.evidence[key]
            for key in ("finding", "sample_totals", "delta_right_minus_left", "attribution", "description_cautions")
        }


class RouteReport(LambdaFunction):
    def __call__(self, state: dict) -> str:
        return "publish" if self.config.error or self.config.evidence else "complete"


class CompleteChecks(LambdaFunction):
    def __call__(self, state: dict) -> dict:
        for step in STEPS:
            self.config.execute(step, "workflow_recovery")
        return {}


class PublishReport(LambdaFunction):
    def __call__(self, state: dict) -> dict:
        run = self.config
        if run.error:
            report = run.error
        elif run.evidence:
            query_conflict = any(not check["matches_version"] for check in run.evidence["query_checks"].values())
            status = "verified_with_cautions" if run.evidence["description_cautions"] or query_conflict else "verified"
            report = {"status": status, "evidence": run.evidence}
        else:
            report = {"status": "verification_failed", "message": "The required evidence checks did not finish."}
        return {"report": {**report, "workflow_trace": run.trace}}
