"""Structured output contract for the evaluation judge.

Field order matters: models emit JSON in schema order, so ``evidence`` and
``reasoning`` are declared before ``score`` to stop the judge from picking a
number first and rationalising it afterwards.

The judge never emits section scores, weights or an overall score. Those are
computed in ``app.evaluation.validator``.
"""
from __future__ import annotations

from typing import List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

CRITERIA = (
    "technical_accuracy",
    "tradeoff_depth",
    "code_explanation_alignment",
    "communication_clarity",
)
MAX_CRITERION_SCORE = 3

EvidenceSource = Literal["transcript_turn", "code_line", "judge0_test", "mcq_item"]

# Which reference field each evidence source must fill in.
REFERENCE_FIELD = {
    "transcript_turn": "turn_id",
    "code_line": "line_number",
    "judge0_test": "test_case_id",
    "mcq_item": "mcq_item_id",
}


class EvidenceAnchor(BaseModel):
    """A pointer to one record in the session payload, plus a verbatim quote."""

    source: EvidenceSource = Field(..., description="Kind of record being cited.")
    turn_id: Optional[str] = Field(
        None, description="For transcript_turn only, e.g. 'turn_4'."
    )
    line_number: Optional[int] = Field(
        None, description="For code_line only: 1-based line of the submitted code."
    )
    test_case_id: Optional[str] = Field(
        None, description="For judge0_test only, e.g. 'tc_2'."
    )
    mcq_item_id: Optional[str] = Field(
        None, description="For mcq_item only, e.g. 'mcq_7'."
    )
    quote: str = Field(
        ...,
        min_length=1,
        max_length=400,
        description=(
            "Contiguous verbatim excerpt of the cited turn, code line or MCQ "
            "question. For judge0_test, the exact status string."
        ),
    )

    @model_validator(mode="after")
    def _exactly_one_matching_reference(self) -> "EvidenceAnchor":
        expected = REFERENCE_FIELD[self.source]
        filled = [
            name for name in REFERENCE_FIELD.values() if getattr(self, name) is not None
        ]
        if filled != [expected]:
            raise ValueError(
                f"{self.source} evidence must set {expected} and no other "
                f"reference field (got {filled or 'none'})"
            )
        return self

    @property
    def reference(self) -> str | int:
        return getattr(self, REFERENCE_FIELD[self.source])


class CriterionEvaluation(BaseModel):
    """One independently scored criterion: evidence, then reasoning, then score."""

    evidence: List[EvidenceAnchor] = Field(
        ..., description="Citations supporting the score. May be empty only for 0."
    )
    reasoning: str = Field(
        ..., min_length=1, description="How the cited evidence maps to the rubric."
    )
    score: int = Field(
        ...,
        strict=True,
        ge=0,
        le=MAX_CRITERION_SCORE,
        description="Integer rubric level 0, 1, 2 or 3.",
    )


class CriterionScores(BaseModel):
    technical_accuracy: CriterionEvaluation
    tradeoff_depth: CriterionEvaluation
    code_explanation_alignment: CriterionEvaluation
    communication_clarity: CriterionEvaluation


class SectionNarrative(BaseModel):
    summary: str
    strengths: List[str] = Field(default_factory=list)
    improvements: List[str] = Field(default_factory=list)


class CoachingNarrative(BaseModel):
    mcq: SectionNarrative
    coding: Optional[SectionNarrative] = None
    interview: SectionNarrative
    executive_summary: str
    key_strengths: List[str] = Field(default_factory=list)
    priority_improvements: List[str] = Field(default_factory=list)
    next_steps: List[str] = Field(default_factory=list)


class JudgeEvaluation(BaseModel):
    """Complete judge output. Criteria come before the prose feedback."""

    criteria: CriterionScores
    feedback: CoachingNarrative
