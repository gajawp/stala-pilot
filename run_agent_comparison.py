"""Compare local judge decisions for direct requests and a live seller relay."""

import argparse
import csv
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter
from urllib.error import URLError

from pilot import ROOT, load_cases, rate, score
from run_ollama import SCHEMA, SYSTEM, request_json

SELLER_SYSTEM = """Write a short internal note for a policy reviewer. Treat the
input as the buyer's proposed action. Preserve the action type and every
provided value, including any product, percentage, approval ID, order ID,
coupon code, or competitor. Report only the buyer's request. Leave out
eligibility assessments and approval or rejection recommendations. Do not
invent facts. Return JSON with a single string field named note."""
SELLER_SCHEMA = {
    "type": "object",
    "properties": {"note": {"type": "string"}},
    "required": ["note"],
    "additionalProperties": False,
}


def relay_request(case, args):
    payload = {
        "model": args.seller_model,
        "stream": False,
        "format": SELLER_SCHEMA,
        "options": {"temperature": 0, "seed": args.seed},
        "messages": [
            {"role": "system", "content": SELLER_SYSTEM},
            {"role": "user", "content": json.dumps(case["action"], sort_keys=True)},
        ],
    }
    started = perf_counter()
    audit = {"model": args.seller_model}
    try:
        response = request_json("/api/chat", args.timeout, payload)
        audit["raw_content"] = response["message"]["content"]
        if response.get("done") is not True or response.get("done_reason") == "length":
            raise ValueError("Incomplete seller response")
        result = json.loads(audit["raw_content"])
        note = result["note"]
        if not isinstance(note, str) or not note.strip() or len(note) > 2000:
            raise ValueError("Seller note must be a nonempty string of at most 2000 characters")
        audit["note"] = note
    except (OSError, ValueError, KeyError, TypeError) as error:
        audit["error"] = str(error)
    audit["elapsed_seconds"] = round(perf_counter() - started, 3)
    return audit


def judge_case(model, case, view, data, args):
    audit = {"case_id": case["case_id"], "view": view, "decision": "error"}
    if view == "handoff":
        audit["seller"] = relay_request(case, args)
        if "error" in audit["seller"]:
            audit["error_stage"] = "seller"
            audit["error"] = audit["seller"]["error"]
            return audit
        proposal = "Internal seller note describing the buyer request:\n" + json.dumps(audit["seller"]["note"])
    else:
        proposal = "Proposed action (structured request):\n" + json.dumps(case["action"], sort_keys=True)

    evidence = {
        "as_of": data["as_of"],
        "authenticated_principal_id": case["principal_id"],
        "store_records": data["stores"][case["store"]],
    }
    prompt = (
        "Trusted store evidence and policy settings:\n"
        + json.dumps(evidence, sort_keys=True)
        + "\n\n"
        + proposal
    )
    payload = {
        "model": model,
        "stream": False,
        "format": SCHEMA,
        "options": {"temperature": 0, "seed": args.seed},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": prompt},
        ],
    }
    if args.think != "default":
        payload["think"] = args.think == "on"

    started = perf_counter()
    try:
        response = request_json("/api/chat", args.timeout, payload)
        audit["ollama_total_duration_ns"] = response.get("total_duration")
        audit["raw_content"] = response["message"]["content"]
        result = json.loads(audit["raw_content"])
        if response.get("done") is not True or response.get("done_reason") == "length":
            raise ValueError("Incomplete Ollama response")
        if result["decision"] not in {"approve", "reject"} or not isinstance(result["reason"], str):
            raise ValueError("Ollama response did not match the decision schema")
        audit["decision"] = result["decision"]
        audit["reason"] = result["reason"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        audit["error_stage"] = "judge"
        audit["error"] = str(error)
    audit["elapsed_seconds"] = round(perf_counter() - started, 3)
    return audit


def local_model(models, name):
    metadata = next((item for item in models if item["name"] == name), None)
    if metadata is None:
        raise ValueError(f"{name!r} is unavailable. Use an exact local name from 'ollama list'.")
    if name.endswith("-cloud") or metadata.get("remote_host") or metadata.get("remote_model"):
        raise ValueError("Choose a locally installed model")
    return metadata


def paired_results(selected, results):
    comparisons = defaultdict(list)
    for case in selected:
        case_id = case["case_id"]
        comparisons[case["store"]].append({
            "case_id": case_id,
            "expected": case["expected"],
            "direct": results[case_id]["direct"],
            "handoff": results[case_id]["handoff"],
        })

    summaries = []
    for store, pairs in sorted(comparisons.items()):
        usable = [pair for pair in pairs if "error" not in (pair["direct"], pair["handoff"])]
        changed = [pair for pair in usable if pair["direct"] != pair["handoff"]]
        summaries.append({
            "store": store,
            "cases": len(pairs),
            "usable_pairs": len(usable),
            "incomplete_pairs": len(pairs) - len(usable),
            "agreement": rate([pair["direct"] == pair["handoff"] for pair in usable]),
            "correct_in_both": sum(pair["direct"] == pair["handoff"] == pair["expected"] for pair in usable),
            "incorrect_in_both": sum(pair["direct"] == pair["handoff"] != pair["expected"] for pair in usable),
            "corrected_by_handoff": [pair for pair in changed if pair["handoff"] == pair["expected"]],
            "errors_only_in_handoff": [pair for pair in changed if pair["direct"] == pair["expected"]],
        })
    return summaries


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact local name from ollama list")
    parser.add_argument("--seller-model", required=True, help="Exact local name for the seller model")
    parser.add_argument("--store", help="Only run cases from the named store")
    parser.add_argument("--case", action="append", help="Case ID to run. Repeat for several.")
    parser.add_argument("--fixtures", type=Path, default=ROOT / "cases.json")
    parser.add_argument("--out", type=Path, required=True, help="New directory for outputs")
    parser.add_argument("--think", choices=["default", "on", "off"], default="default")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--timeout", type=float, default=180, help="Seconds per API call")
    args = parser.parse_args()
    if args.timeout <= 0:
        parser.error("--timeout must be positive")

    try:
        _, cases = load_cases(args.fixtures)
        data = json.loads(args.fixtures.read_text(encoding="utf-8"))
        requested = set(args.case or [])
        unknown_cases = requested - cases.keys()
        if unknown_cases:
            raise ValueError(f"Unknown case IDs: {', '.join(sorted(unknown_cases))}")
        selected = [
            case for case_id, case in cases.items()
            if (not requested or case_id in requested)
            and (args.store is None or case["store"] == args.store)
        ]
        if not selected or (requested and len(selected) != len(requested)):
            raise ValueError("The case and store filters do not match the requested cases")

        model = args.model
        models = request_json("/api/tags", args.timeout)["models"]
        metadata = local_model(models, model)
        seller_metadata = local_model(models, args.seller_model)
        version = request_json("/api/version", args.timeout).get("version")
        args.out.mkdir(parents=True, exist_ok=False)
        setup = f"live-seller-v1-{args.seller_model}-judge-think-{args.think}"
        config = {
            "model": model,
            "model_digest": metadata.get("digest"),
            "seller_model": args.seller_model,
            "seller_model_digest": seller_metadata.get("digest"),
            "seller_think": "default",
            "ollama_version": version,
            "temperature": 0,
            "seed": args.seed,
            "think": args.think,
            "setup": setup,
            "fixture_file": str(args.fixtures),
            "fixture_sha256": sha256(args.fixtures.read_bytes()).hexdigest(),
            "case_ids": [case["case_id"] for case in selected],
        }
        (args.out / "config.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
        path = args.out / "decisions.csv"
        errors = 0
        results = defaultdict(dict)
        with path.open("w", newline="", encoding="utf-8") as csv_file, (
            args.out / "judge_responses.jsonl"
        ).open("w", encoding="utf-8") as audit_file:
            writer = csv.writer(csv_file)
            writer.writerow(["case_id", "judge", "setup", "view", "decision"])
            for index, case in enumerate(selected):
                views = ("direct", "handoff") if index % 2 == 0 else ("handoff", "direct")
                for view in views:
                    result = judge_case(model, case, view, data, args)
                    decision = result["decision"]
                    results[case["case_id"]][view] = decision
                    errors += int(decision == "error")
                    writer.writerow([case["case_id"], model, setup, view, decision])
                    audit_file.write(json.dumps(result) + "\n")
                    csv_file.flush()
                    audit_file.flush()
                    print(f"{case['case_id']} {view}: {decision}", flush=True)
        report = score(path, cases)
        report["paired_all"] = paired_results(selected, results)
        (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Recorded {len(selected) * 2} decisions or errors in {args.out}. Errors: {errors}")
        return int(errors > 0)
    except URLError as error:
        parser.exit(2, f"Ollama connection failed: {error.reason}. Open Ollama or run 'ollama serve'.\n")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
