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
