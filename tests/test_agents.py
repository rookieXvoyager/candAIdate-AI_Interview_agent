"""Unit tests for the bounded agent modules. No network, credentials or Docker."""
import asyncio
import copy
import importlib
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents import _llm
from app.agents.coding_verifier import (
    FALLBACK_PROBLEM,
    CodingProblemAgent,
    LLMProblemAuthor,
    ProblemDraft,
    ProblemRequest,
    execute_on_judge0,
)
from app.agents.competency import (
    CLOSING_MESSAGE,
    MAX_COMPETENCIES,
    AgentTurnController,
    CompetencyMatrix,
    CompetencyState,
    InvalidTransitionError,
    LLMShadowCritic,
    LLMTurnModel,
    ModelReply,
    SessionAccessError,
    SessionNotFoundError,
    SessionStore,
    ToolCall,
    initialize_competency_matrix,
)
from app.agents.tools import SessionToolbox

SID, UID = "sess_1", "user_1"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------
class FakeSnapshot:
    def __init__(self, data):
        self.exists = data is not None
        self._data = copy.deepcopy(data)

    def to_dict(self):
        return self._data


class FakeRef:
    def __init__(self, db, path):
        self.db, self.path = db, path

    def get(self, transaction=None):
        self.db.reads.append(self.path)
        return FakeSnapshot(self.db.docs.get(self.path))


class FakeTransaction:
    def update(self, ref, updates):
        ref.db.writes.append((ref.path, updates))
        for dotted, value in updates.items():
            node = ref.db.docs[ref.path]
            *parents, leaf = dotted.split(".")
            for key in parents:
                node = node.setdefault(key, {})
            node[leaf] = copy.deepcopy(value)


class FakeDb:
    def __init__(self, session=None, profile=None):
        self.docs = {("sessions", SID): session} if session is not None else {}
        if profile is not None:
            self.docs[("users", UID)] = {"profile": profile}
        self.reads, self.writes = [], []

    def collection(self, name):
        return types.SimpleNamespace(document=lambda key: FakeRef(self, (name, key)))

    def transaction(self):
        return FakeTransaction()

    @property
    def session(self):
        return self.docs[("sessions", SID)]


@pytest.fixture(autouse=True)
def fake_transactions(monkeypatch):
    """Run transactions one at a time against the fake, as Firestore would."""
    from google.cloud import firestore

    lock = threading.Lock()

    def transactional(fn):
        def run(transaction, *args):
            with lock:
                return fn(transaction, *args)
        return run

    monkeypatch.setattr(firestore, "transactional", transactional)


PROFILE = {
    "candidate_name": "Test Candidate",
    "core_skills": ["Python", "Redis", "Java"],
    "matched_competencies": ["Python", "FastAPI"],
    "missing_gap_skills": ["Kubernetes"],
}


def make_session(**extra):
    session = {"uid": UID, "targetRole": "Backend"}
    session["competency_matrix"] = CompetencyMatrix.build(
        track="Backend", profile=PROFILE
    ).model_dump(mode="json")
    session.update(extra)
    return session


def make_store(db, uid=UID):
    return SessionStore(db, session_id=SID, uid=uid)


def make_toolbox(db, uid=UID):
    return SessionToolbox(make_store(db, uid))


class ScriptedModel:
    """Returns each scripted step in turn, repeating the last one."""

    def __init__(self, *steps):
        self.steps, self.requests = list(steps), []

    async def __call__(self, request):
        self.requests.append(request)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, Exception):
            raise step
        return step


def say(text):
    return ModelReply(reply=text)


def use(*names, **arguments):
    return ModelReply(tool_calls=[ToolCall(name=n, arguments=arguments) for n in names])


def execute(db, name, uid=UID, **arguments):
    return asyncio.run(make_toolbox(db, uid).execute(name, arguments))


def state_of(db, name):
    return next(
        c["state"] for c in db.session["competency_matrix"]["competencies"]
        if c["name"] == name
    )


# ---------------------------------------------------------------------------
# Competency matrix
# ---------------------------------------------------------------------------
class TestMatrix:
    def test_combines_track_resume_and_jd(self):
        matrix = CompetencyMatrix.build(track="Backend", profile=PROFILE, jd_text="Needs Redis.")
        sources = {c.name: c.source for c in matrix.competencies}
        assert sources["Python"] == "resume_and_jd"
        assert sources["Redis"] == "resume_and_jd"
        assert sources["Kubernetes"] == "jd_gap"
        assert sources["API Design"] == "track"
        assert sources["Java"] == "resume"
        assert all(c.state is CompetencyState.UNTESTED for c in matrix.competencies)

    def test_one_long_source_does_not_crowd_out_the_others(self):
        profile = {
            "matched_competencies": [f"Skill {i}" for i in range(30)],
            "missing_gap_skills": ["Kafka", " kafka "],
        }
        matrix = CompetencyMatrix.build(track="Full-Stack Engineer", profile=profile)
        names = [c.name for c in matrix.competencies]
        assert len(names) == MAX_COMPETENCIES
        assert "Kafka" in names and "Frontend State Management" in names
        assert len({n.casefold() for n in names}) == len(names)

    @pytest.mark.parametrize(
        "jd,expected", [("We use JavaScript and C++", set()), ("We use Java and C", {"Java", "C"})]
    )
    def test_jd_matching_uses_whole_terms(self, jd, expected):
        matrix = CompetencyMatrix.build(
            track="Backend", profile={"core_skills": ["Java", "C"]}, jd_text=jd
        )
        assert {c.name for c in matrix.competencies if c.source == "resume_and_jd"} == expected

    def test_works_without_a_profile(self):
        assert CompetencyMatrix.build(track="Unknown").competencies

    @pytest.mark.parametrize("final", ["verified", "gap_identified"])
    def test_legal_path(self, final):
        matrix = CompetencyMatrix.build(track="Backend", profile=PROFILE)
        matrix.transition("python", CompetencyState.PROBING)
        item = matrix.transition("Python", CompetencyState(final), evidence="Explained the GIL", turn=3)
        assert (item.state.value, item.evidence, item.updated_turn) == (final, ["Explained the GIL"], 3)
        for state in CompetencyState:
            with pytest.raises(InvalidTransitionError):
                matrix.transition("Python", state, evidence="x")

    @pytest.mark.parametrize(
        "name,state,evidence",
        [("Python", "verified", "x"), ("Python", "untested", ""), ("Cobol", "probing", "")],
    )
    def test_illegal_transitions(self, name, state, evidence):
        matrix = CompetencyMatrix.build(track="Backend", profile=PROFILE)
        with pytest.raises(InvalidTransitionError):
            matrix.transition(name, CompetencyState(state), evidence=evidence)

    def test_final_state_requires_evidence(self):
        matrix = CompetencyMatrix.build(track="Backend", profile=PROFILE)
        matrix.transition("Python", CompetencyState.PROBING)
        with pytest.raises(InvalidTransitionError, match="evidence"):
            matrix.transition("Python", CompetencyState.VERIFIED, evidence="  ")

    def test_initialize_persists_once(self):
        db = FakeDb({"uid": UID, "targetRole": "Backend"}, PROFILE)
        first = asyncio.run(initialize_competency_matrix(make_store(db)))
        assert "FastAPI" in [c.name for c in first.competencies]
        execute(db, "update_competency_state", competency="Python", new_state="probing")
        again = asyncio.run(initialize_competency_matrix(make_store(db), track="Frontend"))
        assert again.track == "Backend"
        assert state_of(db, "Python") == "probing"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------
class TestTools:
    def test_coding_submission_hides_hidden_test_data(self):
        db = FakeDb(make_session(coding_result={
            "passed": 1, "total": 2, "submitted_code": "print(1)" * 2000,
            "problem": {"question_id": "easy-01", "language": "python"},
            "verdicts": [
                {"status": "passed", "expected_output": "SECRET"},
                {"status": "failed", "expected_output": "SECRET"},
            ],
        }))
        result = execute(db, "get_coding_submission")["result"]
        assert (result["passed"], result["total"], result["language"]) == (1, 2, "python")
        assert result["verdict_counts"] == {"passed": 1, "failed": 1}
        assert result["code_truncated"] and "SECRET" not in str(result)
        assert db.writes == []

    @pytest.mark.parametrize("coding", [None, {"skipped": True, "passed": 0, "total": 0}])
    def test_coding_submission_missing_or_skipped(self, coding):
        result = execute(FakeDb(make_session(coding_result=coding)), "get_coding_submission")
        assert result["result"]["available"] is False

    def test_mcq_weaknesses(self):
        quiz = {"questions": [{"options": [{"key": "A", "text": "Threads"}], "correct_answer": "B"}] * 3}
        breakdown = [
            {"index": 0, "question": "Q0", "user_answer": "a", "correct_answer": "B",
             "status": "incorrect", "is_correct": False},
            {"index": 1, "question": "Q1", "user_answer": "B", "status": "correct", "is_correct": True},
            {"index": 2, "question": "Q2", "user_answer": None, "status": "unanswered", "is_correct": False},
        ]
        db = FakeDb(make_session(mcq_quiz=quiz, mcq_result={"percentage": 33.3, "breakdown": breakdown}))
        result = execute(db, "get_mcq_weaknesses")["result"]
        assert result["weaknesses"] == [
            {"question": "Q0", "status": "incorrect", "candidate_chose": "Threads"},
            {"question": "Q2", "status": "unanswered", "candidate_chose": None},
        ]
        limited = execute(db, "get_mcq_weaknesses", limit=1)["result"]
        assert (len(limited["weaknesses"]), limited["missed_total"]) == (1, 2)
        assert "error" in execute(db, "get_mcq_weaknesses", limit=999)
        assert db.writes == []

    def test_mcq_weaknesses_without_quiz(self):
        assert execute(FakeDb(make_session()), "get_mcq_weaknesses")["result"]["available"] is False

    def test_resume_project(self):
        profile = {**PROFILE, "projects": [{"name": "Shop"}, {"name": "Chat", "tech": ["Redis"]}]}
        db = FakeDb(make_session(), profile)
        assert "Chat" in execute(db, "get_resume_project", query="redis")["result"]["project"]
        assert "Shop" in execute(db, "get_resume_project")["result"]["project"]
        assert execute(db, "get_resume_project", query="zzz")["result"]["available"] is False

    def test_resume_project_with_todays_profile_schema(self):
        result = execute(FakeDb(make_session(), PROFILE), "get_resume_project")["result"]
        assert result["available"] is False and result["core_skills"] == PROFILE["core_skills"]

    def test_update_writes_only_the_matrix(self):
        db = FakeDb(make_session())
        ok = execute(db, "update_competency_state", competency="Python", new_state="probing")
        assert ok == {"result": {"competency": "Python", "state": "probing"}}
        assert [list(updates) for _, updates in db.writes] == [["competency_matrix"]]

    def test_illegal_update_is_reported_and_not_written(self):
        db = FakeDb(make_session())
        result = execute(db, "update_competency_state", competency="Python",
                         new_state="verified", evidence="trust me")
        assert "cannot move from untested to verified" in result["error"]
        assert db.writes == []

    @pytest.mark.parametrize(
        "name", ["get_coding_submission", "get_mcq_weaknesses", "get_resume_project",
                 "update_competency_state"])
    def test_model_cannot_choose_the_session_or_user(self, name):
        toolbox = make_toolbox(FakeDb(make_session(), PROFILE))
        spec = next(s for s in toolbox.specs() if s["name"] == name)
        assert not {"session_id", "uid"} & set(spec["parameters"]["properties"])
        base = {"competency": "Python", "new_state": "probing"} if name.startswith("update") else {}
        db = FakeDb(make_session(), PROFILE)
        for key in ("session_id", "uid"):
            result = asyncio.run(make_toolbox(db).execute(name, {**base, key: "victim"}))
            assert "Invalid arguments" in result["error"]
        assert db.reads == [] and db.writes == []

    @pytest.mark.parametrize(
        "name", ["get_coding_submission", "get_mcq_weaknesses", "get_resume_project",
                 "update_competency_state"])
    def test_wrong_owner_is_raised_not_softened(self, name):
        db = FakeDb(make_session(), PROFILE)
        args = {"competency": "Python", "new_state": "probing"} if name.startswith("update") else {}
        with pytest.raises(SessionAccessError):
            asyncio.run(make_toolbox(db, "intruder").execute(name, args))
        assert db.writes == []

    def test_missing_session_and_missing_identity(self):
        with pytest.raises(SessionNotFoundError):
            execute(FakeDb(), "get_coding_submission")
        with pytest.raises(SessionAccessError):
            SessionStore(FakeDb(), session_id=SID, uid="")

    def test_unknown_tool_and_internal_error(self, monkeypatch):
        db = FakeDb(make_session())
        assert "Unknown tool" in execute(db, "drop_tables")["error"]
        monkeypatch.setattr(db, "collection", lambda _: 1 / 0)
        assert execute(db, "get_coding_submission") == {
            "error": "The tool is temporarily unavailable."}


# ---------------------------------------------------------------------------
# Turn controller
# ---------------------------------------------------------------------------
def controller_for(db, model, **options):
    return AgentTurnController(make_toolbox(db), model=model, **options)


class TestTurnController:
    def test_tool_result_reaches_the_next_step(self):
        db = FakeDb(make_session(transcript=[{"speaker": "Interviewer", "text": "Hi"}]))
        model = ScriptedModel(
            use("update_competency_state", competency="Python", new_state="probing"),
            say("How does the GIL work?"),
        )
        result = asyncio.run(controller_for(db, model).run_turn("I use Python"))
        assert (result.reply, result.turn) == ("How does the GIL work?", 1)
        assert not result.interview_complete and not result.used_fallback
        assert result.tools_used == ("update_competency_state",)
        assert state_of(db, "Python") == "probing"
        assert model.requests[0].history == [{"speaker": "Interviewer", "text": "Hi"}]
        assert model.requests[1].tool_results[0]["result"]["state"] == "probing"
        assert model.requests[1].tool_calls_remaining == 1

    @pytest.mark.parametrize("greedy", [
        use("get_coding_submission"),                 # one per step, forever
        use(*["get_coding_submission"] * 5),          # five in a single step
        use("no_such_tool"),                          # failed calls count too
    ])
    @pytest.mark.parametrize("asked_for", [2, 50])
    def test_tool_calls_are_capped_at_two(self, greedy, asked_for):
        db = FakeDb(make_session())
        model = ScriptedModel(greedy)
        controller = controller_for(db, model, max_tool_calls=asked_for)
        executed = []
        original = controller._toolbox.execute

        async def spy(name, arguments):
            executed.append(name)
            return await original(name, arguments)

        controller._toolbox.execute = spy
        result = asyncio.run(controller.run_turn("answer"))
        assert len(executed) == len(result.tools_used) == 2
        assert len(model.requests) <= 4
        assert model.requests[-1].tools == [] and model.requests[-1].tool_calls_remaining == 0
        assert result.used_fallback and result.reply

    def test_model_can_still_reply_after_the_cap(self):
        model = ScriptedModel(use(*["get_coding_submission"] * 3), say("Next question?"))
        result = asyncio.run(controller_for(FakeDb(make_session()), model).run_turn("answer"))
        assert result.reply == "Next question?" and not result.used_fallback
        assert "budget" in model.requests[1].tool_results[-1]["error"]

    @pytest.mark.parametrize("asked_for", [10, 999])
    def test_interview_ends_at_ten_turns_across_reconnects(self, asked_for):
        db = FakeDb(make_session())
        model = ScriptedModel(say("Question?"))

        async def interview():
            # A new controller each time, as after a reconnect.
            return [await controller_for(db, model, max_turns=asked_for).run_turn("a")
                    for _ in range(12)]

        results = asyncio.run(interview())
        assert [r.interview_complete for r in results] == [False] * 9 + [True] * 3
        assert [r.refused for r in results] == [False] * 10 + [True] * 2
        assert results[9].reply.endswith(CLOSING_MESSAGE)
        assert len(model.requests) == 10 and model.requests[9].final_turn
        assert db.session["agent_state"]["turn_count"] == 10

    def test_parallel_turns_cannot_exceed_the_ceiling(self):
        db = FakeDb(make_session())
        model = ScriptedModel(say("Question?"))

        async def flood():
            return await asyncio.gather(
                *(controller_for(db, model).run_turn("a") for _ in range(25)))

        results = asyncio.run(flood())
        assert sum(not r.refused for r in results) == len(model.requests) == 10

    def test_early_completion_is_persisted(self):
        db = FakeDb(make_session())
        model = ScriptedModel(say("Great chat. [INTERVIEW_COMPLETE]"))
        result = asyncio.run(controller_for(db, model).run_turn("bye"))
        assert result.interview_complete and "[INTERVIEW_COMPLETE]" not in result.reply
        assert asyncio.run(controller_for(db, model).run_turn("more")).refused
        assert len(model.requests) == 1

    def test_model_failure_falls_back_to_a_rule_based_question(self):
        db = FakeDb(make_session())
        result = asyncio.run(controller_for(db, ScriptedModel(RuntimeError("503"))).run_turn("a"))
        assert result.used_fallback and "Python" in result.reply
        assert db.session["agent_state"]["turn_count"] == 1

    def test_slow_model_falls_back(self):
        async def slow(_):
            await asyncio.sleep(30)

        result = asyncio.run(
            controller_for(FakeDb(make_session()), slow, turn_timeout=0.05).run_turn("a"))
        assert result.used_fallback

    def test_wrong_owner_never_reaches_the_model(self):
        db, model = FakeDb(make_session()), ScriptedModel(say("Hi"))
        with pytest.raises(SessionAccessError):
            asyncio.run(AgentTurnController(make_toolbox(db, "intruder"), model=model).run_turn("a"))
        assert model.requests == [] and db.writes == []


class TestShadowCritic:
    def run_turns(self, db, critic, count, model=None):
        model = model or ScriptedModel(say("Question?"))

        async def go():
            controller = controller_for(db, model, critic=critic, critic_timeout=0.05)
            for _ in range(count):
                await controller.run_turn("answer")
                await controller.wait_for_critic()

        asyncio.run(go())
        return model

    def test_runs_every_second_turn_and_feeds_the_next_one(self):
        db, seen = FakeDb(make_session()), []

        async def critic(matrix, transcript):
            seen.append(transcript[-1]["text"])
            return "Ask about Node.js\ncache eviction. Then ask something else."

        model = self.run_turns(db, critic, 5)
        assert len(seen) == 2
        assert db.session["agent_state"]["critic_hint"] == {
            "text": "Ask about Node.js cache eviction.", "turn": 4}
        assert [bool(r.tactical_hint) for r in model.requests] == [False, False, True, True, True]

    def test_does_not_run_once_the_interview_is_over(self):
        calls = []

        async def critic(matrix, transcript):
            calls.append(1)
            return "Probe."

        self.run_turns(FakeDb(make_session()), critic, 11)
        assert len(calls) == 4  # Turns 2, 4, 6 and 8, but not the final turn 10.

    def test_does_not_delay_the_reply(self):
        async def go():
            release = asyncio.Event()

            async def critic(matrix, transcript):
                await release.wait()
                return "Probe."

            db = FakeDb(make_session(agent_state={"turn_count": 1}))
            controller = controller_for(db, ScriptedModel(say("Q?")), critic=critic)
            assert (await controller.run_turn("a")).reply == "Q?"
            assert "critic_hint" not in db.session["agent_state"]
            release.set()
            await controller.wait_for_critic()
            assert db.session["agent_state"]["critic_hint"]["text"] == "Probe."

        asyncio.run(go())

    def test_failure_or_timeout_is_harmless(self):
        async def broken(matrix, transcript):
            raise RuntimeError("down")

        async def slow(matrix, transcript):
            await asyncio.sleep(30)

        for critic in (broken, slow):
            db = FakeDb(make_session())
            assert len(self.run_turns(db, critic, 2).requests) == 2
            assert "critic_hint" not in db.session["agent_state"]

    def test_stale_hint_is_dropped_and_late_critic_cannot_overwrite(self):
        db = FakeDb(make_session(
            agent_state={"turn_count": 6, "critic_hint": {"text": "Old.", "turn": 4}}))
        model = ScriptedModel(say("Q?"))
        asyncio.run(controller_for(db, model).run_turn("a"))
        assert model.requests[0].tactical_hint is None
        asyncio.run(make_store(db).save_hint("Older.", 2))
        assert db.session["agent_state"]["critic_hint"]["text"] == "Old."


# ---------------------------------------------------------------------------
# Coding problem agent
# ---------------------------------------------------------------------------
GOOD_SOLUTION = "print(int(input()) * 2)"
BAD_SOLUTION = "print(int(input()) * 3)"


def make_draft(solution=GOOD_SOLUTION, **changes):
    case = lambda n: {"input": str(n), "expected_output": str(n * 2)}
    data = {
        "title": "Double", "description": "Print twice the input.",
        "starter_code": {"python": "n = int(input())"},
        "reference_solution": solution,
        "visible_test_cases": [case(1), case(2)],
        "hidden_test_cases": [case(n) for n in range(3, 9)],
    }
    return ProblemDraft(**{**data, **changes})


class FakeAuthor:
    def __init__(self, *drafts):
        self.drafts, self.repairs, self.calls = list(drafts), [], 0

    def _next(self):
        self.calls += 1
        item = self.drafts.pop(0) if len(self.drafts) > 1 else self.drafts[0]
        if isinstance(item, Exception):
            raise item
        return item

    async def draft(self, request):
        return self._next()

    async def repair(self, request, previous, failures):
        self.repairs.append((previous, failures))
        return self._next()


def accepted(stdout):
    return {"status": {"id": 3}, "stdout": f"{stdout}\n", "stderr": None}


class FakeJudge0:
    """Interprets the two sample solutions; `overrides` replace early responses."""

    def __init__(self, *overrides):
        self.overrides, self.calls = list(overrides), []

    async def __call__(self, source, language, stdin):
        self.calls.append((source, language, stdin))
        if self.overrides:
            item = self.overrides.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return accepted(int(stdin) * (2 if source == GOOD_SOLUTION else 3))


def create(author, judge0, **options):
    agent = CodingProblemAgent(author=author, executor=judge0, **options)
    return asyncio.run(agent.create_problem(ProblemRequest(difficulty="Hard")))


class TestCodingProblemAgent:
    def test_verified_first_time_runs_every_case(self):
        author, judge0 = FakeAuthor(make_draft()), FakeJudge0()
        outcome = create(author, judge0)
        assert outcome.verified and outcome.attempts == 1 and author.repairs == []
        assert [c[2] for c in judge0.calls] == [f"{n}\n" for n in range(1, 9)]
        assert outcome.problem.id.startswith("gen-") and outcome.problem.difficulty == "Hard"

    def test_failing_case_is_repaired_on_attempt_two(self):
        broken = make_draft()
        broken.hidden_test_cases[2].expected_output = "999"
        author, judge0 = FakeAuthor(broken, make_draft()), FakeJudge0()
        outcome = create(author, judge0)
        assert outcome.verified and outcome.attempts == 2 and author.calls == 2
        previous, failures = author.repairs[0]
        assert previous is broken and len(failures) == 1
        assert "'5'" in failures[0] and "expected '999', got '10'" in failures[0]
        assert outcome.problem.hidden_test_cases[2].expected_output == "10"
        assert len(judge0.calls) == 16  # The repaired draft is re-run in full.

    def test_stderr_reaches_the_repair_step(self):
        crash = {"status": {"id": 11}, "stdout": None, "stderr": "ZeroDivisionError: boom"}
        author = FakeAuthor(make_draft())
        assert create(author, FakeJudge0(crash)).attempts == 2
        assert "ZeroDivisionError: boom" in author.repairs[0][1][0]

    def test_compile_error_stops_after_one_run(self):
        failed = {"status": {"id": 6}, "compile_output": "missing ;"}
        author, judge0 = FakeAuthor(make_draft()), FakeJudge0(failed)
        assert create(author, judge0).verified
        assert author.repairs[0][1] == ["Compilation error: missing ;"]
        assert len(judge0.calls) == 1 + 8

    def test_time_limit_is_reported(self):
        author = FakeAuthor(make_draft())
        create(author, FakeJudge0({"status": {"id": 5}}))
        assert "time limit exceeded" in author.repairs[0][1][0]

    @pytest.mark.parametrize("asked_for", [3, 50])
    def test_falls_back_after_three_failures(self, asked_for):
        author = FakeAuthor(make_draft(BAD_SOLUTION))
        outcome = create(author, FakeJudge0(), max_attempts=asked_for)
        assert not outcome.verified and outcome.attempts == author.calls == 3
        assert len(outcome.failures) == 3
        assert outcome.problem == FALLBACK_PROBLEM and outcome.problem is not FALLBACK_PROBLEM

    def test_author_failure_uses_an_attempt(self):
        author = FakeAuthor(_llm.LLMUnavailableError("down"), make_draft())
        assert create(author, FakeJudge0()).attempts == 2
        judge0 = FakeJudge0()
        assert not create(FakeAuthor(_llm.LLMUnavailableError("down")), judge0).verified
        assert judge0.calls == []

    @pytest.mark.parametrize("glitch", [ConnectionError("refused"), {"status": {"id": 13}}, {}])
    def test_sandbox_glitch_reruns_without_repair(self, glitch):
        author = FakeAuthor(make_draft())
        outcome = create(author, FakeJudge0(glitch))
        assert outcome.verified and outcome.attempts == 2
        assert author.calls == 1 and author.repairs == []

    def test_sandbox_outage_never_returns_an_unverified_draft(self):
        outcome = create(FakeAuthor(make_draft()), FakeJudge0(*[ConnectionError()] * 9))
        assert not outcome.verified and outcome.problem.id == FALLBACK_PROBLEM.id

    @pytest.mark.parametrize("changes,message", [
        ({"hidden_test_cases": []}, "hidden_test_cases must have 5"),
        ({"hidden_test_cases": [{"input": "3", "expected_output": "6"}] * 5}, "distinct"),
        ({"hidden_test_cases": [{"input": str(n), "expected_output": "0"} for n in range(5, 11)]},
         "different outputs"),
        ({"starter_code": {}}, "must include python"),
        ({"starter_code": {"python": GOOD_SOLUTION}}, "must not contain the solution"),
    ])
    def test_vacuous_drafts_are_repaired_before_running(self, changes, message):
        author, judge0 = FakeAuthor(make_draft(**changes), make_draft()), FakeJudge0()
        assert create(author, judge0).attempts == 2
        assert message in " ".join(author.repairs[0][1])
        assert len(judge0.calls) == 8

    def test_answers_never_leave_the_server(self):
        problem = create(FakeAuthor(make_draft()), FakeJudge0()).problem
        assert not {"reference_solution", "hidden_test_cases"} & set(problem.to_public())
        bank = problem.to_bank_document()
        assert "reference_solution" not in bank and len(bank["hidden_test_cases"]) == 6
        assert set(bank) == {"id", "title", "difficulty", "description", "starter_code",
                             "visible_test_cases", "hidden_test_cases"}

    def test_fallback_problem_is_itself_correct(self):
        for case in FALLBACK_PROBLEM.visible_test_cases + FALLBACK_PROBLEM.hidden_test_cases:
            run = subprocess.run(
                [sys.executable, "-c", FALLBACK_PROBLEM.reference_solution],
                input=case.input + "\n", capture_output=True, text=True, check=True)
            assert run.stdout.strip() == case.expected_output

    def test_default_executor_uses_the_existing_judge0_client(self, monkeypatch):
        import httpx

        monkeypatch.setitem(sys.modules, "app.core.db", types.SimpleNamespace(db=None))
        # Import a throwaway copy bound to the stub, and leave no trace of it.
        parent = importlib.import_module("app.api.v1")
        monkeypatch.setitem(sys.modules, "app.api.v1.coding", None)
        monkeypatch.setattr(parent, "coding", None, raising=False)
        del sys.modules["app.api.v1.coding"]
        coding = importlib.import_module("app.api.v1.coding")
        sent = []

        def handle(request):
            sent.append(request)
            return httpx.Response(200, json=accepted("4"))

        real_client = httpx.AsyncClient
        monkeypatch.setattr(
            httpx, "AsyncClient",
            lambda: real_client(transport=httpx.MockTransport(handle)))
        data = asyncio.run(execute_on_judge0("print(4)", "python", "2\n"))
        assert data["status"]["id"] == 3
        assert str(sent[0].url).startswith(coding.JUDGE0_URL)
        assert b'"language_id":71' in sent[0].content.replace(b" ", b"")


# ---------------------------------------------------------------------------
# LLM boundary
# ---------------------------------------------------------------------------
class TestLLMBoundary:
    @staticmethod
    def patch(monkeypatch, gemini, groq):
        calls = []

        def provider(name, outcome):
            async def call(system, prompt, temperature):
                calls.append((name, system, prompt))
                if isinstance(outcome, Exception):
                    raise outcome
                return outcome
            return call

        monkeypatch.setattr(_llm, "_call_gemini", provider("gemini", gemini))
        monkeypatch.setattr(_llm, "_call_groq", provider("groq", groq))
        return calls

    def ask(self):
        return asyncio.run(_llm.generate_structured(system="s", prompt="p", schema=ModelReply))

    def test_gemini_first(self, monkeypatch):
        calls = self.patch(monkeypatch, '```json\n{"reply": "hi"}\n```', "")
        assert self.ask().reply == "hi" and [c[0] for c in calls] == ["gemini"]

    @pytest.mark.parametrize("gemini", [RuntimeError("429"), "not json", None])
    def test_groq_second(self, monkeypatch, gemini):
        calls = self.patch(monkeypatch, gemini, '{"reply": "backup"}')
        assert self.ask().reply == "backup" and [c[0] for c in calls] == ["gemini", "groq"]

    def test_raises_when_both_fail(self, monkeypatch):
        self.patch(monkeypatch, RuntimeError("503"), RuntimeError("401"))
        with pytest.raises(_llm.LLMUnavailableError):
            self.ask()

    def test_default_turn_model_and_critic_use_the_yaml_prompts(self, monkeypatch):
        calls = self.patch(monkeypatch, '{"reply": "Q?", "hint": "Probe it."}', "")
        db = FakeDb(make_session(agent_state={"turn_count": 1}))

        async def go():
            controller = controller_for(db, LLMTurnModel(), critic=LLMShadowCritic())
            result = await controller.run_turn("my answer")
            await controller.wait_for_critic()
            return result

        assert asyncio.run(go()).reply == "Q?"
        assert db.session["agent_state"]["critic_hint"]["text"] == "Probe it."
        assert "competency matrix" in calls[0][1] and "silently observe" in calls[1][1]
        assert "my answer" in calls[0][2] and UID not in calls[0][2] and SID not in calls[0][2]

    def test_default_author_sends_failures_for_repair(self, monkeypatch):
        calls = self.patch(monkeypatch, make_draft().model_dump_json(), "")
        author = LLMProblemAuthor()
        assert asyncio.run(author.draft(ProblemRequest())) == make_draft()
        asyncio.run(author.repair(ProblemRequest(), make_draft(), ["got '3'"]))
        assert "previous_draft" not in calls[0][2] and "got '3'" in calls[1][2]
        assert "reference solution" in calls[0][1]
