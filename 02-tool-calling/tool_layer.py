"""A deterministic, model-independent tool execution boundary for Part 2.

All records are fictional and in-memory. This is a teaching example, not a
production payment or identity system.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Literal

CUSTOMERS = {
    "C-1001": {"name": "Avery Morgan", "tier": "Gold", "status": "Active"},
    "C-1002": {"name": "Jordan Lee", "tier": "Standard", "status": "Active"},
}
TRANSACTIONS = {
    "C-1001": [
        {"id": "TX-9001", "date": "2026-11-18", "amount": 49.99, "status": "Settled"},
        {"id": "TX-9002", "date": "2026-11-20", "amount": 19.99, "status": "Pending"},
    ],
    "C-1002": [
        {"id": "TX-9010", "date": "2026-11-19", "amount": 12.50, "status": "Settled"},
    ],
}
REFUND_REQUESTS: dict[str, dict[str, Any]] = {}
AUDIT_LOG: list[dict[str, Any]] = []
CUSTOMER_ID = re.compile(r"^C-\d{4}$")
TRANSACTION_ID = re.compile(r"^TX-\d{4}$")


class TransientError(Exception):
    """A downstream failure that may be safe to retry for read operations."""


@dataclass(frozen=True)
class Principal:
    """Identity and entitlements supplied by the trusted application layer."""
    user_id: str
    customer_ids: frozenset[str]
    scopes: frozenset[str]


@dataclass(frozen=True)
class Param:
    name: str
    description: str
    pattern: re.Pattern[str] | None = None
    max_length: int = 200


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    access: Literal["read", "write"]
    params: tuple[Param, ...]
    handler: Callable[..., dict[str, Any]]
    required_scope: str
    max_attempts: int = 1
    timeout_s: float = 2.0

    def schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": f"[{self.access.upper()}] {self.description}",
                "parameters": {
                    "type": "object",
                    "properties": {
                        p.name: {"type": "string", "description": p.description}
                        for p in self.params
                    },
                    "required": [p.name for p in self.params],
                    "additionalProperties": False,
                },
            },
        }


def get_customer_details(customer_id: str) -> dict[str, Any]:
    customer = CUSTOMERS.get(customer_id)
    return {"found": customer is not None, "customer": customer}


def get_transaction_history(customer_id: str) -> dict[str, Any]:
    return {"found": customer_id in CUSTOMERS,
            "transactions": TRANSACTIONS.get(customer_id, [])}


def get_order_status(customer_id: str) -> dict[str, Any]:
    """A second read tool to demonstrate extending the registry."""
    orders = {"C-1001": [{"order_id": "O-3001", "status": "Shipped"}],
              "C-1002": [{"order_id": "O-3002", "status": "Delivered"}]}
    return {"found": customer_id in orders, "orders": orders.get(customer_id, [])}


def request_refund_review(customer_id: str, transaction_id: str, reason: str,
                          *, idempotency_key: str) -> dict[str, Any]:
    """Create a pending review; never issue a refund."""
    if idempotency_key in REFUND_REQUESTS:
        return {**REFUND_REQUESTS[idempotency_key], "duplicate": True}
    valid_ids = {t["id"] for t in TRANSACTIONS.get(customer_id, [])}
    if transaction_id not in valid_ids:
        return {"created": False, "message": "Transaction not found for this customer."}
    record = {
        "created": True, "request_id": f"RR-{len(REFUND_REQUESTS) + 1:04d}",
        "customer_id": customer_id, "transaction_id": transaction_id,
        "reason": reason, "status": "PENDING_HUMAN_APPROVAL",
    }
    REFUND_REQUESTS[idempotency_key] = record
    return record


TOOLS: dict[str, ToolSpec] = {
    spec.name: spec for spec in (
        ToolSpec("get_customer_details", "Look up a customer by ID.", "read",
                 (Param("customer_id", "Customer ID, e.g. C-1001", CUSTOMER_ID),),
                 get_customer_details, "customer:read"),
        ToolSpec("get_transaction_history", "List transactions for a customer.", "read",
                 (Param("customer_id", "Customer ID, e.g. C-1001", CUSTOMER_ID),),
                 get_transaction_history, "transactions:read", max_attempts=3),
        ToolSpec("get_order_status", "List order status for a customer.", "read",
                 (Param("customer_id", "Customer ID, e.g. C-1001", CUSTOMER_ID),),
                 get_order_status, "orders:read"),
        ToolSpec("request_refund_review",
                 "Create a refund review request for a human. Does not issue a refund.",
                 "write",
                 (Param("customer_id", "Customer ID, e.g. C-1001", CUSTOMER_ID),
                  Param("transaction_id", "Transaction ID, e.g. TX-9002", TRANSACTION_ID),
                  Param("reason", "Reason for review (max 300 characters)", max_length=300)),
                 request_refund_review, "refund:request"),
    )
}


def tool_schemas() -> list[dict[str, Any]]:
    """Expose only the public tool contracts to the model."""
    return [spec.schema() for spec in TOOLS.values()]


def _validate(spec: ToolSpec, args: Any) -> str | None:
    if not isinstance(args, dict):
        return "Arguments must be a JSON object."
    expected = {p.name for p in spec.params}
    if set(args) != expected:
        return f"Expected exactly these arguments: {sorted(expected)}."
    for param in spec.params:
        value = args[param.name]
        if not isinstance(value, str) or not value.strip():
            return f"'{param.name}' must be a non-empty string."
        if len(value) > param.max_length:
            return f"'{param.name}' exceeds {param.max_length} characters."
        if param.pattern and not param.pattern.fullmatch(value):
            return f"'{param.name}' has an invalid format."
    return None


def _authorize(spec: ToolSpec, principal: Principal, args: dict[str, Any]) -> str | None:
    if spec.required_scope not in principal.scopes:
        return f"Missing required scope '{spec.required_scope}'."
    customer_id = args.get("customer_id")
    if customer_id and customer_id not in principal.customer_ids:
        return "Principal is not authorized for this customer record."
    return None


def _idempotency_key(principal: Principal, tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps([principal.user_id, tool, args], sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:20]


def execute_tool(name: str, arguments: Any, principal: Principal,
                 *, backoff_s: float = 0.05) -> dict[str, Any]:
    """Allowlist -> validate -> authorize -> execute -> audit.

    Production systems should enforce timeouts in the HTTP/database client and
    use durable, shared idempotency storage rather than in-memory dictionaries.
    """
    started = time.monotonic()
    spec = TOOLS.get(name)
    attempts = 0
    if spec is None:
        result = {"ok": False, "error": "Tool is not in the allowlist."}
    elif (error := _validate(spec, arguments)) is not None:
        result = {"ok": False, "error": error}
    elif (error := _authorize(spec, principal, arguments)) is not None:
        result = {"ok": False, "error": f"Not authorized: {error}"}
    else:
        kwargs = dict(arguments)
        if spec.access == "write":
            kwargs["idempotency_key"] = _idempotency_key(principal, name, arguments)
        max_attempts = spec.max_attempts if spec.access == "read" else 1
        result = {"ok": False, "error": "Tool execution did not complete."}
        for attempts in range(1, max_attempts + 1):
            try:
                result = {"ok": True, "result": spec.handler(**kwargs)}
                break
            except TransientError:
                result = {"ok": False, "error": "Temporary downstream failure.",
                          "retryable": True}
                if attempts < max_attempts:
                    time.sleep(backoff_s * (2 ** (attempts - 1)))
            except (TypeError, ValueError) as exc:
                result = {"ok": False, "error": f"Tool input error: {type(exc).__name__}"}
                break
            except Exception as exc:  # keep internal details out of model-visible errors
                result = {"ok": False, "error": f"Unexpected tool failure: {type(exc).__name__}"}
                break

    AUDIT_LOG.append({
        "timestamp": round(time.time(), 3), "principal": principal.user_id,
        "tool": name, "access": spec.access if spec else "unknown",
        "arguments": arguments, "attempts": attempts, "ok": result["ok"],
        "error": result.get("error"),
        "duration_ms": round((time.monotonic() - started) * 1000),
    })
    return result


def review_refund_request(request_id: str, approver: str, decision: str) -> dict[str, Any]:
    """Trusted human workflow; deliberately NOT registered as a model tool."""
    if decision not in {"APPROVED", "REJECTED"}:
        return {"ok": False, "error": "Decision must be APPROVED or REJECTED."}
    if not approver.strip():
        return {"ok": False, "error": "Approver identity is required."}
    for record in REFUND_REQUESTS.values():
        if record["request_id"] == request_id:
            if record["status"] != "PENDING_HUMAN_APPROVAL":
                return {"ok": False, "error": "Request is no longer pending."}
            record.update(status=decision, approver=approver,
                          reviewed_at=round(time.time(), 3))
            AUDIT_LOG.append({"event": "human_review", "request_id": request_id,
                              "approver": approver, "decision": decision})
            return {"ok": True, "request": dict(record)}
    return {"ok": False, "error": "Refund review request not found."}
