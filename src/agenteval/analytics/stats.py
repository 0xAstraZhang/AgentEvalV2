"""Single-trajectory telemetry helpers and trajectory-vs-trajectory comparison."""

from __future__ import annotations

from dataclasses import dataclass

from agenteval.storage import AgentEvalStore

from . import read_snapshot


def exact_tokens(row):
    i, o = row["total_input_tokens"], row["total_output_tokens"]
    if not row["has_missing_tokens"] and i is not None and o is not None:
        return i + o
    return None


def cache_hit_rate(cached, inputs):
    return cached / inputs if cached is not None and inputs else None


def _delta(left, right):
    return right - left if left is not None and right is not None else None


@dataclass
class TrajectoryDiff:
    left_id: str
    right_id: str
    left_outcome: str
    right_outcome: str
    left_partial: bool
    right_partial: bool
    left_metrics: dict
    right_metrics: dict
    deltas: dict
    error_deltas: list


def _metrics_for(row) -> dict:
    return dict(
        turn_count=row["turn_count"],
        span_count=row["span_count"],
        llm_call_count=row["llm_call_count"],
        tool_call_count=row["tool_call_count"],
        tool_error_count=row["tool_error_count"],
        llm_error_count=row["llm_error_count"],
        duration_ms=row["duration_ms"],
        total_tokens=exact_tokens(row),
        cache_hit_rate=cache_hit_rate(row["total_cached_input_tokens"], row["total_input_tokens"]),
        total_cost_usd=row["total_cost_usd"],
    )


@read_snapshot
def diff_trajectories(
    store: AgentEvalStore,
    left_id: str,
    right_id: str,
    *,
    top_errors: int = 8,
) -> TrajectoryDiff:
    if top_errors < 0:
        raise ValueError("top_errors must be non-negative")
    left = store.get_trajectory(left_id)
    if left is None:
        raise KeyError(left_id)
    right = store.get_trajectory(right_id)
    if right is None:
        raise KeyError(right_id)
    lm, rm = _metrics_for(left), _metrics_for(right)
    deltas = {key: _delta(lm[key], rm[key]) for key in lm}
    errors = store.db.execute(
        """
        SELECT error_signature,
               SUM(trajectory_id=:left) AS left_count,
               SUM(trajectory_id=:right) AS right_count,
               SUM(trajectory_id=:right) - SUM(trajectory_id=:left) AS delta
        FROM spans
        WHERE trajectory_id IN (:left, :right) AND error_signature IS NOT NULL
        GROUP BY error_signature
        ORDER BY COUNT(*) DESC, error_signature
        LIMIT :k
        """,
        dict(left=left_id, right=right_id, k=top_errors),
    )
    return TrajectoryDiff(
        left_id=left_id,
        right_id=right_id,
        left_outcome=left["outcome"],
        right_outcome=right["outcome"],
        left_partial=bool(left["partial"]),
        right_partial=bool(right["partial"]),
        left_metrics=lm,
        right_metrics=rm,
        deltas=deltas,
        error_deltas=[dict(r) for r in errors],
    )


def _num(x):
    return "n/a" if x is None else f"{x:.4g}"


def _signed(x):
    if x is None:
        return "n/a"
    return f"+{x:.4g}" if x > 0 else f"{x:.4g}"


def format_trajectory_diff_text(diff: TrajectoryDiff) -> str:
    d = diff
    lines = [
        f"{d.left_id} ({d.left_outcome}{' PARTIAL' if d.left_partial else ''}) -> "
        f"{d.right_id} ({d.right_outcome}{' PARTIAL' if d.right_partial else ''})"
    ]
    for key in (
        "turn_count",
        "span_count",
        "llm_call_count",
        "tool_call_count",
        "tool_error_count",
        "llm_error_count",
        "duration_ms",
        "total_tokens",
        "cache_hit_rate",
        "total_cost_usd",
    ):
        lv, rv, dv = d.left_metrics[key], d.right_metrics[key], d.deltas[key]
        if lv is None and rv is None:
            continue
        lines.append(f"{key} {_num(lv)} -> {_num(rv)} (delta {_signed(dv)})")
    if d.error_deltas:
        lines.append(
            "Errors (left->right): "
            + ", ".join(
                f"{e['error_signature']} {e['left_count']}->{e['right_count']}"
                for e in d.error_deltas
            )
        )
    else:
        lines.append("Errors (left->right): none")
    return "\n".join(lines)
