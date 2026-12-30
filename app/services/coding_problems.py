"""Track-specific coding problems: create them, store them, look them up.

Generated problems live in their own collection, in the ``coding_bank`` document
shape. ``seed_db.py`` wipes ``coding_bank`` whenever it runs, and a problem written
for one candidate does not belong in everyone's list. The session document holds
only the problem's id, because the browser can read its own session.
"""
import asyncio
import logging
from typing import Any, Mapping, Optional

from app.agents.coding_verifier import CodingProblemAgent, ProblemRequest
from app.agents.competency import SessionStore, session_track
from app.core.guardrails import ServerContext
from app.core.security import is_document_id
from app.core.tracks import get_track

logger = logging.getLogger(__name__)

BANK = "coding_bank"
GENERATED = "generated_problems"
PROBLEM_FIELD = "coding_problem"  # on the session: {"status", "question_id"}
QUESTIONS_PER_SESSION = 3

# An allowlist: a new field on a stored problem stays private until listed here.
PUBLIC_FIELDS = (
    "id",
    "title",
    "difficulty",
    "description",
    "starter_code",
    "visible_test_cases",
)
_DIFFICULTY = {"entry": "Easy", "mid": "Medium", "senior": "Hard"}


def problem_request(session: Mapping[str, Any], profile: Mapping[str, Any]) -> ProblemRequest:
    """Build the generator's brief from the session's track and a gated profile."""
    track = get_track(session.get("track_id"))
    skills = [
        *(track.skills if track else ()),
        *(profile.get("matched_competencies") or []),
        *(profile.get("core_skills") or []),
    ]
    level = str(profile.get("experience_level") or "").casefold()
    return ProblemRequest(
        track=session_track(session),
        difficulty=next((d for key, d in _DIFFICULTY.items() if key in level), "Medium"),
        skills=list(dict.fromkeys(skills))[:8],
        language=track.language if track else "python",
    )


async def prepare_problem(
    db: Any,
    context: ServerContext,
    request: ProblemRequest,
    agent: Optional[CodingProblemAgent] = None,
) -> None:
    """Generate, verify and store one problem for the session.

    Runs in the background while the candidate takes the quiz. Until it finishes,
    or if it fails, the session simply uses the curated bank.
    """
    try:
        store = SessionStore.for_context(db, context)
        outcome = await (agent or CodingProblemAgent()).create_problem(request)
        if outcome.verified:
            document = {
                **outcome.problem.to_bank_document(),  # without the solution
                "uid": context.uid,
                "session_id": context.session_id,
                "track": request.track,
            }
            reference = db.collection(GENERATED).document(outcome.problem.id)
            await asyncio.to_thread(reference.set, document)
            link = {"status": "ready", "question_id": outcome.problem.id}
        else:
            link = {"status": "fallback"}
        await store.mutate(lambda _: ({PROBLEM_FIELD: link}, None))
    except Exception as exc:  # noqa: BLE001 - the curated bank still works
        logger.warning("Preparing a coding problem failed: %s", type(exc).__name__)


def _load_generated(
    db: Any, question_id: Any, context: Optional[ServerContext]
) -> Optional[dict[str, Any]]:
    if context is None or not is_document_id(question_id):
        return None
    snapshot = db.collection(GENERATED).document(question_id).get()
    problem = (snapshot.to_dict() or {}) if snapshot.exists else {}
    owner = (problem.get("uid"), problem.get("session_id"))
    return problem if owner == (context.uid, context.session_id) else None


def load_problem(
    db: Any, question_id: str, context: ServerContext
) -> Optional[dict[str, Any]]:
    """The full problem, hidden tests included. Never return it to a client."""
    if not is_document_id(question_id):
        return None
    snapshot = db.collection(BANK).document(question_id).get()
    if snapshot.exists:
        return snapshot.to_dict() or {}
    return _load_generated(db, question_id, context)


def list_questions(
    db: Any,
    context: Optional[ServerContext] = None,
    session: Optional[Mapping[str, Any]] = None,
) -> list[dict[str, Any]]:
    """What a candidate may see: their own generated problem, then curated ones."""
    link = (session or {}).get(PROBLEM_FIELD)
    link = link if isinstance(link, Mapping) else {}
    own = _load_generated(db, link.get("question_id"), context)
    curated = db.collection(BANK).limit(QUESTIONS_PER_SESSION).stream()
    problems = [own] if own else []
    problems += [snapshot.to_dict() or {} for snapshot in curated]
    return [
        {field: problem[field] for field in PUBLIC_FIELDS if field in problem}
        for problem in problems[:QUESTIONS_PER_SESSION]
    ]
