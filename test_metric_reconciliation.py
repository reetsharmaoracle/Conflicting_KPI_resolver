import json
import shutil
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

import yaml
from fastapi.testclient import TestClient
from iat_agent.interfaces.interfaces import ConfigCrate, InputCrate
from iat_agent.lambdas.lambda_type import LambdaFunction
from iat_agent.pipelines.pipeline import IATAgentPipeline
from langchain_core.messages import HumanMessage

from metric_evidence import (
    DATA_DIR,
    DEFINITIONS_FILE,
    MEASURES_FILE,
    SAMPLE_FILE,
    EvidenceError,
    compare_effective_definitions,
    compare_pair,
    evaluate_sample,
    resolve_measures,
    scan_discrepancies,
    verify_discrepancy,
)
from metric_tool import (
    EvaluateSampleRecords,
    ResolveMetricEvidence,
    VerifySampleDiscrepancy,
)
from reconciliation_workflow import (
    STEPS,
    CompleteChecks,
    PublishReport,
    ReconciliationRun,
    RouteReport,
)
from run_agent import LocalTrace, ingest_sources


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        for source in DATA_DIR.iterdir():
            shutil.copyfile(source, self.data / source.name)

    def edit_json(self, name, edit):
        path = self.data / name
        value = json.loads(path.read_text(encoding="utf-8"))
        edit(value)
        path.write_text(json.dumps(value), encoding="utf-8")

    def write_sample(self, records):
        (self.data / SAMPLE_FILE).write_text(
            "customer_id,account_type,days_since_last_activity\n" + records, encoding="utf-8"
        )

    def test_original_gap_and_inclusive_boundary(self):
        report = compare_pair("finance", "growth", self.data)
        self.assertEqual(report["sample_totals"], {"left": 6, "right": 10})
        self.assertEqual(len(report["records"]), 15)
        self.assertEqual(report["delta_right_minus_left"], 4)
        self.assertEqual(report["only_right_ids"], ["C002", "C007", "C012", "C015"])
        self.assertIn("paying customers", report["left_dashboard"]["measure_meaning"])
        self.assertIn("30 days", report["left_dashboard"]["description"])
        self.assertIn("including people on a trial", report["right_dashboard"]["measure_meaning"])
        self.assertEqual(report["query_checks"]["left"]["sample_count"], 6)
        self.assertEqual(report["query_checks"]["right"]["sample_count"], 10)
        self.assertTrue(all(check["matches_version"] for check in report["query_checks"].values()))
        for change in report["attribution"]:
            self.assertEqual(change["minimal_rule_changes"], [["allowed_account_types"]])
        rows = {record["customer_id"]: record for record in report["records"]}
        self.assertTrue(rows["C005"]["left"]["included"])
        self.assertFalse(rows["C004"]["right"]["included"])
        self.assertEqual(rows["C002"]["source_line"], 3)

    def test_joint_and_single_rule_causes(self):
        report = compare_pair("growth", "product", self.data)
        self.assertEqual(report["sample_totals"], {"left": 10, "right": 3})
        causes = {
            row["customer_id"]: row["minimal_rule_changes"] for row in report["attribution"]
        }
        self.assertEqual(causes["C002"], [["allowed_account_types", "activity_window_days"]])
        self.assertEqual(causes["C005"], [["activity_window_days"]])
        self.assertEqual(causes["C007"], [["allowed_account_types"]])
        self.assertNotIn("C008", causes)

    def test_document_conflict_preserves_versions_as_calculation_basis(self):
        report = compare_pair("growth", "growth_archive", self.data)
        self.assertEqual(report["description_cautions"], ["right"])
        check = report["right_dashboard"]["description_check"]
        self.assertEqual(check["status"], "conflict")
        self.assertEqual(check["differences"]["allowed_account_types"]["version"], ["paid"])
        self.assertEqual(report["sample_totals"], {"left": 10, "right": 6})

    def test_team_query_can_conflict_with_its_linked_definition(self):
        self.edit_json(
            MEASURES_FILE,
            lambda measures: measures["growth"]["query_rules"].update(allowed_account_types=["paid"]),
        )
        report = compare_pair("growth", "finance", self.data)
        self.assertEqual(report["sample_totals"]["left"], 10)
        check = report["query_checks"]["left"]
        self.assertFalse(check["matches_version"])
        self.assertEqual(check["sample_count"], 6)
        self.assertEqual(check["only_version_ids"], ["C002", "C007", "C012", "C015"])

    def test_rule_history_applies_the_revision_in_force_on_each_date(self):
        dates = date(2026, 11, 30), date(2026, 12, 7)
        comparison = compare_effective_definitions(self.data, dates)
        report = verify_discrepancy(comparison, evaluate_sample(self.data, comparison))
        self.assertEqual(report["left_dashboard"]["version"], "v1")
        self.assertEqual(report["right_dashboard"]["version"], "v2")
        self.assertEqual(report["sample_totals"], {"left": 5, "right": 10})
        self.assertEqual(report["description_cautions"], [])
        rows = {record["customer_id"]: record for record in report["records"]}
        self.assertEqual(rows["C002"]["left"]["days_inactive"], 1)
        self.assertFalse(rows["C002"]["left"]["included"])
        self.assertEqual(rows["C002"]["right"]["days_inactive"], 8)
        self.assertTrue(rows["C002"]["right"]["included"])
        self.assertIsNone(rows["C001"]["left"]["days_inactive"])
        self.assertTrue(rows["C011"]["left"]["included"])
        self.assertFalse(rows["C011"]["right"]["included"])
        causes = {entry["customer_id"]: entry["minimal_rule_changes"] for entry in report["attribution"]}
        self.assertEqual(causes["C002"], [["allowed_account_types"]])
        self.assertEqual(causes["C011"], [["activity_timing"]])

    def test_activity_date_drives_both_dashboard_and_historical_totals(self):
        sample = self.data / SAMPLE_FILE
        text = sample.read_text(encoding="utf-8")
        sample.write_text(text.replace("C002,trial,2026-11-29", "C002,trial,2026-11-01"), encoding="utf-8")

        pair = compare_pair("finance", "growth", self.data)
        self.assertEqual(pair["sample_totals"], {"left": 6, "right": 9})
        self.assertEqual(pair["query_checks"]["right"]["sample_count"], 9)
        scan = scan_discrepancies(self.data)
        finding = next(finding for finding in scan["findings"] if finding["ids"] == ["finance", "growth"])
        self.assertEqual(finding["totals"], [6, 9])

        dates = date(2026, 11, 30), date(2026, 12, 7)
        comparison = compare_effective_definitions(self.data, dates)
        history = verify_discrepancy(comparison, evaluate_sample(self.data, comparison))
        self.assertEqual(history["sample_totals"]["right"], pair["sample_totals"]["right"])
        self.assertNotIn("C002", history["only_right_ids"])

    def test_version_changes_on_the_effective_date(self):
        comparison = compare_effective_definitions(self.data, (date(2026, 12, 13), date(2026, 12, 14)))
        self.assertEqual(comparison["left_dashboard"]["version"], "v2")
        self.assertEqual(comparison["right_dashboard"]["version"], "v3")
        with self.assertRaisesRegex(EvidenceError, "No Active Customers version was in force"):
            compare_effective_definitions(self.data, (date(2026, 11, 29), date(2026, 12, 7)))

    def test_scan_finds_count_gaps_and_conflicts_with_equal_totals(self):
        scan = scan_discrepancies(self.data)
        self.assertEqual(scan["dashboard_count"], 4)
        self.assertEqual(scan["checked_pairs"], 6)
        self.assertEqual(scan["blocked"], [])
        by_pair = {tuple(finding["ids"]): finding for finding in scan["findings"]}
        paid_and_trials = by_pair["finance", "growth"]
        self.assertEqual(paid_and_trials["totals"], [6, 10])
        self.assertEqual(paid_and_trials["changed_customers"], 4)
        equal_totals = by_pair["finance", "growth_archive"]
        self.assertEqual(equal_totals["totals"], [6, 6])
        self.assertEqual(equal_totals["categories"], ["Measure description needs review"])

    def test_scan_skips_agreeing_pairs_and_lists_blocked_pairs(self):
        def change_measures(measures):
            measures["growth_archive"]["description"] = measures["finance"]["description"]
            measures["product"]["version"] = "missing"
        self.edit_json(MEASURES_FILE, change_measures)
        scan = scan_discrepancies(self.data)
        self.assertEqual(scan["checked_pairs"], 3)
        self.assertEqual(len(scan["blocked"]), 3)
        self.assertNotIn(["finance", "growth_archive"], [finding["ids"] for finding in scan["findings"]])

    def test_unsupported_description_is_explicitly_unverified(self):
        self.edit_json(MEASURES_FILE, lambda measures: measures["finance"].update(description="Our usual criteria."))
        report = compare_pair("finance", "growth", self.data)
        self.assertEqual(report["left_dashboard"]["description_check"]["status"], "unverified")

    def test_equal_totals_can_hide_different_members(self):
        self.edit_json(
            DEFINITIONS_FILE,
            lambda metrics: metrics["active_customers"]["v2"].update(allowed_account_types=["trial"]),
        )
        self.write_sample("A,paid,5\nB,trial,8\n")
        report = compare_pair("finance", "growth", self.data)
        self.assertEqual(report["sample_totals"], {"left": 1, "right": 1})
        self.assertEqual(report["finding"], "membership_changed")
        self.assertEqual(report["only_left_ids"], ["A"])
        self.assertEqual(report["only_right_ids"], ["B"])

    def test_a_rule_difference_can_have_no_sample_effect(self):
        self.write_sample("A,paid,5\nB,trial,35\n")
        report = compare_pair("finance", "growth", self.data)
        self.assertEqual(report["finding"], "no_sample_effect")
        self.assertEqual(report["attribution"], [])

    def test_missing_version_and_duplicate_records_are_blockers(self):
        self.edit_json(MEASURES_FILE, lambda measures: measures["finance"].update(version="v9"))
        with self.assertRaisesRegex(EvidenceError, "v9") as missing:
            compare_pair("finance", "growth", self.data)
        self.assertEqual(missing.exception.status, "missing_evidence")
        self.write_sample("A,paid,5\nA,trial,8\n")
        with self.assertRaisesRegex(EvidenceError, "Duplicate customer") as invalid:
            compare_pair("product", "growth", self.data)
        self.assertEqual(invalid.exception.status, "invalid_evidence")

    def test_verification_catches_incorrect_row_decisions(self):
        report = compare_pair("finance", "growth", self.data)
        report["records"][0]["left"]["included"] = False
        with self.assertRaisesRegex(EvidenceError, "independent filter check"):
            verify_discrepancy(report, report["records"])

    def test_resolver_handles_overlapping_names_and_asks_for_pair(self):
        measures = resolve_measures(self.data, question="Compare Growth Archive with Growth.")
        self.assertEqual([measure["id"] for measure in measures], ["growth_archive", "growth"])
        with self.assertRaisesRegex(EvidenceError, "Name two different dashboards"):
            resolve_measures(self.data, question="Compare Finance.")


class WorkflowTests(unittest.TestCase):
    def test_tool_order_trace_and_missing_steps(self):
        request = ReconciliationRun("Compare Finance with Growth.", DATA_DIR)
        self.assertEqual(RouteReport(config=request)({}), "complete")
        self.assertEqual(VerifySampleDiscrepancy(config=request)()["status"], "prerequisite_required")
        self.assertEqual(ResolveMetricEvidence(config=request)()["status"], "ok")
        self.assertEqual(RouteReport(config=request)({}), "complete")
        self.assertEqual(EvaluateSampleRecords(config=request)()["status"], "ok")
        CompleteChecks(config=request)({})
        report = PublishReport(config=request)({})["report"]
        self.assertEqual(report["status"], "verified")
        self.assertEqual([entry["tool"] for entry in report["workflow_trace"]], list(STEPS))
        self.assertEqual(report["workflow_trace"][-1]["via"], "workflow_recovery")

    def test_missing_dashboard_stops_the_analysis(self):
        request = ReconciliationRun("Compare Finance with Sales.", DATA_DIR)
        CompleteChecks(config=request)({})
        self.assertEqual(RouteReport(config=request)({}), "publish")
        report = PublishReport(config=request)({})["report"]
        self.assertEqual(report["status"], "clarification_required")
        self.assertEqual(len(report["workflow_trace"]), 1)
        self.assertNotIn("evidence", report)


class AgentWithoutToolCalls(LambdaFunction):
    def __call__(self, state: dict) -> dict:
        return {}


class IATGraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_native_graph_recovers_when_the_agent_finishes_early(self):
        config_path = Path(__file__).with_name("agent_config.yaml")
        settings = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        for name in tuple(settings["agents"]):
            settings["lambdas"][name] = {
                "name": name,
                "description": "Simulates an agent that completes its turn without using tools.",
                "lambda_class": AgentWithoutToolCalls,
                "lambda_schema": {"members_annotations": {"state": "typing.TypedDict"}},
            }
        for section in ("agents", "llms", "prompts"):
            settings[section] = {}
        config = ConfigCrate(**settings)
        question = "Compare Finance and Growth."
        snapshot = await ingest_sources(DATA_DIR)
        self.assertEqual(set(snapshot.documents), {DEFINITIONS_FILE, MEASURES_FILE, SAMPLE_FILE})
        request = ReconciliationRun(question, snapshot)
        for node in config.lambdas.values():
            node.config = request
        pipeline = await IATAgentPipeline.instantiate(config)
        result = await pipeline.lowcode_pipeline_async(
            pipeline_input=InputCrate(pipeline_placeholders={"messages": [HumanMessage(content=question)]}),
            predefined_runtime_graph_label="metric_graph",
        )
        report = result.output["report"]
        self.assertEqual(report["status"], "verified")
        self.assertEqual([entry["tool"] for entry in report["workflow_trace"]], list(STEPS))
        self.assertEqual({entry["via"] for entry in report["workflow_trace"]}, {"workflow_recovery"})

    async def test_ingestion_snapshot_keeps_original_sources_for_a_run(self):
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            for source in DATA_DIR.iterdir():
                shutil.copyfile(source, data / source.name)
            snapshot = await ingest_sources(data)
            (data / SAMPLE_FILE).write_text("changed after ingestion", encoding="utf-8")
            report = compare_pair("finance", "growth", snapshot)
        self.assertEqual(report["sample_totals"], {"left": 6, "right": 10})


class EvaluationTests(unittest.TestCase):
    def test_evaluation_counts_agent_calls_and_excludes_workflow_recovery(self):
        trace = LocalTrace()
        trace.on_tool_start({"name": "resolve_metric_evidence"}, "", run_id="abc")
        trace.on_tool_end({}, run_id="abc")
        metrics = trace.summarize(1234)
        self.assertEqual(metrics["tool_calls"], 1)
        self.assertEqual(metrics["llm_calls"], 0)
        self.assertEqual(metrics["elapsed_ms"], 1234)


class ServiceTests(unittest.TestCase):
    def test_browser_and_chat_route(self):
        from app import app

        clarification = {"status": "clarification_required", "message": "Name two dashboards.", "workflow_trace": []}
        with TestClient(app) as client, patch("app.reconcile", return_value=clarification) as reconcile:
            page = client.get("/")
            self.assertEqual(page.status_code, 200)
            self.assertIn("Find discrepancies", page.text)
            self.assertIn("Versioned metric definitions", page.text)
            self.assertIn("Dashboard measure descriptions", page.text)
            self.assertIn("Exact rule and included sample records", page.text)
            self.assertNotIn("<textarea", page.text)
            scan = client.post("/scan", json={})
            self.assertEqual(scan.status_code, 200)
            self.assertEqual(scan.json()["scan"]["checked_pairs"], 6)
            self.assertEqual(client.post("/chat", json={"message": "  "}).status_code, 422)
            response = client.post("/chat", json={"message": " Compare Finance. "})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()["report"], clarification)
            reconcile.assert_awaited_once_with("Compare Finance.")
            reconcile.reset_mock()
            response = client.post("/chat", json={"dashboards": ["growth", "finance"]})
            self.assertEqual(response.status_code, 200)
            reconcile.assert_awaited_once_with(
                "Investigate the selected dashboard discrepancy.", pair=("growth", "finance")
            )
            self.assertEqual(client.post("/chat", json={"dashboards": ["growth", "growth"]}).status_code, 422)
            reconcile.reset_mock()
            response = client.post("/chat", json={"report_dates": ["2026-11-30", "2026-12-07"]})
            self.assertEqual(response.status_code, 200)
            reconcile.assert_awaited_once_with(
                "Compare the KPI rules in force on the selected dates.",
                dates=(date(2026, 11, 30), date(2026, 12, 7)),
            )
            response = client.post("/chat", json={"report_dates": ["2026-12-07", "2026-11-30"]})
            self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
