"""Deterministic inventory tools served over newline-delimited MCP stdio."""

import hashlib
import json
import sys
from typing import Any

CATALOG = {
    "SKU-401": {
        "sku": "SKU-401",
        "name": "Precision Caliper",
        "unit_price_cents": 4250,
        "stock": 18,
        "warehouse": "WEST-2",
    },
    "SKU-902": {
        "sku": "SKU-902",
        "name": "Thermal Probe",
        "unit_price_cents": 7800,
        "stock": 7,
        "warehouse": "EAST-1",
    },
    "SKU-777": {
        "sku": "SKU-777",
        "name": "Torque Driver",
        "unit_price_cents": 11500,
        "stock": 4,
        "warehouse": "WEST-2",
    },
}
TOOLS = [
    {
        "name": "lookup_sku",
        "description": "Look up the price, stock and warehouse for a SKU.",
        "inputSchema": {
            "type": "object",
            "properties": {"sku": {"type": "string"}},
            "required": ["sku"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "compute_bundle",
        "description": "Quote a list of SKUs with a discount in basis points.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "skus": {"type": "array", "items": {"type": "string"}},
                "discount_bps": {"type": "integer", "minimum": 0, "maximum": 5000},
            },
            "required": ["skus", "discount_bps"],
        },
        "annotations": {"readOnlyHint": True},
    },
]


def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "lookup_sku":
        sku = arguments.get("sku")
        if not isinstance(sku, str) or sku not in CATALOG:
            raise ValueError("Unknown SKU")
        return CATALOG[sku]
    if name != "compute_bundle":
        raise ValueError("Unknown tool")
    skus = arguments.get("skus")
    bps = arguments.get("discount_bps")
    if not isinstance(skus, list) or not all(isinstance(s, str) and s in CATALOG for s in skus):
        raise ValueError("Expected an array of known SKUs")
    if type(bps) is not int or not 0 <= bps <= 5000:
        raise ValueError("discount_bps must be an integer between 0 and 5000")
    subtotal = sum(CATALOG[s]["unit_price_cents"] for s in skus)
    discount = subtotal * bps // 10000
    total = subtotal - discount
    digest = hashlib.sha256(f"{','.join(skus)}:{bps}:{total}".encode()).hexdigest()[:16]
    return {
        "subtotal_cents": subtotal,
        "discount_cents": discount,
        "total_cents": total,
        "quote_digest": digest,
    }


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
    response = {"jsonrpc": "2.0", "id": request["id"]}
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
            "serverInfo": {"name": "virgo-50-inventory", "version": "1.0"},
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
