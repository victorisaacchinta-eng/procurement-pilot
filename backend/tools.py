"""
The agent's "Hands": real functions it can call mid-conversation.

Each function here does actual work against the SQLite memory layer.
These are wired to the Groq API as tool definitions in agent.py.
Keeping the tool logic separate from the agent loop makes each function
independently testable without needing an API key.

Guardrail design, all enforced HERE in backend code, never left to the
model to self-police:
  - AUTO_APPROVE_LIMIT_INR: once one item's spend in a run would reach
    this, a human has to approve. Counted per item, not per order, so a
    large order cannot be split into small ones to avoid approval.
  - Run-level budget: enforced in place_order against agent_runs.budget,
    computed from actual spend, not trusted from model arithmetic.
  - Vendor capacity: a vendor can only fulfill up to its known stock cap
    for an item, forcing genuine partial-fulfillment decisions rather
    than an infinite-supply assumption.
  - Shortage-quantity ceiling: cumulative quantity ordered for an item
    in a run cannot exceed the deterministically computed shortage
    (with a small rounding buffer), this single check is what prevents
    BOTH duplicate re-ordering and hallucinated quantities.
"""

import math

import memory

AUTO_APPROVE_LIMIT_INR = 2000.0
SHORTAGE_BUFFER = 1.05  # allow 5% over the computed shortage for rounding, no more


def check_vendor_prices(item: str):
    """
    Look up every known vendor for a given item, with current price,
    capacity, reliability score, and an explicit computed score (see
    memory.score_vendors). This is the agent's first real move: it
    can't decide who to buy from without checking this, and the score
    it's handed is deterministic, not something it invents.
    """
    vendors = memory.get_vendors_for_item(item)
    if not vendors:
        return {"item": item, "vendors": [], "note": "No vendors found for this item."}
    return {"item": item, "vendors": vendors}


def check_vendor_availability(vendor_name: str):
    """
    Confirm whether a specific vendor can currently deliver. This is what
    turns up "unavailable" when the demo failure is triggered mid-run,
    forcing the agent to notice and re-plan. Note this only reports
    upfront unavailability, a vendor can still pass this check and then
    have its order rejected (fail_next_order) or partially fulfilled
    (capacity), see place_order.
    """
    vendor = memory.get_vendor_by_name(vendor_name)
    if not vendor:
        return {"vendor": vendor_name, "available": False, "note": "Vendor not found."}
    return {
        "vendor": vendor_name,
        "available": bool(vendor["is_available"]),
        "reliability_score": vendor["reliability_score"],
    }


def check_budget_status(run_id: int):
    """
    Deterministic, backend-computed remaining budget for this run. The
    agent is deliberately NOT trusted to sum up spend itself across a
    multi-turn conversation, exactly the same principle as menu/shortage
    math: real arithmetic is backend logic, the agent only reasons over
    the result.
    """
    run = memory.get_run(run_id)
    if not run or run.get("budget") is None:
        return {"budget": None, "spent": None, "remaining": None,
                "note": "No run-level budget is set for this run."}
    spent = memory.get_spent_so_far(run_id)
    return {
        "budget": run["budget"],
        "spent": round(spent, 2),
        "remaining": round(run["budget"] - spent, 2),
    }


def place_order(vendor_name: str, item: str, quantity: float, unit: str, run_id: int):
    """
    Actually place the order. Every outcome below is a real, distinct
    tool result the agent has to read and react to, none of these are
    pre-scripted branches in the conversation, they're computed fresh
    against current DB state every call:

      - exceeds_shortage: cumulative quantity for this item this run
        would exceed the computed shortage. Blocks both duplicate orders
        and hallucinated quantities with one check.
      - failed: vendor was already flagged unavailable upfront, the
        quantity is not a number above 0, the vendor has no price for
        the item, or the item is not on the run's shortage list.
      - needs_approval: this order plus what the run already spent on
        the item is >= AUTO_APPROVE_LIMIT_INR. The agent cannot
        self-approve past this.
      - over_budget: this order would push the run's total spend past
        its budget. Also non-negotiable, not advisory.
      - rejected: vendor looked available but the order itself was
        rejected (simulated delivery-time failure), reliability drops.
      - partial: vendor's stock cap is below the requested quantity,
        fulfills what it can, the agent must decide what to do about
        the rest (try another vendor, accept the shortfall, etc).
      - placed: succeeded in full, reliability nudges up slightly.
    """
    vendor = memory.get_vendor_by_name(vendor_name)
    if not vendor:
        return {"status": "failed", "reason": f"Unknown vendor: {vendor_name}"}

    # A zero, negative or non-finite quantity would be recorded as a
    # placed order with negative spend, lowering both the run's spend and
    # the item's cumulative total, so the budget and shortage caps could
    # later be exceeded. Reject it before anything is recorded.
    if not isinstance(quantity, (int, float)) or not math.isfinite(quantity) or quantity <= 0:
        return {"status": "failed",
                "reason": f"Invalid quantity {quantity!r}: must be a number above 0."}

    shortage_qty = memory.get_shortage_quantity(run_id, item)
    if shortage_qty is not None:
        already = memory.get_cumulative_ordered(run_id, item)
        if already + quantity > shortage_qty * SHORTAGE_BUFFER:
            return {
                "status": "exceeds_shortage",
                "reason": (f"Requested {quantity}{unit} would bring total ordered for {item} "
                           f"to {round(already + quantity, 2)}{unit}, exceeding the computed "
                           f"shortage of {shortage_qty}{unit}. Refusing, to prevent duplicate "
                           f"or over-ordering."),
            }

    # Without a price row the order would go through at price 0 and
    # still raise the vendor's reliability. Items are matched exactly, so
    # this also catches "Onions" for "onions", which would otherwise skip
    # the shortage check above.
    vendors_for_item = memory.get_vendors_for_item(item)
    price_row = next((v for v in vendors_for_item if v["name"] == vendor_name), None)
    if price_row is None:
        return {"status": "failed", "reason": f"{vendor_name} does not sell {item}."}

    # An item with no shortage row has no quantity ceiling, so in a run
    # that has a shortage list it must be refused, not waved through.
    if shortage_qty is None and memory.has_shortage_list(run_id):
        return {"status": "failed",
                "reason": f"{item} is not on this run's shortage list, so it cannot be ordered."}

    price = price_row["price"]
    max_available = price_row["max_available"]

    if not vendor["is_available"]:
        memory.record_order(vendor_name, item, quantity, 0.0, unit, 0.0, "failed", run_id)
        return {"status": "failed", "reason": f"{vendor_name} is not available right now."}

    fulfillable_qty = quantity if max_available is None else min(quantity, max_available)
    total = round(price * fulfillable_qty, 2)

    item_spent = memory.get_spent_so_far(run_id, item)
    item_total = round(item_spent + total, 2)
    if item_total >= AUTO_APPROVE_LIMIT_INR:
        memory.record_order(vendor_name, item, quantity, 0.0, unit, price, "needs_approval", run_id)
        return {
            "status": "needs_approval",
            "reason": (f"This order (\u20b9{total}) would bring the run's spend on {item} to "
                       f"\u20b9{item_total}, which meets or exceeds the "
                       f"\u20b9{AUTO_APPROVE_LIMIT_INR} auto-approve limit."),
            "total": total,
        }

    run = memory.get_run(run_id)
    if run and run.get("budget") is not None:
        spent_so_far = memory.get_spent_so_far(run_id)
        if spent_so_far + total > run["budget"]:
            memory.record_order(vendor_name, item, quantity, 0.0, unit, price, "over_budget", run_id)
            return {
                "status": "over_budget",
                "reason": (f"This order (\u20b9{total}) would push total spend to "
                           f"\u20b9{round(spent_so_far + total, 2)}, over the \u20b9{run['budget']} "
                           f"run budget (\u20b9{round(run['budget'] - spent_so_far, 2)} remaining). "
                           f"Consider a cheaper vendor, a smaller quantity, or skip this item."),
            }

    if vendor["fail_next_order"]:
        memory.set_vendor_fail_next_order(vendor_name, False)
        memory.record_order(vendor_name, item, quantity, 0.0, unit, 0.0, "rejected", run_id)
        before, after = memory.adjust_reliability(vendor_name, -0.05)
        return {
            "status": "rejected",
            "reason": f"{vendor_name} accepted the request but rejected the order at confirmation (simulated delivery-time failure).",
            "reliability_before": before,
            "reliability_after": after,
        }

    if max_available is not None and quantity > max_available:
        memory.record_order(vendor_name, item, quantity, fulfillable_qty, unit, price, "partial", run_id)
        before, after = memory.adjust_reliability(vendor_name, -0.01)
        return {
            "status": "partial",
            "vendor": vendor_name,
            "item": item,
            "quantity_requested": quantity,
            "quantity_fulfilled": fulfillable_qty,
            "quantity_short": round(quantity - fulfillable_qty, 2),
            "unit": unit,
            "price": price,
            "total": total,
            "reliability_before": before,
            "reliability_after": after,
            "note": f"{vendor_name} only had {max_available}{unit} in stock. Remainder still needed elsewhere.",
        }

    memory.record_order(vendor_name, item, quantity, fulfillable_qty, unit, price, "placed", run_id)
    before, after = memory.adjust_reliability(vendor_name, +0.02)
    return {
        "status": "placed",
        "vendor": vendor_name,
        "item": item,
        "quantity": fulfillable_qty,
        "unit": unit,
        "price": price,
        "total": total,
        "reliability_before": before,
        "reliability_after": after,
    }


def describe_event(tool_name: str, phase: str, payload: dict) -> str:
    """
    Turn a raw tool call/result into one clean, human-readable line for
    the frontend event timeline. Judges need evidence of actions and
    decisions, not a raw JSON dump or exposed chain-of-thought.
    """
    if phase == "result" and "error" in payload:
        return f"{tool_name} error: {payload['error']}"

    if tool_name == "check_vendor_prices":
        if phase == "call":
            return f"Checking vendor prices for {payload.get('item')}"
        vendors = payload.get("vendors", [])
        if not vendors:
            return f"No vendors found for {payload.get('item')}"
        top = vendors[0]
        return (f"Found {len(vendors)} vendor(s) for {payload.get('item')}. "
                f"Top-scored: {top['name']} (\u20b9{top['price']}/{top['unit']}, "
                f"reliability {top['reliability_score']}, score {top['score']})")

    if tool_name == "check_vendor_availability":
        if phase == "call":
            return f"Checking whether {payload.get('vendor_name')} can deliver"
        status = "available" if payload.get("available") else "NOT available"
        return f"{payload.get('vendor')} is {status}"

    if tool_name == "check_budget_status":
        if phase == "call":
            return "Checking remaining run budget"
        if payload.get("budget") is None:
            return "No run budget set"
        return f"Budget check: \u20b9{payload.get('spent')} spent of \u20b9{payload.get('budget')}, \u20b9{payload.get('remaining')} remaining"

    if tool_name == "place_order":
        if phase == "call":
            return f"Placing order: {payload.get('quantity')}{payload.get('unit')} {payload.get('item')} from {payload.get('vendor_name')}"
        status = payload.get("status")
        if status == "placed":
            return f"Order placed: \u20b9{payload.get('total')} total (vendor reliability {payload.get('reliability_before')} \u2192 {payload.get('reliability_after')})"
        if status == "partial":
            return (f"Partial fulfillment: got {payload.get('quantity_fulfilled')}{payload.get('unit')} of "
                    f"{payload.get('quantity_requested')}{payload.get('unit')} requested, "
                    f"{payload.get('quantity_short')}{payload.get('unit')} short")
        if status == "needs_approval":
            return f"Order needs human approval: {payload.get('reason')}"
        if status == "over_budget":
            return f"Order blocked, over budget: {payload.get('reason')}"
        if status == "rejected":
            return f"Order rejected after acceptance: {payload.get('reason')} (reliability {payload.get('reliability_before')} \u2192 {payload.get('reliability_after')})"
        if status == "failed":
            return f"Order failed: {payload.get('reason')}"
        if status == "exceeds_shortage":
            return f"Order blocked: {payload.get('reason')}"
        return f"Order result: {status}"

    return f"{tool_name} ({phase})"


TOOL_DEFINITIONS = [
    {
        "type": "function",
        "function": {
            "name": "check_vendor_prices",
            "description": "Look up all known vendors for a given item, with current price, capacity, and reliability score. Always call this before deciding who to order from.",
            "parameters": {
                "type": "object",
                "properties": {
                    "item": {"type": "string", "description": "The item to check, e.g. 'onions', 'LPG cylinder'"}
                },
                "required": ["item"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_vendor_availability",
            "description": "Confirm whether a specific vendor can currently deliver, before placing an order with them.",
            "parameters": {
                "type": "object",
                "properties": {
                    "vendor_name": {"type": "string", "description": "The exact vendor name to check"}
                },
                "required": ["vendor_name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_budget_status",
            "description": "Check how much of the run's total budget has been spent and how much remains. Call this before placing an order if you're unsure whether you have room left.",
            "parameters": {
                "type": "object",
                "properties": {
                    "run_id": {"type": "integer", "description": "The current run ID"}
                },
                "required": ["run_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "place_order",
            "description": "Place an order with a vendor. Only call this after confirming the vendor is available. May come back needs_approval, over_budget, partial, rejected, failed, or exceeds_shortage instead of succeeding, read the status and react accordingly.",
            "parameters": {
                "type": "object",
                "properties": {
                    "vendor_name": {"type": "string"},
                    "item": {"type": "string"},
                    "quantity": {"type": "number"},
                    "unit": {"type": "string", "description": "e.g. kg, litre, cylinder"},
                },
                "required": ["vendor_name", "item", "quantity", "unit"],
            },
        },
    },
]


_REQUIRED_ARGS = {
    d["function"]["name"]: d["function"]["parameters"].get("required", [])
    for d in TOOL_DEFINITIONS
}


def execute_tool(name: str, tool_input: dict, run_id: int):
    """Dispatch a tool_use request from Claude to the real Python function."""
    # The model can send arguments that are not an object or that leave out
    # a required field. Report that back as a tool error it can correct,
    # instead of a KeyError or TypeError that ends the whole run.
    if not isinstance(tool_input, dict):
        return {"error": f"Arguments for {name} must be a JSON object"}
    missing = [k for k in _REQUIRED_ARGS.get(name, []) if k not in tool_input]
    if missing:
        return {"error": f"Missing argument(s) for {name}: {', '.join(missing)}"}
    if name == "check_vendor_prices":
        return check_vendor_prices(tool_input["item"])
    if name == "check_vendor_availability":
        return check_vendor_availability(tool_input["vendor_name"])
    if name == "check_budget_status":
        return check_budget_status(run_id)
    if name == "place_order":
        return place_order(
            tool_input["vendor_name"],
            tool_input["item"],
            tool_input["quantity"],
            tool_input["unit"],
            run_id,
        )
    return {"error": f"Unknown tool: {name}"}
