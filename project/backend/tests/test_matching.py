import pytest
from sqlmodel import select

from app.matching import auto_match, barcode_to_gtin, create_product_from_item, link_manually
from app.models import Platform, PlatformItem, Product


@pytest.mark.parametrize(
    ("barcode", "gtin"),
    [
        ("4600000000017", "04600000000017"),
        ("04600000000017", "04600000000017"),
        (" 460-0000 000017 ", "04600000000017"),
        ("123", "00000000000123"),
        ("994600000000017", "94600000000017"),
        ("", "00000000000000"),
    ],
)
def test_barcode_to_gtin(barcode, gtin):
    assert barcode_to_gtin(barcode) == gtin


def test_same_barcode_on_two_platforms_creates_one_product(session, factory, account):
    wb = factory.item(Platform.wb, barcode="4600000000017", offer_code="A", price=1000)
    ozon = factory.item(Platform.ozon, barcode="4600000000017", offer_code="B", price=1200)
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == {"by_barcode": 2, "by_offer_code": 0, "created": 1, "left_unmatched": 0}
    products = session.exec(select(Product)).all()
    assert len(products) == 1
    product = products[0]
    assert product.gtin == "04600000000017"
    assert product.cost_price == 550.0
    session.refresh(wb)
    session.refresh(ozon)
    assert wb.product_id == ozon.product_id == product.id
    assert wb.match_source == ozon.match_source == "barcode"


def test_offer_code_matches_when_barcodes_differ(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000017", offer_code="TSH-100")
    factory.item(Platform.ozon, barcode="4600000000024", offer_code=" tsh-100 ")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["by_barcode"] == 0
    assert stats["by_offer_code"] == 2
    assert stats["created"] == 1
    items = session.exec(select(PlatformItem)).all()
    assert {i.match_source for i in items} == {"offer_code"}
    assert len({i.product_id for i in items}) == 1


def test_item_on_one_platform_stays_unmatched(session, factory, account):
    factory.item(Platform.wb, barcode="4600000000017", offer_code="A")
    factory.item(Platform.wb, barcode="4600000000017", offer_code="B")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats == {"by_barcode": 0, "by_offer_code": 0, "created": 0, "left_unmatched": 2}
    assert session.exec(select(Product)).all() == []


def test_new_item_joins_existing_product(session, factory, account):
    product = factory.product(gtin="04600000000017")
    factory.item(Platform.wb, barcode="4600000000017", offer_code="A", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000017", offer_code="B")
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["created"] == 0
    assert stats["by_barcode"] == 1
    session.refresh(new_item)
    assert new_item.product_id == product.id


def test_new_item_joins_existing_product_by_offer_code(session, factory, account):
    product = factory.product(gtin="04600000000017")
    factory.item(Platform.wb, barcode="4600000000017", offer_code="TSH-100", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000099", offer_code="tsh-100")
    factory.commit()

    stats = auto_match(session, account.id)

    session.refresh(new_item)
    assert new_item.product_id == product.id
    assert new_item.match_source == "offer_code"
    assert stats["created"] == 0


def test_new_item_joins_existing_product_by_barcode_with_spaces(session, factory, account):
    product = factory.product(gtin="04600000000017")
    factory.item(Platform.wb, barcode=" 4600000000017 ", offer_code="A", product=product)
    new_item = factory.item(Platform.ozon, barcode="4600000000017", offer_code="B")
    factory.commit()

    auto_match(session, account.id)

    session.refresh(new_item)
    assert new_item.product_id == product.id


def test_auto_match_ignores_other_accounts(session, factory, account):
    from app.models import Account

    other = Account(name="ООО Чужое", inn="7700000002")
    session.add(other)
    session.flush()
    factory.item(Platform.wb, barcode="4600000000017")
    session.add(
        PlatformItem(
            account_id=other.id,
            platform=Platform.ozon,
            external_id="oz-1",
            offer_code="X",
            barcode="4600000000017",
            name="Чужая карточка",
        )
    )
    factory.commit()

    stats = auto_match(session, account.id)

    assert stats["created"] == 0
    assert stats["left_unmatched"] == 1


def test_link_manually_and_unlink(session, factory):
    product = factory.product()
    item = factory.item()
    factory.commit()

    linked = link_manually(session, item.id, product.id)
    assert linked.product_id == product.id
    assert linked.match_source == "manual"

    unlinked = link_manually(session, item.id, None)
    assert unlinked.product_id is None
    assert unlinked.match_source == ""


def test_link_manually_errors(session, factory):
    item = factory.item()
    factory.commit()

    with pytest.raises(ValueError, match="Карточка не найдена"):
        link_manually(session, 9999, None)
    with pytest.raises(ValueError, match="Товар не найден"):
        link_manually(session, item.id, 9999)


def test_create_product_from_item(session, factory):
    item = factory.item(barcode="4600000000024", name="Худи", price=2000)
    factory.commit()

    product = create_product_from_item(session, item.id)

    assert product.gtin == "04600000000024"
    assert product.name == "Худи"
    assert product.cost_price == 1100.0
    session.refresh(item)
    assert item.product_id == product.id
    assert item.match_source == "manual"


def test_create_product_from_missing_item(session):
    with pytest.raises(ValueError, match="Карточка не найдена"):
        create_product_from_item(session, 9999)
