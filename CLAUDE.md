# candAIdate — Engineering & Cloud Session Rules

## Stack
- Frontend: React + Vite in `frontend/`
- Backend: FastAPI (Python) in `app/`, YAML agent prompts, Cloud Firestore, Firebase Auth JWT, WebSockets, Judge0 CE
- Local infra: Docker Compose + Caddy + Cloudflare Tunnel (NOT available inside cloud VMs)

## Architecture Invariants
- Never commit secrets (`serviceAccountKey.json`, `.env`, API keys).
- All user/session authorization MUST derive `uid` and `session_id` from the verified Firebase JWT on the server—never trust LLM tool arguments for session ownership.
- Keep deterministic scoring (`25%` MCQ, `35%` Coding, `40%` Interview) and hard turn caps in Python, outside LLM prompts.
- Preserve existing Gemini -> Groq -> rule-based fallback resilience.
- Guardrails must fail closed on policy errors (never catch exceptions and return `allowed=True`).

## Verification Commands (Run Before Finishing)
- Backend: `pytest -q` (mock Firestore, Gemini/Groq APIs, and Judge0 HTTP calls in unit tests; do not require live credentials or Docker daemon)
- Frontend: `cd frontend && npm ci && npm run build`
