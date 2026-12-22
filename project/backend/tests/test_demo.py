from collections import Counter

from sqlmodel import select

from app import demo
from app.crypto import decrypt
from app.matching import auto_match
from app.models import (
    Account,
    Cis,
    Credential,
    Discrepancy,
    DiscrepancyType,
    OrderRow,
    PlatformItem,
    Product,
    ProductGtin,
    StockSnapshot,
    SyncRun,
)
from app.reconcile import run_reconciliation


def run_pipeline(session):
    seeded = demo.seed(session)
    matched = auto_match(session, seeded["account_id"])
    reconciled = run_reconciliation(session, seeded["account_id"])
    return seeded, matched, reconciled


def test_demo_matches_numbers_from_guide(session):
    seeded, matched, reconciled = run_pipeline(session)

    assert seeded["platform_items"] == 32
    assert seeded["codes"] == 1572
    assert matched["created"] == 14
    assert matched["left_unmatched"] == 4
    assert reconciled["products_checked"] == 14
    assert reconciled["discrepancies_found"] == 22


def test_demo_covers_all_discrepancy_types(session):
    run_pipeline(session)

    types = Counter(d.type for d in session.exec(select(Discrepancy)).all())
    assert set(types) == set(DiscrepancyType)


def test_demo_is_deterministic(session):
    first = run_pipeline(session)
    first_codes = sorted(c.cis for c in session.exec(select(Cis)).all())

    second = run_pipeline(session)
    second_codes = sorted(c.cis for c in session.exec(select(Cis)).all())

    assert first[0]["platform_items"] == second[0]["platform_items"]
    assert first[2]["total_amount"] == second[2]["total_amount"]
    assert first_codes == second_codes


def test_seed_replaces_previous_data(session):
    demo.seed(session)
    demo.seed(session)

    assert len(session.exec(select(Account)).all()) == 1


def test_demo_credentials_are_encrypted(session):
    demo.seed(session)

    credentials = session.exec(select(Credential)).all()
    assert {c.kind.value for c in credentials} == {"wb", "ozon", "gismt"}
    for credential in credentials:
        assert "demo" not in credential.secret_encrypted
        assert "demo" in decrypt(credential.secret_encrypted)
        assert credential.hint.startswith("…")


def test_reset_clears_everything(session):
    run_pipeline(session)

    demo.reset(session)

    for model in (Account, Credential, Product, ProductGtin, PlatformItem, StockSnapshot, OrderRow, Cis, Discrepancy, SyncRun):
        assert session.exec(select(model)).all() == []
