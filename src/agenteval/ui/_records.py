"""Workbench projections over indexed ledger columns. Dashboard reads never open blobs."""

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
                "has_trial_end",
                "has_missing_duration",
                "has_missing_tokens",
                "redaction_applied",
                "passed",
                "original_passed",
                "calibrated_passed",
            }
            and value is not None
        ):
            result[key] = bool(value)
    return result


def trial_record(row):
    trial = decode_row(row)
    trial["total_tokens"] = exact_tokens(row)
    trial["cache_hit_rate"] = cache_hit_rate(
        row["total_cached_input_tokens"], row["total_input_tokens"]
    )
    return trial


def get_trial(store, run, trial_id):
    trial = store.get_trial(run, trial_id)
    if trial is None:
        raise KeyError(trial_id)
    return trial_record(trial)


def attribution_command(annotation_id=None, tag=None, run_id=None):
    args = ["agenteval", "attribution-pack"]
    args += ["--annotation", annotation_id] if annotation_id is not None else ["--tag", tag]
    if annotation_id is None and run_id is not None:
        args += ["--run", run_id]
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


def grade_rows(store, run, trial_id):
    corrections = defaultdict(list)
    for row in store.list_calibrations(run, trial_id):
        corrections[row["grade_id"]].append(decode_row(row))
    grades = []
    for row in store.list_grades(run, trial_id):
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


def facets(store, run):
    def distinct(select):
        return [
            r[0]
            for r in store.db.execute(
                f"SELECT DISTINCT value FROM ({select}) WHERE value IS NOT NULL ORDER BY value",
                (run,),
            )
        ]

    return dict(
        outcomes=distinct("SELECT outcome value FROM trials WHERE run_id=?"),
        error_signatures=distinct("SELECT error_signature value FROM spans WHERE run_id=?"),
        rubric_dimensions=distinct("""SELECT d.value ->> '$.name' value
            FROM grades, json_each(dimensions_json) d WHERE run_id=?"""),
        annotation_tags=distinct(
            "SELECT value FROM annotations, json_each(tags_json) WHERE run_id=?"
        ),
        models=distinct("SELECT model value FROM spans WHERE run_id=?"),
    )


_ROLLUPS = """trial_id,task_id,task_digest,outcome,partial,duration_ms,span_count,turn_count,
    llm_call_count,tool_call_count,tool_error_count,llm_error_count,total_input_tokens,
    total_cached_input_tokens,total_output_tokens,total_reasoning_tokens,total_cost_usd,
    has_missing_tokens"""


def trial_items(store, run):
    trials = {
        r["trial_id"]: trial_record(dict(r))
        for r in store.db.execute(
            f"SELECT {_ROLLUPS} FROM trials WHERE run_id=? ORDER BY trial_id", (run,)
        )
    }
    signatures = defaultdict(list)
    for tid, sig in store.db.execute(
        """SELECT DISTINCT trial_id,error_signature FROM spans
        WHERE run_id=? AND error_signature IS NOT NULL ORDER BY error_signature""",
        (run,),
    ):
        signatures[tid].append(sig)

    counts = defaultdict(int)
    tags = defaultdict(set)
    for tid, raw in store.db.execute(
        "SELECT trial_id,tags_json FROM annotations WHERE run_id=?", (run,)
    ):
        counts[tid] += 1
        tags[tid].update(json.loads(raw))

    scores = defaultdict(list)
    dimensions = defaultdict(dict)
    for tid, score, raw in store.db.execute(
        "SELECT trial_id,score,dimensions_json FROM grades WHERE run_id=? ORDER BY created_at,grade_id",
        (run,),
    ):
        if score is not None:
            scores[tid].append(score)
        for dim in json.loads(raw):
            dimensions[tid][dim["name"]] = {k: dim[k] for k in ("score", "max_score", "passed")}

    for tid, item in trials.items():
        dims = dimensions[tid]
        observed = scores[tid] or [d["score"] for d in dims.values() if d["score"] is not None]
        item.update(
            error_signatures=signatures[tid],
            annotation_count=counts[tid],
            annotation_tags=sorted(tags[tid]),
            judge_dimensions=dims,
            judge_score=fmean(observed) if observed else None,
        )
    return list(trials.values())


def matches(item, filters, outcomes, hits):
    if outcomes is not None and item["outcome"] not in outcomes:
        return False
    if filters.partial is not None and filters.partial != item["partial"]:
        return False
    if hits is not None and item["trial_id"] not in hits:
        return False
    if filters.annotated is not None and filters.annotated != bool(item["annotation_count"]):
        return False
    if filters.tag is not None and filters.tag not in item["annotation_tags"]:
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


def task_rows(store, diff):
    categories = {}
    for name in (
        "fixed",
        "regressed",
        "still_failing",
        "still_passing",
        "partial_excluded",
        "infra_excluded",
    ):
        categories.update(dict.fromkeys(getattr(diff, name), name))
    categories.update((r["task_id"], "digest_mismatch") for r in diff.digest_mismatches)
    categories.update((r["task_id"], "unmatched") for r in diff.unmatched_or_ambiguous_tasks)

    def by_task(run):
        grouped = defaultdict(list)
        for trial in store.db.execute(f"SELECT {_ROLLUPS} FROM trials WHERE run_id=?", (run,)):
            grouped[trial["task_id"]].append(trial)
        return grouped

    base, cand = by_task(diff.base_run_id), by_task(diff.cand_run_id)
    rows = []
    for task in sorted(categories, key=lambda t: (t is not None, t)):
        row = dict(task_id=task, category=categories[task])
        for side, matches in (("base", base[task]), ("cand", cand[task])):
            trial = matches[0] if len(matches) == 1 else None
            for key in ("trial_id", "outcome", "partial", "duration_ms"):
                val = trial[key] if trial else None
                row[f"{side}_{key}"] = bool(val) if key == "partial" and trial else val
            row[side + "_tokens"] = exact_tokens(trial) if trial else None
        rows.append(row)
    return rows
