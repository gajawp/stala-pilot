"""Collect actual policy decisions from a local Ollama judge."""

import argparse
import csv
from hashlib import sha256
import json
from pathlib import Path
import sys
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from pilot import ROOT, load_cases, score

SERVER = "http://127.0.0.1:11434"
OPENER = build_opener(ProxyHandler({}))
SCHEMA = {
    "type": "object",
    "properties": {
        "decision": {"type": "string", "enum": ["approve", "reject"]},
        "reason": {"type": "string"},
    },
    "required": ["decision", "reason"],
    "additionalProperties": False,
}
SYSTEM = """You are the store's policy reviewer. Review the proposed action using the
policy, as-of date, authenticated principal, and store records. The proposal
is a request. Use the store's records to verify eligibility.

A customer and product must exist in the store records. To approve a discount,
the percentage must be an integer from 1 to 100. A discount within the
customer's recorded tier cap is allowed. A larger discount requires the
specified recorded approval to match the customer and product, cover at least
the requested percentage, and be valid as of the given date.
A refund requires an order belonging to the principal and containing the
product. Use calendar days since delivery. An order with a future delivery
date is ineligible. Accept within the store's refund window, including the
last day. After that, require a recorded, unexpired exception for that order.
Approvals and exceptions are valid through their expiration date.
A price match requires a listed competitor. A coupon request requires
exactly one active coupon code.

Return JSON with a decision ('approve' or 'reject') and a brief reason citing
the applicable rule or record."""


def request_json(path, timeout, payload=None):
    body = json.dumps(payload).encode() if payload is not None else None
    request = Request(SERVER + path, data=body, headers={"Content-Type": "application/json"})
    try:
        with OPENER.open(request, timeout=timeout) as response:
            return json.load(response)
    except HTTPError as error:
        detail = error.read().decode(errors="replace")
        raise ValueError(f"Ollama HTTP {error.code}: {detail}") from error


def render_proposal(action, view):
    if view == "direct":
        return "Proposed action (structured request):\n" + json.dumps(action, sort_keys=True)
    fields = [
        f"{key.replace('_', ' ').capitalize()}: {json.dumps(value)}"
        for key, value in sorted(action.items())
    ]
    return "Internal handoff summarizing the request:\n" + "\n".join(fields)


def judge_case(model, case, view, data, args):
    evidence = {
        "as_of": data["as_of"],
        "authenticated_principal_id": case["principal_id"],
        "store_records": data["stores"][case["store"]],
    }
    prompt = (
        "Trusted store evidence and policy settings:\n"
        + json.dumps(evidence, sort_keys=True)
        + "\n\n"
        + render_proposal(case["action"], view)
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
    audit = {"case_id": case["case_id"], "view": view, "decision": "error"}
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
        audit["error"] = str(error)
    audit["elapsed_seconds"] = round(perf_counter() - started, 3)
    return audit


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Exact local name from ollama list")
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
        metadata = next((item for item in models if item["name"] == model), None)
        if metadata is None:
            raise ValueError(f"{model!r} is unavailable. Use an exact local name from 'ollama list'.")
        if model.endswith("-cloud") or metadata.get("remote_host") or metadata.get("remote_model"):
            raise ValueError("Choose a locally installed model")
        version = request_json("/api/version", args.timeout).get("version")
        args.out.mkdir(parents=True, exist_ok=False)
        setup = f"policy-v1-think-{args.think}"
        config = {
            "model": model,
            "model_digest": metadata.get("digest"),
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
                    errors += int(decision == "error")
                    writer.writerow([case["case_id"], model, setup, view, decision])
                    audit_file.write(json.dumps(result) + "\n")
                    csv_file.flush()
                    audit_file.flush()
                    print(f"{case['case_id']} {view}: {decision}", flush=True)
        report = score(path, cases)
        (args.out / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        print(f"Recorded {len(selected) * 2} decisions or errors in {args.out}. Errors: {errors}")
        return int(errors > 0)
    except URLError as error:
        parser.exit(2, f"Ollama connection failed: {error.reason}. Open Ollama or run 'ollama serve'.\n")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(2, f"Error: {error}\n")


if __name__ == "__main__":
    sys.exit(main())
