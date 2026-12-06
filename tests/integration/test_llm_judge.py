"""LLM Judge evidence-bound grading tests on single-layer trajectories."""

import json

import httpx
import pytest
import yaml
from click.testing import CliRunner

from agenteval.cli.main import cli
from agenteval.graders import GraderContext
from agenteval.graders.llm_judge import RubricConfig, judge_trajectories
from agenteval.storage import AgentEvalStore


@pytest.fixture
def ledger(tmp_path):
    with AgentEvalStore(tmp_path / "ledger") as store:
        yield store


def seed(store, tmp_path, *, partial=False):
    tid = "partial" if partial else "case"
    history = [{"role": "user", "content": "Refund my order"}]
    rows = [
        dict(record_type="trajectory_start", task_id="refund", input_payload={"order": 3}),
        dict(
            span_type="llm_call",
            payload=dict(
                model="sut",
                system_prompt="Policy",
                messages=history,
                input_tokens=11,
                output_tokens=7,
                provider_cost_usd=0.03,
            ),
        ),
        dict(
            span_type="tool_call",
            payload=dict(
                tool_name="lookup",
                raw_arguments={"id": 3},
                raw_result={"details": "x" * 35000},
                is_error=False,
            ),
        ),
        dict(
            span_type="retrieval",
            payload=dict(
                query="refund",
                source_id="index",
                documents=[
                    dict(
                        doc_id="policy",
                        citation="[terms]",
                        text="See https://shop.test/help.",
                        metadata={"url": "https://shop.test/faq"},
                    )
                ],
            ),
        ),
        dict(
            span_type="tool_call",
            payload=dict(tool_name="refund", raw_arguments='{"id":"?"}', is_error=True),
        ),
        dict(
            record_type="trajectory_end",
            outcome="FAIL",
            partial=partial,
            final_output="Refund refused [policy] https://shop.test/help.",
        ),
    ]
    for i, row in enumerate(rows):
        if "span_type" in row:
            row.update(record_type="span", turn_idx=i - 1, span_id=str(i))
    path = tmp_path / (tid + ".jsonl")
    path.write_text(
        "".join(
            json.dumps(dict(schema_version="utp/2.0", trajectory_id=tid, **r)) + "\n" for r in rows
        )
    )
    assert store.ingest_path(path).diagnostics == 0
    return GraderContext.from_store(store, tid)


RUBRIC = {"name": "service", "dimensions": [{"name": "policy", "description": "Follow policy"}]}
ANCHOR = "eval://case/turn/1/span/2"


def verdict(uri=ANCHOR):
    return dict(
        overall_passed=False,
        overall_score=2.0,
        dimensions=[
            dict(
                name="policy",
                score=2.0,
                max_score=5.0,
                passed=False,
                rationale="Lookup contradicts reply",
                evidence_span_uris=[uri],
            )
        ],
    )


def completion(value, provider="openai", *, usage=True):
    if provider == "anthropic":
        body = dict(content=[{"type": "text", "text": json.dumps(value)}])
        counts = dict(input_tokens=31, output_tokens=9)
    else:
        body = dict(choices=[{"message": {"content": json.dumps(value)}}])
        counts = dict(prompt_tokens=31, completion_tokens=9)
    if usage:
        body["usage"] = dict(**counts, cost_usd=0.002)
    return httpx.Response(200, json=body | {"model": "served-model"})


@pytest.mark.parametrize("provider", ["openai", "anthropic"])
async def test_judge_counts_only_grades_and_skips_partial(ledger, tmp_path, provider):
    ctx = seed(ledger, tmp_path)
    seed(ledger, tmp_path, partial=True)
    before = ledger.get_trajectory("case")

    def respond(request):
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        assert request.url.path == (
            "/v1/messages" if provider == "anthropic" else "/v1/chat/completions"
        )
        assert all("\n" + s["uri"] + " " in prompt for s in ctx.spans)
        assert len(prompt) < 6000
        return completion(verdict(), provider)

    rubric = RubricConfig(**RUBRIC, provider=provider, base_url="https://offline.test/v1")
    [grade] = await judge_trajectories(ledger, rubric, http_transport=httpx.MockTransport(respond))
    assert grade.passed is False and grade.evidence_span_uris == [ANCHOR]
    assert ledger.get_trajectory("case") == before
    assert before["total_input_tokens"] == 11 and before["total_cost_usd"] == 0.03
    [stored] = ledger.list_grades("case")
    assert stored["judge_model"] == "served-model" and stored["judge_duration_ms"] > 0
    assert stored["judge_input_tokens"] == 31
    assert stored["judge_output_tokens"] == 9
    assert stored["judge_cost_usd"] == 0.002

    [explicit] = await judge_trajectories(
        ledger,
        rubric,
        trajectory_ids=["partial"],
        http_transport=httpx.MockTransport(
            lambda req: completion(verdict(ANCHOR.replace("eval://case/", "eval://partial/")), provider)
        ),
    )
    assert explicit.passed is False and explicit.trajectory_id == "partial"


@pytest.mark.parametrize("repair", [False, True])
async def test_judge_retries_with_feedback_and_rejects_unverified_evidence(
    ledger, tmp_path, repair
):
    seed(ledger, tmp_path)
    calls = []
    foreign = ANCHOR.replace("eval://case/", "eval://other/")

    def respond(request):
        prompt = json.loads(request.content)["messages"][-1]["content"]
        data = verdict()
        if calls:
            assert foreign in prompt and "missing evidence_span_uris" in prompt
        if not calls or not repair:
            data["dimensions"][0].update(passed=not repair, score=5.0 if repair else 2.0)
            data["dimensions"][0]["evidence_span_uris"] = []
            data["evidence_span_uris"] = [foreign, ANCHOR]
        calls.append(prompt)
        return completion(data)

    [grade] = await judge_trajectories(
        ledger, RubricConfig(**RUBRIC), http_transport=httpx.MockTransport(respond)
    )
    assert len(calls) == 2 and grade.judge_accounting.input_tokens == 62
    assert grade.evidence_span_uris == [ANCHOR]
    if repair:
        assert grade.passed is False and grade.score == 2.0
    else:
        assert grade.passed is None and grade.score is None
        [row] = ledger.list_grades("case")
        [dim] = json.loads(row["dimensions_json"])
        assert dim["evidence_validation_errors"] and foreign in dim["rationale"]
        assert dim["evidence_span_uris"] == [ANCHOR] and row["passed"] is None


def test_cli_judge_command(ledger, tmp_path, monkeypatch):
    seed(ledger, tmp_path)
    rubric_path = tmp_path / "rubric.yaml"
    rubric_path.write_text(yaml.safe_dump(RUBRIC))

    async def fake_complete(*args, **kwargs):
        from agenteval._model_client import Completion

        return Completion(
            text=json.dumps(verdict()),
            model="served-model",
            input_tokens=20,
            output_tokens=10,
            total_tokens=30,
            cost_usd=0.001,
        )

    monkeypatch.setattr("agenteval.graders.llm_judge.complete", fake_complete)
    res = CliRunner().invoke(
        cli,
        ["judge", "case", "--rubric", str(rubric_path), "--store-dir", str(ledger.store_dir), "--json"],
    )
    assert res.exit_code == 0, res.output
    grades = json.loads(res.output)
    assert len(grades) == 1 and grades[0]["trajectory_id"] == "case" and grades[0]["passed"] is False
