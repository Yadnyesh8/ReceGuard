"""The tests a checkout handler usually ships with: one buyer at a time.

record_proof.py runs them against the vulnerable handler and they pass, which is
the point the website makes. The name keeps them out of the repository's own suite.
"""

import os

import httpx
import psycopg
import pytest

ORDER = {"item_id": 1, "qty": 1}


@pytest.fixture
def shop():
    with psycopg.connect(os.environ["SHOP_DSN"], autocommit=True) as db:
        db.execute("TRUNCATE orders, items RESTART IDENTITY CASCADE")
        db.execute("INSERT INTO items (id, sku, stock) VALUES (1, 'LAST-ONE', 1)")
    with httpx.Client(base_url=os.environ["SHOP_URL"]) as client:
        yield client


def test_sells_the_last_item(shop):
    response = shop.post("/orders", json=ORDER)
    assert response.status_code == 200
    assert response.json()["remaining_stock"] == 0


def test_refuses_when_sold_out(shop):
    shop.post("/orders", json=ORDER)
    assert shop.post("/orders", json=ORDER).status_code == 409


def test_refuses_an_unknown_item(shop):
    assert shop.post("/orders", json={"item_id": 99, "qty": 1}).status_code == 404
