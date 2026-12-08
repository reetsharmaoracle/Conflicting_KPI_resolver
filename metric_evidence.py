import csv
import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from io import StringIO
from itertools import combinations
from pathlib import Path


DATA_DIR = Path(__file__).resolve().parent / "data"
MEASURES_FILE = "dashboard_measures.json"
DEFINITIONS_FILE = "metric_definitions.json"
SAMPLE_FILE = "sample_customers.csv"
SAMPLE_REPORT_DATE = date(2026, 12, 7)
SOURCE_FILES = (MEASURES_FILE, DEFINITIONS_FILE, SAMPLE_FILE)
RULES = ("allowed_account_types", "activity_window_days")
SIDES = ("left", "right")
RULE_NAMES = {
    "allowed_account_types": "account eligibility",
    "activity_window_days": "activity window",
    "activity_timing": "activity timing",
}


class EvidenceError(ValueError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class EvidenceSnapshot:
    documents: dict[str, bytes]


def read_source(data_dir, filename):
    if isinstance(data_dir, EvidenceSnapshot):
        if filename not in data_dir.documents:
            raise FileNotFoundError(filename)
        return data_dir.documents[filename].decode("utf-8-sig")
    return (data_dir / filename).read_bytes().decode("utf-8-sig")


def read_catalog(data_dir, filename):
    try:
        data = json.loads(read_source(data_dir, filename))
    except FileNotFoundError as error:
        raise EvidenceError("missing_evidence", f"Missing source file {filename}.") from error
    except (OSError, ValueError) as error:
        raise EvidenceError("invalid_evidence", f"Could not read {filename}. {error}") from error
    if not isinstance(data, dict) or not data:
        raise EvidenceError("invalid_evidence", f"{filename} needs a nonempty JSON object.")
    return data


def read_measures(data_dir):
    catalog = read_catalog(data_dir, MEASURES_FILE)
    for key, measure in catalog.items():
        if not isinstance(measure, dict) or not all(
            isinstance(measure.get(field), str) and measure[field].strip()
            for field in ("name", "measure", "metric_id", "description")
        ):
            raise EvidenceError("invalid_evidence", f"{MEASURES_FILE} has invalid metadata for {key}.")
        if "measure_meaning" in measure and (
            not isinstance(measure["measure_meaning"], str) or not measure["measure_meaning"].strip()
        ):
            raise EvidenceError("invalid_evidence", f"{MEASURES_FILE} needs a measure meaning for {key}.")

    return catalog


def resolve_measures(data_dir, question=None, pair=None):
    catalog = read_measures(data_dir)
    if pair is None:
        matches = []
        for key, measure in catalog.items():
            for label in {key, measure["name"]}:
                pattern = rf"(?<!\w){re.escape(label)}(?!\w)"
                for match in re.finditer(pattern, question, re.IGNORECASE):
                    matches.append((match.start(), match.end(), key))
        # Prefer complete names when one dashboard's name contains another.
        pair = []
        end_of_name = -1
        by_position = sorted(matches, key=lambda match: (match[0], -match[1]))
        for start, end, key in by_position:
            if start >= end_of_name:
                end_of_name = end
                if key not in pair:
                    pair.append(key)

    if len(pair) != 2 or pair[0] == pair[1] or any(key not in catalog for key in pair):
        names = ", ".join(measure["name"] for measure in catalog.values())
        raise EvidenceError("clarification_required", f"Name two different dashboards to compare. Available dashboards are {names}.")

    left, right = (
        {**catalog[key], "id": key, "source": f"{MEASURES_FILE} [{key}]"}
        for key in pair
    )
    if left["metric_id"] != right["metric_id"]:
        raise EvidenceError(
            "incompatible_metrics",
            f"{left['name']} and {right['name']} reference different metrics.",
        )
    return left, right


def normalize_rules(raw, source):
    if not isinstance(raw, dict) or set(raw) != set(RULES):
        raise EvidenceError(
            "invalid_evidence",
            f"{source} must supply account eligibility and activity window as supported rule fields.",
        )
    allowed = raw["allowed_account_types"]
    days = raw["activity_window_days"]
    if (
        not isinstance(allowed, list)
        or not all(isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_-]*", value.strip().casefold())
                   for value in allowed)
        or type(days) is not int
        or days < 0
    ):
        raise EvidenceError("invalid_evidence", f"{source} contains invalid account types or activity days.")
    return {
        "allowed_account_types": sorted({value.strip().casefold() for value in allowed}),
        "activity_window_days": days,
    }


def description_check(description, rules):
    account = r"[a-z][a-z0-9_-]*"
    account_list = rf"{account}(?:(?:,\s*(?:and\s+)?|\s+and\s+){account})*"
    pattern = (
        rf"count\s+(?P<types>{account_list})\s+customers\s+whose last activity was\s+"
        r"(?P<days>\d+)\s+days? ago or less\.?"
    )
    match = re.fullmatch(pattern, " ".join(description.casefold().split()))
    if match is None:
        return {"status": "unverified", "differences": {}}
    accounts = re.split(r",\s*(?:and\s+)?|\s+and\s+", match["types"])
    if any(value in {"all", "any", "active", "and", "not", "only"} for value in accounts):
        return {"status": "unverified", "differences": {}}
    described = {
        "allowed_account_types": sorted(set(accounts)),
        "activity_window_days": int(match["days"]),
    }
    differences = {
        key: {"description": described[key], "version": rules[key]}
        for key in RULES if described[key] != rules[key]
    }
    return {"status": "conflict" if differences else "matches", "differences": differences}


def compare_definitions(data_dir, measures):
    definitions = read_catalog(data_dir, DEFINITIONS_FILE)
    resolved = []
    for measure in measures:
        metric = measure["metric_id"]
        version = measure.get("version")
        versions = definitions.get(metric)
        if not isinstance(version, str) or not isinstance(versions, dict) or version not in versions:
            raise EvidenceError(
                "missing_evidence",
                f"{measure['name']} has no available definition for {metric} version {version!r}.",
            )
        source = f"{DEFINITIONS_FILE} [{metric}/{version}]"
        definition = versions[version]
        rule_fields = {key: value for key, value in definition.items()
                       if key != "effective_from"} if isinstance(definition, dict) else definition
        rules = normalize_rules(rule_fields, source)
        query_rules = (normalize_rules(measure["query_rules"], f"{measure['source']} team query")
                       if "query_rules" in measure else None)
        resolved.append({
            **measure,
            "definition_source": source,
            "effective_from": definition.get("effective_from"),
            "rules": rules,
            "query_rules": query_rules,
            "description_check": (description_check(measure["description"], rules)
                                  if "description" in measure else {"status": "not_applicable", "differences": {}}),
        })
    left, right = resolved
    return {
        "left_dashboard": left,
        "right_dashboard": right,
        "rule_differences": {
            rule: {"left": left["rules"][rule], "right": right["rules"][rule]}
            for rule in RULES if left["rules"][rule] != right["rules"][rule]
        },
    }


def compare_effective_definitions(data_dir, dates):
    metric = "active_customers"
    if dates[0] >= dates[1]:
        raise EvidenceError("invalid_evidence", "The earlier report date must come before the later one.")
    versions = read_catalog(data_dir, DEFINITIONS_FILE).get(metric, {})
    if not isinstance(versions, dict) or not versions:
        raise EvidenceError("missing_evidence", "No versions are available for Active Customers.")
    by_date = {}
    for version, definition in versions.items():
        try:
            effective = date.fromisoformat(definition["effective_from"])
        except (KeyError, TypeError, ValueError) as error:
            raise EvidenceError("invalid_evidence", f"Active Customers {version} needs a valid effective date.") from error
        if effective in by_date:
            raise EvidenceError("invalid_evidence", f"Two Active Customers versions start on {effective}.")
        by_date[effective] = version

    measures = []
    for label, report_date in zip(("Earlier report", "Later report"), dates):
        applicable = [effective for effective in by_date if effective <= report_date]
        if not applicable:
            raise EvidenceError("missing_evidence", f"No Active Customers version was in force on {report_date}.")
        version = by_date[max(applicable)]
        measures.append({
            "name": label,
            "measure": "Active Customers",
            "metric_id": metric,
            "version": version,
            "report_date": report_date.isoformat(),
        })
    return {**compare_definitions(data_dir, measures), "comparison_mode": "history"}


def evaluate_customer(account_type, days, rules):
    reasons = []
    if account_type not in rules["allowed_account_types"]:
        reasons.append(f"{account_type} accounts are excluded")
    if days is None:
        reasons.append("no recorded activity by the report date")
    elif days > rules["activity_window_days"]:
        reasons.append(f"outside the {rules['activity_window_days']}-day window")
    return {"included": not reasons, "reason": ", ".join(reasons) or "eligible account and activity"}


def days_since_activity(report_date, activity_date):
    if activity_date > report_date:
        return None
    return (report_date - activity_date).days


def evaluate_sample(data_dir, comparison):
    left = comparison["left_dashboard"]["rules"]
    right = comparison["right_dashboard"]["rules"]
    report_dates = ()
    if comparison.get("comparison_mode") == "history":
        report_dates = tuple(date.fromisoformat(comparison[f"{side}_dashboard"]["report_date"]) for side in SIDES)
    seen = set()
    records = []
    try:
        with StringIO(read_source(data_dir, SAMPLE_FILE), newline="") as sample:
            rows = csv.DictReader(sample, strict=True)
            fields = set(rows.fieldnames or ())
            has_activity_dates = "last_activity_date" in fields
            activity_column = "last_activity_date" if report_dates or has_activity_dates else "days_since_last_activity"
            if not {"customer_id", "account_type", activity_column}.issubset(fields):
                raise EvidenceError("invalid_evidence", f"{SAMPLE_FILE} requires customer_id, account_type, and {activity_column}.")
            for row in rows:
                line = rows.line_num
                customer_id = (row["customer_id"] or "").strip()
                account = (row["account_type"] or "").strip().casefold()
                if not customer_id or not account or None in row:
                    raise EvidenceError("invalid_evidence", f"{SAMPLE_FILE} line {line} is invalid.")
                if customer_id in seen:
                    raise EvidenceError("invalid_evidence", f"Duplicate customer ID {customer_id!r} in {SAMPLE_FILE} line {line}.")
                seen.add(customer_id)
                last_activity_date = None
                if has_activity_dates:
                    try:
                        last_activity_date = date.fromisoformat(row["last_activity_date"])
                    except (TypeError, ValueError) as error:
                        raise EvidenceError("invalid_evidence", f"{SAMPLE_FILE} line {line} needs a valid activity date.") from error
                    days = days_since_activity(SAMPLE_REPORT_DATE, last_activity_date)
                    left_days = right_days = days
                    if report_dates:
                        left_days, right_days = (
                            days_since_activity(report_date, last_activity_date) for report_date in report_dates
                        )
                else:
                    # Older dashboard-only CSVs supplied whole days instead of dates.
                    try:
                        days = int(row["days_since_last_activity"])
                    except (TypeError, ValueError) as error:
                        raise EvidenceError("invalid_evidence", f"{SAMPLE_FILE} line {line} needs whole activity days.") from error
                    if days < 0:
                        raise EvidenceError("invalid_evidence", f"{SAMPLE_FILE} line {line} is invalid.")
                    left_days = right_days = days
                records.append({
                    "customer_id": customer_id,
                    "account_type": account,
                    "days_since_last_activity": days,
                    "source_line": line,
                    "last_activity_date": last_activity_date.isoformat() if last_activity_date else None,
                    "left": {**evaluate_customer(account, left_days, left), "days_inactive": left_days},
                    "right": {**evaluate_customer(account, right_days, right), "days_inactive": right_days},
                })
    except FileNotFoundError as error:
        raise EvidenceError("missing_evidence", f"Missing {SAMPLE_FILE}.") from error
    except (OSError, csv.Error, UnicodeError) as error:
        raise EvidenceError("invalid_evidence", f"Could not read {SAMPLE_FILE}. {error}") from error
    if not records:
        raise EvidenceError("missing_evidence", f"{SAMPLE_FILE} contains no customer records.")
    return records


def check_team_queries(comparison, records, included):
    dashboards = {side: comparison[f"{side}_dashboard"] for side in SIDES}
    queries = {side: dashboard["query_rules"] for side, dashboard in dashboards.items()
               if dashboard.get("query_rules") is not None}
    if not queries:
        return {}

    checks = {}
    with closing(sqlite3.connect(":memory:")) as database:
        database.execute(
            "CREATE TABLE sample_customers (customer_id TEXT, account_type TEXT, days_since_last_activity INTEGER)"
        )
        database.executemany(
            "INSERT INTO sample_customers VALUES (?, ?, ?)",
            ((row["customer_id"], row["account_type"], row["days_since_last_activity"]) for row in records),
        )
        for side, query_rules in queries.items():
            accounts = query_rules["allowed_account_types"]
            # The rule validator restricts account types to simple tokens and the
            # cutoff to an integer. The displayed statement is the one we run.
            values = ", ".join(f"'{account}'" for account in accounts) or "NULL"
            statement = (
                "SELECT customer_id\n"
                "FROM sample_customers\n"
                f"WHERE account_type IN ({values})\n"
                f"  AND days_since_last_activity <= {query_rules['activity_window_days']}"
            )
            query_ids = {customer_id for (customer_id,) in database.execute(statement)}
            version_rules = dashboards[side]["rules"]
            checks[side] = {
                "statement": statement,
                "sample_count": len(query_ids),
                "matches_version": query_rules == version_rules and query_ids == included[side],
                "only_query_ids": sorted(query_ids - included[side]),
                "only_version_ids": sorted(included[side] - query_ids),
            }
    return checks


def verify_discrepancy(comparison, records):
    left = comparison["left_dashboard"]["rules"]
    right = comparison["right_dashboard"]["rules"]
    changed_rules = tuple(comparison["rule_differences"])
    included = {}
    for side, rules in zip(SIDES, (left, right)):
        from_flags = {row["customer_id"] for row in records if row[side]["included"]}
        from_filters = {
            row["customer_id"] for row in records
            if row["account_type"] in rules["allowed_account_types"]
            and row[side]["days_inactive"] is not None
            and row[side]["days_inactive"] <= rules["activity_window_days"]
        }
        if from_flags != from_filters:
            raise EvidenceError("verification_failed", f"The {side} inclusion decisions fail an independent filter check.")
        included[side] = from_flags

    only_left = included["left"] - included["right"]
    only_right = included["right"] - included["left"]
    attribution = []
    for row in records:
        if row["left"]["included"] == row["right"]["included"]:
            continue
        # Start at the excluding rule set. A subset of changes to the including
        # rule set must make this record eligible. Keep all minimal subsets.
        from_side = "right" if row["left"]["included"] else "left"
        to_side = "left" if from_side == "right" else "right"
        starting = comparison[f"{from_side}_dashboard"]["rules"]
        target = comparison[f"{to_side}_dashboard"]["rules"]
        start_days = row[from_side]["days_inactive"]
        target_days = row[to_side]["days_inactive"]
        factors = changed_rules + (("activity_timing",) if start_days != target_days else ())
        minimal = []
        for size in range(1, len(factors) + 1):
            for subset in combinations(factors, size):
                if any(set(previous).issubset(subset) for previous in minimal):
                    continue
                mixed = {**starting, **{rule: target[rule] for rule in subset if rule in RULES}}
                days = target_days if "activity_timing" in subset else start_days
                decision = evaluate_customer(row["account_type"], days, mixed)
                if decision["included"]:
                    minimal.append(list(subset))
        if not minimal:
            raise EvidenceError("verification_failed", f"No changed rule explains {row['customer_id']}.")
        attribution.append({
            "customer_id": row["customer_id"],
            "included_by": to_side,
            "minimal_rule_changes": minimal,
        })

    cautions = [
        side for side in SIDES
        if comparison[f"{side}_dashboard"]["description_check"]["status"] in {"conflict", "unverified"}
    ]
    return {
        **comparison,
        "records": records,
        "sample_source": SAMPLE_FILE,
        "sample_totals": {side: len(included[side]) for side in SIDES},
        "delta_right_minus_left": len(only_right) - len(only_left),
        "only_left_ids": sorted(only_left),
        "only_right_ids": sorted(only_right),
        "changed_customer_ids": [item["customer_id"] for item in attribution],
        "attribution": attribution,
        "description_cautions": cautions,
        "query_checks": check_team_queries(comparison, records, included),
        "finding": "membership_changed" if attribution else "no_sample_effect" if changed_rules else "rules_match",
    }


def scan_discrepancies(data_dir):
    catalog = read_measures(data_dir)
    findings = []
    blocked = []
    checked = 0
    for left_id, right_id in combinations(catalog, 2):
        left = catalog[left_id]
        right = catalog[right_id]
        if left["metric_id"] != right["metric_id"]:
            continue
        try:
            measures = resolve_measures(data_dir, pair=(left_id, right_id))
            definitions = compare_definitions(data_dir, measures)
            evidence = verify_discrepancy(definitions, evaluate_sample(data_dir, definitions))
        except EvidenceError as error:
            blocked.append({"pair": [left["name"], right["name"]], "message": str(error)})
            continue

        checked += 1
        changed_rules = evidence["rule_differences"]
        categories = [RULE_NAMES[rule].capitalize() for rule in changed_rules]
        if evidence["description_cautions"]:
            categories.append("Measure description needs review")
        if any(not check["matches_version"] for check in evidence["query_checks"].values()):
            categories.append("Team query differs from its definition")
        if not categories:
            continue
        findings.append({
            "ids": [left_id, right_id],
            "names": [left["name"], right["name"]],
            "measure": left["measure"],
            "totals": [evidence["sample_totals"][side] for side in SIDES],
            "changed_customers": len(evidence["changed_customer_ids"]),
            "categories": categories,
        })

    findings.sort(key=lambda item: (-abs(item["totals"][0] - item["totals"][1]), -item["changed_customers"]))
    return {"dashboard_count": len(catalog), "checked_pairs": checked, "findings": findings, "blocked": blocked}


def compare_pair(left_id, right_id, data_dir=DATA_DIR):
    measures = resolve_measures(data_dir, pair=(left_id.strip().casefold(), right_id.strip().casefold()))
    definitions = compare_definitions(data_dir, measures)
    return verify_discrepancy(definitions, evaluate_sample(data_dir, definitions))
