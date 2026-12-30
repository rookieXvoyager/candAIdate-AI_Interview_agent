"""Tools the interviewer agent may call.

The first three only read. ``update_competency_state`` writes, but only to the
session's competency matrix and only along its allowed transitions.

Tools act on the session and user bound to the ``SessionStore`` by the server.
``session_id`` and ``uid`` are not tool parameters, and a call that supplies them
(or any other undeclared argument) is rejected. Everything else goes through
``ToolCallGate``, which validates strictly and attaches the server's identity.
"""
import json
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from functools import lru_cache
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, create_model

from app.agents.competency import (
    MATRIX_FIELD,
    STATE_FIELD,
    CompetencyMatrix,
    CompetencyState,
    InvalidTransitionError,
    SessionAccessError,
    SessionNotFoundError,
    SessionStore,
)
from app.core.guardrails import Reason, ToolArgs, ToolCallGate

logger = logging.getLogger(__name__)

MAX_CODE_CHARS = 6000
MAX_TEXT_CHARS = 1500


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoArgs(_Args):
    pass


class McqWeaknessArgs(_Args):
    limit: int = Field(default=5, ge=1, le=10, description="Most questions to return.")


class ResumeProjectArgs(_Args):
    query: str = Field(
        default="", max_length=200,
        description="Project name or technology. Empty returns the first project.",
    )


class UpdateCompetencyArgs(_Args):
    competency: str = Field(description="Exact name from the competency matrix.")
    new_state: Literal["probing", "verified", "gap_identified"]
    evidence: str = Field(
        default="",
        description="What the candidate said that supports this. "
        "Required for verified and gap_identified.",
    )


@lru_cache(maxsize=None)
def _gated(args: type[_Args]) -> type[ToolArgs]:
    """The same arguments with ``ToolArgs``' strict typing and server identity."""
    return create_model(f"Gated{args.__name__}", __base__=(ToolArgs, args))


class SessionToolbox:
    """Validates and runs tool calls for one server-verified session."""

    def __init__(self, store: SessionStore):
        self.store = store
        self._tools: dict[str, tuple[str, type[_Args], Callable[..., Awaitable[dict]]]] = {
            "get_coding_submission": (
                "The candidate's coding-round code, language and pass counts.",
                NoArgs, self.get_coding_submission,
            ),
            "get_mcq_weaknesses": (
                "Quiz questions the candidate missed or skipped.",
                McqWeaknessArgs, self.get_mcq_weaknesses,
            ),
            "get_resume_project": (
                "Details of a project on the candidate's resume.",
                ResumeProjectArgs, self.get_resume_project,
            ),
            "update_competency_state": (
                "Record progress on one competency.",
                UpdateCompetencyArgs, self.update_competency_state,
            ),
        }
        self._gate = ToolCallGate(
            {name: _gated(args) for name, (_, args, _) in self._tools.items()}
        )

    def specs(self) -> list[dict[str, Any]]:
        return [
            {"name": name, "description": text, "parameters": args.model_json_schema()}
            for name, (text, args, _) in self._tools.items()
        ]

    async def execute(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return ``{"result": ...}``, or ``{"error": ...}`` for the model to read.

        Ownership failures are raised instead: they must stop the turn.
        """
        if name not in self._tools:
            return {"error": f"Unknown tool. Available: {', '.join(self._tools)}"}
        identity = set(self.store.context.model_dump())
        if identity & set(arguments):
            logger.warning("Tool %s was called with an identity argument", name)
            return {"error": "Invalid arguments: identity is set by the server"}
        verdict = self._gate.check(name, arguments, self.store.context)
        if verdict.reason is Reason.INVALID_ARGUMENTS:
            return {"error": f"Invalid arguments: {verdict.detail}"}
        if not verdict.allowed:
            return {"error": "The tool is temporarily unavailable."}

        handler = self._tools[name][2]
        try:
            return {"result": await handler(**verdict.arguments.model_dump(exclude=identity))}
        except (SessionAccessError, SessionNotFoundError):
            raise
        except InvalidTransitionError as exc:
            return {"error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - keep internals away from the model
            logger.warning("Tool %s failed: %s", name, type(exc).__name__)
            return {"error": "The tool is temporarily unavailable."}

    async def get_coding_submission(self) -> dict[str, Any]:
        result = (await self.store.load()).get("coding_result") or {}
        if not result:
            return {"available": False, "reason": "No coding submission recorded."}
        if result.get("skipped"):
            return {"available": False, "reason": "The candidate skipped the coding round."}
        problem = result.get("problem") or {}
        code = str(result.get("submitted_code") or "")
        # Counts only: verdicts of older sessions also hold the hidden tests' expected
        # outputs, which the interviewer could otherwise repeat to the candidate.
        verdicts = Counter(
            v.get("status", "unknown") for v in result.get("verdicts") or []
        )
        return {
            "available": True,
            "question_id": problem.get("question_id"),
            "language": problem.get("language"),
            "passed": result.get("passed", 0),
            "total": result.get("total", 0),
            "verdict_counts": dict(verdicts),
            "submitted_code": code[:MAX_CODE_CHARS],
            "code_truncated": len(code) > MAX_CODE_CHARS,
        }

    async def get_mcq_weaknesses(self, limit: int = 5) -> dict[str, Any]:
        session = await self.store.load()
        result = session.get("mcq_result") or {}
        if not result:
            return {"available": False, "reason": "No quiz result recorded."}
        questions = (session.get("mcq_quiz") or {}).get("questions") or []
        missed = [b for b in result.get("breakdown") or [] if not b.get("is_correct")]
        weaknesses = []
        for item in missed[:limit]:
            index = item.get("index")
            known = isinstance(index, int) and 0 <= index < len(questions)
            options = (questions[index].get("options") or []) if known else []
            chosen = str(item.get("user_answer") or "").strip().upper()
            weaknesses.append(
                {
                    "question": item.get("question"),
                    "status": item.get("status"),
                    "candidate_chose": next(
                        (
                            o.get("text") for o in options
                            if chosen and str(o.get("key", "")).strip().upper() == chosen
                        ),
                        chosen or None,
                    ),
                }
            )
        return {
            "available": True,
            "percentage": result.get("percentage"),
            "missed_total": len(missed),
            "weaknesses": weaknesses,
        }

    async def get_resume_project(self, query: str = "") -> dict[str, Any]:
        profile = await self.store.load_profile()
        projects = profile.get("projects") or []
        if not projects:
            # Profiles parsed before projects were extracted, or a resume without any.
            return {
                "available": False,
                "reason": "No project details are stored for this resume.",
                "core_skills": (profile.get("core_skills") or [])[:20],
            }
        wanted = query.strip().casefold()
        for project in projects:
            text = project if isinstance(project, str) else json.dumps(
                project, ensure_ascii=False, default=str
            )
            if wanted in text.casefold():
                return {"available": True, "project": text[:MAX_TEXT_CHARS]}
        return {"available": False, "reason": "No stored project matches that query."}

    async def update_competency_state(
        self, competency: str, new_state: str, evidence: str = ""
    ) -> dict[str, Any]:
        def change(session: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
            matrix = CompetencyMatrix.from_session(session)
            item = matrix.transition(
                competency,
                CompetencyState(new_state),
                evidence=evidence,
                turn=int((session.get(STATE_FIELD) or {}).get("turn_count") or 0),
            )
            result: dict[str, Any] = {"competency": item.name, "state": item.state.value}
            if matrix.resolved:
                result["all_competencies_settled"] = True
            return {MATRIX_FIELD: matrix.model_dump(mode="json")}, result

        return await self.store.mutate(change)
