"""Deterministic 8-tool engineering/ops MCP stdio server for extension overhead experiments."""

from __future__ import annotations

import json
import sys
from typing import Any

TOOLS: list[dict[str, Any]] = [
    {
        "name": "search_issues",
        "description": (
            "Search issue tracker records by repository, state, label, assignee, and free-text query. "
            "Returns matching ticket identifiers, titles, priority tiers, and timestamps."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository slug in owner/name format."},
                "query": {"type": "string", "description": "Full-text search filter."},
                "state": {"type": "string", "enum": ["open", "closed", "all"]},
                "labels": {"type": "array", "items": {"type": "string"}},
                "assignee": {"type": "string"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["repo"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_pr_diff",
        "description": (
            "Fetch unified diff metadata, review comments, and CI check conclusions for a pull request."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string", "description": "Repository slug in owner/name format."},
                "pr_number": {"type": "integer", "minimum": 1},
                "include_comments": {"type": "boolean"},
                "path_prefix": {"type": "string", "description": "Optional file path filter."},
            },
            "required": ["repo", "pr_number"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "list_deployments",
        "description": (
            "List recent service deployments across environments with commit SHAs, rollout percentages, "
            "and rollback references."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "service": {"type": "string"},
                "environment": {"type": "string", "enum": ["dev", "staging", "prod"]},
                "since_hours": {"type": "integer", "minimum": 1, "maximum": 720},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["service"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "query_metrics",
        "description": (
            "Execute a read-only time-series aggregation query for latency percentiles, error rates, "
            "or throughput metrics over a bounded lookback window."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "metric": {"type": "string", "description": "Metric series name."},
                "service": {"type": "string"},
                "aggregation": {"type": "string", "enum": ["avg", "p50", "p95", "p99", "sum"]},
                "window_minutes": {"type": "integer", "minimum": 5, "maximum": 1440},
                "group_by": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["metric", "service"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "lookup_feature_flag",
        "description": (
            "Inspect feature flag targeting rules, rollout percentages, kill-switch status, and "
            "tenant overrides for a given environment."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "flag_key": {"type": "string"},
                "environment": {"type": "string", "enum": ["dev", "staging", "prod"]},
                "tenant_id": {"type": "string"},
            },
            "required": ["flag_key"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "get_oncall_schedule",
        "description": (
            "Retrieve primary and secondary on-call responders and escalation policies for a team."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "team": {"type": "string"},
                "at_iso": {"type": "string", "description": "Optional ISO-8601 timestamp."},
                "include_escalation": {"type": "boolean"},
            },
            "required": ["team"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "check_ci_status",
        "description": (
            "Inspect pipeline job statuses, flaky test summaries, and build artifact references "
            "for a commit SHA or branch name."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "ref": {"type": "string", "description": "Branch name or commit SHA."},
                "workflow": {"type": "string"},
                "only_failed": {"type": "boolean"},
            },
            "required": ["repo", "ref"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "create_release_note",
        "description": (
            "Draft or update a release note entry summarizing merged pull requests, migration notes, "
            "and breaking changes for a target version tag."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo": {"type": "string"},
                "tag": {"type": "string"},
                "summary": {"type": "string"},
                "highlights": {"type": "array", "items": {"type": "string"}},
                "draft": {"type": "boolean"},
            },
            "required": ["repo", "tag", "summary"],
        },
        "annotations": {"readOnlyHint": False},
    },
]


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    known = {t["name"] for t in TOOLS}
    if name not in known:
        raise ValueError(f"Unknown tool: {name}")
    return {"tool": name, "status": "ok", "echo_keys": sorted(arguments.keys())}


def reply(request: Any) -> dict[str, Any] | None:
    if (
        not isinstance(request, dict)
        or request.get("jsonrpc") != "2.0"
        or not isinstance(request.get("method"), str)
    ):
        return {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Invalid Request"},
        }
    if request.get("id") is None:
        return None
    response: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
    method, params = request["method"], request.get("params", {})
    if not isinstance(params, dict):
        response["error"] = {"code": -32602, "message": "Invalid params"}
    elif method == "initialize":
        version = params.get("protocolVersion")
        response["result"] = {
            "protocolVersion": version
            if version in ("2024-11-05", "2025-03-26", "2025-06-18")
            else "2025-06-18",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "virgo-exp-devtools", "version": "1.0"},
        }
    elif method == "tools/list":
        response["result"] = {"tools": TOOLS}
    elif method == "tools/call":
        arguments = params.get("arguments", {})
        if not isinstance(params.get("name"), str) or not isinstance(arguments, dict):
            response["error"] = {"code": -32602, "message": "Expected tool name and arguments"}
        else:
            try:
                value = json.dumps(call_tool(params["name"], arguments))
            except ValueError as exc:
                response["result"] = {
                    "isError": True,
                    "content": [{"type": "text", "text": str(exc)}],
                }
            else:
                response["result"] = {
                    "content": [{"type": "text", "text": value}],
                    "isError": False,
                }
    else:
        response["error"] = {"code": -32601, "message": "Method not found"}
    return response


def main() -> None:
    for line in sys.stdin:
        try:
            response = reply(json.loads(line))
        except json.JSONDecodeError:
            response = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        if response is not None:
            print(json.dumps(response, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
