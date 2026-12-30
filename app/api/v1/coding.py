import asyncio
import os

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.agents.competency import CLOSED_STATUSES, SessionClosedError, SessionStore
from app.core.security import get_current_user_uid, load_owned_session
from app.services.coding_problems import list_questions, load_problem

try:
    from app.core.db import db
except ImportError:
    try:
        from app.core.firebase import db
    except ImportError:
        db = None

router = APIRouter(tags=["coding"])

# ---------------------------------------------------------------------------
# Judge0 Configuration & Mappings
# ---------------------------------------------------------------------------
# Points to the internal Docker service name, not localhost!
JUDGE0_URL   = os.getenv("JUDGE0_URL") or "http://judge0-server:2358"
# Must match AUTHN_TOKEN in your judge0.conf
JUDGE0_TOKEN = os.getenv("JUDGE0_AUTH_TOKEN") or "YourSecureToken"

HEADERS = {
    "Content-Type":  "application/json",
    "X-Auth-Token":  JUDGE0_TOKEN,
}

# Judge0 CE language IDs
LANGUAGE_IDS = {
    "python":     71,   # Python 3.8.1
    "javascript": 63,   # Node.js 12.14.0
    "java":       62,   # Java (OpenJDK 13.0.1)
    "cpp":        54,   # C++ (GCC 9.2.0)
    "rust":       73,   # Rust 1.40.0
}

# Per-language cpu_time_limit sent with each submission (seconds)
# Java gets extra time to absorb the heavy JVM startup
CPU_LIMITS = {
    "java":       10,
    "cpp":        5,
    "rust":       5,
    "python":     5,
    "javascript": 5,
}

# Submitted code is stored on the session document, which Firestore caps at 1 MiB.
MAX_CODE_CHARS = 50_000

# Request Schemas. `session_id` is only the client's claim: load_owned_session
# checks it against the verified token before anything uses it.
class ExecutionRequest(BaseModel):
    code: str = Field(max_length=MAX_CODE_CHARS)
    language: str
    question_id: str
    custom_input: str | None = Field(default=None, max_length=MAX_CODE_CHARS)

class SubmitRequest(BaseModel):
    code: str = Field(max_length=MAX_CODE_CHARS)
    language: str
    question_id: str
    session_id: str

class CodingSkipRequest(BaseModel):
    session_id: str


async def _submit_to_judge0(
    client: httpx.AsyncClient,
    source_code: str,
    language: str,
    stdin: str = "",
) -> dict:
    """POST a submission to Judge0 and wait synchronously for the result."""
    lang    = language.lower()
    lang_id = LANGUAGE_IDS.get(lang)
    if not lang_id:
        raise ValueError(f"Unsupported language: {language}")

    payload = {
        "source_code":    source_code,
        "language_id":    lang_id,
        "stdin":          stdin,
        "cpu_time_limit": CPU_LIMITS.get(lang, 5),
        "cpu_extra_time": 2,
        "wall_time_limit": CPU_LIMITS.get(lang, 5) + 5,
        "memory_limit":   524288,   # 512 MB in KB
    }

    # wait=true makes Judge0 block until execution completes (synchronous mode)
    response = await client.post(
        f"{JUDGE0_URL}/submissions?base64_encoded=false&wait=true",
        json=payload,
        headers=HEADERS,
        timeout=40.0,
    )
    response.raise_for_status()
    return response.json()


def _parse_judge0(data: dict) -> dict:
    """Normalize a Judge0 response into our standard frontend format."""
    status_id = data.get("status", {}).get("id", 13)
    stdout     = (data.get("stdout")         or "").strip()
    stderr     = (data.get("stderr")         or "").strip()
    ce_output  = (data.get("compile_output") or "").strip()

    if status_id == 3:          # Accepted
        return {"status": "success", "output": stdout or "No output.", "passed": True}
    elif status_id == 5:        # Time Limit Exceeded
        return {"status": "error",   "message": "Time Limit Exceeded: Your code took too long."}
    elif status_id == 6:        # Compilation Error
        return {"status": "error",   "message": f"Compilation Error:\n{ce_output}"}
    elif status_id == 12:       # Memory Limit Exceeded
        return {"status": "error",   "message": "Memory Limit Exceeded."}
    elif status_id in (7, 8, 9, 10, 11):  # Runtime Errors
        return {"status": "error",   "message": f"Runtime Error:\n{stderr or stdout}"}
    else:
        return {"status": "error",   "message": f"Execution failed (status {status_id}):\n{stderr}"}


def _require_db():
    if not db:
        raise HTTPException(status_code=503, detail="Database not connected.")
    return db


async def _open_session(session_id: str, uid: str) -> SessionStore:
    """The caller's own session, provided it still accepts code."""
    context, session = await load_owned_session(_require_db(), session_id, uid)
    if session.get("status") in CLOSED_STATUSES:
        raise HTTPException(status_code=409, detail="This interview session is closed.")
    return SessionStore.for_context(db, context)


async def _save_coding_result(store: SessionStore, result: dict) -> None:
    try:
        await store.save_coding_result(result)
    except SessionClosedError as exc:  # Closed while the code was running.
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ---------------------------------------------------------------------------
# Route 1 — Fetch Questions
# ---------------------------------------------------------------------------
@router.get("/questions")
async def get_coding_questions(
    session_id: str | None = None, uid: str = Depends(get_current_user_uid)
):
    """
    The session's own generated problem, if it is ready, then curated ones.
    Hidden tests and reference solutions are never part of the response.
    """
    context, session = None, None
    if session_id is not None:
        context, session = await load_owned_session(_require_db(), session_id, uid)
    try:
        questions = await asyncio.to_thread(list_questions, _require_db(), context, session)
    except HTTPException:
        raise
    except Exception as e:
        print(f"🚨 [Coding] Loading questions failed: {type(e).__name__}")
        raise HTTPException(status_code=500, detail="Could not load coding questions.") from e
    if not questions:
        raise HTTPException(status_code=404, detail="No coding questions found.")
    return questions


# ---------------------------------------------------------------------------
# Route 2 — Run Code (Single Execution for Editor Console)
# ---------------------------------------------------------------------------
@router.post("/execute")
async def execute_code(req: ExecutionRequest, uid: str = Depends(get_current_user_uid)):
    if req.language.lower() not in LANGUAGE_IDS:
        raise HTTPException(status_code=400, detail="Unsupported language")
    
    try:
        safe_input = (req.custom_input or "") + "\n"
        async with httpx.AsyncClient() as client:
            data = await _submit_to_judge0(client, req.code, req.language, safe_input)
        return _parse_judge0(data)
    except httpx.ConnectError:
        return {"status": "error", "message": "Cannot reach Judge0. Are the Docker containers running?"}
    except Exception as e:
        return {"status": "error", "message": f"Execution error: {e}"}


# ---------------------------------------------------------------------------
# Route 3 — Submit (Evaluate All Hidden Test Cases)
# ---------------------------------------------------------------------------
@router.get("/session/{session_id}")
async def get_coding_session(session_id: str, uid: str = Depends(get_current_user_uid)):
    context, session = await load_owned_session(_require_db(), session_id, uid)
    result = session.get("coding_result")
    if isinstance(result, dict) and result.get("verdicts"):
        # Older sessions stored the hidden tests' expected outputs here.
        verdicts = [
            {k: v for k, v in verdict.items() if k != "expected_output"}
            for verdict in result["verdicts"]
        ]
        result = {**result, "verdicts": verdicts}
    return {
        "session_id": context.session_id,
        "status": session.get("status"),
        "coding_result": result,
    }


@router.post("/submit")
async def submit_question(req: SubmitRequest, uid: str = Depends(get_current_user_uid)):
    store = await _open_session(req.session_id, uid)

    if req.language.lower() not in LANGUAGE_IDS:
        raise HTTPException(status_code=400, detail="Unsupported language")

    try:
        problem = await asyncio.to_thread(load_problem, db, req.question_id, store.context)
    except Exception as e:
        print(f"🚨 [submit] Loading the question failed: {type(e).__name__}")
        return {"status": "error", "message": "The question could not be loaded."}

    if problem is None:
        return {"status": "error", "message": "Question not found."}

    hidden_cases = problem.get("hidden_test_cases", [])
    if not hidden_cases:
        return {"status": "error", "message": "No hidden test cases found."}

    passed     = 0
    infra_fail = 0
    total      = len(hidden_cases)
    # Saved on the session, which the browser can read: no expected outputs.
    verdicts = []

    # Use a single AsyncClient session for all requests to avoid TCP overhead
    async with httpx.AsyncClient() as client:
        for idx, tc in enumerate(hidden_cases):
            try:
                safe_input = tc.get("input", "") + "\n"
                data       = await _submit_to_judge0(client, req.code, req.language, safe_input)
                result     = _parse_judge0(data)

                # Check if it was a compilation error so we can short-circuit early
                if data.get("status", {}).get("id") == 6:
                    print(f"[submit] TC {idx+1}: Compilation failed, stopping early.")
                    verdicts.append({
                        "index": idx,
                        "status": "compilation_error",
                        "stdout": data.get("stdout"),
                    })
                    break

                if result["status"] == "success":
                    # Judge0 sends null when a program correctly prints nothing.
                    stdout   = (data.get("stdout") or "").strip()
                    expected = tc.get("expected_output", "").strip()
                    if stdout == expected:
                        passed += 1
                        verdict = "passed"
                        print(f"[submit] TC {idx+1}: PASS")
                    else:
                        verdict = "failed"
                        print(f"[submit] TC {idx+1}: WRONG")
                else:
                    verdict = "infra_error"
                    print(f"[submit] TC {idx+1}: {result.get('message', '')[:80]}")
                verdicts.append({
                    "index": idx,
                    "status": verdict,
                    "stdout": data.get("stdout"),
                })

            except Exception as exc:
                print(f"[submit] TC {idx+1}: infra error — {exc}")
                infra_fail += 1
                verdicts.append({
                    "index": idx,
                    "status": "infra_error",
                    "stdout": None,
                })

    result_payload: dict = {"status": "success", "passed": passed, "total": total}
    if infra_fail:
        result_payload["warning"] = f"{infra_fail} case(s) failed due to sandbox load. Resubmit to retry."

    await _save_coding_result(
        store,
        {
            "passed": passed,
            "total": total,
            "warning": result_payload.get("warning"),
            "session_id": store.context.session_id,
            "problem": {
                "question_id": req.question_id,
                "language": req.language,
            },
            "submitted_code": req.code,
            "verdicts": verdicts,
            "attempted": True,
            "skipped": False,
        },
    )

    return result_payload


@router.post("/skip")
async def skip_coding(req: CodingSkipRequest, uid: str = Depends(get_current_user_uid)):
    store = await _open_session(req.session_id, uid)
    await _save_coding_result(
        store,
        {
            "skipped": True,
            "passed": 0,
            "total": 0,
            "session_id": store.context.session_id,
        },
    )
    return {"status": "success", "skipped": True}
