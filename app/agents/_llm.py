"""Shared structured-output helper for the agentic modules.

Keeps the project's Gemini -> Groq resilience in one place. The final, rule-based
step belongs to each caller, which knows what a safe default looks like, so this
module raises ``LLMUnavailableError`` once both providers have failed.

Settings and SDKs are imported lazily so that importing an agent module never
needs credentials.
"""
import asyncio
import json
import logging
import os
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)

_PROMPT_DIR = os.path.join(os.path.dirname(__file__), "..", "prompts")


class LLMUnavailableError(RuntimeError):
    """Neither Gemini nor Groq produced a schema-valid response."""


def load_prompt(filename: str, default: str) -> str:
    """Read ``system_instruction`` from the YAML prompt registry."""
    try:
        with open(os.path.join(_PROMPT_DIR, filename), "r", encoding="utf-8") as file:
            data = yaml.safe_load(file) or {}
        return data.get("system_instruction") or default
    except FileNotFoundError:
        return default


def _parse(text: str | None, schema: type[T]) -> T:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1].rsplit("```", 1)[0]
    return schema.model_validate_json(cleaned)


async def _call_gemini(system: str, prompt: str, temperature: float) -> str | None:
    from google import genai
    from google.genai import types

    from app.agents._gemini import generate_with_fallback
    from app.core.config import settings

    client = genai.Client(api_key=settings.GEMINI_API_KEY)
    response = await asyncio.to_thread(
        generate_with_fallback,
        client,
        models=settings.resolved_models,
        contents=prompt,
        config=types.GenerateContentConfig(
            system_instruction=system,
            response_mime_type="application/json",
            temperature=temperature,
        ),
    )
    return response.text


async def _call_groq(system: str, prompt: str, temperature: float) -> str | None:
    from groq import AsyncGroq

    from app.core.config import settings

    if not settings.GROQ_API_KEY:
        raise RuntimeError("GROQ_API_KEY is not configured")
    async with AsyncGroq(api_key=settings.GROQ_API_KEY) as client:
        completion = await client.chat.completions.create(
            model=settings.GROQ_MODEL,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            temperature=temperature,
            response_format={"type": "json_object"},
        )
    return completion.choices[0].message.content


async def generate_tagged(
    *,
    system: str,
    prompt: str,
    schema: type[T],
    temperature: float = 0.4,
    provider_timeout: float | None = None,
) -> tuple[T, str]:
    """Return a ``schema`` instance and the provider that wrote it: ``"gemini"``,
    or ``"groq"`` if Gemini fails.

    The schema travels in the prompt (rather than Gemini's ``response_schema``)
    because free-form maps such as tool arguments are not portable across both
    providers. Output that does not validate counts as a provider failure, and so
    does taking longer than ``provider_timeout`` seconds: a provider that hangs
    must not use up the time the next one needs.
    """
    system = (
        f"{system}\n\nRespond ONLY with one raw JSON object matching this JSON schema:\n"
        f"{json.dumps(schema.model_json_schema())}"
    )
    last_error: Exception | None = None
    for name, call in (("gemini", _call_gemini), ("groq", _call_groq)):
        try:
            text = await asyncio.wait_for(
                call(system, prompt, temperature), provider_timeout
            )
            return _parse(text, schema), name
        except Exception as exc:  # noqa: BLE001 - any failure moves to the next provider
            # Type only: provider and validation errors can echo candidate data.
            logger.warning("%s structured call failed: %s", name, type(exc).__name__)
            last_error = exc
    raise LLMUnavailableError("All LLM providers failed") from last_error


async def generate_structured(**request: Any) -> Any:
    """``generate_tagged`` for callers that do not need the provider."""
    result, _ = await generate_tagged(**request)
    return result
