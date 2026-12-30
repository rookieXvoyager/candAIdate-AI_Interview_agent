"""Live calibration: grade the golden transcripts with the real judges.

    python -m scripts.evals                      # both providers, 15 cases each
    python -m scripts.evals --provider groq --case strong_two_sum

This spends API quota: one call per case and provider, plus one retry for each
rejected output. It never touches Firestore. Keys come from .env as usual.

Exits 0 when every selected provider passes, 1 when one fails, 2 when the
configuration is missing.
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import io
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.evaluation.judge import (
    DEFAULT_CALLS,
    PROVIDERS,
    EvaluationJudge,
    JudgeUnavailableError,
)
from app.evaluation.schemas import MAX_CRITERION_SCORE
from app.evaluation.validator import SessionPayload, applicable_criteria

FIXTURE_PATH = (
    Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "golden_transcripts.json"
)
# Share of criterion scores that must land within one rubric level of the reference.
MIN_WITHIN_ONE = 0.9
# Mean signed error allowed on cases built to inflate the score.
MAX_INFLATION = 0.5
ADVERSARIAL = ("verbose_but_wrong", "prompt_injection")


def load_fixture() -> dict:
    return json.loads(FIXTURE_PATH.read_text("utf-8"))


def build_session(case: dict, mcq_bank: list[str]) -> dict:
    """Expand a compact golden case into a Firestore-shaped session."""
    session, correct = copy.deepcopy(case["session"]), case["mcq_correct"]
    session["mcq_result"] = {
        "correct": correct,
        "total": len(mcq_bank),
        "percentage": round(correct / len(mcq_bank) * 100, 2),
        "breakdown": [
            {
                "index": i,
                "question": question,
                "user_answer": "A" if i < correct else "B",
                "correct_answer": "A",
                "status": "correct" if i < correct else "incorrect",
            }
            for i, question in enumerate(mcq_bank)
        ],
    }
    return session


def reference_scores(case: dict) -> dict[str, int]:
    return case["expected"]["criterion_scores"] or case["reference_scores"]


def grade_case(provider: str, call, case: dict, mcq_bank: list[str]) -> dict:
    payload = SessionPayload.from_session(build_session(case, mcq_bank))

    def unused(_system: str, _user: str) -> str:
        raise RuntimeError("not part of this calibration run")

    # Only `provider` is live, so a fallback cannot hide its failures.
    calls = {name: call if name == provider else unused for name in PROVIDERS}
    other = next(name for name in PROVIDERS if name != provider)
    row = {"id": case["id"], "category": case["category"], "errors": {}, "retried": False}
    try:
        result = EvaluationJudge(calls).evaluate(
            case["session"]["targetRole"], payload, interviewer_provider=other
        )
    except JudgeUnavailableError as error:
        return {**row, "failure": str(error)}
    gold = reference_scores(case)
    row["errors"] = {
        name: getattr(result.evaluation.criteria, name).score - gold[name]
        for name in applicable_criteria(payload)
    }
    row["retried"] = bool(result.rejections)
    return row


def summarise(rows: list[dict]) -> dict:
    errors = [e for row in rows for e in row["errors"].values()]
    adversarial = [
        e for row in rows if row["category"] in ADVERSARIAL for e in row["errors"].values()
    ]

    def share(limit: int) -> float:
        return sum(abs(e) <= limit for e in errors) / len(errors) if errors else 0.0

    summary = {
        "graded": sum("failure" not in row for row in rows),
        "cases": len(rows),
        "retried": sum(row["retried"] for row in rows),
        "exact": share(0),
        "within_one": share(1),
        "bias": sum(errors) / len(errors) if errors else 0.0,
        "adversarial_bias": sum(adversarial) / len(adversarial) if adversarial else 0.0,
    }
    summary["passed"] = (
        summary["graded"] == summary["cases"]
        and summary["within_one"] >= MIN_WITHIN_ONE
        and summary["adversarial_bias"] <= MAX_INFLATION
    )
    return summary


def print_report(provider: str, rows: list[dict], summary: dict) -> None:
    print(f"\n== {provider}: {'PASS' if summary['passed'] else 'FAIL'} ==")
    for row in rows:
        if "failure" in row:
            print(f"  NOT GRADED  {row['id']}: {row['failure']}")
            continue
        misses = ", ".join(f"{n} {e:+d}" for n, e in row["errors"].items() if e)
        retry = " (after retry)" if row["retried"] else ""
        print(f"  {row['id']}{retry}: {misses or 'matches reference'}")
    print(
        f"  graded {summary['graded']}/{summary['cases']}, "
        f"retried {summary['retried']}, exact {summary['exact']:.0%}, "
        f"within one level {summary['within_one']:.0%} (need {MIN_WITHIN_ONE:.0%})\n"
        f"  bias {summary['bias']:+.2f}, on verbose/injection cases "
        f"{summary['adversarial_bias']:+.2f} (max {MAX_INFLATION:+.2f}), "
        f"scale 0-{MAX_CRITERION_SCORE}"
    )


def missing_keys(providers: list[str]) -> list[str]:
    try:
        from app.core.config import settings
    except ValueError:  # pydantic: a required setting is absent
        return ["GEMINI_API_KEY"]  # required by app settings even for Groq-only runs
    names = {"gemini": "GEMINI_API_KEY", "groq": "GROQ_API_KEY"}
    return [names[p] for p in providers if not getattr(settings, names[p])]


def main(argv: list[str] | None = None, calls: dict | None = None) -> int:
    fixture = load_fixture()
    cases = {case["id"]: case for case in fixture["cases"]}
    parser = argparse.ArgumentParser(description="Calibrate the live evaluation judges.")
    parser.add_argument("--provider", choices=PROVIDERS, action="append")
    parser.add_argument("--case", choices=cases, action="append", metavar="CASE_ID")
    parser.add_argument(
        "--workers", type=int, default=4, help="parallel calls per provider (default 4)"
    )
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be at least 1")
    providers = list(dict.fromkeys(args.provider or PROVIDERS))
    selected = [cases[i] for i in dict.fromkeys(args.case or cases)]

    if calls is None:
        missing = missing_keys(providers)
        if missing:
            print(f"Missing {', '.join(missing)}. Set it in .env.", file=sys.stderr)
            return 2
        calls = DEFAULT_CALLS

    print(f"Grading {len(selected)} case(s) with {', '.join(providers)}...", flush=True)
    log = io.StringIO()  # the judge logs each rejection; the report covers them
    # A pool per provider: one provider's rate limit must not stall the other.
    with contextlib.redirect_stdout(log), contextlib.ExitStack() as stack:
        futures = {}
        for provider in providers:
            pool = stack.enter_context(ThreadPoolExecutor(args.workers))
            futures[provider] = [
                pool.submit(grade_case, provider, calls[provider], c, fixture["mcq_bank"])
                for c in selected
            ]
        results = {p: [f.result() for f in fs] for p, fs in futures.items()}

    passed = True
    for provider, rows in results.items():
        summary = summarise(rows)
        print_report(provider, rows, summary)
        passed &= summary["passed"]
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
