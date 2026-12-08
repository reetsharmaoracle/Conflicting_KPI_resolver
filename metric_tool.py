from iat_agent.lambdas.lambda_type import LambdaFunction


class ResolveMetricEvidence(LambdaFunction):
    def __call__(self) -> dict:
        return self.config.execute("resolve_metric_evidence", "metric_agent")


class EvaluateSampleRecords(LambdaFunction):
    def __call__(self) -> dict:
        return self.config.execute("evaluate_sample_records", "metric_agent")


class VerifySampleDiscrepancy(LambdaFunction):
    def __call__(self) -> dict:
        return self.config.execute("verify_sample_discrepancy", "metric_agent")
