import pytest
from sqlmodel import select

from app.matching import (
    auto_match,
    barcode_problem,
    barcode_to_gtin,
    create_product_from_item,
    import_costs,
    is_valid_gtin,
    link_manually,
    product_gtins,
    set_cost,
)
from app.collectors.rows import ItemRow
from app.collectors.store import save_items
from app.models import Platform, PlatformItem, Product, ProductGtin

EMPTY_STATS = {
    "by_barcode": 0,
    "by_offer_code": 0,
    "created": 0,
    "ambiguous": 0,
    "invalid_barcode": 0,
    "left_unmatched": 0,
}


def stats_with(**values):
    return {**EMPTY_STATS, **values}


@pytest.mark.parametrize(
    ("barcode", "gtin"),
    [
        ("4600000000015", "04600000000015"),
        ("04600000000015", "04600000000015"),
        (" 460-0000 000015 ", "04600000000015"),
        ("123", "00000000000123"),
        ("994600000000015", "94600000000015"),
        ("", "00000000000000"),
    ],
)
def test_barcode_to_gtin(barcode, gtin):
    assert barcode_to_gtin(barcode) == gtin


@pytest.mark.parametrize(
    ("barcode", "valid"),
    [
        ("4600000000015", True),
        ("04600000000015", True),
        ("4600000000017", False),
        ("96385074", True),
        ("036000291452", True),
        ("460000000001", False),
        ("46000000000A5", False),
        ("", False),
    ],
)
def test_gtin_check_digit(barcode, valid):
    assert is_valid_gtin(barcode) is valid


def test_internal_barcode_is_not_gtin():
    assert is_valid_gtin("2000000000008")
    assert "200–289" in barcode_problem("2000000000008")
    assert "200–289" in barcode_problem("02000000000008")
    assert barcode_problem("4600000000015") == ""


def test_technical_gtin_of_national_catalog_is_used():
    assert barcode_problem("2900000000018") == ""
    assert barcode_problem("02900000000018") == ""
    assert barcode_to_gtin("2900000000018") == "02900000000018"


def test_same_barcode_on_two_platforms_creates_one_product(session, factory, account):
    wb = factory.item(Platform.wb, barcode="4600000000015", offer_code="A", price=1000)
    ozon = factory.item(Platform.ozon, barcode="4600000000015", offer_code="B", price=1200)
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(by_barcode=2, created=1)
    products = session.exec(select(Product)).all()
    assert len(products) == 1
    product = products[0]
    assert product.gtin == "04600000000015"
    assert product.cost_price == 550.0
    assert product.cost_source == "assumed"
    session.refresh(wb)
    session.refresh(ozon)
    assert wb.product_id == ozon.product_id == product.id
    assert wb.match_source == ozon.match_source == "barcode"


def test_offer_code_matches_when_barcodes_differ(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100")
    factory.item(Platform.ozon, barcode="4600000000022", offer_code=" tsh-100 ")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["by_barcode"] == 0
    assert stats["by_offer_code"] == 2
    assert stats["created"] == 1
    items = session.exec(select(PlatformItem)).all()
    assert {i.match_source for i in items} == {"offer_code"}
    assert len({i.product_id for i in items}) == 1


def test_offer_code_match_keeps_every_gtin(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100")
    factory.item(Platform.ozon, barcode="4600000000022", offer_code="TSH-100")
    factory.commit()

    auto_match(session, account.id)

    product = session.exec(select(Product)).one()
    assert product_gtins(session, product) == ["04600000000015", "04600000000022"]


def test_item_on_one_platform_stays_unmatched(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="B")
    factory.item(Platform.ozon, barcode="4600000000022", offer_code="C")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(left_unmatched=3)
    assert session.exec(select(Product)).all() == []
    notes = {i.match_note for i in session.exec(select(PlatformItem)).all()}
    assert notes == {"Карточка найдена только на одной площадке: товар создаётся из неё вручную"}


def test_account_with_one_platform_gets_products(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A", price=1000)
    factory.item(Platform.wb, barcode="4600000000022", offer_code="B", price=2000)
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(by_barcode=2, created=2)
    assert sorted(p.cost_price for p in session.exec(select(Product)).all()) == [550.0, 1100.0]


def test_new_product_cost_uses_card_with_price(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A", price=0)
    factory.item(Platform.ozon, barcode="4600000000015", offer_code="A", price=1000)
    factory.commit()

    auto_match(session, account.id)

    product = session.exec(select(Product)).one()
    assert product.cost_price == 550.0
    assert product.cost_source == "assumed"


def test_assumed_cost_is_filled_when_priced_card_joins_later(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A", price=0)
    factory.commit()
    auto_match(session, account.id)
    product = session.exec(select(Product)).one()
    assert product.cost_price == 0

    factory.item(Platform.ozon, barcode="4600000000015", offer_code="A", price=1000)
    factory.commit()
    auto_match(session, account.id)

    session.refresh(product)
    assert product.cost_price == 550.0


def test_ambiguous_offer_code_is_not_matched(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100")
    factory.item(Platform.wb, barcode="4600000000022", offer_code="TSH-100")
    factory.item(Platform.ozon, barcode="4600000000039", offer_code="TSH-100")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(ambiguous=3, left_unmatched=3)
    assert session.exec(select(Product)).all() == []
    notes = {i.match_note for i in session.exec(select(PlatformItem)).all()}
    assert len(notes) == 1
    assert "неоднозначен" in notes.pop()


def test_offer_code_of_two_products_is_ambiguous(session, factory, account):
    first = factory.product(gtin="04600000000015")
    second = factory.product(gtin="04600000000022")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100", product=first)
    factory.item(Platform.ozon, barcode="4600000000022", offer_code="TSH-100", product=second)
    newcomer = factory.item(Platform.ozon, barcode="4600000000039", offer_code="tsh-100")
    factory.commit()

    stats = auto_match(session, account.id)

    session.refresh(newcomer)
    assert newcomer.product_id is None
    assert stats["ambiguous"] == 1


def test_barcodes_of_two_products_in_one_card_are_ambiguous(session, factory, account):
    first = factory.product(gtin="04600000000015")
    second = factory.product(gtin="04600000000022")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100", product=first)
    factory.item(Platform.wb, barcode="4600000000022", offer_code="HOD-7", product=second)
    mixed = factory.item(Platform.ozon, barcode="4600000000015", offer_code="TSH-100", extra_barcodes="4600000000022")
    factory.commit()

    stats = auto_match(session, account.id)

    session.refresh(mixed)
    assert mixed.product_id is None
    assert stats["ambiguous"] == 1
    assert "разным товарам" in mixed.match_note


def test_extra_barcodes_link_cards(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A", extra_barcodes="4600000000022")
    factory.item(Platform.ozon, barcode="4600000000022", offer_code="B")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(by_barcode=2, created=1)
    product = session.exec(select(Product)).one()
    assert set(product_gtins(session, product)) == {"04600000000015", "04600000000022"}


def test_invalid_barcode_is_not_used(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000017", offer_code="A")
    factory.item(Platform.ozon, barcode="4600000000017", offer_code="B")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == stats_with(invalid_barcode=2, left_unmatched=2)
    assert session.exec(select(Product)).all() == []
    note = session.exec(select(PlatformItem)).first().match_note
    assert "контрольная цифра" in note


def test_invalid_barcode_still_matches_by_offer_code_without_gtin(session, factory, account):
    product = factory.product(gtin="04600000000015")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100", product=product)
    newcomer = factory.item(Platform.ozon, barcode="123", offer_code="TSH-100")
    factory.commit()

    stats = auto_match(session, account.id)

    session.refresh(newcomer)
    assert newcomer.product_id == product.id
    assert stats["by_offer_code"] == 1
    assert product_gtins(session, product) == ["04600000000015"]


def test_new_item_joins_existing_product(session, factory, account):
    product = factory.product(gtin="04600000000015")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="A", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000015", offer_code="B")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["created"] == 0
    assert stats["by_barcode"] == 1
    session.refresh(new_item)
    assert new_item.product_id == product.id


def test_new_item_joins_existing_product_by_offer_code(session, factory, account):
    product = factory.product(gtin="04600000000015")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000091", offer_code="tsh-100")
    factory.commit()

    stats = auto_match(session, account.id)

    session.refresh(new_item)
    assert new_item.product_id == product.id
    assert new_item.match_source == "offer_code"
    assert stats["created"] == 0
    assert "04600000000091" in product_gtins(session, product)


def test_new_item_joins_existing_product_by_barcode_with_spaces(session, factory, account):
    product = factory.product(gtin="04600000000015")
    factory.item(Platform.wb, barcode=" 4600000000015 ", offer_code="A", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000015", offer_code="B")
    factory.commit()

    auto_match(session, account.id)

    session.refresh(new_item)
    assert new_item.product_id == product.id


def test_auto_match_ignores_other_accounts(session, factory, account):
    from app.models import Account

    other = Account(name="ООО Чужое", inn="7700000002")
    session.add(other)
    session.flush()
    factory.item(Platform.wb, barcode="4600000000015")
    session.add(
        PlatformItem(
            account_id=other.id,
            platform=Platform.ozon,
            external_id="oz-1",
            offer_code="X",
            barcode="4600000000015",
            name="Чужая карточка",
        )
    )
    factory.commit()

    factory.item(Platform.ozon, barcode="4600000000022", offer_code="Y")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["created"] == 0
    assert stats["left_unmatched"] == 2


def test_link_manually_and_unlink(session, factory):
    product = factory.product()
    item = factory.item()
    factory.commit()

    linked = link_manually(session, item.id, product.id)
    assert linked.product_id == product.id
    assert linked.match_source == "manual"

    unlinked = link_manually(session, item.id, None)
    assert unlinked.product_id is None
    assert unlinked.match_source == "unlinked"


def test_unlink_releases_gtin_of_wrong_offer_match(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000015", offer_code="B-2")
    wrong = factory.item(Platform.ozon, barcode="4600000000022", offer_code="B-2")
    factory.item(Platform.ozon, barcode="4600000000039", offer_code="C")
    factory.commit()
    auto_match(session, account.id)
    product = session.get(Product, wrong.product_id)
    assert product_gtins(session, product) == ["04600000000015", "04600000000022"]

    link_manually(session, wrong.id, None)

    assert product_gtins(session, product) == ["04600000000015"]
    other = create_product_from_item(session, wrong.id)
    assert other.id != product.id
    link_manually(session, wrong.id, None)
    stats = auto_match(session, account.id)
    session.refresh(wrong)
    assert wrong.product_id is None
    assert stats["by_offer_code"] == 0

    save_items(session, account.id, Platform.ozon, [
        ItemRow(external_id=wrong.external_id, offer_code="B-2", name=wrong.name, price=0, barcodes=["4600000000046"])
    ])
    session.refresh(wrong)
    assert wrong.match_source == ""


def test_link_manually_rejects_foreign_gtin(session, factory):
    owner = factory.product(gtin="04600000000015")
    other = factory.product(gtin="04600000000022")
    item = factory.item(barcode="4600000000015")
    factory.commit()

    with pytest.raises(ValueError, match="другому товару"):
        link_manually(session, item.id, other.id)
    assert link_manually(session, item.id, owner.id).product_id == owner.id


def test_link_manually_errors(session, factory):
    item = factory.item()
    factory.commit()

    with pytest.raises(ValueError, match="Карточка не найдена"):
        link_manually(session, 9999, None)
    with pytest.raises(ValueError, match="Товар не найден"):
        link_manually(session, item.id, 9999)


def test_create_product_from_item(session, factory):
    item = factory.item(barcode="4600000000022", name="Худи", price=2000)
    factory.commit()

    product = create_product_from_item(session, item.id)

    assert product.gtin == "04600000000022"
    assert product.name == "Худи"
    assert product.cost_price == 1100.0
    session.refresh(item)
    assert item.product_id == product.id
    assert item.match_source == "manual"
    assert session.exec(select(ProductGtin)).all() == []


def test_create_product_from_item_with_bad_barcode(session, factory):
    item = factory.item(barcode="4600000000017")
    factory.commit()

    with pytest.raises(ValueError, match="корректного штрихкода"):
        create_product_from_item(session, item.id)


def test_create_product_from_missing_item(session):
    with pytest.raises(ValueError, match="Карточка не найдена"):
        create_product_from_item(session, 9999)


def test_set_cost_marks_manual(session, factory):
    product = factory.product(cost_price=550.0)
    factory.commit()

    updated = set_cost(session, product.id, 410.5)

    assert updated.cost_price == 410.5
    assert updated.cost_source == "manual"
    with pytest.raises(ValueError):
        set_cost(session, product.id, -1)


def test_import_costs_by_gtin_and_offer_code(session, factory, account):
    first = factory.product(gtin="04600000000015")
    second = factory.product(gtin="04600000000022")
    factory.item(Platform.wb, barcode="4600000000015", offer_code="TSH-100", product=first)
    factory.item(Platform.wb, barcode="4600000000022", offer_code="HOD-7", product=second)
    factory.commit()

    stats = import_costs(
        session,
        account.id,
        "код;себестоимость\n4600000000015;400,50\nhod-7;1 250\nXXX-1;10\n4600000000022;abc\n",
    )

    assert stats == {"updated": 2, "not_found": 1, "bad_rows": 1}
    session.refresh(first)
    session.refresh(second)
    assert (first.cost_price, first.cost_source) == (400.5, "import")
    assert (second.cost_price, second.cost_source) == (1250.0, "import")
