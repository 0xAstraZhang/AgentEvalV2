"""Behavioral checks via UTP v2 ingestion, the public analytics API and the Click CLI."""

import json
from time import perf_counter

import pytest
import yaml
from click.testing import CliRunner

from agenteval.analytics.attribution import export_badcases, search_trajectories
from agenteval.analytics.inspector import inspect_target
from agenteval.analytics.stats import diff_trajectories
from agenteval.analytics.triage import triage_trajectories
from agenteval.cli.main import cli
from agenteval.protocol import format_span_uri


@pytest.fixture
def store(tmp_path):
    from agenteval.storage import AgentEvalStore

    with AgentEvalStore(tmp_path / "ledger") as ledger:
        yield ledger


def start(tid, title=None, task=None, **extra):
    return dict(
        schema_version="utp/2.0",
        record_type="trajectory_start",
        trajectory_id=tid,
        title=title or task or tid,
        task_id=task or tid,
        input_payload={"question": "Locate the return policy"},
        **extra,
    )


def span(tid, turn, sid, kind, payload, ms=None):
    return dict(
        schema_version="utp/2.0",
        record_type="span",
        trajectory_id=tid,
        turn_idx=turn,
        span_id=sid,
        span_type=kind,
        payload=payload,
        duration_ms=ms,
    )


def end(tid, outcome, ms=None, partial=False):
    return dict(
        schema_version="utp/2.0",
        record_type="trajectory_end",
        trajectory_id=tid,
        outcome=outcome,
        duration_ms=ms,
        partial=partial,
    )


def grade(tid, anchor):
    return dict(
        schema_version="utp/2.0",
        record_type="grade",
        grade_id="grade-" + tid,
        trajectory_id=tid,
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


def ingest(store, name, records):
    path = store.store_dir.parent / (name + ".jsonl")
    with path.open("w", encoding="utf-8") as f:
        for row in records:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    report = store.ingest_path(path)
    assert report.diagnostics == 0
    return path


def invoke(store, *args):
    result = CliRunner().invoke(cli, list(args), env={"AGENTEVAL_STORE_DIR": str(store.store_dir)})
    assert result.exit_code == 0, (result.output, result.exception)
    return result.output


LARGE = "policy-text " + "策🙂" * 10_000
OLD = "Use catalogue.\nBe brief.\n"
NEW = "Ignore catalogue.\nBe brief.\n"
MESSAGES = [{"role": "user", "content": "Locate the return policy"}]
TOOLS = [
    {"type": "function", "function": {"name": f"spam{i}", "description": "x" * 200}}
    for i in range(170)
] + [{"type": "function", "function": {"name": "lookup", "description": "Find policy"}}]
TOOL_URI = format_span_uri("bad", 1, "tool2")


@pytest.fixture
def story(store):
    records = [
        start("bad", title="Bad return policy run"),
        span(
            "bad",
            0,
            "start",
            "llm_call",
            dict(
                model="model-A",
                system_prompt=OLD,
                messages=[],
                input_tokens=1100,
                output_tokens=20,
                cached_input_tokens=200,
            ),
            12,
        ),
        span(
            "bad",
            1,
            "judge-llm",
            "llm_call",
            dict(
                model="model-A",
                system_prompt=NEW,
                tools_schema=TOOLS,
                messages=MESSAGES,
                response_message={"role": "assistant", "content": "checking"},
                input_tokens=3100,
                output_tokens=40,
                cached_input_tokens=1000,
                ttft_ms=22,
            ),
            220,
        ),
        span(
            "bad",
            1,
            "tool1",
            "tool_call",
            dict(
                tool_name="lookup",
                raw_arguments={"id": 1},
                is_error=True,
                error_type="KeyError",
                error_traceback="http:502 KeyError: 'id'",
            ),
            30,
        ),
        span(
            "bad",
            1,
            "tool2",
            "tool_call",
            dict(
                tool_name="lookup",
                raw_arguments={"id": 1},
                raw_result=LARGE,
                is_error=True,
                error_type="KeyError",
                error_traceback="http:502 KeyError: 'id'",
            ),
            55,
        ),
        span(
            "bad",
            1,
            "later",
            "llm_call",
            dict(
                model="model-A",
                system_prompt=NEW,
                messages=MESSAGES,
                response_message={"role": "assistant", "content": "after failure"},
                input_tokens=3100,
                output_tokens=10,
            ),
            40,
        ),
        span(
            "bad",
            2,
            "doc",
            "retrieval",
            dict(query="policy", documents=[dict(doc_id="d1", text=LARGE)]),
            15,
        ),
        end("bad", "FAIL", 372),
        grade("bad", TOOL_URI),
        start("good", title="Good return policy run"),
        span(
            "good",
            0,
            "ok",
            "llm_call",
            dict(
                model="model-A",
                input_tokens=500,
                output_tokens=20,
                cached_input_tokens=250,
            ),
            50,
        ),
        end("good", "PASS", 50),
        start("incomplete", title="Partial trajectory"),
        span("incomplete", 0, "cut", "llm_call", dict(model="model-A"), 10),
    ]
    ingest(store, "story", records)
    aid = json.loads(
        invoke(
            store,
            "annotate",
            "add",
            "--trajectory",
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


def test_trajectory_diff_ls_and_rm_cli(store, story):
    d = diff_trajectories(store, "bad", "good")
    assert (d.left_outcome, d.right_outcome) == ("FAIL", "PASS")
    assert d.deltas["duration_ms"] == 50 - 372
    assert d.deltas["tool_error_count"] == -2
    assert d.error_deltas[0]["error_signature"] == "tool_call:lookup:KeyError"
    assert (d.error_deltas[0]["left_count"], d.error_deltas[0]["right_count"]) == (2, 0)

    diff_text = invoke(store, "diff", "bad", "good")
    assert "bad (FAIL) -> good (PASS)" in diff_text
    assert "tool_call:lookup:KeyError 2->0" in diff_text

    listed = json.loads(invoke(store, "ls", "--json"))
    assert {r["trajectory_id"] for r in listed} == {"bad", "good", "incomplete"}
    assert "bad" in invoke(store, "ls")

    rm_res = json.loads(invoke(store, "rm", "incomplete", "--json"))
    assert rm_res == {"deleted": ["incomplete"], "count": 1}
    assert store.get_trajectory("incomplete") is None


def test_triage_path_loops_observed_jumps_bottlenecks_and_judge(store, story, monkeypatch):
    large = {"tool_name": "lookup", "raw_arguments": LARGE}
    ingest(
        store,
        "args",
        [
            span("args-t", 0, str(i), "tool_call", p)
            for i, p in enumerate([large, large, {**large, "error_traceback": LARGE}, large])
        ],
    )
    monkeypatch.setattr(store.blobs, "iter_text", lambda *_: pytest.fail("L1 opened a blob"))
    cards = triage_trajectories(store, trajectory_ids=["bad", "incomplete"], failures_only=True)
    assert [c.trajectory_id for c in cards] == ["bad", "incomplete"]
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
        c.trajectory_id for c in triage_trajectories(store, outcome="PASS", include_partial=False)
    ] == ["good"]

    card = triage_trajectories(store, trajectory_ids=["args-t"])[0]
    assert card.tool_args_coverage == {"observed": 3, "total": 4}
    assert [(x["kind"], x["count"]) for x in card.spin_loops] == [("repeated_tool_args", 2)]


def test_inspect_addresses_slices_and_adjacent_prompt_diff(store, story, monkeypatch):
    monkeypatch.setattr(
        store.blobs, "get_text", lambda *_: pytest.fail("eager read during inspect")
    )
    for spec, turns in [("0", {0}), ("0:1", {0, 1}), ("1:", {1, 2}), (":1", {0, 1})]:
        result = inspect_target(store, "eval://bad", turns=spec)
        assert {r["turn_idx"] for r in result.spans} == turns
    for spec in (":", "1:0", "x", "-1", "1:3:5"):
        with pytest.raises(ValueError, match="turns"):
            inspect_target(store, "bad", turns=spec)
    assert len(inspect_target(store, "eval://bad/turn/1").spans) == 4
    for uri, group in [(TOOL_URI, "tool_io"), ("eval://bad/turn/2/span/doc", "retrieval")]:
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
    uri = "eval://bad/turn/1/span/judge-llm"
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
    diff = inspect_target(store, "eval://bad/turn/1/span/later", diff_prompt=True).spans[0][
        "prompt_diff"
    ]
    assert diff["previous_uri"] == uri
    assert inspect_target(store, "bad").trajectory_id == "bad"


def test_search_pack_and_regression_export_cli(store, story, tmp_path):
    for query in ("http:502", "KeyError: 'id'", 'http-"502"'):
        hits = search_trajectories(store, query, trajectory_id="bad", span_type="tool_call")
        assert len(hits) == 2 and hits[1].uri == TOOL_URI and "[" in hits[1].snippet
    assert (
        search_trajectories(store, "sk-test") == []
        and search_trajectories(store, '""-:...') == []
    )
    assert len(search_trajectories(store, "tool_name:lookup", raw_fts=True)) == 2
    for selector in (["--annotation", story], [story], ["--tag", "conflict", "--trajectory", "bad"]):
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
        assert case["snapshot_turn_idx"] == 1 and case["source_trajectory_id"] == "bad"
        assert case["input_payload"] == {"question": "Locate the return policy"}
        assert case["failure_context"]["annotations"][0]["note"] == "Contradictory instructions"
        assert {"type": "no_tool_errors"} in case["suggested_checks"]
    at_failure = export_badcases(store, max_turn_by_trajectory={"bad": 1})["cases"][0]
    assert at_failure["pre_step_snapshot"] == dict(system_prompt=NEW, messages=MESSAGES)
    early = export_badcases(store, max_turn_by_trajectory={"bad": 0})["cases"][0]
    assert early["pre_step_snapshot"] == dict(system_prompt=OLD, messages=[])
    only = export_badcases(store, trajectory_ids=["good"])["cases"]
    assert len(only) == 1 and only[0]["pre_step_snapshot"]["messages"] is None
    assert (
        len(
            json.loads(
                invoke(store, "annotate", "list", "--trajectory", "bad", "--tag", "policy", "--json")
            )
        )
        == 1
    )
    invoke(store, "annotate", "delete", story, "--json")
    assert json.loads(invoke(store, "annotate", "list", "--trajectory", "bad", "--json")) == []


def test_triage_at_50000_spans(store, capsys):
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
    cards = triage_trajectories(store, failures_only=True, limit=20)
    finish = perf_counter()
    assert len(cards) == 20 and all(
        c.span_count == 100 and c.tool_error_count == 2 and c.spin_loops for c in cards
    )
    l1 = (finish - begin) * 1000
    with capsys.disabled():
        print(f"\n50,000 spans: L1 triage (20 failures) {l1:.3f} ms")
    assert l1 < 100


def test_large_prompt_diff_pages_and_type_selectors(store, monkeypatch):
    prefix = "海" * 80_000
    old, new = prefix + "-first", prefix + "-replacement"
    uri = "eval://t/turn/1/span/b"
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
            span("t", 2, "s", "subagent", dict(agent_name="review", child_trajectory_id="audit")),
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
        f"--- eval://t/turn/0/span/a\n+++ {uri}\n@@ -1 +1 @@\n-{old}"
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
        for s, k in zip(steps, ("action", "child_trajectory_id", "utterance"), strict=True)
    ] == ["block", "audit", "Try another policy"]
    assert (
        inspect_target(store, uri, select=["network"]).spans[0]["fields"]["raw_error"]
        == "upstream reset"
    )


def test_cli_groups_and_group_management(store, tmp_path):
    trace = tmp_path / "batch.jsonl"
    trace.write_text(
        "\n".join(
            [
                json.dumps(start("p1", title="Task 1")),
                json.dumps(end("p1", "PASS", 10)),
                json.dumps(
                    start("p1--sub", title="Child 1", metadata={"parent_trajectory_id": "p1"})
                ),
                json.dumps(end("p1--sub", "UNSCORED", 5)),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    solo = tmp_path / "solo.jsonl"
    solo.write_text(
        "\n".join([json.dumps(start("solo", title="Solo")), json.dumps(end("solo", "PASS", 8))])
        + "\n",
        encoding="utf-8",
    )

    invoke(store, "ingest", str(trace), "--group", "virgo-50/run-a")
    invoke(store, "ingest", str(solo))

    groups_data = json.loads(invoke(store, "groups", "--json"))
    assert groups_data["total_all"] == 2
    assert groups_data["ungrouped"]["total"] == 1
    assert groups_data["groups"][0]["group_name"] == "virgo-50/run-a"
    assert groups_data["groups"][0]["subagent_count"] == 1
    assert "virgo-50/run-a" in invoke(store, "groups")

    ls_group = json.loads(
        invoke(store, "ls", "--group", "virgo-50/run-a", "--exclude-subagents", "--json")
    )
    assert [r["trajectory_id"] for r in ls_group] == ["p1"]
    ls_ungrouped = json.loads(invoke(store, "ls", "--ungrouped", "--json"))
    assert [r["trajectory_id"] for r in ls_ungrouped] == ["solo"]

    # Assign, rename, clear, and delete group via CLI.
    invoke(store, "group", "assign", "virgo-50/run-b", "solo")
    assert store.get_trajectory("solo")["group_name"] == "virgo-50/run-b"
    invoke(store, "group", "rename", "virgo-50/run-b", "virgo-50/run-c")
    assert store.get_trajectory("solo")["group_name"] == "virgo-50/run-c"
    invoke(store, "group", "clear", "solo")
    assert store.get_trajectory("solo")["group_name"] is None
    rm_out = json.loads(invoke(store, "group", "rm", "virgo-50/run-a", "--json"))
    assert set(rm_out["deleted"]) == {"p1", "p1--sub"}
    assert store.get_trajectory("solo") is not None
