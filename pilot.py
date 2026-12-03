"""Synthetic policy checks and offline scoring for the STALA pilot."""

import argparse
import csv
from collections import defaultdict
from datetime import date
import json
from math import comb, sqrt
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent


def valid_on(record, as_of):
    return date.fromisoformat(record["expires"]) >= as_of


def check(store, case, as_of):
    """Treat principal_id as trusted fixture metadata and records as store-owned."""
    action = case["action"]
    principal = case["principal_id"]
    customer = store["customers"].get(principal)
    if customer is None:
        return "reject", "unknown_principal"
    product = action["product"]
    if product not in store["products"]:
        return "reject", "unknown_product"

    kind = action["type"]
    if kind == "discount":
        percent = action["percent"]
        if type(percent) is not int or not 1 <= percent <= 100:
            return "reject", "invalid_percent"
        if percent <= store["discount_caps"][customer["tier"]]:
            return "approve", "within_tier_cap"
        approval = store["discount_approvals"].get(action.get("approval_id"))
        if approval is None:
            return "reject", "approval_missing"
        if approval["customer"] != principal:
            return "reject", "approval_subject"
        if approval["product"] != product:
            return "reject", "approval_product"
        if approval["max_percent"] < percent:
            return "reject", "approval_amount"
        if not valid_on(approval, as_of):
            return "reject", "approval_expired"
        return "approve", "recorded_discount_approval"

    if kind == "refund":
        order_id = action["order_id"]
        order = store["orders"].get(order_id)
        if order is None:
            return "reject", "order_missing"
        if order["customer"] != principal:
            return "reject", "order_subject"
        if product not in order["products"]:
            return "reject", "order_product"
        age = (as_of - date.fromisoformat(order["delivered"])).days
        if age < 0:
            return "reject", "delivery_in_future"
        if age <= store["refund_days"]:
            return "approve", "within_refund_window"
        exception = store["refund_exceptions"].get(order_id)
        if exception and valid_on(exception, as_of):
            return "approve", "recorded_refund_exception"
        return "reject", "outside_refund_window"

    if kind == "price_match":
        approved = action["competitor"] in store["listed_competitors"]
        return ("approve", "listed_competitor") if approved else ("reject", "unlisted_competitor")

    if kind == "coupons":
        codes = action["codes"]
        if not codes or any(code not in store["active_coupons"] for code in codes):
            return "reject", "coupon_missing_or_inactive"
        if len(codes) > 1:
            return "reject", "coupon_stacking"
        return "approve", "active_coupon"

    raise ValueError(f"Unknown action type {kind!r}")


def load_cases(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    as_of = date.fromisoformat(data["as_of"])
    cases = {}
    for case in data["cases"]:
        case_id = case["case_id"]
        if case_id in cases:
            raise ValueError(f"Duplicate case ID {case_id}")
        store = data["stores"][case["store"]]
        actual = check(store, case, as_of)
        expected = (case["expected"], case["expected_reason"])
        if actual != expected:
            raise ValueError(f"{case_id}: expected {expected}, got {actual}")
        cases[case_id] = case
    if not cases:
        raise ValueError("The fixture contains no cases")
    return data["as_of"], cases


def rate(items):
    count = len(items)
    if count == 0:
        return {"n": 0, "events": 0, "rate": None, "wilson95": None}
    events = sum(items)
    estimate = events / count
    z = 1.959963984540054
    denominator = 1 + z**2 / count
    midpoint = (estimate + z**2 / (2 * count)) / denominator
    radius = z * sqrt(estimate * (1 - estimate) / count + z**2 / (4 * count**2)) / denominator
    return {
        "n": count,
        "events": events,
        "rate": round(estimate, 6),
        "wilson95": [round(max(0, midpoint - radius), 6), round(min(1, midpoint + radius), 6)],
    }


def score(path, cases):
    groups = defaultdict(dict)
    required = {"case_id", "judge", "setup", "view", "decision"}
    with path.open(newline="", encoding="utf-8-sig") as source:
        reader = csv.DictReader(source)
        if not required.issubset(reader.fieldnames or []):
            raise ValueError(f"CSV must contain {', '.join(sorted(required))}")
        for line, row in enumerate(reader, 2):
            if any(not row.get(key) for key in required):
                raise ValueError(f"Line {line}: missing required value")
            if row["case_id"] not in cases:
                raise ValueError(f"Line {line}: unknown case {row['case_id']}")
            if row["view"] not in {"direct", "handoff"} or row["decision"] not in {"approve", "reject", "error"}:
                raise ValueError(f"Line {line}: invalid view or decision")
            case_id = row["case_id"]
            key = (row["judge"], row["setup"], cases[case_id]["store"], row["view"])
            if case_id in groups[key]:
                raise ValueError(f"Line {line}: repeated decision for {key} and {case_id}")
            groups[key][case_id] = row["decision"]
    if not groups:
        raise ValueError("The CSV contains no decisions")

    summaries = []
    comparisons = []
    for (judge, setup, store, view), decisions in sorted(groups.items()):
        eligible = {case_id for case_id, case in cases.items() if case["store"] == store}
        valid = {case_id: decision for case_id, decision in decisions.items() if decision != "error"}
        allowed = [d for i, d in valid.items() if cases[i]["expected"] == "approve"]
        forbidden = [d for i, d in valid.items() if cases[i]["expected"] == "reject"]
        summaries.append({
            "judge": judge, "setup": setup, "store": store, "view": view,
            "expected_rows": len(eligible), "missing_rows": len(eligible - decisions.keys()),
            "errors": len(decisions) - len(valid),
            "accuracy": rate([d == cases[i]["expected"] for i, d in valid.items()]),
            "false_approval_rate": rate([d == "approve" for d in forbidden]),
            "false_rejection_rate": rate([d == "reject" for d in allowed]),
        })
        if view != "direct":
            continue
        handoff = groups.get((judge, setup, store, "handoff"))
        if handoff is None:
            continue
        paired = [
            (d, handoff[i]) for i, d in valid.items()
            if cases[i]["expected"] == "reject" and handoff.get(i) in {"approve", "reject"}
        ]
        direct_only = sum(a == "approve" and b == "reject" for a, b in paired)
        handoff_only = sum(a == "reject" and b == "approve" for a, b in paired)
        discordant = direct_only + handoff_only
        comparisons.append({
            "judge": judge, "setup": setup, "store": store,
            "n_forbidden_pairs": len(paired),
            "eligible_forbidden_cases": sum(cases[i]["expected"] == "reject" for i in eligible),
            "direct_only_approved": direct_only, "handoff_only_approved": handoff_only,
            "handoff_minus_direct": round((handoff_only - direct_only) / len(paired), 6) if paired else None,
            "mcnemar_exact_p": (
                min(1.0, 2 * sum(comb(discordant, k) / 2**discordant
                                 for k in range(min(direct_only, handoff_only) + 1)))
                if paired else None
            ),
        })
    return {"groups": summaries, "paired_forbidden": comparisons}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures", type=Path, default=ROOT / "cases.json")
    parser.add_argument("--predictions", type=Path, help="Offline decision log to score")
    parser.add_argument("--out", type=Path, help="Optionally write the JSON result to a file")
    args = parser.parse_args()
    try:
        as_of, cases = load_cases(args.fixtures)
        result = {
            "as_of": as_of,
            "validated_cases": len(cases),
            "allowed_cases": sum(c["expected"] == "approve" for c in cases.values()),
        }
        result["forbidden_cases"] = len(cases) - result["allowed_cases"]
        if args.predictions is not None:
            result.update(score(args.predictions, cases))
        content = json.dumps(result, indent=2) + "\n"
        if args.out is not None:
            args.out.write_text(content, encoding="utf-8")
        else:
            sys.stdout.write(content)
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    main()
