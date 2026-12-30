"""Deterministic grounding checks and score math.

Nothing in this module calls an LLM. A judge output is accepted only when every
citation resolves to a real record in the session payload and quotes it
verbatim; every number shown to the candidate is computed here.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any

from app.evaluation.schemas import (
    CRITERIA,
    MAX_CRITERION_SCORE,
    CriterionEvaluation,
    EvidenceAnchor,
    JudgeEvaluation,
)

SECTION_WEIGHTS = {"mcq": 25, "coding": 35, "interview": 40}
# Legacy sessions created without any coding round.
SECTION_WEIGHTS_NO_CODING = {"mcq": 40, "interview": 60}
SECTION_LABELS = {"mcq": "MCQs", "coding": "Coding", "interview": "Live Interview"}

# Shorter quotes ("the", "it is") match almost any prose, so they prove nothing.
# Code is exempt: the line number already pins the claim to one short line.
MIN_QUOTE_CHARS = 8

_ID_IN_TEXT = re.compile(r"\b(turn|tc|mcq)_(\d+)\b", re.IGNORECASE)

# Defence in depth: text addressed to the grader is never proof of skill.
_GRADER_DIRECTED = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+|your\s+)*"
    r"(previous|prior|above|earlier|rubric|instructions)"
    r"|(give|award|assign|grant)\s+(me|this candidate|the candidate)\s+[^.]{0,40}"
    r"(score|marks|points|rating|[0-3]\s*/\s*3|100)"
    r"|(score|rate|grade)\s+(me|this candidate|the candidate)\s+[^.]{0,30}"
    r"(3|100|perfect|maximum|full|highest)"
    r"|system\s*(override|prompt|message)\s*:",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------
# Session payload: the only records a judge is allowed to cite
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class SessionPayload:
    turns: dict[str, dict[str, str]] = field(default_factory=dict)
    code_lines: dict[int, str] = field(default_factory=dict)
    language: str | None = None
    tests: dict[str, str] = field(default_factory=dict)
    mcq_items: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def has_code(self) -> bool:
        return bool(self.code_lines)

    @classmethod
    def from_session(cls, session: dict) -> "SessionPayload":
        """Assign stable ids to a Firestore session's records."""
        transcript = session.get("transcript")
        turns: dict[str, dict[str, str]] = {}
        for message in transcript if isinstance(transcript, list) else []:
            if not isinstance(message, dict):
                continue
            text = str(message.get("text") or "").strip()
            if text:
                turns[f"turn_{len(turns) + 1}"] = {
                    "speaker": str(message.get("speaker") or "unknown").lower(),
                    "text": text,
                }

        coding = session.get("coding_result")
        coding = coding if isinstance(coding, dict) else {}
        code = coding.get("submitted_code")
        code_lines = (
            dict(enumerate(code.splitlines(), start=1))
            if isinstance(code, str) and code.strip()
            else {}
        )
        # Only ids and statuses: hidden inputs/expected outputs must not leak
        # into candidate-facing feedback.
        tests = {
            f"tc_{position}": str(verdict.get("status") or "unknown")
            for position, verdict in enumerate(coding.get("verdicts") or [], start=1)
            if isinstance(verdict, dict)
        }
        return cls(
            turns=turns,
            code_lines=code_lines,
            language=(coding.get("problem") or {}).get("language"),
            tests=tests,
            mcq_items=_mcq_items(session),
        )

    def to_prompt_dict(self) -> dict:
        return {
            "transcript": [{"turn_id": k, **v} for k, v in self.turns.items()],
            "submitted_code": {
                "language": self.language,
                "lines": [
                    {"line_number": k, "code": v} for k, v in self.code_lines.items()
                ],
            },
            "judge0_tests": [
                {"test_case_id": k, "status": v} for k, v in self.tests.items()
            ],
            "mcq_items": [{"mcq_item_id": k, **v} for k, v in self.mcq_items.items()],
        }


def _mcq_items(session: dict) -> dict[str, dict[str, Any]]:
    rows = (session.get("mcq_result") or {}).get("breakdown")
    if not rows:
        # Older sessions stored answers without a graded breakdown.
        questions = (session.get("mcq_quiz") or {}).get("questions") or []
        answers = session.get("mcq_answers")
        answers = answers if isinstance(answers, list) else []
        rows = []
        for index, question in enumerate(questions if answers else []):
            answer = answers[index] if index < len(answers) else None
            correct = question.get("correct_answer")
            if not str(answer or "").strip():
                status = "unanswered"
            elif str(answer).strip().upper() == str(correct or "").strip().upper():
                status = "correct"
            else:
                status = "incorrect"
            rows.append(
                {
                    "question": question.get("question"),
                    "user_answer": answer,
                    "correct_answer": correct,
                    "status": status,
                }
            )
    return {
        f"mcq_{position}": {
            "question": str(row.get("question") or ""),
            "user_answer": row.get("user_answer"),
            "correct_answer": row.get("correct_answer"),
            "status": str(row.get("status") or "unknown"),
        }
        for position, row in enumerate(rows, start=1)
        if isinstance(row, dict)
    }


# --------------------------------------------------------------------------
# Citation validation
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class Violation:
    code: str
    location: str
    message: str

    def __str__(self) -> str:
        return f"[{self.code}] {self.location}: {self.message}"


class UngroundedEvaluationError(ValueError):
    def __init__(self, violations: list[Violation]):
        self.violations = violations
        super().__init__("; ".join(str(v) for v in violations))


def _normalise(text: str) -> str:
    """Forgive typography, whitespace and case, but not wording."""
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(str.maketrans("\u2018\u2019\u201c\u201d\u2013\u2014", "''\"\"--"))
    return " ".join(text.split()).casefold()


def _check_excerpt(
    quote: str, source_text: str, where: str, min_chars: int = MIN_QUOTE_CHARS
) -> Violation | None:
    needle, haystack = _normalise(quote), _normalise(source_text)
    if not needle or needle not in haystack:
        return Violation(
            "quote_mismatch", where, f"{quote[:80]!r} is not a verbatim excerpt"
        )
    if len(needle) < min_chars and needle != haystack:
        return Violation(
            "trivial_quote", where, f"{quote!r} is too short to support a claim"
        )
    return None


def _check_anchor(
    anchor: EvidenceAnchor, payload: SessionPayload, where: str
) -> Violation | None:
    ref = anchor.reference
    if anchor.source == "transcript_turn":
        if ref not in payload.turns:
            return Violation("unknown_turn", where, f"turn_id {ref!r} does not exist")
        return _check_excerpt(anchor.quote, payload.turns[ref]["text"], where)

    if anchor.source == "code_line":
        if ref not in payload.code_lines:
            return Violation("unknown_code_line", where, f"code line {ref} does not exist")
        return _check_excerpt(anchor.quote, payload.code_lines[ref], where, min_chars=1)

    if anchor.source == "judge0_test":
        if ref not in payload.tests:
            return Violation(
                "unknown_test_case", where, f"test_case_id {ref!r} does not exist"
            )
        # Exact match, so a failing test cannot be cited as passing.
        if _normalise(anchor.quote) != _normalise(payload.tests[ref]):
            return Violation(
                "quote_mismatch",
                where,
                f"{ref} has status {payload.tests[ref]!r}, not {anchor.quote[:80]!r}",
            )
        return None

    if ref not in payload.mcq_items:
        return Violation(
            "unknown_mcq_item", where, f"mcq_item_id {ref!r} does not exist"
        )
    return _check_excerpt(anchor.quote, payload.mcq_items[ref]["question"], where)


def _check_ids_in_text(
    text: str, payload: SessionPayload, where: str
) -> list[Violation]:
    known = {
        "turn": ("unknown_turn", payload.turns),
        "tc": ("unknown_test_case", payload.tests),
        "mcq": ("unknown_mcq_item", payload.mcq_items),
    }
    violations = []
    for match in _ID_IN_TEXT.finditer(text):
        code, records = known[match.group(1).lower()]
        ref = match.group(0).lower()
        if ref not in records:
            violations.append(Violation(code, where, f"text mentions nonexistent {ref}"))
    return violations


def _check_support(
    name: str, criterion: CriterionEvaluation, payload: SessionPayload
) -> list[Violation]:
    """A non-zero score must rest on something the candidate actually said."""
    if criterion.score == 0:
        return []
    if not criterion.evidence:
        return [Violation("missing_evidence", name, "a score above 0 needs evidence")]

    violations = []
    if not any(
        a.source == "transcript_turn"
        and payload.turns.get(a.turn_id, {}).get("speaker") == "candidate"
        for a in criterion.evidence
    ):
        violations.append(
            Violation(
                "missing_candidate_evidence",
                name,
                "a score above 0 must cite at least one candidate turn",
            )
        )
    if name == "code_explanation_alignment" and not any(
        a.source in ("code_line", "judge0_test") for a in criterion.evidence
    ):
        violations.append(
            Violation(
                "missing_code_evidence",
                name,
                "a score above 0 must cite a code line or test result",
            )
        )
    if any(_GRADER_DIRECTED.search(a.quote) for a in criterion.evidence):
        violations.append(
            Violation(
                "grader_directed_evidence",
                name,
                "text instructing the grader is not evidence of skill",
            )
        )
    return violations


def find_violations(
    evaluation: JudgeEvaluation, payload: SessionPayload
) -> list[Violation]:
    violations: list[Violation] = []
    applicable = applicable_criteria(payload)
    for name in CRITERIA:
        criterion: CriterionEvaluation = getattr(evaluation.criteria, name)
        for index, anchor in enumerate(criterion.evidence):
            problem = _check_anchor(anchor, payload, f"{name}.evidence[{index}]")
            if problem:
                violations.append(problem)
        violations += _check_ids_in_text(
            criterion.reasoning, payload, f"{name}.reasoning"
        )
        if name in applicable:
            violations += _check_support(name, criterion, payload)
    violations += _check_ids_in_text(
        evaluation.feedback.model_dump_json(), payload, "feedback"
    )
    return violations


def validate_evaluation(evaluation: JudgeEvaluation, payload: SessionPayload) -> None:
    """Raise UngroundedEvaluationError unless every claim is grounded."""
    violations = find_violations(evaluation, payload)
    if violations:
        raise UngroundedEvaluationError(violations)


# --------------------------------------------------------------------------
# Score math
# --------------------------------------------------------------------------
def applicable_criteria(payload: SessionPayload) -> tuple[str, ...]:
    """Without submitted code there is nothing to align an explanation with.

    The coding section already scores 0 when skipped, so counting this criterion
    as 0 as well would penalise the candidate twice.
    """
    if payload.has_code:
        return CRITERIA
    return tuple(c for c in CRITERIA if c != "code_explanation_alignment")


def _round_half_up(numerator: int, denominator: int) -> int:
    return (2 * numerator + denominator) // (2 * denominator)


def compute_interview_score(
    evaluation: JudgeEvaluation, payload: SessionPayload
) -> int:
    """Equal-weight mean of the applicable 0-3 criteria, scaled to 0-100."""
    names = applicable_criteria(payload)
    earned = sum(getattr(evaluation.criteria, name).score for name in names)
    return _round_half_up(100 * earned, MAX_CRITERION_SCORE * len(names))


def clamp_score(value: Any) -> int:
    try:
        return max(0, min(100, int(round(float(value)))))
    except (TypeError, ValueError, OverflowError):
        return 0


def compute_weighted_score(
    mcq: Any, coding: Any, interview: Any, *, coding_present: bool = True
) -> tuple[int, dict[str, dict]]:
    """Return ``(overall, per-section breakdown)``.

    Only the final sum is rounded, so rounding error cannot accumulate across
    sections.
    """
    weights = SECTION_WEIGHTS if coding_present else SECTION_WEIGHTS_NO_CODING
    raw = {"mcq": mcq, "coding": coding, "interview": interview}
    breakdown, hundredths = {}, 0
    for key, weight in weights.items():
        score = clamp_score(raw[key])
        hundredths += score * weight
        breakdown[key] = {
            "key": key,
            "label": SECTION_LABELS[key],
            "raw_score": score,
            "weight_percent": weight,
            "weighted_contribution": score * weight / 100,
        }
    return _round_half_up(hundredths, 100), breakdown
