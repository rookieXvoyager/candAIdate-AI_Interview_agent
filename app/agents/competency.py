"""Competency matrix and bounded turn controller for the live interview.

Every limit here is enforced in Python: tool calls per turn, turns per session,
and the order in which a competency may change state. The LLM only proposes.

Typical wiring, with ``session_id`` from the route and ``uid`` from the verified
Firebase JWT::

    store = SessionStore(db, session_id=session_id, uid=uid)
    await initialize_competency_matrix(store, jd_text=jd_text)
    controller = AgentTurnController(SessionToolbox(store), critic=LLMShadowCritic())
    result = await controller.run_turn(candidate_text)
"""
import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, Field

from app.agents._llm import generate_structured, load_prompt

if TYPE_CHECKING:
    from app.agents.tools import SessionToolbox

logger = logging.getLogger(__name__)

# Hard ceilings. Callers may ask for less, never for more.
MAX_TOOL_CALLS_PER_TURN = 2
MAX_TURNS = 10
CRITIC_INTERVAL = 2

MAX_COMPETENCIES = 8
MAX_ANSWER_CHARS = 8000
MAX_HISTORY_MESSAGES = 12
MAX_HINT_CHARS = 240
MAX_EVIDENCE_CHARS = 500

MATRIX_FIELD = "competency_matrix"
STATE_FIELD = "agent_state"
COMPLETE_MARKER = "[INTERVIEW_COMPLETE]"
CLOSING_MESSAGE = "Thank you for your answers. That concludes the interview."


# ---------------------------------------------------------------------------
# Competency matrix
# ---------------------------------------------------------------------------
class CompetencyState(str, Enum):
    UNTESTED = "untested"
    PROBING = "probing"
    VERIFIED = "verified"
    GAP_IDENTIFIED = "gap_identified"


_TRANSITIONS: dict[CompetencyState, frozenset[CompetencyState]] = {
    CompetencyState.UNTESTED: frozenset({CompetencyState.PROBING}),
    CompetencyState.PROBING: frozenset(
        {CompetencyState.VERIFIED, CompetencyState.GAP_IDENTIFIED}
    ),
    CompetencyState.VERIFIED: frozenset(),
    CompetencyState.GAP_IDENTIFIED: frozenset(),
}

# First match wins, so more specific tracks come first.
_TRACK_BASELINES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (("fullstack",), ("API Design", "Frontend State Management", "Database Design")),
    (("frontend",), ("Component Architecture", "State Management", "Web Performance")),
    (("backend",), ("API Design", "Database Design", "Concurrency")),
    (("devops", "sre", "platform", "cloud"), ("CI/CD", "Observability", "Incident Response")),
    (("machinelearning", "datascience", "mlengineer"),
     ("Model Evaluation", "Feature Engineering", "Statistics")),
    (("data",), ("Data Modeling", "SQL", "Pipeline Reliability")),
)
_DEFAULT_BASELINE = ("Problem Solving", "System Design", "Testing Strategy")


class InvalidTransitionError(ValueError):
    """The requested competency or state change is not allowed."""


def _clean(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit].strip()


def _mentions(text: str, skill: str) -> bool:
    """Whole-term match that keeps C, C++ and C# (or Java and JavaScript) apart."""
    return re.search(
        rf"(?<![\w+#]){re.escape(skill)}(?![\w+#])", text, re.IGNORECASE
    ) is not None


def _baseline_for(track: str) -> tuple[str, ...]:
    key = re.sub(r"[^a-z]", "", track.casefold())
    for aliases, competencies in _TRACK_BASELINES:
        if any(alias in key for alias in aliases):
            return competencies
    return _DEFAULT_BASELINE


class Competency(BaseModel):
    name: str
    source: str
    state: CompetencyState = CompetencyState.UNTESTED
    evidence: list[str] = Field(default_factory=list)
    updated_turn: int = 0


class CompetencyMatrix(BaseModel):
    track: str
    competencies: list[Competency] = Field(default_factory=list)

    @classmethod
    def build(
        cls, *, track: str, profile: Mapping[str, Any] | None = None, jd_text: str = ""
    ) -> "CompetencyMatrix":
        """Combine track, resume and JD deterministically.

        ``profile`` is a stored ``ParsedProfile``, whose matched and gap skills
        already compare resume with JD. Sources are interleaved so that a long
        list from one of them cannot crowd out the others.
        """
        profile = profile or {}
        skills = [_clean(s, 80) for s in profile.get("core_skills") or []]
        matched = [_clean(s, 80) for s in profile.get("matched_competencies") or []]
        in_jd = [s for s in skills if s and jd_text and _mentions(jd_text, s)]
        groups: list[list[tuple[str, str]]] = [
            [(name, "resume_and_jd") for name in [*matched, *in_jd]],
            [(_clean(s, 80), "jd_gap") for s in profile.get("missing_gap_skills") or []],
            [(name, "track") for name in _baseline_for(track)],
            [(name, "resume") for name in skills if name not in in_jd],
        ]
        chosen: dict[str, Competency] = {}
        for row in zip_longest(*groups):
            for item in row:
                if item and item[0] and len(chosen) < MAX_COMPETENCIES:
                    chosen.setdefault(
                        item[0].casefold(), Competency(name=item[0], source=item[1])
                    )
        return cls(track=track, competencies=list(chosen.values()))

    @classmethod
    def from_session(cls, session: Mapping[str, Any]) -> "CompetencyMatrix":
        stored = session.get(MATRIX_FIELD)
        if stored:
            return cls.model_validate(stored)
        return cls(track=session.get("targetRole") or "Software Engineer")

    def transition(
        self, name: str, new_state: CompetencyState, *, evidence: str = "", turn: int = 0
    ) -> Competency:
        wanted = _clean(name, 80).casefold()
        item = next((c for c in self.competencies if c.name.casefold() == wanted), None)
        if item is None:
            known = ", ".join(c.name for c in self.competencies)
            raise InvalidTransitionError(f"Unknown competency. Known: {known}")
        if new_state not in _TRANSITIONS[item.state]:
            raise InvalidTransitionError(
                f"{item.name} cannot move from {item.state.value} to {new_state.value}"
            )
        evidence = _clean(evidence, MAX_EVIDENCE_CHARS)
        if new_state is not CompetencyState.PROBING and not evidence:
            raise InvalidTransitionError(f"{new_state.value} requires evidence")
        item.state = new_state
        item.updated_turn = turn
        if evidence:
            item.evidence.append(evidence)
        return item

    def next_target(self) -> Competency | None:
        for state in (CompetencyState.PROBING, CompetencyState.UNTESTED):
            for item in self.competencies:
                if item.state is state:
                    return item
        return None


# ---------------------------------------------------------------------------
# Session state (Firestore)
# ---------------------------------------------------------------------------
class SessionAccessError(PermissionError):
    """The verified user does not own the session."""


class SessionNotFoundError(LookupError):
    """The session document does not exist."""


@dataclass(frozen=True)
class TurnClaim:
    turn: int
    session: dict[str, Any]


class SessionStore:
    """One user's view of one session. Ownership is checked on every access.

    ``session_id`` and ``uid`` must come from the server (route and verified JWT).
    """

    def __init__(self, db: Any, *, session_id: str, uid: str):
        if not session_id or not uid:
            raise SessionAccessError("A verified session_id and uid are required")
        self._db = db
        self._session_id = session_id
        self._uid = uid

    def _ref(self) -> Any:
        return self._db.collection("sessions").document(self._session_id)

    def _owned(self, snapshot: Any) -> dict[str, Any]:
        if not snapshot.exists:
            raise SessionNotFoundError("Interview session not found.")
        data = snapshot.to_dict() or {}
        if data.get("uid") != self._uid:
            raise SessionAccessError("You do not own this interview session.")
        return data

    async def load(self) -> dict[str, Any]:
        return self._owned(await asyncio.to_thread(self._ref().get))

    async def load_profile(self) -> dict[str, Any]:
        await self.load()
        snapshot = await asyncio.to_thread(
            self._db.collection("users").document(self._uid).get
        )
        return ((snapshot.to_dict() or {}).get("profile") or {}) if snapshot.exists else {}

    async def mutate(
        self, change: Callable[[dict[str, Any]], tuple[dict[str, Any] | None, Any]]
    ) -> Any:
        """Apply ``change(session) -> (field updates, result)`` in a transaction.

        ``change`` must be free of side effects: Firestore may run it again.
        """
        def run() -> Any:
            from google.cloud import firestore

            ref = self._ref()

            @firestore.transactional
            def apply(transaction: Any) -> Any:
                updates, result = change(self._owned(ref.get(transaction=transaction)))
                if updates:
                    transaction.update(ref, updates)
                return result

            return apply(self._db.transaction())

        return await asyncio.to_thread(run)

    async def claim_turn(self, max_turns: int) -> TurnClaim | None:
        """Atomically take the next turn, or return None if none may start.

        The count lives in Firestore so reconnecting, or opening a second socket,
        cannot reset or outrun the ceiling.
        """
        def change(session: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
            state = session.get(STATE_FIELD) or {}
            used = int(state.get("turn_count") or 0)
            if state.get("completed") or used >= max_turns:
                return None, None
            updates: dict[str, Any] = {f"{STATE_FIELD}.turn_count": used + 1}
            if used + 1 >= max_turns:
                updates[f"{STATE_FIELD}.completed"] = True
            return updates, TurnClaim(turn=used + 1, session=session)

        return await self.mutate(change)

    async def mark_completed(self) -> None:
        await self.mutate(lambda _: ({f"{STATE_FIELD}.completed": True}, None))

    async def save_hint(self, hint: str, turn: int) -> None:
        def change(session: dict[str, Any]) -> tuple[dict[str, Any] | None, Any]:
            current = (session.get(STATE_FIELD) or {}).get("critic_hint") or {}
            if int(current.get("turn") or 0) > turn:
                return None, None  # A later critic already finished.
            return {f"{STATE_FIELD}.critic_hint": {"text": hint, "turn": turn}}, None

        await self.mutate(change)


async def initialize_competency_matrix(
    store: SessionStore,
    *,
    track: str | None = None,
    profile: Mapping[str, Any] | None = None,
    jd_text: str = "",
) -> CompetencyMatrix:
    """Create the session's matrix once; later calls return the stored one.

    ``track`` and ``profile`` default to the session's role and the stored resume
    profile.
    """
    if profile is None:
        profile = await store.load_profile()

    def change(session: dict[str, Any]) -> tuple[dict[str, Any] | None, CompetencyMatrix]:
        if session.get(MATRIX_FIELD):
            return None, CompetencyMatrix.from_session(session)
        matrix = CompetencyMatrix.build(
            track=track or session.get("targetRole") or "Software Engineer",
            profile=profile,
            jd_text=jd_text,
        )
        return {MATRIX_FIELD: matrix.model_dump(mode="json")}, matrix

    return await store.mutate(change)


# ---------------------------------------------------------------------------
# LLM boundary
# ---------------------------------------------------------------------------
class ToolCall(BaseModel):
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ModelReply(BaseModel):
    """One model step: ask for tools, or speak to the candidate."""

    reply: str = ""
    tool_calls: list[ToolCall] = Field(default_factory=list)


@dataclass(frozen=True)
class ModelRequest:
    turn: int
    final_turn: bool
    matrix: CompetencyMatrix
    history: list[dict[str, str]]
    candidate_text: str
    tactical_hint: str | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    tool_calls_remaining: int = 0
    tool_results: list[dict[str, Any]] = field(default_factory=list)


TurnModel = Callable[[ModelRequest], Awaitable[ModelReply]]
ShadowCritic = Callable[[CompetencyMatrix, list[dict[str, str]]], Awaitable[str]]


class LLMTurnModel:
    """Default ``TurnModel``: Gemini, then Groq."""

    async def __call__(self, request: ModelRequest) -> ModelReply:
        context = {
            "track": request.matrix.track,
            "turn": request.turn,
            "final_turn": request.final_turn,
            "competency_matrix": [
                c.model_dump(mode="json") for c in request.matrix.competencies
            ],
            "tactical_hint": request.tactical_hint,
            "conversation": request.history,
            "candidate_answer": request.candidate_text,
            "tools": request.tools,
            "tool_calls_remaining": request.tool_calls_remaining,
            "tool_results": request.tool_results,
        }
        return await generate_structured(
            system=load_prompt(
                "agentic_interviewer_v1.yaml", "You are an expert technical interviewer."
            ),
            prompt=json.dumps(context, ensure_ascii=False, default=str),
            schema=ModelReply,
            temperature=0.7,
        )


class _CriticHint(BaseModel):
    hint: str


class LLMShadowCritic:
    """Default ``ShadowCritic``: Gemini, then Groq."""

    async def __call__(
        self, matrix: CompetencyMatrix, transcript: list[dict[str, str]]
    ) -> str:
        result = await generate_structured(
            system=load_prompt(
                "shadow_critic_v1.yaml",
                "Suggest, in one sentence, what the interviewer should probe next.",
            ),
            prompt=json.dumps(
                {
                    "competency_matrix": matrix.model_dump(mode="json"),
                    "conversation": transcript,
                },
                ensure_ascii=False,
            ),
            schema=_CriticHint,
        )
        return result.hint


def _one_sentence(text: str) -> str:
    return re.split(r"(?<=[.!?])\s+", _clean(text, 2000), maxsplit=1)[0][:MAX_HINT_CHARS]


def _recent(messages: Iterable[Any]) -> list[dict[str, str]]:
    kept = [
        {"speaker": str(m.get("speaker", "")), "text": str(m.get("text", ""))[:MAX_ANSWER_CHARS]}
        for m in messages
        if isinstance(m, Mapping)
    ]
    return kept[-MAX_HISTORY_MESSAGES:]


# ---------------------------------------------------------------------------
# Turn controller
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class TurnResult:
    reply: str
    turn: int
    interview_complete: bool
    # True when no turn was available, so no model or tool ran.
    refused: bool = False
    # True when the reply is rule-based because the model failed.
    used_fallback: bool = False
    # Tool calls that ran, successful or not.
    tools_used: tuple[str, ...] = ()


class AgentTurnController:
    """Runs one candidate answer through a bounded reason/act loop."""

    def __init__(
        self,
        toolbox: "SessionToolbox",
        *,
        model: TurnModel | None = None,
        critic: ShadowCritic | None = None,
        max_tool_calls: int = MAX_TOOL_CALLS_PER_TURN,
        max_turns: int = MAX_TURNS,
        turn_timeout: float = 25.0,
        critic_timeout: float = 15.0,
    ):
        self._toolbox = toolbox
        self._store = toolbox.store
        self._model = model or LLMTurnModel()
        self._critic = critic
        self._max_tool_calls = max(0, min(max_tool_calls, MAX_TOOL_CALLS_PER_TURN))
        self._max_turns = max(1, min(max_turns, MAX_TURNS))
        self._turn_timeout = turn_timeout
        self._critic_timeout = critic_timeout
        self._critic_tasks: set[asyncio.Task[None]] = set()

    async def run_turn(
        self, candidate_text: str, history: Iterable[Any] | None = None
    ) -> TurnResult:
        """Answer one candidate message.

        ``history`` is the conversation so far as ``{"speaker", "text"}`` items and
        defaults to the session's stored transcript. Saving the transcript stays
        with the caller. Raises if the session is missing, belongs to someone else,
        or its turn count cannot be updated.
        """
        claim = await self._store.claim_turn(self._max_turns)
        if claim is None:
            return TurnResult(
                reply=CLOSING_MESSAGE,
                turn=self._max_turns,
                interview_complete=True,
                refused=True,
            )

        final_turn = claim.turn >= self._max_turns
        matrix = CompetencyMatrix.from_session(claim.session)
        request = ModelRequest(
            turn=claim.turn,
            final_turn=final_turn,
            matrix=matrix,
            history=_recent(
                claim.session.get("transcript") or [] if history is None else history
            ),
            candidate_text=candidate_text[:MAX_ANSWER_CHARS],
            tactical_hint=self._fresh_hint(claim),
        )

        tools_used: list[str] = []
        reply = ""
        try:
            reply = await asyncio.wait_for(
                self._reason_and_act(request, tools_used), self._turn_timeout
            )
        except (SessionAccessError, SessionNotFoundError):
            raise
        except Exception as exc:  # noqa: BLE001 - the interview continues rule-based
            logger.warning("Turn %d model failed: %s", claim.turn, type(exc).__name__)

        ended_by_model = COMPLETE_MARKER in reply
        reply = reply.replace(COMPLETE_MARKER, "").strip()
        used_fallback = not reply and not ended_by_model
        complete = final_turn or ended_by_model
        if complete:
            reply = f"{reply} {CLOSING_MESSAGE}".strip()
        elif used_fallback:
            reply = self._fallback_question(matrix)

        if ended_by_model and not final_turn:  # claim_turn already closed a final turn
            await self._store.mark_completed()
        if self._critic and not complete and claim.turn % CRITIC_INTERVAL == 0:
            self._start_critic(request, reply)

        return TurnResult(
            reply=reply,
            turn=claim.turn,
            interview_complete=complete,
            used_fallback=used_fallback,
            tools_used=tuple(tools_used),
        )

    async def wait_for_critic(self) -> None:
        """Let pending critic work finish, e.g. before closing the socket."""
        await asyncio.gather(*self._critic_tasks)

    async def _reason_and_act(self, request: ModelRequest, tools_used: list[str]) -> str:
        results: list[dict[str, Any]] = []
        # Each tool step spends budget, then one step to reply and one spare for a
        # model that still asks for tools after the budget is gone.
        for _ in range(self._max_tool_calls + 2):
            remaining = self._max_tool_calls - len(tools_used)
            step = await self._model(
                replace(
                    request,
                    tools=self._toolbox.specs() if remaining else [],
                    tool_calls_remaining=remaining,
                    tool_results=list(results),
                )
            )
            if not step.tool_calls or (not remaining and step.reply.strip()):
                return step.reply
            for call in step.tool_calls:
                if len(tools_used) >= self._max_tool_calls:
                    results.append(
                        {"tool": call.name, "error": "Tool budget used up. Reply now."}
                    )
                    break
                tools_used.append(call.name)
                output = await self._toolbox.execute(call.name, call.arguments)
                results.append({"tool": call.name, **output})
        return ""

    @staticmethod
    def _fresh_hint(claim: TurnClaim) -> str | None:
        hint = (claim.session.get(STATE_FIELD) or {}).get("critic_hint") or {}
        age = claim.turn - int(hint.get("turn") or 0)
        return hint.get("text") if hint and age <= CRITIC_INTERVAL else None

    @staticmethod
    def _fallback_question(matrix: CompetencyMatrix) -> str:
        target = matrix.next_target()
        if target is None:
            return (
                "Thanks. Could you walk me through a recent technical challenge "
                "and how you solved it?"
            )
        return (
            f"Thanks. Let's talk about {target.name}: could you walk me through a "
            "concrete example of how you would apply it, and the trade-offs involved?"
        )

    def _start_critic(self, request: ModelRequest, reply: str) -> None:
        transcript = [
            *request.history,
            {"speaker": "Candidate", "text": request.candidate_text},
            {"speaker": "Interviewer", "text": reply},
        ]
        # Runs in the background so that it never delays the candidate.
        task = asyncio.create_task(self._run_critic(request.turn, transcript))
        self._critic_tasks.add(task)
        task.add_done_callback(self._critic_tasks.discard)

    async def _run_critic(self, turn: int, transcript: list[dict[str, str]]) -> None:
        try:
            matrix = CompetencyMatrix.from_session(await self._store.load())
            hint = _one_sentence(
                await asyncio.wait_for(
                    self._critic(matrix, transcript), self._critic_timeout
                )
            )
            if hint:
                await self._store.save_hint(hint, turn)
        except Exception as exc:  # noqa: BLE001 - the critic is optional
            logger.warning("Shadow critic failed: %s", type(exc).__name__)
