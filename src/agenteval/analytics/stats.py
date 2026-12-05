"""Run-level statistics. Pass-rate and telemetry have independent denominators."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from statistics import fmean

from agenteval.protocol.utp import Outcome
from agenteval.storage import AgentEvalStore

from . import read_snapshot

SCORED = {"PASS", "FAIL", "TIMEOUT"}
_TRIAL_COLUMNS = """trial_id, task_id, task_digest, outcome, partial, span_count, duration_ms,
    total_input_tokens, total_output_tokens, total_cached_input_tokens, has_missing_tokens,
    total_cost_usd"""


def wilson_ci(
    successes: int, total: int, z: float = 1.959963984540054
) -> tuple[float | None, float | None]:
    if not 0 <= successes <= total:
        raise ValueError("Expected 0 <= successes <= total")
    if not total:
        return None, None
    p = successes / total
    denom = 1 + z * z / total
    center = (p + z * z / (2 * total)) / denom
    radius = z * math.sqrt((p * (1 - p) + z * z / (4 * total)) / total) / denom
    return (
        0.0 if successes == 0 else max(0.0, center - radius),
        1.0 if successes == total else min(1.0, center + radius),
    )


def percentile(values: Sequence[float], q: float) -> float | None:
    """Linearly interpolated quantile, with q in [0, 1]."""
    if not 0 <= q <= 1:
        raise ValueError("q must be between 0 and 1")
    if not values:
        return None
    ordered = sorted(values)
    index = (len(ordered) - 1) * q
    lower = math.floor(index)
    return ordered[lower] + (ordered[math.ceil(index)] - ordered[lower]) * (index - lower)


def paired_bootstrap_ci(
    deltas: Sequence[float], *, n_resamples: int = 2000, seed: int = 42
) -> tuple[float | None, float | None]:
    if n_resamples < 1:
        raise ValueError("n_resamples must be positive")
    if not deltas:
        return None, None
    rng = random.Random(seed)
    means = [fmean(rng.choices(deltas, k=len(deltas))) for _ in range(n_resamples)]
    return percentile(means, 0.025), percentile(means, 0.975)


def require_run(store, run_id):
    if store.db.execute("SELECT 1 FROM runs WHERE run_id=?", (run_id,)).fetchone() is None:
        raise KeyError(run_id)


def _trials(store, run_id):
    require_run(store, run_id)
    return list(
        store.db.execute(
            f"SELECT {_TRIAL_COLUMNS} FROM trials WHERE run_id=? ORDER BY trial_id", (run_id,)
        )
    )


def exact_tokens(row):
    i, o = row["total_input_tokens"], row["total_output_tokens"]
    if not row["has_missing_tokens"] and i is not None and o is not None:
        return i + o
    return None


def cache_hit_rate(cached, inputs):
    return cached / inputs if cached is not None and inputs else None


def _observed(values: Iterable):
    return [v for v in values if v is not None]


def _distribution(values, total):
    return dict(
        p50=percentile(values, 0.5), p95=percentile(values, 0.95), observed=len(values), total=total
    )


def _observed_sum(values):
    return sum(values) if values else None


@dataclass
class RunSummary:
    run_id: str
    outcomes: dict
    scored_trials: int
    infra_excluded: int
    pass_rate: float | None
    wilson_ci_95: tuple
    duration_ms: dict
    total_tokens: dict
    cost_usd: dict
    cache_hit_rate: dict
    top_errors: list
    partial_trials: dict
    judge_accounting: dict


@read_snapshot
def summarize_run(store: AgentEvalStore, run_id: str, *, top_errors: int = 8) -> RunSummary:
    if top_errors < 0:
        raise ValueError("top_errors must be non-negative")
    rows = _trials(store, run_id)
    complete = [r for r in rows if not r["partial"]]
    partial = [r for r in rows if r["partial"]]
    total = len(complete)
    outcomes = dict.fromkeys((o.value for o in Outcome), 0)
    for trial in complete:
        outcomes[trial["outcome"]] += 1
    scored = sum(outcomes[o] for o in SCORED)
    tokens = _observed(exact_tokens(r) for r in complete)
    costs = _observed(r["total_cost_usd"] for r in complete)
    cache = _observed(
        cache_hit_rate(r["total_cached_input_tokens"], r["total_input_tokens"]) for r in complete
    )
    partial_tokens = [
        _observed([r["total_input_tokens"], r["total_output_tokens"]]) for r in partial
    ]
    partial_times = _observed(r["duration_ms"] for r in partial)
    errors = store.db.execute(
        """
        SELECT error_signature, COUNT(*) AS cnt, COUNT(DISTINCT trial_id) AS trials
        FROM spans WHERE run_id=? AND error_signature IS NOT NULL
        GROUP BY error_signature ORDER BY cnt DESC, error_signature LIMIT ?
    """,
        (run_id, top_errors),
    )
    accounting = dict(
        store.db.execute(
            """
        SELECT COUNT(*) grades_count, SUM(judge_input_tokens) judge_input_tokens,
            SUM(judge_output_tokens) judge_output_tokens, SUM(judge_cost_usd) judge_cost_usd,
            SUM(judge_duration_ms) judge_duration_ms,
            COUNT(judge_input_tokens) input_observed, COUNT(judge_output_tokens) output_observed,
            COUNT(judge_cost_usd) cost_observed FROM grades WHERE run_id=? AND grader_type='llm_judge'
    """,
            (run_id,),
        ).fetchone()
    )
    return RunSummary(
        run_id=run_id,
        outcomes=outcomes,
        scored_trials=scored,
        infra_excluded=total - scored,
        pass_rate=outcomes["PASS"] / scored if scored else None,
        wilson_ci_95=wilson_ci(outcomes["PASS"], scored),
        duration_ms=_distribution(_observed(r["duration_ms"] for r in complete), total),
        total_tokens=dict(
            _distribution(tokens, total), incomplete_token_trials=total - len(tokens)
        ),
        cost_usd=dict(_distribution(costs, total), sum=_observed_sum(costs)),
        cache_hit_rate=dict(mean=fmean(cache) if cache else None, observed=len(cache), total=total),
        top_errors=[dict(r) for r in errors],
        partial_trials=dict(
            count=len(partial),
            observed_spans_lower_bound=sum(r["span_count"] for r in partial),
            observed_tokens_lower_bound=_observed_sum([sum(v) for v in partial_tokens if v]),
            observed_duration_ms_lower_bound=_observed_sum(partial_times),
            tokens_observed=sum(bool(v) for v in partial_tokens),
            duration_observed=len(partial_times),
            trial_ids=[r["trial_id"] for r in partial[:20]],
        ),
        judge_accounting=accounting,
    )


@dataclass
class RunDiff:
    base_run_id: str
    cand_run_id: str
    paired_tasks: int
    unmatched_or_ambiguous_tasks: list
    digest_mismatches: list
    partial_excluded: list
    infra_excluded: list
    fixed: list
    regressed: list
    still_failing: list
    still_passing: list
    base_pass_rate: float | None
    cand_pass_rate: float | None
    pass_rate_delta: float | None
    pass_rate_delta_ci_95: tuple
    duration_ms_delta: dict
    total_tokens_delta: dict
    error_deltas: list


def _by_task(rows):
    groups = defaultdict(list)
    for r in rows:
        groups[r["task_id"]].append(r)
    return groups


@read_snapshot
def diff_runs(
    store: AgentEvalStore,
    base_run_id: str,
    cand_run_id: str,
    *,
    n_resamples: int = 2000,
    seed: int = 42,
    top_errors: int = 8,
) -> RunDiff:
    if top_errors < 0:
        raise ValueError("top_errors must be non-negative")
    base = _by_task(_trials(store, base_run_id))
    cand = _by_task(_trials(store, cand_run_id))
    ambiguous, mismatches, partial, infra = [], [], [], []
    fixed, regressed, failing, passing = [], [], [], []
    pass_deltas, durations, tokens = [], [], []
    for task in sorted(base.keys() | cand.keys(), key=lambda t: (t is not None, t)):
        left, right = base[task], cand[task]
        if task is None or len(left) != 1 or len(right) != 1:
            ambiguous.append(
                dict(
                    task_id=task,
                    base_trial_ids=[r["trial_id"] for r in left],
                    cand_trial_ids=[r["trial_id"] for r in right],
                )
            )
            continue
        a, b = left[0], right[0]
        if a["task_digest"] != b["task_digest"]:
            mismatches.append(
                dict(task_id=task, base_digest=a["task_digest"], cand_digest=b["task_digest"])
            )
            continue
        if a["partial"] or b["partial"]:
            partial.append(task)
            continue
        if a["outcome"] not in SCORED or b["outcome"] not in SCORED:
            infra.append(task)
            continue
        pa, pb = a["outcome"] == "PASS", b["outcome"] == "PASS"
        {
            (True, True): passing,
            (False, True): fixed,
            (True, False): regressed,
            (False, False): failing,
        }[pa, pb].append(task)
        pass_deltas.append(pb - pa)
        if a["duration_ms"] is not None and b["duration_ms"] is not None:
            durations.append(b["duration_ms"] - a["duration_ms"])
        ta, tb = exact_tokens(a), exact_tokens(b)
        if ta is not None and tb is not None:
            tokens.append(tb - ta)
    n = len(pass_deltas)

    def ci(values):
        return paired_bootstrap_ci(values, n_resamples=n_resamples, seed=seed)

    def paired_metric(values):
        return dict(
            mean=fmean(values) if values else None, ci_95=ci(values), observed=len(values), total=n
        )

    # Rank across the union before limiting; a signature can fall outside one side's top K.
    errors = store.db.execute(
        """
        SELECT error_signature, SUM(run_id=:base) base_count, SUM(run_id=:cand) cand_count,
               SUM(run_id=:cand)-SUM(run_id=:base) delta
        FROM spans WHERE run_id IN (:base,:cand) AND error_signature IS NOT NULL
        GROUP BY error_signature ORDER BY COUNT(*) DESC, error_signature LIMIT :k
    """,
        dict(base=base_run_id, cand=cand_run_id, k=top_errors),
    )
    return RunDiff(
        base_run_id=base_run_id,
        cand_run_id=cand_run_id,
        paired_tasks=n,
        unmatched_or_ambiguous_tasks=ambiguous,
        digest_mismatches=mismatches,
        partial_excluded=partial,
        infra_excluded=infra,
        fixed=fixed,
        regressed=regressed,
        still_failing=failing,
        still_passing=passing,
        base_pass_rate=(len(passing) + len(regressed)) / n if n else None,
        cand_pass_rate=(len(passing) + len(fixed)) / n if n else None,
        pass_rate_delta=fmean(pass_deltas) if n else None,
        pass_rate_delta_ci_95=ci(pass_deltas),
        duration_ms_delta=paired_metric(durations),
        total_tokens_delta=paired_metric(tokens),
        error_deltas=[dict(r) for r in errors],
    )


def _num(x):
    return "n/a" if x is None else f"{x:.4g}"


def _ci_text(ci):
    return f"[{_num(ci[0])}, {_num(ci[1])}]"


def _short_list(items, limit=4):
    return ", ".join(str(s)[:64] for s in items[:limit]) + (
        f" …(+{len(items) - limit})" if len(items) > limit else ""
    )


def format_summary_text(summary: RunSummary) -> str:
    s = summary
    lines = [
        f"Run {s.run_id} | " + " ".join(f"{k}={v}" for k, v in s.outcomes.items()),
        f"Pass rate {_num(s.pass_rate)} ({s.outcomes['PASS']}/{s.scored_trials} scored), "
        f"Wilson 95% {_ci_text(s.wilson_ci_95)} | infra excluded {s.infra_excluded}",
    ]
    for name in ("duration_ms", "total_tokens", "cost_usd"):
        m = getattr(s, name)
        extra = f", sum {_num(m['sum'])}" if "sum" in m else ""
        if "incomplete_token_trials" in m:
            extra += f", incomplete {m['incomplete_token_trials']}"
        lines.append(
            f"{name} p50/p95 {_num(m['p50'])}/{_num(m['p95'])} ({m['observed']}/{m['total']} observed{extra})"
        )
    c, p, j = s.cache_hit_rate, s.partial_trials, s.judge_accounting
    lines.extend(
        [
            f"Cache hit mean {_num(c['mean'])} ({c['observed']}/{c['total']} observed)",
            f"Partial {p['count']} | lower bounds: {p['observed_spans_lower_bound']} spans, "
            f"{_num(p['observed_tokens_lower_bound'])} tokens, {_num(p['observed_duration_ms_lower_bound'])} ms",
            f"Judge {j['grades_count']} grades | in/out {_num(j['judge_input_tokens'])}/{_num(j['judge_output_tokens'])} tokens, USD {_num(j['judge_cost_usd'])}",
            "Global errors (spans/trials): "
            + (
                _short_list(
                    [f"{r['error_signature']} {r['cnt']}/{r['trials']}" for r in s.top_errors], 8
                )
                or "none"
            ),
        ]
    )
    return "\n".join(lines)


def format_diff_text(diff: RunDiff) -> str:
    d = diff
    lines = [
        f"{d.base_run_id} -> {d.cand_run_id} | {d.paired_tasks} scored task pairs",
        f"Pass rate {_num(d.base_pass_rate)} -> {_num(d.cand_pass_rate)} | delta {_num(d.pass_rate_delta)}, paired bootstrap 95% {_ci_text(d.pass_rate_delta_ci_95)}",
    ]
    for key in (
        "fixed",
        "regressed",
        "still_passing",
        "still_failing",
        "partial_excluded",
        "infra_excluded",
        "digest_mismatches",
        "unmatched_or_ambiguous_tasks",
    ):
        items = getattr(d, key)
        labels = [i["task_id"] if isinstance(i, dict) else i for i in items]
        lines.append(f"{key} {len(items)}" + (f" | {_short_list(labels)}" if items else ""))
    for key in ("duration_ms_delta", "total_tokens_delta"):
        m = getattr(d, key)
        lines.append(
            f"{key} mean {_num(m['mean'])}, 95% {_ci_text(m['ci_95'])} ({m['observed']}/{m['total']} pairs)"
        )
    lines.append(
        "Global errors (base->candidate): "
        + (
            _short_list(
                [
                    f"{e['error_signature']} {e['base_count']}->{e['cand_count']}"
                    for e in d.error_deltas
                ],
                8,
            )
            or "none"
        )
    )
    return "\n".join(lines)
