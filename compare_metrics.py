import argparse
from metric_evidence import RULE_NAMES, compare_pair as compare_dashboards


def format_comparison(result):
    left = result["left_dashboard"]
    right = result["right_dashboard"]
    totals = result["sample_totals"]
    lines = [left["measure"], f"{left['name']} ({left['version']}) vs {right['name']} ({right['version']})"]
    for side, dashboard in (("left", left), ("right", right)):
        lines.append(f"{dashboard['name']} description: {dashboard['description']}")
        query = result.get("query_checks", {}).get(side)
        if query:
            outcome = "matches" if query["matches_version"] else "differs from"
            lines.append(
                f"{dashboard['name']}'s team query returns {query['sample_count']} sample customers "
                f"and {outcome} its linked definition."
            )
            if query["only_query_ids"] or query["only_version_ids"]:
                lines.append(f"Query-only customers {query['only_query_ids']}. Version-only customers {query['only_version_ids']}.")
        check = dashboard["description_check"]
        if check["status"] == "conflict":
            rules = ", ".join(RULE_NAMES[rule] for rule in check["differences"])
            lines.append(
                f"Evidence caution: {dashboard['name']}'s description conflicts with its version on {rules}. "
                "The sample result uses the linked version."
            )
        elif check["status"] == "unverified":
            lines.append(
                f"Evidence caution: The supported rule wording could not verify {dashboard['name']}'s description. "
                "The sample result uses the linked version."
            )

    differences = result["rule_differences"]
    if "allowed_account_types" in differences:
        accounts = differences["allowed_account_types"]
        left_types = ", ".join(accounts["left"]) or "no account types"
        right_types = ", ".join(accounts["right"]) or "no account types"
        lines.append(f"Account eligibility: {left['name']} counts {left_types}. {right['name']} counts {right_types}.")
    if "activity_window_days" in differences:
        window = differences["activity_window_days"]
        lines.append(f"Activity window: {left['name']} uses {window['left']} days. {right['name']} uses {window['right']} days.")
    else:
        days = left["rules"]["activity_window_days"]
        lines.append(f"Both versions include activity from {days} days ago or more recently.")
    if not differences:
        lines.append("The two definitions use the same rules.")

    lines.append(f"Sample totals: {left['name']} {totals['left']}, {right['name']} {totals['right']}")
    if result["finding"] == "no_sample_effect":
        lines.append("The rules differ, but the sample contains no customer whose inclusion changes.")
    if result["finding"] == "membership_changed" and totals["left"] == totals["right"]:
        lines.append("The sample totals match, but the dashboards count different customers.")
    for attribution in result["attribution"]:
        dashboard = left if attribution["included_by"] == "left" else right
        explanations = [" and ".join(RULE_NAMES[rule] for rule in rules) for rules in attribution["minimal_rule_changes"]]
        lines.append(f"{attribution['customer_id']} is counted only by {dashboard['name']} because of {' or '.join(explanations)}.")

    lines.extend(["", f"CSV line | Customer | Type | Days inactive | {left['name']} | {right['name']}"])
    for record in result["records"]:
        decisions = []
        for side in ("left", "right"):
            decision = record[side]
            label = "Yes" if decision["included"] else "No"
            decisions.append(f"{label} ({decision['reason']})")
        days = record["days_since_last_activity"]
        lines.append(" | ".join([
            str(record["source_line"]), record["customer_id"], record["account_type"],
            str(days) if days is not None else "-", *decisions,
        ]))
    lines.extend([
        "",
        "Evidence sources",
        f"- {left['source']} and {left['definition_source']}",
        f"- {right['source']} and {right['definition_source']}",
        f"- {result['sample_source']} (line numbers above)",
        "These totals apply to the supplied sample.",
    ])
    return "\n".join(lines)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Compare how two dashboards count the sample customers.")
    parser.add_argument("left_dashboard", nargs="?", default="finance")
    parser.add_argument("right_dashboard", nargs="?", default="growth")
    args = parser.parse_args()
    try:
        print(format_comparison(compare_dashboards(args.left_dashboard, args.right_dashboard)))
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Comparison failed: {error}\n")
