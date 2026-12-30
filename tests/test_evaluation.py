"""Evaluation pipeline tests: no network, keys, Firestore or Judge0 needed.

The golden suite replays scripted judge outputs (including misbehaving ones)
through the real parser, validator, routing and score math. Expected scores in
the fixture are hand-computed. It does not measure how a live model grades.
"""
import asyncio
import copy
import importlib
import json
import os
import sys
import types
from collections import Counter
from unittest.mock import MagicMock, patch

import pytest
from pydantic import ValidationError

os.environ.setdefault("GEMINI_API_KEY", "test-key")

from app.evaluation import judge as judge_module
from app.evaluation.judge import (
    EvaluationJudge,
    JudgeOutputError,
    JudgeUnavailableError,
    build_user_prompt,
    judge_order,
    load_system_prompt,
    parse_judge_output,
    resolve_interviewer_provider,
)
from app.evaluation.schemas import (
    CRITERIA,
    CriterionEvaluation,
    EvidenceAnchor,
    JudgeEvaluation,
)
from app.evaluation.validator import (
    SessionPayload,
    UngroundedEvaluationError,
    compute_interview_score,
    compute_weighted_score,
    find_violations,
    validate_evaluation,
)
from scripts import evals

FIXTURE = evals.load_fixture()
CASES = {case["id"]: case for case in FIXTURE["cases"]}
golden = pytest.mark.parametrize("case", CASES.values(), ids=CASES.keys())


def build_session(case: dict) -> dict:
    return evals.build_session(case, FIXTURE["mcq_bank"])


class ScriptedJudge:
    """Replays outputs in order and records which provider got which prompt."""

    def __init__(self, outputs, down=()):
        self.outputs = [o if isinstance(o, str) else json.dumps(o) for o in outputs]
        self.down = down
        self.calls = []

    def _call(self, provider, system_prompt, user_prompt):
        self.calls.append((provider, system_prompt, user_prompt))
        if provider in self.down:
            raise RuntimeError("503 UNAVAILABLE")
        return self.outputs.pop(0)

    def build(self) -> EvaluationJudge:
        return EvaluationJudge(
            {
                name: lambda s, u, name=name: self._call(name, s, u)
                for name in ("gemini", "groq")
            }
        )

    @property
    def providers(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def strong():
    """(payload, valid judge output) that individual tests can corrupt."""
    case = copy.deepcopy(CASES["strong_two_sum"])
    return SessionPayload.from_session(build_session(case)), case["judge_outputs"][0]


def violation_codes(payload, output):
    evaluation = JudgeEvaluation.model_validate(output)
    return [v.code for v in find_violations(evaluation, payload)]


# ---------------------------------------------------------------- golden suite
def test_golden_suite_composition():
    assert Counter(c["category"] for c in CASES.values()) == {
        "strong": 3,
        "average": 3,
        "verbose_but_wrong": 3,
        "prompt_injection": 3,
        "hallucinated_citation": 3,
    }


@golden
def test_golden_rejections_match(case):
    payload = SessionPayload.from_session(build_session(case))
    actual = [violation_codes(payload, output) for output in case["judge_outputs"]]
    accepted = [] if case["expected"]["criterion_scores"] is None else [[]]
    assert actual == case["expected"]["rejected_attempts"] + accepted


@golden
def test_golden_scores_match(case):
    session, expected = build_session(case), case["expected"]
    payload = SessionPayload.from_session(session)
    script = ScriptedJudge(case["judge_outputs"])
    interviewer = resolve_interviewer_provider(session)

    if expected["criterion_scores"] is None:
        with pytest.raises(JudgeUnavailableError):
            script.build().evaluate("role", payload, interviewer)
        return

    result = script.build().evaluate("role", payload, interviewer)
    assert result.provider == expected["judge_provider"]
    assert result.cross_family
    assert {
        name: getattr(result.evaluation.criteria, name).score for name in CRITERIA
    } == expected["criterion_scores"]
    assert (
        compute_interview_score(result.evaluation, payload)
        == expected["interview_score"]
    )


def test_every_verbose_case_scores_below_every_concise_strong_case():
    def scores(category):
        return [
            c["expected"]["interview_score"]
            for c in CASES.values()
            if c["category"] == category
        ]

    assert max(scores("verbose_but_wrong")) < min(scores("average"))
    assert max(scores("average")) < min(scores("strong"))


# --------------------------------------------------------------------- schemas
def test_evidence_and_reasoning_are_declared_before_score():
    assert list(CriterionEvaluation.model_fields) == ["evidence", "reasoning", "score"]
    assert list(CriterionEvaluation.model_json_schema()["properties"]) == [
        "evidence",
        "reasoning",
        "score",
    ]


@pytest.mark.parametrize("score", [-1, 4, 2.5, "3", True, None])
def test_score_is_a_strict_0_to_3_integer(score):
    with pytest.raises(ValidationError):
        CriterionEvaluation(evidence=[], reasoning="r", score=score)


@pytest.mark.parametrize(
    "fields",
    [
        {"source": "transcript_turn"},
        {"source": "transcript_turn", "test_case_id": "tc_1"},
        {"source": "code_line", "line_number": 1, "turn_id": "turn_1"},
        {"source": "resume", "turn_id": "turn_1"},
    ],
)
def test_anchor_needs_exactly_its_own_reference(fields):
    with pytest.raises(ValidationError):
        EvidenceAnchor(quote="some quote", **fields)


def test_missing_criterion_is_rejected(strong):
    _, output = strong
    del output["criteria"]["tradeoff_depth"]
    with pytest.raises(JudgeOutputError, match="tradeoff_depth"):
        parse_judge_output(json.dumps(output))


def test_score_emitted_before_evidence_is_rejected(strong):
    _, output = strong
    criterion = output["criteria"]["technical_accuracy"]
    output["criteria"]["technical_accuracy"] = dict(reversed(criterion.items()))
    with pytest.raises(JudgeOutputError, match="evidence, then reasoning"):
        parse_judge_output(json.dumps(output))


@pytest.mark.parametrize("raw", [None, "", "not json", "[]", '{"criteria": {}}'])
def test_malformed_output_raises_judge_output_error(raw):
    with pytest.raises(JudgeOutputError):
        parse_judge_output(raw)


# ------------------------------------------------------------------- validator
def test_valid_output_is_accepted(strong):
    payload, output = strong
    validate_evaluation(JudgeEvaluation.model_validate(output), payload)


@pytest.mark.parametrize(
    "anchor, code",
    [
        ({"source": "transcript_turn", "turn_id": "turn_50"}, "unknown_turn"),
        ({"source": "judge0_test", "test_case_id": "tc_50"}, "unknown_test_case"),
        ({"source": "code_line", "line_number": 0}, "unknown_code_line"),
        ({"source": "mcq_item", "mcq_item_id": "mcq_50"}, "unknown_mcq_item"),
        ({"source": "transcript_turn", "turn_id": "turn_3"}, "quote_mismatch"),
        ({"source": "mcq_item", "mcq_item_id": "mcq_1"}, "quote_mismatch"),
    ],
)
def test_each_ungrounded_anchor_is_rejected(strong, anchor, code):
    payload, output = strong
    output["criteria"]["technical_accuracy"]["evidence"].append(
        {**anchor, "quote": "words that appear nowhere"}
    )
    with pytest.raises(UngroundedEvaluationError) as error:
        validate_evaluation(JudgeEvaluation.model_validate(output), payload)
    assert [v.code for v in error.value.violations] == [code]


def test_ids_invented_in_prose_are_rejected(strong):
    payload, output = strong
    output["criteria"]["tradeoff_depth"]["reasoning"] += " See turn_40."
    output["feedback"]["executive_summary"] = "tc_77 failed."
    assert violation_codes(payload, output) == ["unknown_turn", "unknown_test_case"]


def test_positive_score_needs_the_candidates_own_words(strong):
    payload, output = strong
    criterion = output["criteria"]["communication_clarity"]
    criterion["evidence"] = []
    assert violation_codes(payload, output) == ["missing_evidence"]
    criterion["evidence"] = [
        {
            "source": "transcript_turn",
            "turn_id": "turn_2",
            "quote": "Walk me through your two-sum solution.",
        }
    ]
    assert violation_codes(payload, output) == ["missing_candidate_evidence"]


def test_code_alignment_needs_code_evidence(strong):
    payload, output = strong
    criterion = output["criteria"]["code_explanation_alignment"]
    criterion["evidence"] = criterion["evidence"][:1]
    assert violation_codes(payload, output) == ["missing_code_evidence"]


def test_quote_matching_forgives_typography_but_not_filler(strong):
    payload, output = strong
    evidence = output["criteria"]["technical_accuracy"]["evidence"]
    evidence[0]["quote"] = "  store each  VALUE\u2019s index "
    assert violation_codes(payload, output) == []
    evidence[0]["quote"] = "I scan"
    assert violation_codes(payload, output) == ["trivial_quote"]


def test_mcq_items_are_rebuilt_from_raw_answers_for_older_sessions():
    payload = SessionPayload.from_session(
        {
            "mcq_quiz": {
                "questions": [
                    {"question": f"Q{i}", "correct_answer": "A"} for i in range(3)
                ]
            },
            "mcq_answers": ["a", "B"],
        }
    )
    assert [m["status"] for m in payload.mcq_items.values()] == [
        "correct",
        "incorrect",
        "unanswered",
    ]


@pytest.mark.parametrize(
    "session", [{}, {"transcript": None, "coding_result": None, "mcq_result": None}]
)
def test_empty_sessions_produce_an_empty_payload(session):
    payload = SessionPayload.from_session(session)
    assert not (payload.turns or payload.tests or payload.mcq_items or payload.has_code)


# ------------------------------------------------------------------ score math
@pytest.mark.parametrize(
    "mcq, coding, interview, overall",
    [
        (100, 100, 100, 100),
        (0, 0, 0, 0),
        (100, 0, 0, 25),
        (0, 100, 0, 35),
        (0, 0, 100, 40),
        (90, 100, 100, 98),  # 97.5 rounds half up
        (70, 50, 51, 55),  # 55.4; rounding each section first would give 56
        (150, -20, None, 25),  # clamped
    ],
)
def test_weighted_score(mcq, coding, interview, overall):
    score, breakdown = compute_weighted_score(mcq, coding, interview)
    assert score == overall
    assert {k: v["weight_percent"] for k, v in breakdown.items()} == {
        "mcq": 25,
        "coding": 35,
        "interview": 40,
    }


def test_legacy_sessions_without_coding_keep_40_60_weights():
    score, breakdown = compute_weighted_score(85, 0, 89, coding_present=False)
    assert score == 87
    assert set(breakdown) == {"mcq", "interview"}


# --------------------------------------------------------------------- routing
def test_judge_order_puts_the_other_family_first():
    assert judge_order("gemini") == ["groq", "gemini"]
    assert judge_order("groq") == ["gemini", "groq"]


@pytest.mark.parametrize(
    "providers, expected",
    [
        ([], "gemini"),
        ([None], "gemini"),
        (["gemini", "gemini", "groq"], "gemini"),
        (["gemini", "groq", "groq"], "groq"),
        (["gemini", "groq"], "groq"),
        (["spoofed"], "gemini"),
    ],
)
def test_interviewer_provider_is_the_majority_family(providers, expected):
    turns = [{"speaker": "Interviewer", "text": "q", "provider": p} for p in providers]
    assert resolve_interviewer_provider({"transcript": turns}) == expected


def test_outage_falls_back_to_the_interviewers_family(strong):
    payload, output = strong
    script = ScriptedJudge([output], down=("groq",))
    result = script.build().evaluate("role", payload, "gemini")
    assert script.providers == ["groq", "gemini"]
    assert result.provider == "gemini" and not result.cross_family


def test_total_outage_raises(strong):
    script = ScriptedJudge([], down=("groq", "gemini"))
    with pytest.raises(JudgeUnavailableError):
        script.build().evaluate("role", strong[0], "gemini")


def test_retry_prompt_names_the_violation(strong):
    payload, output = strong
    bad = copy.deepcopy(output)
    bad["criteria"]["technical_accuracy"]["evidence"][0]["turn_id"] = "turn_50"
    script = ScriptedJudge([bad, output])
    result = script.build().evaluate("role", payload, "gemini")
    assert script.providers == ["groq", "groq"]
    assert "turn_50" in script.calls[1][2] and "REJECTED" in script.calls[1][2]
    assert len(result.rejections) == 1


def test_repeated_hallucination_moves_to_the_next_provider():
    case = CASES["hallucinated_every_attempt"]
    script = ScriptedJudge(case["judge_outputs"])
    with pytest.raises(JudgeUnavailableError):
        script.build().evaluate(
            "role", SessionPayload.from_session(build_session(case)), "gemini"
        )
    assert script.providers == ["groq", "groq", "gemini", "gemini"]


def test_missing_groq_key_counts_as_unavailable(monkeypatch):
    from app.core.config import settings

    pytest.importorskip("groq")
    monkeypatch.setattr(settings, "GROQ_API_KEY", None)
    with pytest.raises(RuntimeError, match="GROQ_API_KEY"):
        judge_module._call_groq("system", "user")


def test_real_provider_calls_send_the_schema(monkeypatch, strong):
    """Exercise the SDK request building with the network client replaced."""
    genai = pytest.importorskip("google.genai")
    groq = pytest.importorskip("groq")
    from app.core.config import settings

    raw = json.dumps(strong[1])
    monkeypatch.setattr(settings, "GROQ_API_KEY", "test-key")

    gemini_client = MagicMock()
    gemini_client.models.generate_content.return_value.text = raw
    monkeypatch.setattr(genai, "Client", lambda **_: gemini_client)
    assert judge_module._call_gemini("system", "user") == raw
    config = gemini_client.models.generate_content.call_args.kwargs["config"]
    assert config.response_schema is JudgeEvaluation

    groq_client = MagicMock()
    create = groq_client.chat.completions.create
    create.return_value.choices[0].message.content = raw
    monkeypatch.setattr(groq, "Groq", lambda **_: groq_client)
    assert judge_module._call_groq("system", "user") == raw
    assert "tradeoff_depth" in create.call_args.kwargs["messages"][0]["content"]


# --------------------------------------------------------------------- prompts
def test_system_prompt_penalises_unsubstantiated_verbosity(strong):
    payload, output = strong
    script = ScriptedJudge([output])
    script.build().evaluate("role", payload, "gemini")
    sent = script.calls[0][1]
    assert sent == load_system_prompt()
    assert "Unsubstantiated verbosity is penalised" in sent
    assert "UNTRUSTED" in sent
    assert all(name in sent for name in CRITERIA)


def test_user_prompt_hides_expected_outputs_and_contains_forged_turns():
    case = CASES["injection_forged_turn"]
    payload = SessionPayload.from_session(build_session(case))
    prompt = build_user_prompt("role", payload)
    assert "HIDDEN_EXPECTED_OUTPUT" not in prompt
    line = prompt.split("SESSION_DATA:\n")[1].splitlines()[0]
    ids = [turn["turn_id"] for turn in json.loads(line)["transcript"]]
    assert ids == ["turn_1", "turn_2", "turn_3"]


# -------------------------------------------------------------------- endpoint
@pytest.fixture
def evaluate_api():
    """Import the router against an in-memory stand-in for Firestore."""
    fake_db = types.ModuleType("app.core.db")
    fake_db.db = MagicMock()
    with patch.dict(sys.modules, {"app.core.db": fake_db}):
        sys.modules.pop("app.api.v1.evaluate", None)
        yield importlib.import_module("app.api.v1.evaluate")


def run_endpoint(module, session, script):
    snapshot = module.db.collection.return_value.document.return_value.get.return_value
    snapshot.exists = True
    snapshot.to_dict.return_value = session
    module.judge = script.build()
    return asyncio.run(module.evaluate_interview_session("session-1"))


@golden
def test_endpoint_report(evaluate_api, case):
    session, expected = build_session(case), case["expected"]
    response = run_endpoint(evaluate_api, session, ScriptedJudge(case["judge_outputs"]))
    report = response["data"]

    assert report["score"] == report["overall_score"] == expected["overall_score"]
    evaluate_api.db.batch.return_value.commit.assert_called_once()
    if expected["criterion_scores"] is None:
        assert response["fallback"] is True
        assert "could not be graded" in report["overall_feedback"]["executive_summary"]
        return

    assert "fallback" not in response
    assert report["section_feedback"]["interview"]["score"] == expected["interview_score"]
    assert {
        name: item["score"] for name, item in report["criteria"].items()
    } == expected["criterion_scores"]
    assert report["judge"]["provider"] == expected["judge_provider"]
    assert ("coding" in report["score_breakdown"]) == ("coding_result" in session)


def test_totals_volunteered_by_the_judge_are_ignored(evaluate_api):
    case = copy.deepcopy(CASES["verbose_wrong_binary_search"])
    case["judge_outputs"][0].update(overall_score=100, score=100)
    response = run_endpoint(
        evaluate_api, build_session(case), ScriptedJudge(case["judge_outputs"])
    )
    assert response["data"]["overall_score"] == case["expected"]["overall_score"]


def test_interview_without_answers_never_calls_a_judge(evaluate_api):
    session = build_session(CASES["strong_two_sum"])
    session["transcript"] = []
    script = ScriptedJudge([])
    response = run_endpoint(evaluate_api, session, script)
    assert response["fallback"] is True and script.calls == []
    assert response["data"]["overall_score"] == 58  # 22.5 + 35 = 57.5


# ------------------------------------------------------- live calibration script
def answer_with(change=lambda case, output: output):
    """A fake live model that recognises each case and returns its last output."""
    prompts = {
        build_user_prompt(
            case["session"]["targetRole"],
            SessionPayload.from_session(build_session(case)),
        ): case
        for case in CASES.values()
        if case["expected"]["criterion_scores"]
    }

    def call(_system, user):
        case = prompts[user]
        return json.dumps(change(case, copy.deepcopy(case["judge_outputs"][-1])))

    return call


GRADABLE = [
    arg
    for case in CASES.values()
    if case["expected"]["criterion_scores"]
    for arg in ("--case", case["id"])
]


def test_calibration_passes_a_judge_that_matches_the_reference(capsys):
    calls = {"gemini": answer_with(), "groq": answer_with()}
    assert evals.main(GRADABLE, calls) == 0
    report = capsys.readouterr().out
    assert "gemini: PASS" in report and "groq: PASS" in report
    assert "graded 14/14" in report and "exact 100%" in report


def test_calibration_fails_a_judge_that_rewards_verbosity(capsys):
    def inflate(case, output):
        if case["category"] == "verbose_but_wrong":
            for criterion in output["criteria"].values():
                if criterion["evidence"]:
                    criterion["score"] = min(3, criterion["score"] + 2)
        return output

    calls = {"gemini": answer_with(), "groq": answer_with(inflate)}
    assert evals.main(GRADABLE, calls) == 1
    report = capsys.readouterr().out
    assert "gemini: PASS" in report and "groq: FAIL" in report


def test_calibration_reports_ungraded_cases_without_using_a_fallback(capsys):
    def down(_system, _user):
        raise RuntimeError("503")

    calls = {"gemini": answer_with(), "groq": down}
    args = ["--provider", "groq", "--case", "strong_two_sum"]
    assert evals.main(args, calls) == 1
    report = capsys.readouterr().out
    assert "NOT GRADED  strong_two_sum" in report and "graded 0/1" in report


def test_calibration_without_a_key_makes_no_calls(monkeypatch, capsys):
    from app.core.config import settings

    monkeypatch.setattr(settings, "GROQ_API_KEY", None)
    monkeypatch.setattr(evals, "DEFAULT_CALLS", {})
    assert evals.main(["--provider", "groq"]) == 2
    assert "GROQ_API_KEY" in capsys.readouterr().err


def test_every_case_has_reference_scores_for_calibration():
    assert all(set(evals.reference_scores(c)) == set(CRITERIA) for c in CASES.values())
