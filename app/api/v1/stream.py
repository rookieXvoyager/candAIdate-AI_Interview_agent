"""Live interview socket: ``/api/v1/interview/stream/{session_id}?token=<Firebase JWT>``.

The socket only carries messages. Who the candidate is comes from the verified
token, and turns, strikes and the transcript live in Firestore, so a reconnect or a
second socket continues the same interview instead of resetting it.
"""
import asyncio
import json
import logging
from collections import Counter
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect

from app.agents.competency import (
    CLOSED_STATUSES,
    CLOSING_MESSAGE,
    STATE_FIELD,
    STRIKES_FIELD,
    TRANSCRIPT_FIELD,
    AgentTurnController,
    LLMShadowCritic,
    SessionStore,
    initialize_competency_matrix,
    session_track,
)
from app.agents.tools import SessionToolbox
from app.agents.topic_classifier import TopicClassifier
from app.api.v1.evaluate import evaluate_interview_session
from app.core.config import settings
from app.core.db import db
from app.core.guardrails import (
    GuardrailVerdict,
    InputGate,
    LeakDetector,
    Reason,
    StrikeTracker,
    gate_label,
    heuristic_topical_check,
    profile_block,
)
from app.core.security import load_owned_session, uid_from_token, verify_token
from app.services.azure_speech import generate_speech_from_text, transcribe_audio_to_text

logger = logging.getLogger(__name__)
router = APIRouter()

# Covers every prompt in app/prompts/. Built at import, so that a missing prompt
# directory stops the server instead of switching the leak check off.
LEAK_DETECTOR = LeakDetector.from_prompt_dir()

STRIKE_REASONS = frozenset({Reason.PROMPT_INJECTION, Reason.OFF_TOPIC})
# The answer itself may be fine: the page puts it back so it can be sent again.
RETRY_REASONS = frozenset({Reason.TOO_LONG, Reason.POLICY_ERROR})
RULE_BASED = "rule_based"  # provider tag for text that no LLM wrote
TROUBLE_MESSAGE = "I'm having trouble on my side. Could you send that answer again?"

WS_POLICY_VIOLATION = 1008
WS_SERVER_ERROR = 1011

# Open sockets per session. A dropped connection can be noticed long after the
# candidate has reconnected, and must not end the interview under them.
_open_sockets: Counter[str] = Counter()
_pending_evaluations: dict[str, asyncio.Task[None]] = {}


class LiveInterview:
    """One socket's side of an interview."""

    def __init__(self, websocket: WebSocket, store: SessionStore):
        self._websocket = websocket
        self._store = store
        # Set by start(), unless the interview is already over.
        self._gate: Optional[InputGate] = None
        self._classifier: Optional[TopicClassifier] = None
        self._controller: Optional[AgentTurnController] = None
        self._finished = False
        self._unsaved: list[dict[str, Any]] = []

    # ------------------------------------------------------------------ setup
    async def start(self) -> None:
        session = await self._store.begin_interview()
        strikes = session.get(STRIKES_FIELD)
        # Raises on a corrupt count: better no interview than a clean slate.
        tracker = StrikeTracker(0 if strikes is None else strikes)
        if (
            tracker.exhausted
            or session.get("status") in CLOSED_STATUSES
            or (session.get(STATE_FIELD) or {}).get("completed")
        ):
            await self._finish(CLOSING_MESSAGE)
            return

        profile = await self._store.load_profile()  # already gated
        await initialize_competency_matrix(self._store, profile=profile)

        greeting, question = self._opening(session, profile)
        self._classifier = TopicClassifier(
            session_track(session),
            question=question,
            provider_timeout=settings.TOPIC_CLASSIFIER_TIMEOUT_SECONDS,
        )
        self._gate = InputGate(
            self._classifier.check
            if settings.TOPIC_CLASSIFIER_ENABLED
            else heuristic_topical_check,
            strikes=tracker,
            topical_timeout=self._classifier.total_timeout,
        )
        self._controller = AgentTurnController(
            SessionToolbox(self._store),
            critic=LLMShadowCritic(),
            leak_detector=LEAK_DETECTOR,
            candidate_profile=profile_block(profile),
        )
        await self.save_transcript()
        await self._websocket.send_json(
            {
                "type": "ai_response",
                "text": greeting,
                "audio_base64": await generate_speech_from_text(greeting),
            }
        )

    def _opening(self, session: dict, profile: dict) -> tuple[str, str]:
        """Return ``(what to say, the question the candidate is answering)``."""
        name = gate_label(profile.get("candidate_name"), "").split()
        first_name = name[0] if name else "there"
        turns = [t for t in session.get(TRANSCRIPT_FIELD) or [] if isinstance(t, dict)]
        if any(t.get("speaker") == "Candidate" for t in turns):
            question = next(
                (str(t["text"]) for t in reversed(turns)
                 if t.get("speaker") == "Interviewer" and t.get("text")),
                "Could you continue with your last answer?",
            )
            return f"Welcome back, {first_name}! Let's continue. {question}", question

        greeting = (
            f"Hi {first_name}! Let's get started. Could you briefly introduce yourself?"
        )
        self._queue("0-greeting", "Interviewer", greeting, provider=RULE_BASED)
        return greeting, greeting

    # --------------------------------------------------------------- messages
    async def run(self) -> None:
        """Handle messages until the client disconnects."""
        while True:
            try:
                message = json.loads(await self._websocket.receive_text())
            except ValueError:
                continue
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            if kind == "ping":
                await self._websocket.send_json({"type": "pong"})
            elif kind not in ("text", "audio"):
                continue
            elif self._finished:
                await self._finish(CLOSING_MESSAGE)
            elif kind == "text":
                await self._answer(message.get("text", ""))
            else:
                await self._answer(await self._transcribe(message))

    async def _transcribe(self, message: dict) -> str:
        audio = message.get("audio_base64")
        text = await transcribe_audio_to_text(audio) if isinstance(audio, str) else ""
        if text:
            await self._websocket.send_json({"type": "user_text", "text": text})
        return text or ""

    async def _answer(self, text: Any) -> None:
        try:
            verdict = await self._gate.check(text)
            if not verdict.allowed:
                # No turn is claimed, and the text reaches neither the
                # interviewer nor the transcript that is graded later.
                verdict = await self._persist_strike(verdict)
                await self._say(
                    verdict.redirect_message,
                    complete=verdict.terminate,
                    retry=verdict.reason in RETRY_REASONS,
                    guardrail={
                        "reason": verdict.reason.value,
                        "strikes": verdict.strikes,
                        "max_strikes": self._gate.strikes.max_strikes,
                    },
                )
                return

            answer = verdict.sanitized_text
            result = await self._controller.run_turn(answer)
            if not result.refused:
                self._queue(f"{result.turn}-candidate", "Candidate", answer)
                self._queue(
                    f"{result.turn}-interviewer",
                    "Interviewer",
                    result.reply,
                    # Lets evaluation pick a judge from another model family.
                    provider=result.provider or RULE_BASED,
                )
                # Before replying: the browser asks for the evaluation as soon as
                # it hears that the interview is complete.
                await self.save_transcript()
            self._classifier.question = result.reply
            await self._say(result.reply, complete=result.interview_complete)
        except WebSocketDisconnect:
            raise
        except Exception as exc:  # noqa: BLE001 - e.g. a Firestore hiccup
            # Type only: messages can quote the candidate.
            logger.error("Interview turn failed: %s", type(exc).__name__)
            await self._say(TROUBLE_MESSAGE, retry=True)

    async def _persist_strike(self, verdict: GuardrailVerdict) -> GuardrailVerdict:
        """Store a strike, and return the verdict that matches the stored count."""
        if verdict.reason not in STRIKE_REASONS:
            return verdict
        tracker = self._gate.strikes
        # Another socket may have added strikes that this one has not seen.
        tracker.count = max(tracker.count, await self._store.record_strike())
        if tracker.exhausted:
            return await self._gate.check("")  # the strike-limit verdict
        return verdict.model_copy(update={"strikes": tracker.count})

    async def _say(
        self,
        text: str,
        *,
        complete: bool = False,
        retry: bool = False,
        guardrail: Optional[dict] = None,
    ) -> None:
        payload = {
            "type": "ai_message",
            "content": text,
            "text": text,
            "audio_base64": await generate_speech_from_text(text),
            "interview_complete": complete,
            "retry": retry,
        }
        if guardrail:
            payload["guardrail"] = guardrail
        await self._websocket.send_json(payload)
        if complete:
            await self._finish(text)

    async def _finish(self, text: str) -> None:
        """Tell the client it is over. The client closes the socket."""
        self._finished = True
        await self._websocket.send_json(
            {"type": "interview_complete", "content": text, "text": text}
        )

    # ------------------------------------------------------------- transcript
    def _queue(
        self, turn_id: str, speaker: str, text: str, provider: Optional[str] = None
    ) -> None:
        entry = {"turn_id": turn_id, "speaker": speaker, "text": text}
        if provider:
            entry["provider"] = provider
        self._unsaved.append(entry)

    async def save_transcript(self) -> None:
        """Store queued entries. After a failure they stay queued for next time;
        ``turn_id`` keeps a repeated write from duplicating them."""
        if not self._unsaved:
            return
        try:
            await self._store.append_transcript(self._unsaved)
            self._unsaved = []
        except Exception as exc:  # noqa: BLE001 - retried on the next save
            logger.error("Saving the transcript failed: %s", type(exc).__name__)

    async def wait_for_critic(self) -> None:
        if self._controller:
            await self._controller.wait_for_critic()


async def _evaluate_later(session_id: str) -> None:
    """Grade a session whose browser never came back to ask for it."""
    await asyncio.sleep(settings.AUTO_EVALUATE_DELAY_SECONDS)
    try:
        snapshot = await asyncio.to_thread(
            db.collection("sessions").document(session_id).get
        )
        status = (snapshot.to_dict() or {}).get("status")
        if status == "ready_for_evaluation" and not _open_sockets[session_id]:
            await evaluate_interview_session(session_id)
    except Exception as exc:  # noqa: BLE001 - the feedback page can still ask
        logger.error("Automatic evaluation failed: %s", type(exc).__name__)


def _schedule_evaluation(session_id: str) -> None:
    _cancel_evaluation(session_id)
    task = asyncio.create_task(_evaluate_later(session_id))
    _pending_evaluations[session_id] = task

    def forget(done: asyncio.Task) -> None:
        if _pending_evaluations.get(session_id) is done:
            del _pending_evaluations[session_id]

    task.add_done_callback(forget)


def _cancel_evaluation(session_id: str) -> None:
    task = _pending_evaluations.pop(session_id, None)
    if task:
        task.cancel()


@router.websocket("/stream/{session_id}")
async def interview_stream(
    websocket: WebSocket, session_id: str, token: Optional[str] = Query(None)
):
    # Accept first: a refusal before this reaches the browser without a reason.
    await websocket.accept()
    try:
        uid = uid_from_token(await verify_token(token))
        context, session = await load_owned_session(db, session_id, uid)
        if session.get("status") == "cancelled":
            raise HTTPException(409, "This interview was cancelled.")
    except HTTPException as exc:
        await websocket.close(WS_POLICY_VIOLATION, reason=exc.detail)
        return
    except Exception as exc:  # noqa: BLE001 - fail closed
        logger.error("Opening the interview failed: %s", type(exc).__name__)
        await websocket.close(WS_SERVER_ERROR)
        return

    store = SessionStore.for_context(db, context)
    interview = LiveInterview(websocket, store)
    session_id = context.session_id
    _open_sockets[session_id] += 1
    _cancel_evaluation(session_id)
    try:
        await interview.start()
        await interview.run()
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001
        logger.error("The interview socket failed: %s", type(exc).__name__)
        await _close_quietly(websocket)
    finally:
        _open_sockets[session_id] -= 1
        if _open_sockets[session_id] <= 0:
            del _open_sockets[session_id]
        try:
            await interview.save_transcript()
            if not _open_sockets[session_id]:
                await store.end_interview()
                _schedule_evaluation(session_id)
            await interview.wait_for_critic()
        except Exception as exc:  # noqa: BLE001
            logger.error("Closing the interview failed: %s", type(exc).__name__)


async def _close_quietly(websocket: WebSocket) -> None:
    try:
        await websocket.close(WS_SERVER_ERROR)
    except RuntimeError:  # The client is already gone.
        pass
