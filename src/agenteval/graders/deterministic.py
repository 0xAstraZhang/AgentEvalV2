"""Rules over final outputs and the observed trial trajectory."""

from __future__ import annotations

import inspect
import json
import re
from collections import Counter

from jsonschema import Draft202012Validator

from agenteval._config import load_callable
from agenteval.protocol import GradeDimension, GradeRecord
from agenteval.protocol.utp import canonical_json


def _text(value):
    return value if isinstance(value, str) else canonical_json(value)


def _verdict(passed, **details):
    return dict(passed=passed, score=float(passed), **details)


def exact_match(ctx, spec):
    value = ctx.final_output
    path = spec.get("field_path")
    if path:
        for key in path.split(".") if isinstance(path, str) else path:
            try:
                value = value[int(key)] if isinstance(value, list) else value[key]
            except (TypeError, KeyError, IndexError, ValueError):
                return _verdict(False)

    def normalize(v):
        if isinstance(v, str):
            v = v.strip() if spec.get("strip", True) else v
            return v.casefold() if spec.get("case_insensitive") else v
        return v

    return _verdict(normalize(value) == normalize(spec["expected"]))


def regex_match(ctx, spec):
    match = re.search(
        spec["pattern"],
        _text(ctx.final_output),
        re.IGNORECASE if spec.get("case_insensitive") else 0,
    )
    return _verdict(bool(match) != spec.get("negate", False))


def json_schema(ctx, spec):
    validator = Draft202012Validator(spec["schema"])

    def valid(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                pass
        return validator.is_valid(value)

    target = spec.get("target", "final_output")
    if target == "final_output":
        return _verdict(valid(ctx.final_output))
    field = {"tool_arguments": "raw_arguments", "tool_result": "raw_result"}[target]
    calls = [
        s
        for s in ctx.spans
        if s["span_type"] == "tool_call" and ctx.payload(s)["tool_name"] == spec["tool_name"]
    ]
    failures = [s["uri"] for s in calls if not valid(ctx.payload(s).get(field))]
    return _verdict(bool(calls) and not failures, evidence_span_uris=failures)


def fact_coverage(ctx, spec):
    output = _text(ctx.final_output)

    def count(facts):
        return sum(
            bool(re.search(f if spec.get("use_regex") else re.escape(f), output, re.I))
            for f in facts
        )

    expected = spec["expected_facts"]
    hits = count(expected)
    forbidden = count(spec.get("forbidden_facts", []))
    recall = hits / len(expected) if expected else 1.0
    precision = hits / (hits + forbidden) if hits + forbidden else 1.0
    dimensions = [
        GradeDimension(name=name, score=score, max_score=1.0, passed=score >= threshold)
        for name, score, threshold in (
            ("recall", recall, spec.get("min_recall", 1.0)),
            ("precision", precision, spec.get("min_precision", 1.0)),
        )
    ]
    return _verdict(all(d.passed for d in dimensions), dimensions=dimensions)


def required_tools(ctx, spec):
    required = spec["tools"]
    observed = []
    uris = []
    error = False
    for s in ctx.spans:
        if s["span_type"] != "tool_call":
            continue
        p = ctx.payload(s)
        if p["tool_name"] in required:
            observed.append(p["tool_name"])
            uris.append(s["uri"])
            error |= bool(p.get("is_error") or p.get("error_type") or s.get("status", "ok") != "ok")
    if spec.get("in_order"):
        calls = iter(observed)
        matched = all(name in calls for name in required)
    else:
        matched = Counter(required) <= Counter(observed)
    return _verdict(
        matched and not (spec.get("require_no_error", True) and error), evidence_span_uris=uris
    )


_URL = re.compile(r"""https?://[^\s<>"'\]\[]+""")
_DOC = r"\[([^\[\]\n]+)\](?!\()"


def _urls(text):
    urls = []
    for match in _URL.findall(text):
        url = match.rstrip(".,;:!?")
        unmatched = max(0, url.count(")") - url.count("("))
        if unmatched:
            stripped = url.rstrip(")")
            url = url[: max(len(stripped), len(url) - unmatched)]
        urls.append(url)
    return urls


def citation_validity(ctx, spec):
    output = _text(ctx.final_output)
    citations = _urls(output)
    for match in re.finditer(spec.get("citation_pattern", _DOC), output):
        token = match.group(1) if match.lastindex else match.group()
        if token and not _URL.fullmatch(token):
            citations.append(token)
    known = set()
    uris = []
    for s in ctx.spans:
        if s["span_type"] != "retrieval":
            continue
        uris.append(s["uri"])
        p = ctx.payload(s)
        known.add(p.get("source_id"))
        for doc in p.get("documents", []):
            for obj in [doc, doc.get("metadata", {})]:
                for key in ("doc_id", "source_id", "url", "citation"):
                    value = obj.get(key)
                    if isinstance(value, str):
                        known.update([value, value.strip("[]"), *_urls(value)])
            known.update(_urls(doc.get("text") or ""))
            known.update(_urls(canonical_json(doc.get("metadata", {}))))
    precision = sum(c in known for c in citations) / len(citations) if citations else 1.0
    passed = precision >= spec.get("min_precision", 1.0)
    return _verdict(
        len(citations) >= spec.get("min_citations", 1) and passed,
        dimensions=[
            GradeDimension(name="precision", score=precision, max_score=1.0, passed=passed)
        ],
        evidence_span_uris=uris,
    )


_RULES = {
    fn.__name__: fn
    for fn in (
        exact_match,
        regex_match,
        json_schema,
        fact_coverage,
        required_tools,
        citation_validity,
    )
}


class DeterministicGrader:
    grader_type = "deterministic"

    def __init__(self, kind, spec):
        self.spec = spec
        self.name = spec.get("name", kind)
        self.custom = None
        if kind == "custom_python":
            self.custom = spec["entrypoint"]
        elif kind not in _RULES:
            raise ValueError(f"Unknown grader type: {kind!r}")
        else:
            self.rule = _RULES[kind]
            if kind == "json_schema":
                Draft202012Validator.check_schema(spec["schema"])

    async def grade(self, ctx) -> GradeRecord:
        if self.custom is None:
            return ctx.result(self, **self.rule(ctx, self.spec))
        result = load_callable(self.custom)(ctx)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, GradeRecord):
            result = result.model_dump(
                exclude={
                    "run_id",
                    "trial_id",
                    "grade_id",
                    "grader_name",
                    "grader_type",
                    "created_at",
                    "judge_accounting",
                }
            )
        if isinstance(result, bool):
            result = _verdict(result)
        if not isinstance(result, dict) or "passed" not in result:
            raise ValueError("Custom grader must return a bool, GradeRecord or dict with 'passed'")
        if "rationale" in result:
            result = dict(result)
            rationale = result.pop("rationale")
            result.setdefault(
                "dimensions",
                [GradeDimension(name=self.name, passed=result["passed"], rationale=rationale)],
            )
        return ctx.result(self, **result)
