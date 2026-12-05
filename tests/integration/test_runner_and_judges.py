"""Stage 4 contracts exercised through the runner, ledger and CLI without network I/O."""

import asyncio
import fcntl
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from click.testing import CliRunner

from agenteval.analytics.stats import summarize_run
from agenteval.cli.main import cli
from agenteval.graders import GraderContext, build_grader
from agenteval.graders.llm_judge import RubricConfig, judge_run
from agenteval.protocol import compute_task_digest
from agenteval.runner.engine import run_manifest
from agenteval.runner.manifest import RunManifest, load_manifest
from agenteval.storage import AgentEvalStore


@pytest.fixture
def ledger(tmp_path):
    with AgentEvalStore(tmp_path / "ledger") as store:
        yield store


def seed(store, tmp_path, *, partial=False):
    tid = "partial" if partial else "case"
    history = [{"role": "user", "content": "Refund my order"}]
    rows = [
        dict(record_type="trial_start", task_id="refund", input_payload={"order": 3}),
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
            record_type="trial_end",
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
        "".join(json.dumps(dict(**r, run_id="source", trial_id=tid)) + "\n" for r in rows)
    )
    assert store.ingest_path(path).diagnostics == 0
    return GraderContext.from_store(store, "source", tid)


async def test_seven_composable_rules_on_stored_trajectory(ledger, tmp_path):
    ctx = seed(ledger, tmp_path)
    lookup, retrieval, refund = [s["uri"] for s in ctx.spans[1:]]

    async def grade(kind, **options):
        return await build_grader({"type": kind, **options}).grade(ctx)

    ctx.trial["final_output"] = {"answer": ["  APPROVED "]}
    assert (
        await grade(
            "exact_match", field_path="answer.0", expected="approved", case_insensitive=True
        )
    ).passed
    assert not (await grade("exact_match", field_path="missing", expected=None)).passed
    del ctx.trial["final_output"]
    assert (await grade("regex_match", pattern="^refund", case_insensitive=True)).passed
    assert not (await grade("regex_match", pattern="refused", negate=True)).passed
    facts = await grade(
        "fact_coverage",
        expected_facts=["refund", "approved"],
        forbidden_facts=["REFUS.D"],
        use_regex=True,
        min_recall=0.5,
    )
    assert not facts.passed
    assert {d.name: d.score for d in facts.dimensions} == {"precision": 0.5, "recall": 0.5}
    schema = dict(type="object", required=["id"], properties={"id": {"type": "integer"}})
    assert (
        await grade("json_schema", target="tool_arguments", tool_name="lookup", schema=schema)
    ).passed
    invalid = await grade("json_schema", target="tool_arguments", tool_name="refund", schema=schema)
    assert invalid.passed is False and invalid.evidence_span_uris == [refund]
    assert (
        await grade(
            "json_schema",
            target="tool_result",
            tool_name="lookup",
            schema={"properties": {"details": {"minLength": 35000}}},
        )
    ).passed
    ctx.trial["final_output"] = '{"id":7}'
    assert (await grade("json_schema", schema=schema)).passed
    tools = dict(tools=["lookup", "refund"], in_order=True)
    assert (await grade("required_tools", **tools, require_no_error=False)).passed
    errored = await grade("required_tools", **tools)
    assert not errored.passed and errored.evidence_span_uris == [lookup, refund]
    assert not (
        await grade(
            "required_tools", tools=["refund", "lookup"], in_order=True, require_no_error=False
        )
    ).passed

    ctx.trial["final_output"] = (
        "[index] [policy] [terms] https://shop.test/help. https://shop.test/faq"
    )
    valid = await grade("citation_validity", min_citations=5)
    assert valid.passed and valid.evidence_span_uris == [retrieval]
    ctx.trial["final_output"] += " [guess] https://shop.test/fake"
    invalid = await grade("citation_validity")
    assert invalid.passed is False and invalid.dimensions[0].score == pytest.approx(5 / 7)
    ctx.trial["final_output"] = "(ref:policy)"
    assert (await grade("citation_validity", citation_pattern=r"\(ref:([^)]+)\)")).passed

    plugin = tmp_path / "rules.py"
    plugin.write_text(
        "async def rule(ctx):\n    return {'passed': ctx.final_output == '(ref:policy)', 'score': 4.0}\n"
    )
    custom = await grade("custom_python", name="external", entrypoint=f"{plugin}:rule")
    assert custom.passed and custom.grader_name == "external" and custom.score == 4


RUBRIC = {"name": "service", "dimensions": [{"name": "policy", "description": "Follow policy"}]}
ANCHOR = "eval://source/case/turn/1/span/2"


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
    trial_before = ledger.get_trial("source", "case")
    prompts = []

    def respond(request):
        body = json.loads(request.content)
        prompt = body["messages"][-1]["content"]
        prompts.append(prompt)
        assert request.url.path == (
            "/v1/messages" if provider == "anthropic" else "/v1/chat/completions"
        )
        assert all("\n" + s["uri"] + " " in prompt for s in ctx.spans)
        assert len(prompt) < 6000
        return completion(verdict(), provider)

    rubric = RubricConfig(**RUBRIC, provider=provider, base_url="https://offline.test/v1")
    [grade] = await judge_run(ledger, "source", rubric, http_transport=httpx.MockTransport(respond))
    assert grade.passed is False and grade.evidence_span_uris == [ANCHOR]
    assert ledger.get_trial("source", "case") == trial_before
    assert trial_before["total_input_tokens"] == 11 and trial_before["total_cost_usd"] == 0.03
    [stored] = ledger.list_grades("source")
    assert stored["judge_model"] == "served-model" and stored["judge_duration_ms"] > 0
    ledger.add_grade(await build_grader({"type": "regex_match", "pattern": ".*"}).grade(ctx))
    summary = summarize_run(ledger, "source")
    assert summary.judge_accounting["grades_count"] == 1
    assert summary.judge_accounting["judge_duration_ms"] == stored["judge_duration_ms"]
    for key, expected in dict(
        judge_input_tokens=31, judge_output_tokens=9, judge_cost_usd=0.002
    ).items():
        assert stored[key] == summary.judge_accounting[key] == expected
    [explicit] = await judge_run(
        ledger,
        "source",
        rubric,
        trial_ids=["partial"],
        http_transport=httpx.MockTransport(
            lambda req: completion(verdict(ANCHOR.replace("/case/", "/partial/")), provider)
        ),
    )
    assert explicit.passed is False and explicit.trial_id == "partial"


@pytest.mark.parametrize("repair", [False, True])
async def test_judge_retries_with_feedback_and_rejects_unverified_evidence(
    ledger, tmp_path, repair
):
    seed(ledger, tmp_path)
    calls = []
    foreign = ANCHOR.replace("/case/", "/other/")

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

    [grade] = await judge_run(
        ledger, "source", RubricConfig(**RUBRIC), http_transport=httpx.MockTransport(respond)
    )
    assert len(calls) == 2 and grade.judge_accounting.input_tokens == 62
    assert grade.evidence_span_uris == [ANCHOR]
    if repair:
        assert grade.passed is False and grade.score == 2.0
    else:
        assert grade.passed is None and grade.score is None
        [row] = ledger.list_grades("source")
        [dim] = json.loads(row["dimensions_json"])
        assert dim["evidence_validation_errors"] and foreign in dim["rationale"]
        assert dim["evidence_span_uris"] == [ANCHOR] and row["passed"] is None


@pytest.mark.parametrize("mode", ["scripted", "llm"])
@pytest.mark.parametrize("kind", ["python", "http"])
async def test_simulator_drives_session_and_keeps_usage_separate(ledger, tmp_path, kind, mode):
    plugin = tmp_path / "service.py"
    plugin.write_text("""
async def reply(message, ctx):
    assert len(ctx.conversation) == 2 * ctx.turn_idx + 1
    ctx.emit_span('llm_call', {'model':'sut', 'input_tokens':3, 'output_tokens':1})
    async def lookup(order):
        return "resolved" if order == "order 3" else "which order?"
    return await ctx.call_tool(lookup, {"order": message})
""")
    target = (
        {"type": "python", "entrypoint": f"{plugin}:reply"}
        if kind == "python"
        else {
            "type": "http",
            "url": "https://sut.test/chat",
            "session_id_field": "session",
            "message_field": "query",
            "response_field": "answer",
        }
    )
    requests = []
    decisions = []

    def respond(request):
        body = json.loads(request.content)
        if request.url.host == "sut.test":
            if requests:
                assert body["session"] == "server-session"
            requests.append(body["query"])
            return httpx.Response(
                200,
                json={
                    "session": "server-session",
                    "answer": "resolved" if body["query"] == "order 3" else "which order?",
                },
            )
        state = json.loads(body["messages"][-1]["content"])
        i = len(decisions)
        assert len(state["conversation"]) == 2 * i and state["goal"] == "refund"
        decisions.append(i)
        return completion(
            dict(
                utterance=["refund", "order 3", ""][i],
                goal_progress="working",
                should_terminate=i == 2,
                termination_reason="done" if i == 2 else None,
            ),
            usage=i != 1,
        )

    sim = dict(mode=mode, goal="refund", stop_on_substring="resolved", turns=["unused"])
    manifest = RunManifest(
        target=target,
        user_sim=sim,
        tasks=[dict(task_id="customer", user_sim={"turns": ["refund", "order 3", "unreachable"]})],
        graders=[dict(type="exact_match", expected="resolved")],
    )
    report = await run_manifest(
        manifest, store_dir=ledger.store_dir, http_transport=httpx.MockTransport(respond)
    )
    assert report.outcomes == {"PASS": 1}
    trial = ledger.get_trial(report.run_id, "customer")
    spans = ledger.get_trial_spans(report.run_id, "customer")
    sims = [ledger.rehydrate_span_payload(s) for s in spans if s["span_type"] == "user_sim"]
    assert [p["utterance"] for p in sims] == ["refund", "order 3", ""]
    assert sims[-1]["should_terminate"] is True
    assert sims[-1]["previous_assistant_reply"] == "resolved"
    assert [p["sim_tokens"] for p in sims] == ([40, None, 40] if mode == "llm" else [None] * 3)
    assert trial["total_input_tokens"] == (6 if kind == "python" else None)
    assert trial["total_output_tokens"] == (2 if kind == "python" else None)
    if kind == "http":
        assert requests == ["refund", "order 3"]
    else:
        tools = [ledger.rehydrate_span_payload(s) for s in spans if s["span_type"] == "tool_call"]
        assert [(t["raw_arguments"], t["raw_result"], t["is_error"]) for t in tools] == [
            ({"order": "refund"}, "which order?", False),
            ({"order": "order 3"}, "resolved", False),
        ]


async def test_concurrent_python_workdirs_are_disjoint_and_cleaned(ledger, tmp_path):
    plugin = tmp_path / "writer.py"
    plugin.write_text("""
import os, time
from pathlib import Path

def write(ctx):
    directory = Path(ctx.input_payload)
    assert Path.cwd() == ctx.workdir == Path(os.environ['AGENTEVAL_WORKDIR'])
    Path('same-name').write_text(ctx.task_id)
    (directory / ('ready-' + ctx.task_id)).touch()
    while len(list(directory.glob('ready-*'))) < 2:
        time.sleep(.01)
    return {'owner': Path('same-name').read_text(), 'dir': str(Path.cwd())}
""")
    manifest = RunManifest(
        target=dict(type="python", entrypoint=f"{plugin}:write"),
        execution=dict(isolated_workspace=True, concurrency=2, timeout_seconds=6),
        tasks=[dict(task_id=k, input_payload=str(tmp_path)) for k in ("a", "b")],
    )
    report = await run_manifest(manifest, store_dir=ledger.store_dir)
    assert report.outcomes == {"UNSCORED": 2}
    outputs = [json.loads(row["final_output_json"]) for row in ledger.list_trials(report.run_id)]
    assert [o["owner"] for o in outputs] == ["a", "b"]
    assert outputs[0]["dir"] != outputs[1]["dir"]
    assert all(not Path(o["dir"]).exists() for o in outputs)


def invoke(store, *args):
    result = CliRunner().invoke(cli, [*args, "--store-dir", str(store.store_dir)])
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def test_cli_timeout_kills_group_preserves_spans_and_resumes_once(ledger, tmp_path):
    plugin = tmp_path / "agent.py"
    plugin.write_text("""
import fcntl, json, os, subprocess, sys, time
from pathlib import Path

tid = os.environ['AGENTEVAL_TASK_ID']
task = json.loads(os.environ['AGENTEVAL_TASK_JSON'])
root = Path(task['input_payload'])
count = root / ('count-' + tid)
n = int(count.read_text()) + 1 if count.exists() else 1
count.write_text(str(n))
base = dict(run_id=os.environ['AGENTEVAL_RUN_ID'], trial_id=os.environ['AGENTEVAL_TRIAL_ID'])
trace = Path(os.environ['AGENTEVAL_TRACE_OUT'])
with trace.open('a') as f:
    print(json.dumps(dict(**base, record_type='span', span_type='llm_call', span_id='attempt-'+str(n),
                          turn_idx=0, payload=dict(model='sut', input_tokens=n, output_tokens=1))), file=f)
if tid == 'slow' and n == 1:
    with (root / 'lock').open('w') as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], pass_fds=[f.fileno()])
        time.sleep(60)
with trace.open('a') as f:
    print(json.dumps(dict(**base, record_type='trial_end', outcome='UNSCORED', final_output='fixed')), file=f)
print('diagnostic stdout')
""")
    path = tmp_path / "manifest.yaml"
    manifest = dict(
        run_id="checkpoint",
        target=dict(type="cli", command=[sys.executable, str(plugin)]),
        tasks=[dict(task_id=k, input_payload=str(tmp_path)) for k in ("done", "slow")],
        execution=dict(timeout_seconds=1, isolated_workspace=True),
        graders=[dict(type="exact_match", expected="fixed")],
    )
    path.write_text(yaml.safe_dump(manifest))
    first = invoke(ledger, "run", str(path))
    assert "PASS=1" in first and "TIMEOUT=1" in first
    row = ledger.get_trial("checkpoint", "slow")
    assert row["partial"] and row["total_input_tokens"] == 1
    with (tmp_path / "lock").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    manifest["tasks"].append(dict(task_id="pending", input_payload=str(tmp_path)))
    path.write_text(yaml.safe_dump(manifest))
    report = json.loads(
        invoke(ledger, "run", str(path), "--concurrency", "1", "--resume", "--json")
    )
    assert report == dict(run_id="checkpoint", skipped=1, executed=2, outcomes={"PASS": 3})
    assert [(tmp_path / ("count-" + k)).read_text() for k in ["done", "slow", "pending"]] == [
        "1",
        "2",
        "1",
    ]
    slow = ledger.get_trial("checkpoint", "slow")
    assert slow["total_input_tokens"] == 2 and not slow["partial"]
    assert [s["span_id"] for s in ledger.get_trial_spans("checkpoint", "slow")] == ["attempt-2"]
    assert len(ledger.search_fts("checkpoint", "sut")) == 3


@pytest.mark.parametrize("fmt", ["yaml", "json", "jsonl"])
def test_export_badcases_replay_and_cli_judge(ledger, tmp_path, monkeypatch, fmt):
    seed(ledger, tmp_path)
    data = tmp_path / f"cases.{fmt}"
    invoke(ledger, "export-badcases", "source", "--format", fmt, "--out", str(data))
    (tmp_path / "replay.py").write_text("""
def reply(ctx):
    assert ctx.input_payload == {'order': 3} and ctx.task_id == 'refund'
    ctx.emit_span('retrieval', {'query': ctx.pre_step_snapshot['system_prompt']}, span_id='policy')
    return ctx.pre_step_snapshot['messages'][-1]['content']

def check(ctx):
    return ctx.trial['final_output'] == ctx.task['pre_step_snapshot']['messages'][-1]['content']
""")
    path = tmp_path / "manifest.json"
    path.write_text(
        json.dumps(
            dict(
                target={"type": "python", "python": {"entrypoint": "replay.py:reply"}},
                tasks=data.name,
                graders=[
                    dict(type="exact_match", expected="Refund my order"),
                    dict(type="custom_python", entrypoint="replay.py:check"),
                ],
            )
        )
    )
    assert load_manifest(path).tasks[0].task_digest == compute_task_digest("refund", {"order": 3})
    report = json.loads(invoke(ledger, "run", str(path), "--run-id", "regression", "--json"))
    assert report["outcomes"] == {"PASS": 1}
    rubric = tmp_path / "judge.yaml"
    rubric.write_text(yaml.safe_dump(RUBRIC))
    transport = httpx.MockTransport(
        lambda r: completion(verdict("eval://regression/case/turn/0/span/policy"))
    )

    async def offline(self, request):
        return await transport.handle_async_request(request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", offline)
    args = ("judge", "regression", "--rubric", str(rubric), "--trial", "case")
    assert "case service FAIL" in invoke(ledger, *args)
    [grade] = json.loads(invoke(ledger, *args, "--json"))
    assert grade["passed"] is False and grade["dimensions"][0]["evidence_span_uris"] == [
        "eval://regression/case/turn/0/span/policy"
    ]


async def test_budget_errors_aggregate_grades_and_resume(ledger):
    calls = []

    def respond(request):
        if request.url.host == "judge.test":
            return completion(verdict("eval://other/t/turn/0/span/1"))
        tid = request.headers["X-AgentEval-Trial-Id"]
        calls.append(tid)
        if tid == "broken":
            raise httpx.ConnectError("unavailable", request=request)
        return httpx.Response(200, json={"response": tid})

    judge = dict(
        type="llm_judge", rubric=dict(**RUBRIC, base_url="https://judge.test", max_retries=0)
    )
    manifest = RunManifest(
        run_id="mixed",
        target={"type": "http", "url": "https://sut.test"},
        tasks=[dict(task_id=k) for k in ["broken", "reject", "ungrounded"]]
        + [dict(task_id="budget", user_sim=dict(mode="scripted", turns=["a", "b"]))],
        execution=dict(max_turns=1),
        graders=[judge, dict(type="exact_match", expected="ungrounded")],
    )

    async def run(resume):
        return await run_manifest(
            manifest,
            store_dir=ledger.store_dir,
            resume=resume,
            http_transport=httpx.MockTransport(respond),
        )

    assert (await run(False)).outcomes == {"TIMEOUT": 1, "ERROR": 1, "FAIL": 1, "UNSCORED": 1}
    assert not ledger.get_trial("mixed", "budget")["partial"]
    assert ledger.get_trial("mixed", "broken")["partial"]
    calls.clear()
    assert (await run(True)).skipped == 2
    assert sorted(calls) == ["broken", "ungrounded"]


async def test_concurrency_limit_holds_across_http_trials(ledger):
    active = peak = 0
    entered = asyncio.Event()

    async def respond(request):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        if active == 2:
            entered.set()
        await entered.wait()
        await asyncio.sleep(0)
        active -= 1
        return httpx.Response(200, json={"response": "ok"})

    manifest = RunManifest(
        target=dict(type="http", url="https://sut.test"),
        tasks=[dict(task_id=str(i)) for i in range(6)],
    )
    report = await run_manifest(
        manifest,
        store_dir=ledger.store_dir,
        concurrency_override=2,
        http_transport=httpx.MockTransport(respond),
    )
    assert peak == 2 and report.outcomes == {"UNSCORED": 6}


async def test_blocking_custom_grader_cannot_outlive_trial_deadline(ledger, tmp_path):
    plugin = tmp_path / "rule.py"
    plugin.write_text("import time\ndef grade(ctx):\n    time.sleep(2)\n    return True\n")
    manifest = RunManifest(
        target=dict(type="http", url="https://sut.test"),
        tasks=[dict(task_id="slow-grade")],
        graders=[dict(type="custom_python", entrypoint=f"{plugin}:grade")],
        execution=dict(timeout_seconds=0.5),
    )
    report = await run_manifest(
        manifest,
        store_dir=ledger.store_dir,
        http_transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={"response": "ok"})
        ),
    )
    row = ledger.get_trial(report.run_id, "slow-grade")
    assert (row["outcome"], row["partial"]) == ("TIMEOUT", 1)
    assert row["duration_ms"] < 500 and json.loads(row["final_output_json"]) == "ok"
    assert not ledger.list_grades(report.run_id)
