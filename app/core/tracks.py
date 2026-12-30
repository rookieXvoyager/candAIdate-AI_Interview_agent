"""Preparation tracks the browser may select, keyed by the ids in
``frontend/src/lib/tracks.js``.

The client sends only an id. Everything a prompt or the competency matrix sees
comes from this table, so the choice cannot carry free text into the backend.
"""
from dataclasses import dataclass
from typing import Literal, Optional

TrackId = Literal["backend-fastapi", "fullstack-react-node", "ai-ml-engineering", "custom"]
Language = Literal["python", "javascript", "java", "cpp"]


@dataclass(frozen=True)
class Track:
    id: str
    label: str
    skills: tuple[str, ...]
    language: Language


TRACKS = {
    track.id: track
    for track in (
        Track(
            "backend-fastapi",
            "Backend / FastAPI",
            ("Python", "FastAPI", "SQL", "System design"),
            "python",
        ),
        Track(
            "fullstack-react-node",
            "Full-Stack React + Node",
            ("JavaScript", "React", "Node.js", "REST"),
            "javascript",
        ),
        Track(
            "ai-ml-engineering",
            "AI / ML Engineering",
            ("Python", "Machine learning", "Statistics", "LLMs"),
            "python",
        ),
    )
}


def get_track(track_id: Optional[str]) -> Optional[Track]:
    """The selected track, or ``None`` for "custom", unknown or no selection."""
    return TRACKS.get(track_id) if track_id else None
