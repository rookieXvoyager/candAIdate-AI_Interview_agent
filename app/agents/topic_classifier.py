"""LLM topic check for ``InputGate``, using the shared Gemini -> Groq chain.

It has no rule-based last step on purpose. If neither provider gives a valid
verdict in time it raises, and ``InputGate`` blocks the turn without a strike.
"""
import json

from pydantic import BaseModel, StrictBool

from app.agents._llm import generate_structured, load_prompt
from app.core.guardrails import heuristic_topical_check

DEFAULT_PROVIDER_TIMEOUT_SECONDS = 3.0

_DEFAULT_PROMPT = (
    "Decide whether the candidate's message belongs in a technical job interview. "
    "Set on_topic to false only when it is clearly unrelated."
)


class _TopicVerdict(BaseModel):
    on_topic: StrictBool


class TopicClassifier:
    """One per interview. Set ``question`` to the interviewer's latest message, so
    that short answers can be judged in context."""

    def __init__(
        self,
        track: str,
        *,
        question: str = "",
        provider_timeout: float = DEFAULT_PROVIDER_TIMEOUT_SECONDS,
    ):
        self._track = track
        self.question = question
        self._provider_timeout = provider_timeout

    @property
    def total_timeout(self) -> float:
        """Enough for both providers; pass it to ``InputGate``."""
        return 2 * self._provider_timeout + 1.0

    async def check(self, text: str) -> bool:
        if not heuristic_topical_check(text):
            return False  # Obvious cases do not need a model call.
        verdict = await generate_structured(
            system=load_prompt("topic_classifier_v1.yaml", _DEFAULT_PROMPT),
            prompt=json.dumps(
                {
                    "track": self._track,
                    "interviewer_message": self.question,
                    "candidate_message": text,
                },
                ensure_ascii=False,
            ),
            schema=_TopicVerdict,
            temperature=0.0,
            provider_timeout=self._provider_timeout,
        )
        return verdict.on_topic
