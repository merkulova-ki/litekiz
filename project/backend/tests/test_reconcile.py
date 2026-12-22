from datetime import timedelta

import pytest
from sqlmodel import select

from app.models import (
    Account,
    CisStatus,
    Discrepancy,
    DiscrepancyStatus,
    DiscrepancyType,
    GtinLimit,
    Platform,
    ProductGtin,
    SyncRun,
)
from app.reconcile import latest_stock_by_product, run_reconciliation

GTIN = "04600000000015"


def discrepancies(session, dtype=None):
    query = select(Discrepancy)
    if dtype is not None:
        query = query.where(Discrepancy.type == dtype)
    return session.exec(query).all()


@pytest.fixture
def product(factory):
    return factory.product(gtin=GTIN, cost_price=100.0)


@pytest.fixture
def wb_item(factory, product):
    return factory.item(Platform.wb, product=product)


@pytest.fixture
def ozon_item(factory, product):
    return factory.item(Platform.ozon, product=product)


def test_balanced_product_has_no_discrepancies(session, factory, account, wb_item):
    factory.stock(wb_item, 10)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()

    result = run_reconciliation(session, account.id)

    assert result["products_checked"] == 1
    assert result["discrepancies_found"] == 0
    assert result["total_amount"] == 0
    assert discrepancies(session) == []


def test_code_without_stock(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session)
    assert len(found) == 1
    assert found[0].type == DiscrepancyType.code_without_stock
    assert found[0].qty == 3
    assert found[0].amount == 300.0
    assert found[0].status == DiscrepancyStatus.new


def test_stock_without_code(session, factory, account, wb_item, ozon_item):
    factory.stock(wb_item, 6)
    factory.stock(ozon_item, 4)
    factory.codes(GTIN, CisStatus.introduced, 8)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session)
    assert [(d.type, d.qty, d.amount) for d in found] == [
        (DiscrepancyType.stock_without_code, 2, 200.0)
    ]


def test_frozen_codes_use_code_price(session, factory, account, wb_item):
    factory.codes(GTIN, CisStatus.emitted, 100)
    factory.codes(GTIN, CisStatus.applied, 50)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session, DiscrepancyType.frozen_codes)
    assert len(found) == 1
    assert found[0].qty == 150
    assert found[0].amount == 91.5


def test_return_not_reintroduced(session, factory, account, wb_item):
    factory.orders(wb_item, 4, is_return=True, days_ago=3)
    factory.codes(GTIN, CisStatus.retired, 5, days_ago=10)
    factory.codes(GTIN, CisStatus.introduced, 1, days_ago=2, reintroduced=True)
    factory.stock(wb_item, 1)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session)
    assert [(d.type, d.qty, d.amount) for d in found] == [
        (DiscrepancyType.return_not_reintroduced, 3, 300.0)
    ]
    assert "оценка по количеству возвратов без кодов – 3 шт." in found[0].comment


def test_new_goods_do_not_hide_returns(session, factory, account, wb_item):
    factory.orders(wb_item, 3, is_return=True, days_ago=3)
    factory.codes(GTIN, CisStatus.retired, 3, days_ago=10)
    factory.codes(GTIN, CisStatus.introduced, 20, days_ago=2)
    factory.stock(wb_item, 20)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session, DiscrepancyType.return_not_reintroduced)
    assert [d.qty for d in found] == [3]


def test_returned_codes_are_counted_exactly(session, factory, account, wb_item):
    lost = factory.codes(GTIN, CisStatus.retired, 2, days_ago=10)
    back = factory.codes(GTIN, CisStatus.introduced, 1, days_ago=2, reintroduced=True)
    factory.codes(GTIN, CisStatus.retired, 6, days_ago=12)
    factory.orders(wb_item, 3, is_return=True, days_ago=3, codes=lost + back)
    factory.stock(wb_item, 1)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session, DiscrepancyType.return_not_reintroduced)
    assert [(d.qty, d.amount) for d in found] == [(2, 200.0)]
    assert "по кодам возвратов – 2 шт." in found[0].comment
    assert "оценка" not in found[0].comment


def test_repeated_return_of_one_code_counts_once(session, factory, account, wb_item):
    lost = factory.codes(GTIN, CisStatus.retired, 1, days_ago=10)
    factory.orders(wb_item, 2, is_return=True, days_ago=3, codes=lost * 2)
    factory.stock(wb_item, 0)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session, DiscrepancyType.return_not_reintroduced)
    assert [d.qty for d in found] == [1]


def test_returned_code_from_other_window_is_ignored(session, factory, account, wb_item):
    old = factory.codes(GTIN, CisStatus.retired, 1, days_ago=50)
    factory.orders(wb_item, 1, is_return=True, days_ago=45, codes=old)
    factory.stock(wb_item, 0)
    factory.commit()

    run_reconciliation(session, account.id)

    assert discrepancies(session, DiscrepancyType.return_not_reintroduced) == []


def test_stock_and_return_overlap_is_counted_once(session, factory, account, wb_item):
    lost = factory.codes(GTIN, CisStatus.retired, 2, days_ago=10)
    factory.codes(GTIN, CisStatus.introduced, 5)
    factory.orders(wb_item, 2, is_return=True, days_ago=3, codes=lost)
    factory.stock(wb_item, 8)
    factory.commit()

    result = run_reconciliation(session, account.id)

    found = {d.type: d for d in discrepancies(session)}
    assert found[DiscrepancyType.return_not_reintroduced].qty == 2
    assert found[DiscrepancyType.stock_without_code].qty == 1
    assert "2 шт. учтены как возвраты" in found[DiscrepancyType.stock_without_code].comment
    assert result["total_amount"] == 300.0


def test_codes_of_every_product_gtin_are_counted(session, factory, account, product, wb_item):
    session.add(ProductGtin(account_id=account.id, product_id=product.id, gtin="04600000000022"))
    factory.stock(wb_item, 10)
    factory.codes(GTIN, CisStatus.introduced, 6)
    factory.codes("04600000000022", CisStatus.introduced, 4)
    factory.commit()

    run_reconciliation(session, account.id)

    assert discrepancies(session) == []


def test_incomplete_stock_data_skips_stock_classes(session, factory, account, wb_item, ozon_item):
    factory.stock(wb_item, 2)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.codes(GTIN, CisStatus.emitted, 3)
    factory.commit()

    result = run_reconciliation(session, account.id)

    assert result["products_without_stock_data"] == 1
    assert {d.type for d in discrepancies(session)} == {DiscrepancyType.frozen_codes}


def test_partial_code_list_skips_stock_classes(session, factory, account, wb_item, ozon_item):
    factory.stock(wb_item, 12)
    factory.stock(ozon_item, 3)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.codes(GTIN, CisStatus.emitted, 3)
    session.add(GtinLimit(account_id=account.id, gtin=GTIN))
    factory.commit()

    result = run_reconciliation(session, account.id)

    assert result["products_with_partial_codes"] == 1
    assert {d.type for d in discrepancies(session)} == {DiscrepancyType.frozen_codes}
    run = session.exec(select(SyncRun)).one()
    assert run.message.endswith("с неполной выгрузкой кодов: 1")


def test_assumed_cost_is_marked(session, factory, account, product, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()

    run_reconciliation(session, account.id)
    assert "условная" in discrepancies(session)[0].comment

    product.cost_source = "manual"
    session.add(product)
    session.commit()
    run_reconciliation(session, account.id)
    assert "условная" not in discrepancies(session)[0].comment


def test_old_returns_and_retirements_are_outside_window(session, factory, account, wb_item):
    factory.orders(wb_item, 4, is_return=True, days_ago=45)
    factory.codes(GTIN, CisStatus.retired, 4, days_ago=45)
    factory.commit()

    run_reconciliation(session, account.id)

    assert discrepancies(session, DiscrepancyType.return_not_reintroduced) == []


def test_sales_are_not_returns(session, factory, account, wb_item):
    factory.orders(wb_item, 5, is_return=False, days_ago=3)
    factory.codes(GTIN, CisStatus.retired, 5, days_ago=3)
    factory.commit()

    run_reconciliation(session, account.id)

    assert discrepancies(session, DiscrepancyType.return_not_reintroduced) == []


def test_only_latest_snapshot_counts(session, factory, account, wb_item):
    factory.stock(wb_item, 50, taken_at=factory.now - timedelta(days=1))
    factory.stock(wb_item, 3, taken_at=factory.now, warehouse="Коледино")
    factory.stock(wb_item, 2, taken_at=factory.now, warehouse="Казань")
    factory.commit()

    assert latest_stock_by_product(session, account.id) == {wb_item.product_id: 5}


def test_stock_sums_across_platforms_and_skips_unmatched(session, factory, account, wb_item, ozon_item):
    factory.stock(wb_item, 3)
    factory.stock(ozon_item, 4)
    lonely = factory.item(Platform.wb, barcode="4600000000022", offer_code="X")
    factory.stock(lonely, 100)
    factory.commit()

    assert latest_stock_by_product(session, account.id) == {wb_item.product_id: 7}


def test_codes_of_other_account_are_ignored(session, factory, account, wb_item):
    other = Account(name="ООО Чужое", inn="7700000002")
    session.add(other)
    session.flush()
    factory.stock(wb_item, 5)
    factory.codes(GTIN, CisStatus.introduced, 5)
    factory.codes(GTIN, CisStatus.introduced, 20, account_id=other.id)
    factory.commit()

    run_reconciliation(session, account.id)

    assert discrepancies(session) == []


def test_amount_is_rounded(session, factory, account):
    product = factory.product(cost_price=33.333)
    item = factory.item(product=product)
    factory.stock(item, 0)
    factory.codes(GTIN, CisStatus.introduced, 3)
    factory.commit()

    result = run_reconciliation(session, account.id)

    assert discrepancies(session)[0].amount == 100.0
    assert result["total_amount"] == 100.0


def test_rerun_does_not_duplicate_new(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()

    run_reconciliation(session, account.id)
    run_reconciliation(session, account.id)

    assert len(discrepancies(session)) == 1


def test_rerun_updates_in_progress_and_keeps_status(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()
    run_reconciliation(session, account.id)
    first = discrepancies(session)[0]
    first.status = DiscrepancyStatus.in_progress
    session.add(first)
    session.commit()
    first_id = first.id

    factory.codes(GTIN, CisStatus.introduced, 2)
    factory.commit()
    result = run_reconciliation(session, account.id)

    found = discrepancies(session)
    assert len(found) == 1
    assert found[0].id == first_id
    assert found[0].status == DiscrepancyStatus.in_progress
    assert found[0].qty == 5
    assert found[0].amount == 500.0
    assert result["discrepancies_found"] == 0


def test_in_progress_is_closed_when_cause_removed(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()
    run_reconciliation(session, account.id)
    first = discrepancies(session)[0]
    first.status = DiscrepancyStatus.in_progress
    session.add(first)
    session.commit()

    factory.stock(wb_item, 10, taken_at=factory.now + timedelta(minutes=1))
    factory.commit()
    result = run_reconciliation(session, account.id)

    session.refresh(first)
    assert first.status == DiscrepancyStatus.resolved
    assert (first.qty, first.amount) == (0, 0.0)
    assert first.comment.startswith("Причина устранена")
    assert result["discrepancies_closed"] == 1
    assert discrepancies(session) == [first]


@pytest.mark.parametrize("closed", [DiscrepancyStatus.resolved, DiscrepancyStatus.ignored])
def test_closed_discrepancy_stays_in_history(session, factory, account, wb_item, closed):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()
    run_reconciliation(session, account.id)
    first = discrepancies(session)[0]
    first.status = closed
    session.add(first)
    session.commit()

    run_reconciliation(session, account.id)
    rows = sorted(discrepancies(session), key=lambda d: d.id)
    assert [(d.status, d.qty) for d in rows] == [(closed, 3), (DiscrepancyStatus.new, 3)]

    factory.stock(wb_item, 10, taken_at=factory.now + timedelta(minutes=1))
    factory.commit()
    run_reconciliation(session, account.id)
    assert [(d.status, d.qty) for d in discrepancies(session)] == [(closed, 3)]


def test_fixed_problem_removes_new_discrepancy(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()
    run_reconciliation(session, account.id)

    factory.stock(wb_item, 10, taken_at=factory.now + timedelta(minutes=1))
    factory.commit()
    run_reconciliation(session, account.id)

    assert discrepancies(session) == []


def test_comments_follow_brand_tone(session, factory, account, wb_item, ozon_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.codes(GTIN, CisStatus.emitted, 5)
    factory.stock(ozon_item, 0)
    factory.orders(ozon_item, 3, is_return=True)
    factory.codes(GTIN, CisStatus.retired, 3, days_ago=3)
    other = factory.product(gtin="04600000000022")
    other_item = factory.item(Platform.wb, barcode="4600000000022", offer_code="X", product=other)
    factory.stock(other_item, 5)
    factory.commit()

    run_reconciliation(session, account.id)

    found = discrepancies(session)
    assert {d.type for d in found} == set(DiscrepancyType)
    for item in found:
        text = item.comment.lower()
        assert "!" not in text
        for word in ("нарушени", "штраф", "срочно"):
            assert word not in text


def test_run_is_logged(session, factory, account, wb_item):
    factory.stock(wb_item, 7)
    factory.codes(GTIN, CisStatus.introduced, 10)
    factory.commit()

    result = run_reconciliation(session, account.id)

    runs = session.exec(select(SyncRun).where(SyncRun.kind == "reconcile")).all()
    assert len(runs) == 1
    assert runs[0].account_id == account.id
    assert runs[0].message == "товаров: 1, новых расхождений: 1, закрыто: 0, без данных об остатках: 0"
    assert set(result) == {
        "products_checked",
        "discrepancies_found",
        "discrepancies_closed",
        "products_without_stock_data",
        "products_with_partial_codes",
        "total_amount",
        "as_of",
        "duration_ms",
    }
