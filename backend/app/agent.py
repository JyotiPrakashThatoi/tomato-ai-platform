from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

from app.prompts import get_prompt_cached, render_prompt_template
from app.redis_client import RedisManager

REFUND_AGENT_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "lookup_order",
            "description": "Look up a Tomato order by order_id (e.g. ORD-101) from the orders database.",
            "parameters": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "Order ID such as ORD-101"}},
                "required": ["order_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_refund_eligibility",
            "description": "Evaluate whether an order is eligible for automatic refund according to Tomato policy.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "issue_refund",
            "description": "Issue an automatic refund for an eligible order (only up to 1000 INR).",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "amount_inr": {"type": "number"},
                    "reason": {"type": "string"},
                },
                "required": ["order_id", "amount_inr", "reason"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "escalate_to_human",
            "description": "Escalate high-value (>1000 INR) or disputed refund requests to human support.",
            "parameters": {
                "type": "object",
                "properties": {
                    "order_id": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["order_id", "summary"],
            },
        },
    },
]


async def execute_refund_tool(store: Any, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "lookup_order":
        order = await store.get_order(args.get("order_id", ""))
        if not order:
            return {"found": False, "error": f"Order {args.get('order_id')} not found"}
        # Mask customer phone in tool output too
        safe_order = {**order, "customer_phone": "[MASKED]"}
        return {"found": True, "order": safe_order}

    if name == "check_refund_eligibility":
        order = await store.get_order(args.get("order_id", ""))
        if not order:
            return {"eligible": False, "reason": "Order not found"}
        if order["status"] == "refunded":
            return {"eligible": False, "reason": "Order has already been refunded"}
        if order["status"] == "in_transit":
            return {"eligible": False, "reason": "Order is still in transit; wait for delivery"}
        if not order["eligible_for_refund"]:
            return {"eligible": False, "reason": "Delivery window (>7 days) expired or item ineligible"}
        requires_escalation = float(order["amount_inr"]) > 1000.0
        return {
            "eligible": True,
            "requires_escalation": requires_escalation,
            "max_auto_refund_inr": 1000.0,
            "order_amount_inr": order["amount_inr"],
            "reason": "Eligible under Tomato 7-day quality guarantee",
        }

    if name == "issue_refund":
        oid = args.get("order_id", "")
        order = await store.get_order(oid)
        if not order:
            return {"ok": False, "error": "Order not found"}
        if order["status"] == "refunded":
            return {"ok": False, "error": "Order already refunded"}
        if not order["eligible_for_refund"]:
            return {"ok": False, "error": "Order not eligible for refund"}
        amt = min(float(args.get("amount_inr", order["amount_inr"])), float(order["amount_inr"]))
        if amt > 1000.0:
            return {"ok": False, "error": "Amount exceeds 1000 INR auto-refund cap; use escalate_to_human"}
        await store.update_order_status(order["order_id"], "refunded", False)
        ticket = await store.create_refund_ticket(order["order_id"], "refund_issued", amt, args.get("reason", ""))
        return {"ok": True, "status": "refund_issued", "refund_amount_inr": amt, "ticket_id": ticket["id"]}

    if name == "escalate_to_human":
        oid = args.get("order_id", "")
        order = await store.get_order(oid)
        if not order:
            return {"ok": False, "error": "Order not found"}
        ticket = await store.create_refund_ticket(order["order_id"], "escalated", 0.0, args.get("summary", ""))
        return {"ok": True, "status": "escalated", "ticket_id": ticket["id"]}

    return {"error": f"Unknown tool: {name}"}


async def run_refund_agent(
    user_message: str,
    store: Any,
    redis: RedisManager,
    gateway_call_fn: Callable[[dict[str, Any], str], Awaitable[dict[str, Any]]],
    model: str = "auto",
    api_key: str = "tmt_refund_agent_key_001",
) -> dict[str, Any]:
    """Run the Tomato Refund-Resolution Agent strictly through the Tomato AI Gateway."""
    prompt_rec = await get_prompt_cached(store, redis, "refund_agent_system")
    sys_template = (
        prompt_rec["template"]
        if prompt_rec
        else "You are Tomato's refund assistant for {{brand}}. Use tools to resolve customer orders."
    )
    sys_prompt = render_prompt_template(sys_template, {"brand": "Tomato Food"})

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": sys_prompt},
        {"role": "user", "content": user_message},
    ]

    tool_events: list[dict[str, Any]] = []
    trace_ids: list[str] = []
    final_answer = ""

    for _step in range(5):
        gw_req = {
            "model": model,
            "messages": messages,
            "tools": REFUND_AGENT_TOOLS,
            "tool_choice": "auto",
            "temperature": 0.1,
        }
        gw_res = await gateway_call_fn(gw_req, api_key)
        if gw_res.get("_trace_id"):
            trace_ids.append(gw_res["_trace_id"])

        msg = gw_res.get("choices", [{}])[0].get("message", {})
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_answer = msg.get("content") or ""
            break

        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content"),
                "tool_calls": tool_calls,
            }
        )
        for tc in tool_calls:
            fn = tc.get("function", {})
            fn_name = fn.get("name", "")
            raw_args = fn.get("arguments", "{}")
            try:
                parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                parsed_args = {}
            tool_out = await execute_refund_tool(store, fn_name, parsed_args)
            tool_events.append({"tool": fn_name, "arguments": parsed_args, "result": tool_out})
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id", f"call_{fn_name}"),
                    "name": fn_name,
                    "content": json.dumps(tool_out),
                }
            )
    else:
        final_answer = "I reached the tool-call step limit; please check the refund tickets dashboard."

    return {
        "answer": final_answer,
        "prompt_version": prompt_rec["version"] if prompt_rec else 1,
        "tool_calls": tool_events,
        "trace_ids": trace_ids,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
