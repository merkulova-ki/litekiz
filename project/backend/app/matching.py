from collections import defaultdict

from sqlmodel import Session, select

from .models import PlatformItem, Product, ProductGtin

COST_SHARE_OF_PRICE = 0.55
GTIN_LENGTHS = (8, 12, 13, 14)
TECHNICAL_PREFIX = "29"
UNLINKED = "unlinked"


def digits_only(barcode: str) -> str:
    return "".join(ch for ch in (barcode or "") if ch.isdigit())


def is_valid_gtin(barcode: str) -> bool:
    digits = (barcode or "").replace(" ", "").replace("-", "")
    if not digits.isdigit() or len(digits) not in GTIN_LENGTHS:
        return False
    body, check = digits[:-1], int(digits[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def is_internal_barcode(barcode: str) -> bool:
    digits = (barcode or "").replace(" ", "").replace("-", "")
    if len(digits) == 14 and digits.startswith("0"):
        digits = digits[1:]
    return len(digits) == 13 and digits.startswith("2") and not digits.startswith(TECHNICAL_PREFIX)


def barcode_problem(barcode: str) -> str:
    if not is_valid_gtin(barcode):
        return "контрольная цифра или длина не соответствуют GTIN"
    if is_internal_barcode(barcode):
        return "штрихкод ограниченного обращения с префиксом 200–289, не GTIN"
    return ""


def barcode_to_gtin(barcode: str) -> str:
    digits = digits_only(barcode)
    return digits.rjust(14, "0")[-14:]


def item_barcodes(item: PlatformItem) -> list[str]:
    values = [item.barcode] + [b for b in (item.extra_barcodes or "").split(",") if b.strip()]
    return [b.strip() for b in values if b and b.strip()]


def item_gtins(item: PlatformItem) -> list[str]:
    result: list[str] = []
    for barcode in item_barcodes(item):
        if not barcode_problem(barcode):
            gtin = barcode_to_gtin(barcode)
            if gtin not in result:
                result.append(gtin)
    return result


def product_gtins(session: Session, product: Product) -> list[str]:
    rows = session.exec(select(ProductGtin.gtin).where(ProductGtin.product_id == product.id)).all()
    values = list(rows)
    if product.gtin and product.gtin not in values:
        values.insert(0, product.gtin)
    return values


def gtin_owners(session: Session, account_id: int) -> dict[str, int]:
    owners: dict[str, int] = {}
    for product in session.exec(select(Product).where(Product.account_id == account_id)).all():
        if product.gtin:
            owners.setdefault(product.gtin, product.id)
    for row in session.exec(select(ProductGtin).where(ProductGtin.account_id == account_id)).all():
        owners.setdefault(row.gtin, row.product_id)
    return owners


def attach_gtins(session: Session, product: Product, gtins: list[str], owners: dict[str, int]) -> None:
    known = set(product_gtins(session, product))
    for gtin in gtins:
        if gtin in known:
            continue
        session.add(ProductGtin(account_id=product.account_id, product_id=product.id, gtin=gtin))
        owners[gtin] = product.id
        known.add(gtin)
    if not product.gtin and gtins:
        product.gtin = gtins[0]
        session.add(product)


def _new_product(session: Session, items: list[PlatformItem], gtins: list[str], owners: dict[str, int]) -> Product:
    sample = items[0]
    price = next((i.price for i in items if i.price and i.price > 0), 0.0)
    product = Product(
        account_id=sample.account_id,
        gtin=gtins[0] if gtins else "",
        name=sample.name,
        cost_price=round(price * COST_SHARE_OF_PRICE, 2),
        cost_source="assumed",
    )
    session.add(product)
    session.flush()
    owners[product.gtin] = product.id
    attach_gtins(session, product, gtins, owners)
    return product


def _link(session: Session, items: list[PlatformItem], product: Product, source: str, owners: dict[str, int]) -> None:
    if product.cost_source == "assumed" and product.cost_price <= 0:
        price = next((i.price for i in items if i.price and i.price > 0), 0.0)
        if price:
            product.cost_price = round(price * COST_SHARE_OF_PRICE, 2)
            session.add(product)
    gtins: list[str] = []
    for item in items:
        item.product_id = product.id
        item.match_source = source
        item.match_note = ""
        session.add(item)
        for gtin in item_gtins(item):
            if gtin not in gtins:
                gtins.append(gtin)
    attach_gtins(session, product, gtins, owners)


def _components(items: list[PlatformItem]) -> list[list[PlatformItem]]:
    parent = list(range(len(items)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first_by_gtin: dict[str, int] = {}
    for index, item in enumerate(items):
        for gtin in item_gtins(item):
            if gtin in first_by_gtin:
                parent[find(index)] = find(first_by_gtin[gtin])
            else:
                first_by_gtin[gtin] = index

    groups: dict[int, list[PlatformItem]] = defaultdict(list)
    for index, item in enumerate(items):
        if item_gtins(item):
            groups[find(index)].append(item)
    return list(groups.values())


def _offer_index(session: Session, account_id: int) -> dict[str, set[int]]:
    index: dict[str, set[int]] = defaultdict(set)
    linked = session.exec(
        select(PlatformItem).where(PlatformItem.account_id == account_id, PlatformItem.product_id.is_not(None))
    ).all()
    for item in linked:
        key = (item.offer_code or "").strip().lower()
        if key:
            index[key].add(item.product_id)
    return index


def auto_match(session: Session, account_id: int) -> dict:
    stats = {"by_barcode": 0, "by_offer_code": 0, "created": 0, "ambiguous": 0, "invalid_barcode": 0, "left_unmatched": 0}
    owners = gtin_owners(session, account_id)

    platforms = session.exec(
        select(PlatformItem.platform).where(PlatformItem.account_id == account_id).distinct()
    ).all()
    single = len(platforms) == 1

    pending = session.exec(
        select(PlatformItem).where(
            PlatformItem.account_id == account_id,
            PlatformItem.product_id.is_(None),
            PlatformItem.match_source != UNLINKED,
        )
    ).all()
    for item in pending:
        item.match_note = ""

    for group in _components(pending):
        existing = {owners[g] for item in group for g in item_gtins(item) if g in owners}
        if len(existing) > 1:
            for item in group:
                item.match_note = "Штрихкоды карточки относятся к разным товарам справочника"
                session.add(item)
            stats["ambiguous"] += len(group)
            continue
        if existing:
            product = session.get(Product, existing.pop())
        elif single or len({i.platform for i in group}) >= 2:
            gtins = []
            for item in group:
                gtins += [g for g in item_gtins(item) if g not in gtins]
            product = _new_product(session, group, gtins, owners)
            stats["created"] += 1
        else:
            continue
        _link(session, group, product, "barcode", owners)
        stats["by_barcode"] += len(group)
    session.flush()

    offer_index = _offer_index(session, account_id)
    remaining = [i for i in pending if i.product_id is None and not i.match_note]
    by_offer: dict[str, list[PlatformItem]] = defaultdict(list)
    for item in remaining:
        key = (item.offer_code or "").strip().lower()
        if key:
            by_offer[key].append(item)

    for key, group in by_offer.items():
        group_platforms = [i.platform for i in group]
        known = offer_index.get(key, set())
        if len(group_platforms) != len(set(group_platforms)) or len(known) > 1:
            for item in group:
                item.match_note = f"Артикул «{group[0].offer_code}» неоднозначен: несколько карточек или товаров"
                session.add(item)
            stats["ambiguous"] += len(group)
            continue
        gtins: list[str] = []
        for item in group:
            gtins += [g for g in item_gtins(item) if g not in gtins]
        conflict = {owners[g] for g in gtins if g in owners} - known
        if conflict:
            for item in group:
                item.match_note = "Штрихкод карточки уже принадлежит другому товару справочника"
                session.add(item)
            stats["ambiguous"] += len(group)
            continue
        if known:
            product = session.get(Product, next(iter(known)))
        elif (single or len(set(group_platforms)) >= 2) and gtins:
            product = _new_product(session, group, gtins, owners)
            stats["created"] += 1
        else:
            continue
        _link(session, group, product, "offer_code", owners)
        offer_index[key].add(product.id)
        stats["by_offer_code"] += len(group)

    for item in pending:
        if item.product_id is None and not item_gtins(item):
            problem = barcode_problem(item.barcode) if item.barcode else "штрихкод не указан"
            item.match_note = item.match_note or f"Штрихкод не используется для сопоставления: {problem}"
            stats["invalid_barcode"] += 1
            session.add(item)
        elif item.product_id is None and not item.match_note:
            item.match_note = "Карточка найдена только на одной площадке: товар создаётся из неё вручную"
            session.add(item)

    session.commit()
    stats["left_unmatched"] = len([i for i in pending if i.product_id is None])
    return stats


def link_manually(session: Session, item_id: int, product_id: int | None) -> PlatformItem:
    item = session.get(PlatformItem, item_id)
    if item is None:
        raise ValueError("Карточка не найдена")
    if product_id is not None:
        product = session.get(Product, product_id)
        if product is None or product.account_id != item.account_id:
            raise ValueError("Товар не найден")
        owners = gtin_owners(session, item.account_id)
        foreign = [g for g in item_gtins(item) if owners.get(g, product.id) != product.id]
        if foreign:
            raise ValueError("Штрихкод карточки уже принадлежит другому товару")
        _link(session, [item], product, "manual", owners)
    else:
        if item.product_id is not None:
            _release_gtins(session, item)
        item.product_id = None
        item.match_source = UNLINKED
        item.match_note = "Карточка отвязана вручную и в автосопоставление не входит"
        session.add(item)
    session.commit()
    session.refresh(item)
    return item


def _release_gtins(session: Session, item: PlatformItem) -> None:
    product = session.get(Product, item.product_id)
    if product is None:
        return
    others = session.exec(
        select(PlatformItem).where(PlatformItem.product_id == product.id, PlatformItem.id != item.id)
    ).all()
    kept = {g for other in others for g in item_gtins(other)}
    released = [g for g in item_gtins(item) if g not in kept]
    if not released:
        return
    remaining = []
    for row in session.exec(select(ProductGtin).where(ProductGtin.product_id == product.id)).all():
        if row.gtin in released:
            session.delete(row)
        else:
            remaining.append(row.gtin)
    if product.gtin in released:
        product.gtin = remaining[0] if remaining else ""
        session.add(product)


def create_product_from_item(session: Session, item_id: int) -> Product:
    item = session.get(PlatformItem, item_id)
    if item is None:
        raise ValueError("Карточка не найдена")
    gtins = item_gtins(item)
    if not gtins:
        raise ValueError("У карточки нет корректного штрихкода GTIN")
    owners = gtin_owners(session, item.account_id)
    if any(g in owners for g in gtins):
        raise ValueError("Штрихкод карточки уже принадлежит другому товару")
    product = _new_product(session, [item], gtins, owners)
    _link(session, [item], product, "manual", owners)
    session.commit()
    session.refresh(product)
    return product


def set_cost(session: Session, product_id: int, cost: float, source: str = "manual") -> Product:
    product = session.get(Product, product_id)
    if product is None:
        raise ValueError("Товар не найден")
    if cost < 0:
        raise ValueError("Себестоимость не может быть отрицательной")
    product.cost_price = round(cost, 2)
    product.cost_source = source
    session.add(product)
    session.commit()
    session.refresh(product)
    return product


def import_costs(session: Session, account_id: int, text: str) -> dict:
    stats = {"updated": 0, "not_found": 0, "bad_rows": 0}
    products = session.exec(select(Product).where(Product.account_id == account_id)).all()
    by_gtin: dict[str, Product] = {}
    for product in products:
        for gtin in product_gtins(session, product):
            by_gtin.setdefault(gtin, product)
    by_offer: dict[str, set[int]] = _offer_index(session, account_id)
    by_id = {p.id: p for p in products}

    for line_no, raw in enumerate(text.splitlines()):
        line = raw.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.replace("\t", ";").split(";")]
        if len(parts) < 2:
            stats["bad_rows"] += 1
            continue
        key, value = parts[0], parts[1].replace(" ", "").replace(",", ".")
        try:
            cost = float(value)
        except ValueError:
            if line_no == 0:
                continue
            stats["bad_rows"] += 1
            continue
        product = None
        if digits_only(key) == key and key:
            product = by_gtin.get(barcode_to_gtin(key))
        if product is None:
            ids = by_offer.get(key.lower(), set())
            if len(ids) == 1:
                product = by_id.get(next(iter(ids)))
        if product is None or cost < 0:
            stats["not_found" if product is None else "bad_rows"] += 1
            continue
        product.cost_price = round(cost, 2)
        product.cost_source = "import"
        session.add(product)
        stats["updated"] += 1
    session.commit()
    return stats
