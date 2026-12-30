"""Firebase authentication and session ownership.

Every route that touches a session goes through ``load_owned_session``. The
``ServerContext`` it returns is the only source of ``uid`` and ``session_id``
from then on: a session id sent by a client is just a claim until it is checked
here, and nothing an LLM produces is ever used as an identity.
"""
import asyncio
import logging
import re
from typing import Any, Dict, Optional, Tuple

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from firebase_admin import auth

from app.core.guardrails import ServerContext

# auto_error is off so that a missing header is a 401 on every FastAPI version.
_bearer = HTTPBearer(auto_error=False)

# Also keeps "/" and reserved "__x__" ids away from Firestore's document().
_DOCUMENT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")


def is_document_id(value: Any) -> bool:
    return isinstance(value, str) and _DOCUMENT_ID.fullmatch(value) is not None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def verify_token(token: Optional[str]) -> Dict[str, Any]:
    """Return the decoded Firebase ID token, or raise HTTP 401."""
    if not token:
        raise _unauthorized("Authentication required")
    try:
        # Runs in a thread: fetching Google's signing keys does network I/O.
        return await asyncio.to_thread(auth.verify_id_token, token)
    except Exception as e:
        raise _unauthorized("Invalid or expired Firebase token") from e


def uid_from_token(decoded_token: Dict[str, Any]) -> str:
    uid = decoded_token.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        raise _unauthorized("Token doesn't contain a valid user ID")
    return uid


_URL_TOKEN = re.compile(r"(?<=[?&]token=)[^&\s\"]+")


class RedactUrlTokens(logging.Filter):
    """Browsers cannot set headers on a WebSocket, so the interview socket gets its
    token in the URL, and uvicorn logs URLs."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(
                _URL_TOKEN.sub("[redacted]", arg) if isinstance(arg, str) else arg
                for arg in record.args
            )
        return True


async def verify_firebase_token(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(_bearer),
) -> Dict[str, Any]:
    """Dependency to verify the Firebase JWT in the Authorization header."""
    return await verify_token(credentials.credentials if credentials else None)


async def get_current_user_uid(
    decoded_token: Dict[str, Any] = Depends(verify_firebase_token),
) -> str:
    """Dependency that extracts just the user ID from the verified token."""
    return uid_from_token(decoded_token)


async def load_owned_session(
    db: Any, session_id: Any, uid: str
) -> Tuple[ServerContext, Dict[str, Any]]:
    """Check that ``uid`` (from a verified token) owns ``session_id``.

    Raises HTTP 404 for an unknown session and 403 for someone else's.
    """
    missing = HTTPException(status_code=404, detail="Interview session not found.")
    if not is_document_id(session_id):
        raise missing
    snapshot = await asyncio.to_thread(
        db.collection("sessions").document(session_id).get
    )
    if not snapshot.exists:
        raise missing
    session = snapshot.to_dict() or {}
    if session.get("uid") != uid:
        raise HTTPException(
            status_code=403, detail="You do not own this interview session."
        )
    return ServerContext(uid=uid, session_id=session_id), session
