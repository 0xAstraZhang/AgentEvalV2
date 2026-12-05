"""Behavioral checks via UTP ingestion, the public analytics API and the Click CLI."""

import json
import re
from math import sqrt
from time import perf_counter

import pytest
import yaml
from click.testing import CliRunner

from agenteval.analytics.attribution import export_badcases, search_run
from agenteval.analytics.inspector import inspect_target
from agenteval.analytics.stats import (
    diff_runs,
    paired_bootstrap_ci,
    percentile,
    summarize_run,
    wilson_ci,
)
from agenteval.analytics.triage import triage_run
from agenteval.cli.main import cli
from agenteval.protocol import format_span_uri


@pytest.fixture
def store(tmp_path):
    from agenteval.storage import AgentEvalStore

    with AgentEvalStore(tmp_path / "ledger") as ledger:
        yield ledger


def start(tid, task=None, **extra):
    return dict(
        record_type="trial_start",
        trial_id=tid,
        task_id=task or tid,
        input_payload={"question": "Locate the return policy"},
        **extra,
    )


def span(tid, turn, sid, kind, payload, ms=None):
    return dict(
        record_type="span",
        trial_id=tid,
        turn_idx=turn,
        span_id=sid,
        span_type=kind,
        payload=payload,
        duration_ms=ms,
    )


def end(tid, outcome, ms=None, partial=False):
    return dict(
        record_type="trial_end", trial_id=tid, outcome=outcome, duration_ms=ms, partial=partial
    )


def grade(run, tid, anchor):
    return dict(
        record_type="grade",
        grade_id=run + "-" + tid,
        trial_id=tid,
        grader_name="review",
        grader_type="llm_judge",
        dimensions=[
            dict(
                name="support",
                score=1,
                max_score=3,
                rationale="Missing policy evidence",
                evidence_span_uris=[anchor],
            ),
            dict(name="tone", passed=True, score=3, max_score=3),
        ],
        judge_accounting=dict(input_tokens=123, output_tokens=8, cost_usd=0.01),
    )


def ingest(store, run, records):
    path = store.store_dir.parent / (run + ".jsonl")
    with path.open("w", encoding="utf-8") as f:
        for row in records:
            f.write(json.dumps(dict(run_id=run, **row), ensure_ascii=False) + "\n")
    report = store.ingest_path(path)
    assert report.diagnostics == 0
    return path


def invoke(store, *args):
    result = CliRunner().invoke(cli, list(args), env={"AGENTEVAL_STORE_DIR": str(store.store_dir)})
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


def test_honest_summary_separates_populations_and_coverage(store):
    rows = []
    for tid, outcome, ms, usage in [
        (
            "p",
            "PASS",
            10,
            dict(input_tokens=10, output_tokens=0, cached_input_tokens=2, provider_cost_usd=0),
        ),
        ("f", "FAIL", None, dict(input_tokens=3000, output_tokens=100)),
        (
            "t",
            "TIMEOUT",
            30,
            dict(input_tokens=20, output_tokens=10, cached_input_tokens=0, provider_cost_usd=0.4),
        ),
        ("i", "ERROR", None, dict(response_received=False)),
        ("u", "UNSCORED", None, {}),
        ("cut", "PASS", 99999, dict(output_tokens=7777)),
    ]:
        rows.extend([start(tid), span(tid, 0, "a", "llm_call", usage)])
        if tid == "f":
            rows.append(span(tid, 1, "b", "llm_call", dict(input_tokens=99999)))
        rows.append(end(tid, outcome, ms, partial=tid == "cut"))
    rows.extend(
        [span("crash", 0, "a", "llm_call", {}), grade("mix", "f", "eval://mix/f/turn/0/span/a")]
    )
    ingest(store, "mix", rows)
    s = summarize_run(store, "mix")
    assert s.outcomes == dict(PASS=1, FAIL=1, TIMEOUT=1, ERROR=1, UNSCORED=1)
    assert (s.infra_excluded, s.scored_trials, s.pass_rate) == (2, 3, 1 / 3)
    z = 1.959963984540054
    assert s.wilson_ci_95 == pytest.approx(
        tuple((2 + z * z + sign * z * sqrt(z * z + 8 / 3)) / (2 * (3 + z * z)) for sign in (-1, 1))
    )
    assert s.duration_ms == dict(p50=20, p95=29, observed=2, total=5)
    assert s.total_tokens == dict(p50=20, p95=29, observed=2, total=5, incomplete_token_trials=3)
    assert s.cache_hit_rate == dict(mean=0.1, observed=2, total=5)
    assert s.cost_usd == dict(sum=0.4, p50=0.2, p95=0.38, observed=2, total=5)
    assert s.partial_trials == dict(
        count=2,
        observed_spans_lower_bound=2,
        observed_tokens_lower_bound=7777,
        observed_duration_ms_lower_bound=99999,
        tokens_observed=1,
        duration_observed=1,
        trial_ids=["crash", "cut"],
    )
    assert (
        s.judge_accounting["judge_input_tokens"] == 123
        and s.judge_accounting["judge_cost_usd"] == 0.01
    )
    assert s.top_errors == [dict(error_signature="llm_call:no_response", cnt=1, trials=1)]
    ingest(store, "empty", [dict(record_type="run_meta")])
    empty = summarize_run(store, "empty")
    assert empty.pass_rate is None and empty.wilson_ci_95 == (None, None)
    assert empty.cost_usd["sum"] is empty.partial_trials["observed_tokens_lower_bound"] is None
    assert empty.judge_accounting["judge_input_tokens"] is None
    assert wilson_ci(0, 5)[0] == 0 and wilson_ci(5, 5)[1] == 1
    assert percentile([2, 12, 1], 0.75) == 7 and percentile([], 0.5) is None
    with pytest.raises(KeyError, match="absent"):
        summarize_run(store, "absent")


def test_diff_pairs_digest_partial_infra_ambiguity_and_intervals(store):
    for base, run in ((True, "base"), (False, "candidate")):
        rows = []
        for task, old, new in [
            ("A", "FAIL", "PASS"),
            ("B", "PASS", "TIMEOUT"),
            ("C", "PASS", "PASS"),
            ("D", "FAIL", "FAIL"),
            ("content", "FAIL", "PASS"),
            ("cut", "PASS", "PASS"),
            ("infra", "ERROR", "PASS"),
            ("dupe", "PASS", "PASS"),
        ]:
            tid = run + task
            rows.extend(
                [
                    start(tid, task, task_digest="old" if base and task == "content" else "same"),
                    span(
                        tid,
                        0,
                        "llm",
                        "llm_call",
                        dict(
                            input_tokens=5 if base else 8, output_tokens=None if task == "D" else 0
                        ),
                    ),
                    end(
                        tid,
                        old if base else new,
                        None if not base and task == "C" else (10 if base else 15),
                        partial=task == "cut" and not base,
                    ),
                ]
            )
        if base:
            rows.extend(
                [
                    start("dupe2", "dupe"),
                    end("dupe2", "PASS"),
                    end("null", "PASS"),
                    start("only"),
                    end("only", "PASS"),
                ]
            )
        else:
            rows.append(
                span(run + "infra", 1, "tool", "tool_call", dict(tool_name="x", is_error=True))
            )
        ingest(store, run, rows)
    d = diff_runs(store, "base", "candidate")
    assert (d.fixed, d.regressed, d.still_failing, d.still_passing) == (["A"], ["B"], ["D"], ["C"])
    assert (
        d.paired_tasks == 4
        and d.cand_pass_rate == d.base_pass_rate == 0.5
        and d.pass_rate_delta == 0
    )
    # The exact distribution of four draws from {-1,0,0,+1} has 2.5/97.5 percentiles ±0.75.
    assert d.pass_rate_delta_ci_95 == (-0.75, 0.75)
    assert paired_bootstrap_ci([1, -1, 0, 0]) == d.pass_rate_delta_ci_95
    assert diff_runs(store, "base", "candidate") == d
    assert d.digest_mismatches == [dict(task_id="content", base_digest="old", cand_digest="same")]
    assert d.infra_excluded == ["infra"] and d.partial_excluded == ["cut"]
    assert {x["task_id"] for x in d.unmatched_or_ambiguous_tasks} == {None, "only", "dupe"}
    assert d.total_tokens_delta == dict(mean=3, ci_95=(3, 3), observed=3, total=4)
    assert d.duration_ms_delta == dict(mean=5, ci_95=(5, 5), observed=3, total=4)
    assert d.error_deltas == [
        dict(error_signature="tool_call:x:error", base_count=0, cand_count=1, delta=1)
    ]
    assert json.loads(
        invoke(store, "diff", "base", "candidate", "--resamples", "50", "--seed", "7", "--json")
    )["fixed"] == ["A"]


OLD = "Cite policy.\nUse catalogue.\n"
NEW = "Cite policy.\nIgnore catalogue.\n"
LARGE = "report\n\t海🙂" * 8192
MESSAGES = [
    dict(role="user", content="Where is the policy?"),
    dict(role="assistant", content="Searching"),
]
TOOL_URI = "eval://story/bad/turn/1/span/tool2"


@pytest.fixture
def story(store):
    tool = dict(
        tool_name="lookup",
        raw_arguments={"item": "id"},
        is_error=True,
        error_type="KeyError",
        error_traceback="http:502 KeyError: 'id'",
        raw_result=LARGE,
    )
    schema = [
        {
            "type": "function",
            "function": {"name": "spam" + str(i), "description": "irrelevant " * 22},
        }
        for i in range(170)
    ]
    schema.append(
        {"type": "function", "function": {"name": "lookup", "description": "Find policy"}}
    )
    ingest(
        store,
        "story",
        [
            start("bad"),
            span(
                "bad",
                0,
                "first",
                "llm_call",
                dict(system_prompt=OLD, input_tokens=1100, messages=[]),
                12,
            ),
            span(
                "bad",
                1,
                "judge-llm",
                "llm_call",
                dict(
                    system_prompt=NEW,
                    input_tokens=3100,
                    ttft_ms=22,
                    model="model-A",
                    tools_schema=schema,
                    messages=MESSAGES,
                    response_message={"content": "retry"},
                    http_status=200,
                ),
                220,
            ),
            span("bad", 1, "tool1", "tool_call", tool, 30),
            span("bad", 1, "tool2", "tool_call", tool, 55),
            span(
                "bad", 1, "later", "llm_call", dict(system_prompt="after failure", messages=[]), 15
            ),
            span(
                "bad",
                2,
                "doc",
                "retrieval",
                dict(query="policy", documents=[dict(text=LARGE)], extension=LARGE),
                13,
            ),
            grade("story", "bad", TOOL_URI),
            end("bad", "FAIL", 385),
            start("good"),
            end("good", "PASS"),
            start("incomplete"),
            end("incomplete", "PASS", partial=True),
        ],
    )
    aid = json.loads(
        invoke(
            store,
            "annotate",
            "add",
            "--run",
            "story",
            "--trial",
            "bad",
            "--span-uri",
            TOOL_URI,
            "--tag",
            "conflict",
            "--tag",
            "policy",
            "--note",
            "Contradictory instructions",
            "--json",
        )
    )["annotation_id"]
    return aid


def test_triage_path_loops_observed_jumps_bottlenecks_and_judge(store, story, monkeypatch):
    # A large raw argument has an indexed envelope with a hash. With an oversized
    # traceback the envelope itself is offloaded, so that argument is unknown at L1.
    large = {"tool_name": "lookup", "raw_arguments": LARGE}
    ingest(
        store,
        "args",
        [
            span("t", 0, str(i), "tool_call", p)
            for i, p in enumerate([large, large, {**large, "error_traceback": LARGE}, large])
        ],
    )
    monkeypatch.setattr(store.blobs, "iter_text", lambda *_: pytest.fail("L1 opened a blob"))
    cards = triage_run(store, "story", failures_only=True)
    assert [c.trial_id for c in cards] == ["bad", "incomplete"]
    c = cards[0]
    assert c.action_topology.startswith(
        "T0:llm(12ms) | T1:llm(220ms)->tool:lookup[ERR](30ms)->tool:lookup[ERR](55ms)"
    )
    assert {x["kind"] for x in c.spin_loops} == {
        "tool_error_loop",
        "repeated_tool_args",
        "repeated_error_sig",
    }
    assert all(x["count"] == 2 and x["end_uri"] == TOOL_URI for x in c.spin_loops)
    assert (
        c.slowest_llm["model"] == "model-A"
        and c.slowest_llm["ttft_ms"] == 22
        and c.slowest_tool["uri"] == TOOL_URI
    )
    assert c.context_jumps == [
        dict(
            turn_idx=1,
            prev_tokens=1100,
            curr_tokens=3100,
            delta_tokens=2000,
            ratio=3100 / 1100,
            span_uri=c.slowest_llm["uri"],
        )
    ]
    assert [d["dimension"] for d in c.judge_deductions] == ["support"]
    assert c.judge_deductions[0]["evidence_span_uris"] == [TOOL_URI]
    assert c.annotations == [
        dict(annotation_id=story, tags=["conflict", "policy"], span_uri=TOOL_URI)
    ]
    assert [
        c.trial_id for c in triage_run(store, "story", outcome="PASS", include_partial=False)
    ] == ["good"]

    card = triage_run(store, "args")[0]
    assert card.tool_args_coverage == {"observed": 3, "total": 4}
    assert [(x["kind"], x["count"]) for x in card.spin_loops] == [("repeated_tool_args", 2)]


def test_inspect_addresses_slices_and_adjacent_prompt_diff(store, story, monkeypatch):
    # Guard whole-object offload as well as the individual field blobs.
    monkeypatch.setattr(
        store.blobs, "get_text", lambda *_: pytest.fail("eager read during inspect")
    )
    for spec, turns in [("0", {0}), ("0:1", {0, 1}), ("1:", {1, 2}), (":1", {0, 1})]:
        result = inspect_target(store, "eval://story/bad", turns=spec)
        assert {r["turn_idx"] for r in result.spans} == turns
    for spec in (":", "1:0", "x", "-1", "1:3:5"):
        with pytest.raises(ValueError, match="turns"):
            inspect_target(store, "bad", turns=spec)
    assert len(inspect_target(store, "eval://story/bad/turn/1").spans) == 4
    for uri, group in [(TOOL_URI, "tool_io"), ("eval://story/bad/turn/2/span/doc", "retrieval")]:
        result = inspect_target(store, uri, select=[group], offset=19001, limit=37)
        fields = result.spans[0]["fields"]
        page = fields["raw_result"] if group == "tool_io" else fields["documents"][0]["text"]
        assert page == dict(
            text=LARGE[19001:19038],
            offset=19001,
            limit=37,
            total_chars=len(LARGE),
            truncated=True,
            next_offset=19038,
        )
        assert f"[TRUNCATED total={len(LARGE)} chars; next: --offset 19038 --limit 37]" in invoke(
            store, "inspect", uri, "--select", group, "--offset", "19001", "--limit", "37"
        )
    uri = "eval://story/bad/turn/1/span/judge-llm"
    step = json.loads(
        invoke(
            store,
            "inspect",
            uri,
            "--select",
            "messages,response",
            "--select",
            "system_prompt",
            "--json",
        )
    )["spans"][0]
    assert set(step["fields"]) == {"messages", "system_prompt", "response_message"}
    assert json.loads(step["fields"]["messages"]["text"]) == MESSAGES
    assert "-Use catalogue.\n+Ignore catalogue." in step["prompt_diff"]["text"]
    diff = inspect_target(store, "eval://story/bad/turn/1/span/later", diff_prompt=True).spans[0][
        "prompt_diff"
    ]
    assert diff["previous_uri"] == uri
    assert inspect_target(store, "bad").run_id == "story"
    ingest(store, "other", [start("bad"), end("bad", "PASS")])
    with pytest.raises(ValueError, match="--run"):
        inspect_target(store, "bad")
    assert inspect_target(store, "bad", run_id="other").spans == []


def test_search_pack_and_regression_export_cli(store, story, tmp_path):
    for query in ("http:502", "KeyError: 'id'", 'http-"502"'):
        hits = search_run(store, "story", query, span_type="tool_call")
        assert len(hits) == 2 and hits[1].uri == TOOL_URI and "[" in hits[1].snippet
    assert (
        search_run(store, "story", "sk-test") == [] and search_run(store, "story", '""-:...') == []
    )
    assert len(search_run(store, "story", "tool_name:lookup", raw_fts=True)) == 2
    for selector in (["--annotation", story], [story], ["--tag", "conflict", "--run", "story"]):
        args = ["attribution-pack", *selector, "--max-chars", "3200"]
        pack = json.loads(invoke(store, *args, "--json"))["items"][0]
        assert pack["target_span"]["fields"]["error_traceback"] == "http:502 KeyError: 'id'"
        assert (
            pack["turn_system_prompt"] == NEW and "-Use catalogue." in pack["prompt_diff"]["text"]
        )
        assert [x["function"]["name"] for x in pack["relevant_tools_schema"]] == ["lookup"]
        assert pack["causal_context"]["action_topology"].endswith("tool:lookup[ERR](55ms)")
        assert pack["causal_context"]["judge_deductions"][0]["evidence_span_uris"] == [TOOL_URI]
        rendered = invoke(store, *args)
        assert len(rendered) <= 3200
        assert all(
            value in rendered
            for value in (
                "Contradictory instructions",
                "KeyError",
                "Ignore catalogue.",
                "-Use catalogue.",
                "Find policy",
                "tool:lookup[ERR]",
                "agenteval inspect",
            )
        )
        assert "spam169" not in rendered and "after failure" not in rendered
    for fmt in ("json", "jsonl", "yaml"):
        path = tmp_path / ("replay." + fmt)
        invoke(
            store,
            "export-badcases",
            "story",
            "--tag",
            "policy",
            "--format",
            fmt,
            "--out",
            str(path),
        )
        raw = path.read_text()
        if fmt == "jsonl":
            cases = [json.loads(line) for line in raw.splitlines()]
        elif fmt == "json":
            cases = json.loads(raw)["cases"]
        else:
            cases = yaml.safe_load(raw)["cases"]
        assert len(cases) == 1
        case = cases[0]
        assert case["pre_step_snapshot"] == dict(system_prompt=NEW, messages=MESSAGES)
        assert case["snapshot_turn_idx"] == 1 and case["source_trial_id"] == "bad"
        assert case["input_payload"] == {"question": "Locate the return policy"}
        assert case["failure_context"]["annotations"][0]["note"] == "Contradictory instructions"
        assert {"type": "no_tool_errors"} in case["suggested_checks"]
    at_failure = export_badcases(store, "story", max_turn_by_trial={"bad": 1})["cases"][0]
    assert at_failure["pre_step_snapshot"] == dict(system_prompt=NEW, messages=MESSAGES)
    early = export_badcases(store, "story", max_turn_by_trial={"bad": 0})["cases"][0]
    assert early["pre_step_snapshot"] == dict(system_prompt=OLD, messages=[])
    only = export_badcases(store, "story", trial_ids=["good"])["cases"]
    assert len(only) == 1 and only[0]["pre_step_snapshot"]["messages"] is None
    assert (
        len(
            json.loads(
                invoke(store, "annotate", "list", "--run", "story", "--tag", "policy", "--json")
            )
        )
        == 1
    )
    invoke(store, "annotate", "delete", story, "--json")
    assert json.loads(invoke(store, "annotate", "list", "--run", "story", "--json")) == []


def test_summary_and_triage_at_50000_spans(store, capsys):
    def records():
        for i in range(500):
            tid = f"t{i:03}"
            yield start(tid)
            for j in range(50):
                yield span(
                    tid,
                    j,
                    "model",
                    "llm_call",
                    dict(model="assistant", input_tokens=50 + j, output_tokens=8),
                    12,
                )
                failed = i % 10 == 0 and j >= 48
                yield span(
                    tid,
                    j,
                    "tool",
                    "tool_call",
                    dict(
                        tool_name="lookup",
                        is_error=failed,
                        raw_arguments=dict(policy=j % 4),
                        error_type="MissingPolicy" if failed else None,
                    ),
                    3,
                )
            yield end(tid, "FAIL" if i % 10 == 0 else "PASS", 750)

    ingest(store, "scale", records())
    begin = perf_counter()
    s = summarize_run(store, "scale")
    mid = perf_counter()
    cards = triage_run(store, "scale", failures_only=True, limit=20)
    finish = perf_counter()
    assert s.scored_trials == 500 and s.pass_rate == 0.9 and s.top_errors[0]["cnt"] == 100
    assert len(cards) == 20 and all(
        c.span_count == 100 and c.tool_error_count == 2 and c.spin_loops for c in cards
    )
    l0, l1 = (mid - begin) * 1000, (finish - mid) * 1000
    with capsys.disabled():
        print(f"\n50,000 spans: L0 summary {l0:.3f} ms, L1 triage (20 failures) {l1:.3f} ms")
    assert max(l0, l1) < 100


def test_30_trial_progressive_cli_token_budget(store, tmp_path, capsys):
    run = "support"
    outcomes = [
        "FAIL",
        "FAIL",
        "FAIL",
        "TIMEOUT",
        "ERROR",
        "UNSCORED",
        "PASS",
        "PASS",
        "FAIL",
        "FAIL",
    ] * 3

    def records():
        for i, outcome in enumerate(outcomes):
            tid = f"ticket-{i:02}"
            intent = ["refund", "exchange", "warranty"][i // 10]
            scenario = i % 10
            query = f"{intent} eligibility for SKU {4000 + i}"
            yield {**start(tid), "input_payload": {"question": query}}
            messages = [dict(role="user", content=query)]
            yield span(
                tid,
                0,
                "plan",
                "llm_call",
                dict(
                    model="assistant",
                    system_prompt=OLD,
                    messages=messages,
                    input_tokens=320,
                    cached_input_tokens=80,
                    output_tokens=30,
                    provider_cost_usd=0.002,
                ),
                120,
            )
            # An untrimmed catalogue response, including item IDs, policy details and citations.
            # Some requests have no matching documents. Other queries return overbroad results.
            if scenario not in (2, 4, 5):
                catalogue = "\n".join(
                    f"SKU {4000 + j}: {intent} after {j % 30 + 1} days requires receipt; consult policy {i}.{j} for region {j % 6}."
                    for j in range(1000)
                )[: 50 * 1024]
                assert len(catalogue) == 50 * 1024
                yield span(
                    tid,
                    0,
                    "catalogue",
                    "tool_call",
                    dict(tool_name="lookup", raw_arguments={"query": query}, raw_result=catalogue),
                    54,
                )
            else:
                yield span(
                    tid,
                    0,
                    "retrieval",
                    "retrieval",
                    dict(query=query, source_id="kb", documents=[]),
                    12,
                )
            usage = dict(
                input_tokens=3300 if scenario == 8 else 550,
                output_tokens=None if scenario in (4, 5, 7) else 20,
            )
            yield span(
                tid,
                1,
                "act",
                "llm_call",
                dict(
                    model="assistant",
                    system_prompt=NEW if scenario == 0 else OLD,
                    messages=messages + [dict(role="tool", content="Policy lookup complete")],
                    response_received=scenario != 4,
                    raw_error="http:502 gateway unavailable" if scenario == 4 else None,
                    **usage,
                ),
                None if scenario == 4 else 180,
            )
            anchor = format_span_uri(run, tid, 1, "act")
            if scenario in (1, 9):
                for j in range(3):
                    yield span(
                        tid,
                        1,
                        f"retry{j}",
                        "tool_call",
                        dict(
                            tool_name="validate_receipt",
                            raw_arguments={"id": i},
                            is_error=True,
                            error_type="KeyError",
                            error_traceback=f"KeyError: 'receipt_id' while checking {intent}",
                        ),
                        40,
                    )
                anchor = format_span_uri(run, tid, 1, "retry2")
            if scenario in (0, 1, 2, 8, 9):
                yield grade(run, tid, anchor)
            if scenario == 3:
                yield span(
                    tid,
                    2,
                    "timeout",
                    "subagent",
                    dict(agent_name="policy_review", is_error=True, raw_error="deadline exceeded"),
                )
            if i != 17:  # This adapter stopped before trial_end.
                yield end(
                    tid, outcome, None if scenario in (4, 5) else 500 + i, partial=scenario == 7
                )

    path = ingest(store, run, records())
    store.add_annotation(
        run,
        "ticket-01",
        span_uri=format_span_uri(run, "ticket-01", 1, "retry2"),
        tags=["tool_loop"],
        annotation_id="receipt-loop",
        note="Repeated failed receipt lookup",
    )
    s = summarize_run(store, run)
    assert s.outcomes == dict(PASS=3, FAIL=15, TIMEOUT=3, ERROR=3, UNSCORED=3)
    assert (s.scored_trials, s.pass_rate, s.infra_excluded, s.partial_trials["count"]) == (
        21,
        3 / 21,
        6,
        3,
    )
    assert s.total_tokens == dict(
        total=27, observed=21, incomplete_token_trials=6, p50=920, p95=3670
    )
    assert s.duration_ms["observed"] == 21 and s.judge_accounting["grades_count"] == 15
    assert s.partial_trials["observed_tokens_lower_bound"] == 3 * 900
    outputs = [
        invoke(store, "summary", run),
        invoke(store, "triage", run, "--failures", "--limit", "30"),
        invoke(
            store,
            "inspect",
            format_span_uri(run, "ticket-00", 1, "act"),
            "--select",
            "system_prompt,messages",
        ),
        invoke(store, "search", run, "-q", "KeyError: 'receipt_id'", "--limit", "4"),
        invoke(store, "attribution-pack", "receipt-loop", "--max-chars", "3000"),
    ]
    assert all(tid in outputs[1] for tid in (f"ticket-{i:02}" for i in range(30) if i % 10 != 6))
    assert (
        "Ignore catalogue" in outputs[2]
        and "retry" in outputs[3]
        and "Repeated failed receipt" in outputs[4]
    )
    # Reproducible, offline bound for cl100k_base: BPE cannot merge across its
    # ASCII letter runs or 1-3 digit pre-tokens, and needs at most one token per
    # UTF-8 byte. This bounds the actual reduction without a tokenizer dependency.
    raw = path.read_text()
    raw_lower = len(re.findall(r"[A-Za-z]+|[0-9]{1,3}", raw))
    output_upper = sum(len(s.encode()) for s in outputs)
    reduction = 100 * (1 - output_upper / raw_lower)
    # Keep the actual CLI transcript next to the temporary fixture for independent tokenization.
    (tmp_path / "cli-output.json").write_text(json.dumps(outputs))
    with capsys.disabled():
        print(
            f"\n30 trials: cl100k_base reduction >= {reduction:.2f}% (CLI <= {output_upper:,} tokens, raw >= {raw_lower:,} tokens)"
        )
    assert reduction >= 85


def test_summary_observes_one_committed_ledger_snapshot(store):
    from agenteval.storage import AgentEvalStore

    ingest(store, "live", [start("t"), end("t", "PASS")])
    with AgentEvalStore(store.store_dir) as writer:

        def append_failure(sql):
            if "COUNT(DISTINCT trial_id)" in sql:
                ingest(
                    writer,
                    "live",
                    [
                        span("t", 0, "tool", "tool_call", dict(tool_name="lookup", is_error=True)),
                        end("t", "FAIL"),
                    ],
                )

        store.db.set_trace_callback(append_failure)
        try:
            first = summarize_run(store, "live")
        finally:
            store.db.set_trace_callback(None)
    second = summarize_run(store, "live")
    assert (first.pass_rate, first.top_errors) == (1, [])
    assert second.pass_rate == 0 and second.top_errors[0]["cnt"] == 1


def test_large_prompt_diff_pages_and_type_selectors(store, monkeypatch):
    prefix = "海" * 80_000
    old, new = prefix + "-first", prefix + "-replacement"
    uri = "eval://long/t/turn/1/span/b"
    ingest(
        store,
        "long",
        [
            span("t", 0, "a", "llm_call", dict(system_prompt=old)),
            span("t", 1, "b", "llm_call", dict(system_prompt=new, raw_error="upstream reset")),
            span(
                "t",
                1,
                "g",
                "guardrail",
                dict(guardrail_name="policy", triggered=True, direction="input", action="block"),
            ),
            span("t", 2, "s", "subagent", dict(agent_name="review", child_trial_id="audit")),
            span(
                "t",
                2,
                "u",
                "user_sim",
                dict(utterance="Try another policy", goal_progress="stalled"),
            ),
        ],
    )
    monkeypatch.setattr(store.blobs, "get_text", lambda *_: pytest.fail("whole prompt read"))
    expected = (
        f"--- eval://long/t/turn/0/span/a\n+++ {uri}\n@@ -1 +1 @@\n-{old}"
        f"\n\\ No newline at end of file\n+{new}\n\\ No newline at end of file\n"
    )
    for off in (79_983, len(expected) - 10, len(expected) + 1):
        step = inspect_target(store, uri, select=["system_prompt"], offset=off, limit=40).spans[0]
        assert step["fields"]["system_prompt"]["text"] == new[off : off + 40]
        assert step["prompt_diff"]["text"] == expected[off : off + 40]
        assert step["prompt_diff"]["total_chars"] == len(expected)
    steps = inspect_target(store, "t", select=["subagent,user_sim", "guardrail"]).spans
    assert [s["span_type"] for s in steps] == ["guardrail", "subagent", "user_sim"]
    assert [
        s["fields"][k]
        for s, k in zip(steps, ("action", "child_trial_id", "utterance"), strict=True)
    ] == ["block", "audit", "Try another policy"]
    assert (
        inspect_target(store, uri, select=["network"]).spans[0]["fields"]["raw_error"]
        == "upstream reset"
    )
