"""Workbench projections over indexed ledger columns. Explorer reads never open blobs."""

import json
import shlex
from collections import defaultdict
from statistics import fmean

from agenteval.analytics.attribution import annotations
from agenteval.analytics.stats import cache_hit_rate, exact_tokens


def decode_row(row):
    """Decode the ledger's JSON columns and preserve nullable boolean observations."""
    result = dict(row)
    for key, value in row.items():
        if key.endswith("_json"):
            result.pop(key)
            result[key[:-5]] = json.loads(value) if value is not None else None
        elif (
            key
            in {
                "partial",
                "end_partial",
                "has_trajectory_end",
                "has_missing_duration",
                "has_missing_tokens",
                "passed",
                "original_passed",
                "calibrated_passed",
            }
            and value is not None
        ):
            result[key] = bool(value)
    return result


def trajectory_record(row):
    trajectory = decode_row(row)
    trajectory["total_tokens"] = exact_tokens(row)
    trajectory["cache_hit_rate"] = cache_hit_rate(
        row["total_cached_input_tokens"], row["total_input_tokens"]
    )
    return trajectory


def get_trajectory(store, trajectory_id):
    trajectory = store.get_trajectory(trajectory_id)
    if trajectory is None:
        raise KeyError(trajectory_id)
    return trajectory_record(trajectory)


def attribution_command(annotation_id=None, tag=None, trajectory_id=None):
    args = ["agenteval", "attribution-pack"]
    args += ["--annotation", annotation_id] if annotation_id is not None else ["--tag", tag]
    if annotation_id is None and trajectory_id is not None:
        args += ["--trajectory", trajectory_id]
    return shlex.join(args)


def annotation_rows(store, **filters):
    return [
        {**row, "cli_command": attribution_command(row["annotation_id"])}
        for row in annotations(store, **filters)
    ]


def get_annotation(store, annotation_id):
    rows = annotation_rows(store, annotation_id=annotation_id)
    if not rows:
        raise KeyError(annotation_id)
    return rows[0]


def grade_rows(store, trajectory_id):
    corrections = defaultdict(list)
    for row in store.list_calibrations(trajectory_id):
        corrections[row["grade_id"]].append(decode_row(row))
    grades = []
    for row in store.list_grades(trajectory_id):
        grade = decode_row(row)
        grade["judge_accounting"] = {
            key: grade.pop("judge_" + key)
            for key in ("model", "input_tokens", "output_tokens", "duration_ms", "cost_usd")
        }
        grade["calibrations"] = corrections[row["grade_id"]]
        grades.append(grade)
    return grades


def judge_references(grades):
    def reference(grade, dimension, scores):
        return dict(
            grade_id=grade["grade_id"],
            grader_name=grade["grader_name"],
            dimension=dimension,
            passed=scores["passed"],
            score=scores["score"],
            max_score=scores.get("max_score"),
        )

    references = defaultdict(list)
    for grade in grades:
        cited = set()
        for dim in grade["dimensions"]:
            for uri in dict.fromkeys(dim["evidence_span_uris"] or grade["evidence_span_uris"]):
                references[uri].append(reference(grade, dim["name"], dim))
                cited.add(uri)
        for uri in sorted(set(grade["evidence_span_uris"]) - cited):
            references[uri].append(reference(grade, None, grade))
    return references


def facets(store, *, include_subagents: bool = False):
    def distinct(select):
        return [
            r[0]
            for r in store.db.execute(
                f"SELECT DISTINCT value FROM ({select}) WHERE value IS NOT NULL ORDER BY value"
            )
        ]

    group_info = store.list_groups(include_subagents=include_subagents)
    return dict(
        outcomes=distinct("SELECT outcome value FROM trajectories"),
        error_signatures=distinct("SELECT error_signature value FROM spans"),
        rubric_dimensions=distinct(
            "SELECT d.value ->> '$.name' value FROM grades, json_each(dimensions_json) d"
        ),
        annotation_tags=distinct("SELECT value FROM annotations, json_each(tags_json)"),
        models=distinct("SELECT model value FROM spans"),
        source_formats=distinct("SELECT source_format value FROM trajectories"),
        groups=group_info["groups"],
        ungrouped_count=group_info["ungrouped"]["total"],
    )


_ROLLUPS = """trajectory_id,title,group_name,task_id,task_digest,source_format,sut_name,created_at,
    started_at,ended_at,outcome,partial,duration_ms,span_count,turn_count,llm_call_count,
    tool_call_count,tool_error_count,llm_error_count,total_input_tokens,total_cached_input_tokens,
    total_output_tokens,total_reasoning_tokens,total_cost_usd,has_missing_tokens,
    json_extract(metadata_json, '$.parent_trajectory_id') AS parent_trajectory_id"""


def trajectory_items(store):
    trajectories = {
        r["trajectory_id"]: trajectory_record(dict(r))
        for r in store.db.execute(
            f"SELECT {_ROLLUPS} FROM trajectories "
            "ORDER BY COALESCE(started_at, created_at) DESC, trajectory_id DESC"
        )
    }
    signatures = defaultdict(list)
    for tid, sig in store.db.execute(
        """SELECT DISTINCT trajectory_id,error_signature FROM spans
        WHERE error_signature IS NOT NULL ORDER BY error_signature"""
    ):
        signatures[tid].append(sig)

    models = defaultdict(list)
    for tid, model in store.db.execute(
        """SELECT DISTINCT trajectory_id,model FROM spans
        WHERE model IS NOT NULL ORDER BY model"""
    ):
        models[tid].append(model)

    counts = defaultdict(int)
    tags = defaultdict(set)
    for tid, raw in store.db.execute("SELECT trajectory_id,tags_json FROM annotations"):
        counts[tid] += 1
        tags[tid].update(json.loads(raw))

    scores = defaultdict(list)
    dimensions = defaultdict(dict)
    for tid, score, raw in store.db.execute(
        "SELECT trajectory_id,score,dimensions_json FROM grades ORDER BY created_at,grade_id"
    ):
        if score is not None:
            scores[tid].append(score)
        for dim in json.loads(raw):
            dimensions[tid][dim["name"]] = {k: dim[k] for k in ("score", "max_score", "passed")}

    for tid, item in trajectories.items():
        dims = dimensions[tid]
        observed = scores[tid] or [d["score"] for d in dims.values() if d["score"] is not None]
        item.update(
            models=models[tid],
            error_signatures=signatures[tid],
            annotation_count=counts[tid],
            annotation_tags=sorted(tags[tid]),
            judge_dimensions=dims,
            judge_score=fmean(observed) if observed else None,
        )
    return list(trajectories.values())


def matches(item, filters, outcomes, hits, needle):
    if not filters.include_subagents and item.get("parent_trajectory_id") is not None:
        return False
    if filters.ungrouped is True:
        if item.get("group_name") is not None:
            return False
    elif filters.group_name is not None:
        if item.get("group_name") != filters.group_name:
            return False
    if outcomes is not None and item["outcome"] not in outcomes:
        return False
    if filters.partial is not None and filters.partial != item["partial"]:
        return False
    if needle is not None:
        in_fts = hits is not None and item["trajectory_id"] in hits
        haystack = " ".join(
            part
            for part in (
                item["trajectory_id"],
                item["title"],
                item["task_id"],
                item.get("group_name"),
            )
            if part
        ).lower()
        if not in_fts and needle not in haystack:
            return False
    if filters.annotated is not None and filters.annotated != bool(item["annotation_count"]):
        return False
    if filters.tag is not None and filters.tag not in item["annotation_tags"]:
        return False
    if filters.model is not None and filters.model not in item["models"]:
        return False
    if filters.tool_error_sig is not None and not any(
        filters.tool_error_sig in sig for sig in item["error_signatures"]
    ):
        return False
    score = item["judge_score"]
    if filters.rubric_dim is not None:
        dim = item["judge_dimensions"].get(filters.rubric_dim)
        if dim is None:
            return False
        score = dim["score"]
    return all(
        (lo is None or (value is not None and value >= lo))
        and (hi is None or (value is not None and value <= hi))
        for value, lo, hi in (
            (score, filters.min_score, filters.max_score),
            (item["duration_ms"], filters.min_duration_ms, filters.max_duration_ms),
            (item["cache_hit_rate"], filters.min_cache_hit_rate, filters.max_cache_hit_rate),
        )
    )
