import time
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from app.models import Credential, SyncRun


@pytest.fixture
def seeded(client):
    response = client.post("/api/demo/seed")
    assert response.status_code == 200
    return response.json()


def test_health(client):
    assert client.get("/api/health").json() == {"status": "ok"}


def test_summary_of_empty_base(client):
    data = client.get("/api/dashboard/summary").json()

    assert data["account"] is None
    assert data["products_total"] == 0
    assert data["by_type"] == []


def test_demo_seed_via_api(seeded):
    assert seeded["match"]["created"] == 14
    assert seeded["reconcile"]["discrepancies_found"] == 22


def test_summary_after_seed(client, seeded):
    data = client.get("/api/dashboard/summary").json()

    assert data["account"]["id"] == seeded["account_id"]
    assert data["account"]["inn"] == "770912345678"
    assert data["products_total"] == 14
    assert data["items_unmatched"] == 4
    assert data["discrepancies_open"] == 22
    assert data["as_of"] is not None
    assert len(data["by_type"]) == 4
    assert sum(t["count"] for t in data["by_type"]) == 22
    assert data["amount_at_risk"] == pytest.approx(sum(t["amount"] for t in data["by_type"]))
    credentials = data["credentials_expiring"]
    days = [c["days_left"] for c in credentials]
    assert days == sorted(days)
    assert credentials[0]["kind"] == "gismt"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="Сменить часовой пояс процесса можно только в Linux и macOS")
def test_days_left_does_not_depend_on_timezone(client, monkeypatch):
    zone = "Etc/GMT-14" if datetime.now(timezone.utc).hour >= 10 else "Etc/GMT+11"
    monkeypatch.setenv("TZ", zone)
    time.tzset()
    try:
        client.post("/api/demo/seed")
        data = client.get("/api/dashboard/summary").json()
    finally:
        monkeypatch.setenv("TZ", "UTC")
        time.tzset()

    assert data["credentials_expiring"][0]["days_left"] == 1


def test_accounts_list(client, seeded):
    accounts = client.get("/api/accounts").json()

    assert [a["id"] for a in accounts] == [seeded["account_id"]]


def test_discrepancies_sorted_by_amount(client, seeded):
    rows = client.get("/api/reconciliation/discrepancies", params={"account_id": seeded["account_id"]}).json()

    amounts = [r["amount"] for r in rows]
    assert len(rows) == 22
    assert amounts == sorted(amounts, reverse=True)
    assert all(r["type_title"] and r["product_name"] != "—" for r in rows)


def test_discrepancies_filters(client, seeded):
    params = {"account_id": seeded["account_id"], "type": "FROZEN_CODES"}
    rows = client.get("/api/reconciliation/discrepancies", params=params).json()

    assert rows
    assert {r["type"] for r in rows} == {"FROZEN_CODES"}

    params = {"account_id": seeded["account_id"], "status": "resolved"}
    assert client.get("/api/reconciliation/discrepancies", params=params).json() == []


def test_discrepancies_reject_unknown_type(client, seeded):
    params = {"account_id": seeded["account_id"], "type": "UNKNOWN"}

    assert client.get("/api/reconciliation/discrepancies", params=params).status_code == 422


def test_status_change_and_rerun(client, seeded):
    account_id = seeded["account_id"]
    rows = client.get("/api/reconciliation/discrepancies", params={"account_id": account_id}).json()
    target = rows[0]

    response = client.patch(f"/api/reconciliation/discrepancies/{target['id']}", json={"status": "in_progress"})
    assert response.status_code == 200
    assert response.json()["status"] == "in_progress"

    client.post("/api/reconciliation/run", params={"account_id": account_id})

    params = {"account_id": account_id, "status": "in_progress"}
    kept = client.get("/api/reconciliation/discrepancies", params=params).json()
    assert [r["id"] for r in kept] == [target["id"]]
    total = client.get("/api/reconciliation/discrepancies", params={"account_id": account_id}).json()
    assert len(total) == 22


def test_resolved_is_not_open(client, seeded):
    account_id = seeded["account_id"]
    rows = client.get("/api/reconciliation/discrepancies", params={"account_id": account_id}).json()

    client.patch(f"/api/reconciliation/discrepancies/{rows[0]['id']}", json={"status": "resolved"})

    summary = client.get("/api/dashboard/summary", params={"account_id": account_id}).json()
    assert summary["discrepancies_open"] == 21


def test_status_change_errors(client, seeded):
    assert client.patch("/api/reconciliation/discrepancies/9999", json={"status": "resolved"}).status_code == 404

    rows = client.get("/api/reconciliation/discrepancies", params={"account_id": seeded["account_id"]}).json()
    response = client.patch(f"/api/reconciliation/discrepancies/{rows[0]['id']}", json={"status": "done"})
    assert response.status_code == 422


def test_credentials_flow(client, engine, seeded):
    account_id = seeded["account_id"]
    payload = {
        "account_id": account_id,
        "kind": "ozon",
        "secret": "real-ozon-api-key-1234",
        "expires_at": (date.today() + timedelta(days=30)).isoformat(),
    }

    response = client.post("/api/credentials", json=payload)

    assert response.status_code == 201
    created = response.json()
    assert "secret" not in created
    assert "real-ozon-api-key-1234" not in response.text
    assert created["hint"] == "…1234"
    assert created["label"] == "OZON"
    assert created["days_left"] == 30
    with Session(engine) as db_session:
        stored = db_session.get(Credential, created["id"])
        assert "real-ozon-api-key" not in stored.secret_encrypted

    listed = client.get("/api/credentials", params={"account_id": account_id}).json()
    assert created["id"] in [c["id"] for c in listed]

    checked = client.post(f"/api/credentials/{created['id']}/check").json()
    assert checked["last_check_ok"] is True
    assert "Демо-режим" in checked["last_check_message"]

    assert client.delete(f"/api/credentials/{created['id']}").status_code == 204
    assert client.delete(f"/api/credentials/{created['id']}").status_code == 404


def test_empty_secret_rejected(client, seeded):
    payload = {"account_id": seeded["account_id"], "kind": "wb", "secret": "   "}

    assert client.post("/api/credentials", json=payload).status_code == 400


@pytest.mark.parametrize(
    ("days", "ok", "message"),
    [
        (-1, False, "истёк"),
        (5, True, "истекает через 5 дн."),
        (100, True, "Демо-режим"),
    ],
)
def test_credential_check_by_expiry(client, engine, seeded, days, ok, message):
    payload = {
        "account_id": seeded["account_id"],
        "kind": "gismt",
        "secret": "token-value",
        "expires_at": (date.today() + timedelta(days=days)).isoformat(),
    }
    created = client.post("/api/credentials", json=payload).json()

    checked = client.post(f"/api/credentials/{created['id']}/check").json()

    assert checked["last_check_ok"] is ok
    assert message in checked["last_check_message"]
    with Session(engine) as db_session:
        runs = db_session.exec(select(SyncRun).where(SyncRun.kind == "credential_check")).all()
        assert runs[-1].status == ("ok" if ok else "error")


def test_check_missing_credential(client):
    assert client.post("/api/credentials/9999/check").status_code == 404


def test_products_and_search(client, seeded):
    account_id = seeded["account_id"]
    products = client.get("/api/catalog/products", params={"account_id": account_id}).json()

    assert len(products) == 14
    assert [p["name"] for p in products] == sorted(p["name"] for p in products)
    assert all(len(p["gtin"]) == 14 for p in products)
    assert all(p["items"] for p in products)

    found = client.get("/api/catalog/products", params={"account_id": account_id, "search": "худи"}).json()
    assert found
    assert all("худи" in p["name"].lower() for p in found)

    by_gtin = client.get(
        "/api/catalog/products", params={"account_id": account_id, "search": products[0]["gtin"]}
    ).json()
    assert products[0]["id"] in [p["id"] for p in by_gtin]


def test_manual_linking(client, seeded):
    account_id = seeded["account_id"]
    unmatched = client.get("/api/catalog/unmatched", params={"account_id": account_id}).json()
    products = client.get("/api/catalog/products", params={"account_id": account_id}).json()
    assert len(unmatched) == 4

    response = client.post("/api/catalog/match", json={"item_id": unmatched[0]["id"], "product_id": products[0]["id"]})
    assert response.status_code == 200
    assert response.json()["match_source"] == "manual"

    created = client.post(f"/api/catalog/items/{unmatched[1]['id']}/create-product")
    assert created.status_code == 200
    assert len(created.json()["gtin"]) == 14

    left = client.get("/api/catalog/unmatched", params={"account_id": account_id}).json()
    assert len(left) == 2


def test_manual_linking_errors(client, seeded):
    assert client.post("/api/catalog/match", json={"item_id": 9999, "product_id": None}).status_code == 400
    assert client.post("/api/catalog/items/9999/create-product").status_code == 400


def test_auto_match_via_api_is_idempotent(client, seeded):
    stats = client.post("/api/catalog/auto-match", params={"account_id": seeded["account_id"]}).json()

    assert stats["created"] == 0
    assert stats["left_unmatched"] == 4


def test_demo_reset(client, seeded):
    assert client.post("/api/demo/reset").json() == {"status": "ok"}

    assert client.get("/api/dashboard/summary").json()["account"] is None
