"""Tests for the order guardrails in tools.place_order, against a fresh
seeded SQLite database in tmp_path. No LLM or API key is needed.

Run from backend/: python -m pytest tests
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

import memory
import seed_data
import tools


@pytest.fixture
def run_id(tmp_path, monkeypatch):
    monkeypatch.setattr(memory, "DB_PATH", tmp_path / "test.db")
    memory.init_db()
    seed_data.seed()
    rid = memory.start_run("test", budget=5000.0)
    memory.save_run_shortage(rid, {"onions": {"quantity": 10.0, "unit": "kg"}})
    return rid


@pytest.mark.parametrize("quantity", [-20, 0, float("nan"), float("inf"), "5"])
def test_bad_quantity_is_not_placed(run_id, quantity):
    res = tools.place_order("Uppal Vegetable Traders", "onions", quantity, "kg", run_id)
    assert res["status"] == "failed"
    assert "quantity" in res["reason"]
    assert memory.get_spent_so_far(run_id) == 0
    assert memory.get_cumulative_ordered(run_id, "onions") == 0
    assert memory.list_orders() == []


def test_negative_order_cannot_raise_the_shortage_cap(run_id):
    tools.place_order("Uppal Vegetable Traders", "onions", -20, "kg", run_id)
    res = tools.place_order("Uppal Vegetable Traders", "onions", 25, "kg", run_id)
    assert res["status"] == "exceeds_shortage"


def test_valid_order_is_placed(run_id):
    res = tools.place_order("Uppal Vegetable Traders", "onions", 10, "kg", run_id)
    assert res["status"] == "placed"
    assert res["total"] == 320.0
    assert memory.get_spent_so_far(run_id) == 320.0


def test_splitting_an_order_does_not_avoid_approval(run_id):
    memory.save_run_shortage(run_id, {"LPG cylinder": {"quantity": 4.0, "unit": "cylinder"}})
    order = ("Sri Balaji Gas Suppliers", "LPG cylinder", 1, "cylinder", run_id)
    assert tools.place_order(*order)["status"] == "placed"

    res = tools.place_order(*order)
    assert res["status"] == "needs_approval"
    assert res["total"] == 1080.0
    assert "2160.0" in res["reason"]
    # Another vendor for the same item counts towards the same limit.
    res = tools.place_order("Telangana Gas Agency", *order[1:])
    assert res["status"] == "needs_approval"
    assert memory.get_spent_so_far(run_id) == 1080.0


def test_approval_limit_is_counted_per_item(run_id):
    memory.save_run_shortage(run_id, {
        "LPG cylinder": {"quantity": 1.0, "unit": "cylinder"},
        "rice": {"quantity": 20.0, "unit": "kg"},
    })
    gas = tools.place_order("Sri Balaji Gas Suppliers", "LPG cylinder", 1, "cylinder", run_id)
    rice = tools.place_order("Balaji Wholesale Traders", "rice", 20, "kg", run_id)
    assert gas["status"] == rice["status"] == "placed"
    assert memory.get_spent_so_far(run_id) == 2100.0


@pytest.mark.parametrize("start, delta, expected", [
    (0.8, 0.02, 0.82),
    (0.95, -0.05, 0.9),
    (0.99, 0.02, 1.0),
    (0.03, -0.05, 0.0),
])
def test_reliability_is_stored_without_float_noise(run_id, start, delta, expected):
    name = "Uppal Vegetable Traders"
    with memory.get_conn() as conn:
        conn.execute("UPDATE vendors SET reliability_score = ? WHERE name = ?", (start, name))
    assert memory.adjust_reliability(name, delta) == (start, expected)
    assert memory.get_vendor_by_name(name)["reliability_score"] == expected


@pytest.mark.parametrize("vendor, item", [
    ("Sri Lakshmi Grocers", "onions"),
    ("Uppal Vegetable Traders", "Onions"),
])
def test_vendor_without_a_price_for_the_item_is_not_placed(run_id, vendor, item):
    before = memory.get_vendor_by_name(vendor)["reliability_score"]
    res = tools.place_order(vendor, item, 5, "kg", run_id)
    assert res["status"] == "failed"
    assert res["reason"] == f"{vendor} does not sell {item}."
    assert memory.get_vendor_by_name(vendor)["reliability_score"] == before
    assert memory.list_orders() == []


def test_item_not_on_the_shortage_list_is_not_placed(run_id):
    res = tools.place_order("Sri Lakshmi Grocers", "rice", 30, "kg", run_id)
    assert res["status"] == "failed"
    assert "shortage list" in res["reason"]
    assert memory.list_orders() == []


def test_run_without_a_shortage_list_can_order_any_item(run_id):
    adhoc = memory.start_run("ad-hoc")
    res = tools.place_order("Sri Lakshmi Grocers", "rice", 30, "kg", adhoc)
    assert res["status"] == "placed"


@pytest.mark.parametrize("name, tool_input, expected", [
    ("place_order", {"vendor_name": "Uppal Vegetable Traders", "item": "onions", "unit": "kg"},
     "Missing argument(s) for place_order: quantity"),
    ("check_vendor_prices", {}, "Missing argument(s) for check_vendor_prices: item"),
    ("check_vendor_availability", ["Uppal Vegetable Traders"],
     "Arguments for check_vendor_availability must be a JSON object"),
])
def test_bad_tool_arguments_come_back_as_a_tool_error(run_id, name, tool_input, expected):
    res = tools.execute_tool(name, tool_input, run_id)
    assert res == {"error": expected}
    assert tools.describe_event(name, "result", res) == f"{name} error: {expected}"
    assert memory.list_orders() == []
