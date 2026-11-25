import pytest

from evalkit import aevaluate, evaluate
from evalkit.sdk import evaluator
from evalkit.sdk.in_memory import EvaluationReport, InMemoryCase
from evalkit.sdk.runner import RunResult


def test_sync_agent_basic():
    def simple_agent(question: str) -> str:
        return f"echo: {question}"

    report = evaluate(
        agent=simple_agent,
        cases=[
            {"id": "c1", "input": "hello", "expected": "echo: hello"},
            {"id": "c2", "input": "world"},
        ],
        evaluators=["max_response_time"],
    )

    assert isinstance(report, EvaluationReport)
    assert report.total_cases == 2
    assert report.passed_cases == 2
    assert report.failed_cases == 0
    assert report.pass_rate == 1.0
    assert len(report.results) == 2
    assert report.results[0].case_id == "c1"
    assert report.results[0].answer == "echo: hello"
    assert report.results[0].passed is True
    assert len(report.results[0].scores) == 1
    assert report.results[0].scores[0].name == "max_response_time"
    assert report.results[0].scores[0].score == 1.0


@pytest.mark.asyncio
async def test_async_agent_with_raw_string_cases():
    async def async_agent(prompt: str) -> str:
        return prompt.upper()

    report = await aevaluate(
        agent=async_agent,
        cases=["first prompt", "second prompt"],
        evaluators=["max_response_time"],
    )

    assert report.total_cases == 2
    assert report.results[0].case_id == "case-1"
    assert report.results[0].answer == "FIRST PROMPT"
    assert report.results[1].case_id == "case-2"
    assert report.results[1].answer == "SECOND PROMPT"


def test_custom_python_evaluators():
    def agent(prompt: str) -> str:
        return "The answer is 42."

    @evaluator
    def check_42(case, run):
        return 1.0 if "42" in run.answer else 0.0

    @evaluator
    def check_missing(case, run):
        return 1.0 if "missing" in run.answer else 0.0

    report = evaluate(
        agent=agent,
        cases=[{"id": "c1", "input": "what is the answer?"}],
        evaluators=[check_42, check_missing],
    )

    assert report.total_cases == 1
    assert report.passed_cases == 0  # check_missing scored 0.0, so case failed
    scores_by_name = {s.name: s for s in report.results[0].scores}
    assert scores_by_name["check_42"].score == 1.0
    assert scores_by_name["check_42"].label == "pass"
    assert scores_by_name["check_missing"].score == 0.0
    assert scores_by_name["check_missing"].label == "fail"


def test_agent_returning_dict_and_run_result():
    def dict_agent(prompt: str) -> dict:
        return {"status": "ok", "value": 123}

    def run_result_agent(prompt: str) -> RunResult:
        return RunResult(answer="structured", output={"key": "val"})

    report1 = evaluate(dict_agent, cases=[{"input": "test"}])
    assert report1.results[0].output == {"status": "ok", "value": 123}
    assert report1.results[0].answer is None

    report2 = evaluate(run_result_agent, cases=[{"input": "test"}])
    assert report2.results[0].answer == "structured"
    assert report2.results[0].output == {"key": "val"}


def test_agent_exception_handled_gracefully():
    def failing_agent(prompt: str) -> str:
        raise ValueError("simulated agent crash")

    report = evaluate(
        agent=failing_agent,
        cases=["test case"],
        evaluators=["max_response_time"],
    )

    assert report.total_cases == 1
    assert report.passed_cases == 0
    assert report.failed_cases == 1
    assert report.pass_rate == 0.0
    res = report.results[0]
    assert res.passed is False
    assert res.error is not None
    assert "ValueError: simulated agent crash" in res.error


def test_in_memory_case_model():
    case = InMemoryCase(
        id="explicit-id",
        input={"query": "test"},
        expected="answer",
        rubrics=["Must say answer"],
        tags=["unit", "fast"],
    )

    def echo_agent(q):
        return "answer"

    report = evaluate(echo_agent, cases=[case])
    assert report.total_cases == 1
    assert report.results[0].case_id == "explicit-id"


def test_report_to_dict_and_format_table():
    def agent(prompt: str) -> str:
        return "ok"

    report = evaluate(agent, cases=["test"], evaluators=["max_response_time"])
    as_dict = report.to_dict()

    assert "summary" in as_dict
    assert as_dict["summary"]["total_cases"] == 1
    assert as_dict["summary"]["pass_rate"] == 1.0
    assert len(as_dict["cases"]) == 1

    table = report._format_table()
    assert "Case ID" in table
    assert "max_response_time" in table
    assert "Summary: 1/1 passed" in table


def test_report_export_suite(tmp_path):
    def agent(prompt: str) -> str:
        return "done"

    report = evaluate(
        agent=agent,
        cases=[
            {
                "id": "case-alpha",
                "input": {"question": "How many?"},
                "expected": "42",
                "rubrics": ["Must state 42"],
            }
        ],
    )

    out_dir = tmp_path / "exported_suite"
    report.export_suite(out_dir)

    yaml_file = out_dir / "cases.yaml"
    assert yaml_file.exists()
    content = yaml_file.read_text()
    assert "case-alpha" in content
    assert "How many?" in content
    assert "42" in content
    assert "Must state 42" in content


def test_to_dataframe_without_pandas(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "pandas", None)
    report = evaluate(lambda q: "test", cases=["test"])
    with pytest.raises(ImportError, match="pandas is required"):
        report.to_dataframe()


def test_unknown_evaluator_raises():
    with pytest.raises(ValueError, match="unknown evaluator 'does_not_exist'"):
        evaluate(lambda q: "ok", cases=["hi"], evaluators=["does_not_exist"])


def test_python_evaluator_error_and_expected():
    seen_expected = []

    @evaluator
    def boom(case, run):
        seen_expected.append(case.expected)
        raise RuntimeError("broken scorer")

    report = evaluate(
        lambda q: "ok",
        cases=[{"id": "c1", "input": "q", "expected": "ok"}],
        evaluators=[boom],
    )
    assert seen_expected == [{"answer": "ok"}]
    assert report.passed_cases == 0
    assert report.results[0].passed is False
    assert report.results[0].scores[0].label == "error"
    assert "broken scorer" in (report.results[0].scores[0].error or "")


def test_resolve_judge_variants(monkeypatch):
    from evalkit.sdk import Judge
    from evalkit.sdk.in_memory import _resolve_judge

    monkeypatch.setenv("OPENAI_API_KEY", "sk-oai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant")

    cfg, key = _resolve_judge("openai/gpt-4o-mini")
    assert cfg is not None
    assert cfg.api_type == "openai"
    assert cfg.model == "gpt-4o-mini"
    assert cfg.max_tokens is None
    assert key == "sk-oai"

    cfg_ant, key_ant = _resolve_judge("anthropic/claude-sonnet-4-5")
    assert cfg_ant is not None
    assert cfg_ant.api_type == "anthropic"
    assert cfg_ant.model == "claude-sonnet-4-5"
    assert cfg_ant.base_url == "https://api.anthropic.com"
    assert key_ant == "sk-ant"

    with pytest.raises(ValueError, match="no server"):
        _resolve_judge(Judge(provider="openai", model="gpt-4o-mini"))


def test_answer_rubrics_with_mocked_judge():
    import json

    import httpx
    import respx

    from evalkit.sdk import Judge

    judge = Judge(base_url="https://judge.test/v1", model="gpt-4o-mini", api_key="k")
    verdict = json.dumps(
        {
            "verdicts": [
                {
                    "index": 1,
                    "verdict": "satisfied",
                    "stated": "Must be 18 or older.",
                    "note": "States minimum age 18.",
                    "source": None,
                }
            ]
        }
    )
    completion = {
        "id": "c1",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": verdict},
                "finish_reason": "stop",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    }

    with respx.mock(assert_all_called=True) as router:
        router.post("https://judge.test/v1/chat/completions").mock(
            return_value=httpx.Response(200, json=completion)
        )
        report = evaluate(
            lambda q: "Must be 18 or older.",
            cases=[
                {
                    "id": "age",
                    "input": "What is the age requirement?",
                    "rubrics": ["States minimum age 18"],
                }
            ],
            evaluators=["answer_rubrics"],
            judge=judge,
        )

    assert report.passed_cases == 1
    by_name = {s.name: s for s in report.results[0].scores}
    assert by_name["answer_rubric_score"].score == 1.0
    assert by_name["answer_rubric_score"].label == "pass"
