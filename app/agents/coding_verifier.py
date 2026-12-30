"""Self-verifying coding problem agent: generate -> run in Judge0 -> repair.

A generated problem is returned only after its reference solution has passed every
visible and hidden test case in Judge0. After ``MAX_ATTEMPTS`` failures the caller
gets a curated fallback problem instead, marked ``verified=False``.
"""
import asyncio
import json
import logging
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

from app.agents._llm import generate_structured, load_prompt

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3  # Hard ceiling: the first draft plus two repairs.
MAX_REPORTED_FAILURES = 3
MAX_OUTPUT_CHARS = 1000
VISIBLE_CASES = (1, 5)
HIDDEN_CASES = (5, 12)

# Judge0 status ids
_ACCEPTED = 3
_TIME_LIMIT = 5
_COMPILE_ERROR = 6
_PROGRAM_ERRORS = range(4, 13)  # Anything else is the sandbox's fault, not the draft's.


class ProblemRequest(BaseModel):
    track: str = "Software Engineer"
    difficulty: Literal["Easy", "Medium", "Hard"] = "Medium"
    skills: list[str] = Field(default_factory=list)
    language: Literal["python", "javascript", "java", "cpp"] = "python"


class TestCase(BaseModel):
    __test__ = False  # Not a pytest class.

    input: str
    expected_output: str


class ProblemDraft(BaseModel):
    title: str = Field(min_length=1)
    description: str = Field(min_length=1)
    starter_code: dict[str, str]
    reference_solution: str = Field(min_length=1)
    visible_test_cases: list[TestCase]
    hidden_test_cases: list[TestCase]


class CodingProblem(ProblemDraft):
    """Server-side problem. Never send this object to the browser."""

    id: str
    difficulty: str

    def to_bank_document(self) -> dict[str, Any]:
        """The ``coding_bank`` document shape.

        Leaves out the reference solution because ``GET /questions`` strips only
        ``hidden_test_cases`` before returning a stored document.
        """
        return self.model_dump(exclude={"reference_solution"})

    def to_public(self) -> dict[str, Any]:
        """What a candidate may see."""
        return self.model_dump(exclude={"reference_solution", "hidden_test_cases"})


@dataclass(frozen=True)
class ProblemOutcome:
    problem: CodingProblem
    verified: bool
    attempts: int
    # Why each failed attempt failed. Server logs only: may quote hidden tests.
    failures: tuple[str, ...] = ()


class ProblemAuthor(Protocol):
    async def draft(self, request: ProblemRequest) -> ProblemDraft: ...

    async def repair(
        self, request: ProblemRequest, previous: ProblemDraft, failures: list[str]
    ) -> ProblemDraft: ...


# (source_code, language, stdin) -> raw Judge0 response
CodeExecutor = Callable[[str, str, str], Awaitable[dict[str, Any]]]


class LLMProblemAuthor:
    """Default author: Gemini, then Groq."""

    async def _ask(self, payload: dict[str, Any]) -> ProblemDraft:
        return await generate_structured(
            system=load_prompt(
                "coding_verifier_v1.yaml",
                "You write original coding interview problems that use stdin and stdout.",
            ),
            prompt=json.dumps(payload, ensure_ascii=False),
            schema=ProblemDraft,
        )

    async def draft(self, request: ProblemRequest) -> ProblemDraft:
        return await self._ask({"request": request.model_dump()})

    async def repair(
        self, request: ProblemRequest, previous: ProblemDraft, failures: list[str]
    ) -> ProblemDraft:
        return await self._ask(
            {
                "request": request.model_dump(),
                "previous_draft": previous.model_dump(),
                "failures": failures,
            }
        )


async def execute_on_judge0(source_code: str, language: str, stdin: str) -> dict[str, Any]:
    """Default executor: the same Judge0 client and limits candidates run under."""
    import httpx

    from app.api.v1.coding import _submit_to_judge0

    async with httpx.AsyncClient() as client:
        return await _submit_to_judge0(client, source_code, language, stdin)


class SandboxError(RuntimeError):
    """Judge0 gave no verdict on the program."""


def _shorten(text: Any) -> str:
    return str(text or "").strip()[:MAX_OUTPUT_CHARS]


def _structural_problems(draft: ProblemDraft, language: str) -> list[str]:
    """Reject drafts that could pass Judge0 without testing anything."""
    problems = []
    for label, cases, (low, high) in (
        ("visible_test_cases", draft.visible_test_cases, VISIBLE_CASES),
        ("hidden_test_cases", draft.hidden_test_cases, HIDDEN_CASES),
    ):
        if not low <= len(cases) <= high:
            problems.append(f"{label} must have {low} to {high} cases, got {len(cases)}.")
    inputs = [c.input.strip() for c in draft.visible_test_cases + draft.hidden_test_cases]
    if len(set(inputs)) != len(inputs):
        problems.append("Every visible and hidden test input must be distinct.")
    if len({c.expected_output.strip() for c in draft.hidden_test_cases}) < 2:
        problems.append("hidden_test_cases must have at least two different outputs.")
    starter = draft.starter_code.get(language, "").strip()
    if not starter:
        problems.append(f"starter_code must include {language}.")
    elif starter == draft.reference_solution.strip():
        problems.append("starter_code must not contain the solution.")
    return problems


class CodingProblemAgent:
    """Runs the bounded generate/verify/repair loop. Always returns a problem."""

    def __init__(
        self,
        *,
        author: ProblemAuthor | None = None,
        executor: CodeExecutor = execute_on_judge0,
        fallback: Callable[[ProblemRequest], CodingProblem] | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        author_timeout: float = 60.0,
    ):
        self._author = author or LLMProblemAuthor()
        self._executor = executor
        self._fallback = fallback or (lambda _: FALLBACK_PROBLEM.model_copy(deep=True))
        self._max_attempts = max(1, min(max_attempts, MAX_ATTEMPTS))
        self._author_timeout = author_timeout

    async def create_problem(self, request: ProblemRequest) -> ProblemOutcome:
        log: list[str] = []
        draft: ProblemDraft | None = None
        failures: list[str] = []

        for attempt in range(1, self._max_attempts + 1):
            # A sandbox failure leaves `failures` empty: run the same draft again
            # rather than "repair" something that was never shown to be wrong.
            if draft is None or failures:
                try:
                    draft = await asyncio.wait_for(
                        self._author.repair(request, draft, failures)
                        if draft
                        else self._author.draft(request),
                        self._author_timeout,
                    )
                except Exception as exc:  # noqa: BLE001 - spend an attempt, then retry
                    log.append(f"attempt {attempt}: author failed ({type(exc).__name__})")
                    continue

            failures = _structural_problems(draft, request.language)
            if not failures:
                try:
                    failures = await self._verify(draft, request.language)
                except SandboxError as exc:
                    log.append(f"attempt {attempt}: sandbox failed ({exc})")
                    continue
            if not failures:
                return ProblemOutcome(
                    problem=CodingProblem(
                        **draft.model_dump(),
                        id=f"gen-{uuid.uuid4().hex[:12]}",
                        difficulty=request.difficulty,
                    ),
                    verified=True,
                    attempts=attempt,
                    failures=tuple(log),
                )
            log.append(f"attempt {attempt}: " + " | ".join(failures))

        logger.warning(
            "No verified coding problem after %d attempts; using fallback",
            self._max_attempts,
        )
        return ProblemOutcome(
            problem=self._fallback(request),
            verified=False,
            attempts=self._max_attempts,
            failures=tuple(log),
        )

    async def _verify(self, draft: ProblemDraft, language: str) -> list[str]:
        """Run the reference solution on every case; return what went wrong."""
        failures: list[str] = []
        for case in draft.visible_test_cases + draft.hidden_test_cases:
            try:
                # Same stdin and comparison as POST /coding/submit, so a case that
                # passes here is passable there.
                data = await self._executor(
                    draft.reference_solution, language, case.input + "\n"
                )
                status = int((data.get("status") or {}).get("id") or 0)
            except Exception as exc:  # noqa: BLE001 - transport or malformed response
                raise SandboxError(type(exc).__name__) from exc

            if status == _ACCEPTED:
                actual = (data.get("stdout") or "").strip()
                if actual == case.expected_output.strip():
                    continue
                failures.append(
                    f"Input {case.input!r}: expected {_shorten(case.expected_output)!r}, "
                    f"got {_shorten(actual)!r}. stderr: {_shorten(data.get('stderr'))!r}"
                )
            elif status == _COMPILE_ERROR:
                return [f"Compilation error: {_shorten(data.get('compile_output'))}"]
            elif status in _PROGRAM_ERRORS:
                kind = "time limit exceeded" if status == _TIME_LIMIT else "runtime error"
                detail = _shorten(data.get("stderr") or data.get("message"))
                failures.append(f"Input {case.input!r}: {kind}. stderr: {detail!r}")
            else:
                raise SandboxError(f"Judge0 status {status}")
            if len(failures) >= MAX_REPORTED_FAILURES:
                break
        return failures


# Mirrors "easy-01" in seed_db.py, so POST /coding/submit can grade it by id
# wherever the coding bank has been seeded.
FALLBACK_PROBLEM = CodingProblem(
    id="easy-01",
    title="Valid Anagram",
    difficulty="Easy",
    description=(
        "Given two strings `s` and `t`, return `true` if `t` is an anagram of `s`, "
        "and `false` otherwise."
    ),
    starter_code={
        "python": (
            "import sys\n\n"
            "def isAnagram(s: str, t: str) -> bool:\n"
            "    # Write your Python solution here\n"
            "    pass\n\n"
            "if __name__ == '__main__':\n"
            "    input_data = sys.stdin.read().split()\n"
            "    if len(input_data) >= 2:\n"
            "        print(str(isAnagram(input_data[0], input_data[1])).lower())"
        ),
        "javascript": (
            "const fs = require('fs');\n\n"
            "function isAnagram(s, t) {\n"
            "    // Write your JS solution here\n"
            "    return false;\n"
            "}\n\n"
            "const input = fs.readFileSync('/dev/stdin').toString().trim().split(/\\s+/);\n"
            "if(input.length >= 2) {\n"
            "    console.log(isAnagram(input[0], input[1]));\n"
            "}"
        ),
        "java": (
            "import java.util.Scanner;\n\n"
            "public class Main {\n"
            "    public static boolean isAnagram(String s, String t) {\n"
            "        // Write your Java solution here\n"
            "        return false;\n"
            "    }\n\n"
            "    public static void main(String[] args) {\n"
            "        Scanner sc = new Scanner(System.in);\n"
            "        if (sc.hasNext()) {\n"
            "            System.out.print(isAnagram(sc.next(), sc.next()));\n"
            "        }\n"
            "        sc.close();\n"
            "    }\n"
            "}"
        ),
        "cpp": (
            "#include <iostream>\n#include <string>\nusing namespace std;\n\n"
            "bool isAnagram(string s, string t) {\n"
            "    // Write your C++ solution here\n"
            "    return false;\n"
            "}\n\n"
            "int main() {\n"
            "    string s, t;\n"
            "    if (cin >> s >> t) {\n"
            "        cout << (isAnagram(s, t) ? \"true\" : \"false\");\n"
            "    }\n"
            "    return 0;\n"
            "}"
        ),
    },
    reference_solution=(
        "import sys\n"
        "s, t = sys.stdin.read().split()[:2]\n"
        "print(str(sorted(s) == sorted(t)).lower())\n"
    ),
    visible_test_cases=[
        TestCase(input="anagram nagaram", expected_output="true"),
        TestCase(input="rat car", expected_output="false"),
        TestCase(input="a ab", expected_output="false"),
    ],
    hidden_test_cases=[
        TestCase(input="listen silent", expected_output="true"),
        TestCase(input="triangle integral", expected_output="true"),
        TestCase(input="apple papel", expected_output="true"),
        TestCase(input="hello world", expected_output="false"),
        TestCase(input="a a", expected_output="true"),
        TestCase(input="ab ba", expected_output="true"),
        TestCase(input="coding nocdig", expected_output="true"),
        TestCase(input="test tset", expected_output="true"),
        TestCase(input="software hardware", expected_output="false"),
        TestCase(input="qwerty ytrewq", expected_output="true"),
    ],
)
