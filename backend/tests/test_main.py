"""Tests for /admin/seed and /inventory/set. seed, get_inventory and
set_inventory are replaced and startup never runs, so no database or LLM
is needed.

Run from backend/: python -m pytest tests
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest
from fastapi.testclient import TestClient

import main
import planning
import seed_data


@pytest.fixture
def client():
    return TestClient(main.app)


def test_seed_needs_post(client, monkeypatch):
    calls = []
    monkeypatch.setattr(seed_data, "seed", lambda: calls.append(1))
    assert client.get("/admin/seed").status_code == 405
    assert calls == []
    res = client.post("/admin/seed")
    assert res.status_code == 200
    assert res.json() == {"status": "seeded"}
    assert calls == [1]


@pytest.fixture
def stored(monkeypatch):
    rows = []
    monkeypatch.setattr(planning, "set_inventory", lambda *args: rows.append(args))
    monkeypatch.setattr(planning, "get_inventory", lambda: {
        "rice": {"quantity": 20.0, "unit": "kg"},
        "LPG cylinder": {"quantity": 1.0, "unit": "cylinder"},
    })
    return rows


@pytest.mark.parametrize("quantity", ["-1", "-0.5", "NaN", "Infinity", "-Infinity"])
def test_inventory_rejects_negative_or_non_finite_quantity(client, stored, quantity):
    # NaN and Infinity are not valid JSON, but Python's parser accepts them.
    body = '{"item": "rice", "quantity": %s, "unit": "kg"}' % quantity
    res = client.post("/inventory/set", content=body, headers={"Content-Type": "application/json"})
    assert res.status_code == 422
    assert res.json()["detail"][0]["loc"] == ["body", "quantity"]
    assert stored == []


@pytest.mark.parametrize("quantity", [0, 12.5])
def test_inventory_accepts_zero_and_positive_quantity(client, stored, quantity):
    res = client.post("/inventory/set", json={"item": "rice", "quantity": quantity, "unit": "kg"})
    assert res.status_code == 200
    assert stored == [("rice", quantity, "kg")]


def test_other_validation_errors_keep_the_default_body(client, stored):
    res = client.post("/inventory/set", json={"item": "rice", "unit": "kg"})
    assert res.status_code == 422
    assert res.json()["detail"][0]["type"] == "missing"
    assert "input" in res.json()["detail"][0]


def test_inventory_matches_a_stocked_item_ignoring_case_and_spaces(client, stored):
    res = client.post("/inventory/set", json={"item": "  Rice ", "quantity": 5, "unit": "KG "})
    assert res.status_code == 200
    assert res.json() == {"item": "rice", "quantity": 5, "unit": "kg"}
    res = client.post("/inventory/set", json={"item": "lpg cylinder", "quantity": 2, "unit": "Cylinder"})
    assert res.status_code == 200
    assert stored == [("rice", 5, "kg"), ("LPG cylinder", 2, "cylinder")]


def test_inventory_rejects_a_different_unit_for_a_stocked_item(client, stored):
    # 5000 g stored as-is would be read as 5000 kg by calculate_shortage.
    res = client.post("/inventory/set", json={"item": "Rice", "quantity": 5000, "unit": "g"})
    assert res.status_code == 400
    assert res.json()["detail"] == "rice is stocked in kg, not g. Enter the quantity in kg."
    assert stored == []


def test_inventory_accepts_any_unit_for_a_new_item(client, stored):
    res = client.post("/inventory/set", json={"item": " Cooking oil ", "quantity": 4, "unit": "litre"})
    assert res.status_code == 200
    assert stored == [("Cooking oil", 4, "litre")]


@pytest.mark.parametrize("item,unit", [("  ", "kg"), ("rice", " ")])
def test_inventory_rejects_blank_item_or_unit(client, stored, item, unit):
    res = client.post("/inventory/set", json={"item": item, "quantity": 1, "unit": unit})
    assert res.status_code == 400
    assert stored == []


@pytest.fixture
def kitchen(monkeypatch):
    """Stub out inventory and the agent so a valid body reaches the
    handler without a database or an LLM. Records the agent calls."""
    calls = []
    monkeypatch.setattr(planning, "get_inventory", lambda: {})

    def fake_run(objective, budget=None, shortage=None):
        calls.append({"budget": budget, "shortage": shortage})
        return {"status": "done"}

    monkeypatch.setattr(main.agent, "run_procurement_cycle", fake_run)
    return calls


@pytest.mark.parametrize("body,field", [
    ('{"menu": ["plain rice"], "student_count": 0}', "student_count"),
    ('{"menu": ["plain rice"], "student_count": -50}', "student_count"),
    ('{"menu": ["plain rice"], "student_count": 10001}', "student_count"),
    ('{"menu": [], "student_count": 100}', "menu"),
])
def test_kitchen_run_rejects_bad_menu_or_head_count(client, kitchen, body, field):
    res = client.post("/kitchen/run-procurement", content=body,
                      headers={"Content-Type": "application/json"})
    assert res.status_code == 422
    assert res.json()["detail"][0]["loc"] == ["body", field]
    assert kitchen == []


def test_kitchen_run_valid_body_reaches_the_agent(client, kitchen):
    res = client.post("/kitchen/run-procurement",
                      json={"menu": ["plain rice"], "student_count": 100, "budget": 5000})
    assert res.status_code == 200
    assert kitchen[0]["budget"] == 5000
    assert kitchen[0]["shortage"]["rice"]["quantity"] == pytest.approx(15.0)


@pytest.mark.parametrize("budget", ["NaN", "Infinity", "-1"])
def test_kitchen_run_rejects_negative_or_non_finite_budget(client, kitchen, budget):
    body = '{"menu": ["plain rice"], "student_count": 100, "budget": %s}' % budget
    res = client.post("/kitchen/run-procurement", content=body,
                      headers={"Content-Type": "application/json"})
    assert res.status_code == 422
    assert res.json()["detail"][0]["loc"] == ["body", "budget"]
    assert kitchen == []


def test_kitchen_run_without_budget_uses_the_default(client, kitchen, monkeypatch):
    monkeypatch.setattr(planning, "estimate_default_budget", lambda shortage: 1234.5)
    res = client.post("/kitchen/run-procurement",
                      json={"menu": ["plain rice"], "student_count": 100})
    assert res.status_code == 200
    assert kitchen[0]["budget"] == 1234.5
