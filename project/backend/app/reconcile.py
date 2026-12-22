from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import Session, select

from .config import get_settings
from .models import (
    ALL_GTINS,
    Cis,
    CisStatus,
    Discrepancy,
    DiscrepancyStatus,
    DiscrepancyType,
    GtinLimit,
    OrderRow,
    PlatformItem,
    Product,
    ProductGtin,
    StockSnapshot,
    SyncRun,
)

RETURN_WINDOW_DAYS = 30

TYPE_TITLES = {
    DiscrepancyType.code_without_stock: "Код в обороте, товара на складах нет",
    DiscrepancyType.stock_without_code: "Товар на складе есть, кодов не хватает",
    DiscrepancyType.frozen_codes: "Коды заказаны, но не введены в оборот",
    DiscrepancyType.return_not_reintroduced: "Возврат без повторного ввода в оборот",
}


@dataclass
class CodeState:
    status: CisStatus
    changed_at: datetime
    reintroduced_at: datetime | None


@dataclass
class ProductCodes:
    introduced: int = 0
    frozen: int = 0
    retired_recent: set[str] = field(default_factory=set)
    reintroduced_recent: set[str] = field(default_factory=set)


def stock_state(session: Session, account_id: int) -> tuple[dict[int, int], set[int]]:
    items = session.exec(
        select(PlatformItem.id, PlatformItem.product_id).where(
            PlatformItem.account_id == account_id,
            PlatformItem.product_id.is_not(None),
        )
    ).all()
    product_of = {item_id: product_id for item_id, product_id in items}

    rows = session.exec(
        select(StockSnapshot.platform_item_id, StockSnapshot.taken_at, StockSnapshot.qty).where(
            StockSnapshot.account_id == account_id
        )
    ).all()
    last_time: dict[int, datetime] = {}
    for item_id, taken_at, _ in rows:
        if item_id in product_of and (item_id not in last_time or taken_at > last_time[item_id]):
            last_time[item_id] = taken_at

    totals: dict[int, int] = defaultdict(int)
    for item_id, taken_at, qty in rows:
        if last_time.get(item_id) == taken_at:
            totals[product_of[item_id]] += qty

    incomplete = {product_of[item_id] for item_id in product_of if item_id not in last_time}
    return dict(totals), incomplete


def latest_stock_by_product(session: Session, account_id: int) -> dict[int, int]:
    return stock_state(session, account_id)[0]


def gtins_by_product(session: Session, account_id: int) -> dict[int, list[str]]:
    result: dict[int, list[str]] = defaultdict(list)
    for product_id, gtin in session.exec(
        select(Product.id, Product.gtin).where(Product.account_id == account_id)
    ).all():
        if gtin:
            result[product_id].append(gtin)
    for product_id, gtin in session.exec(
        select(ProductGtin.product_id, ProductGtin.gtin).where(ProductGtin.account_id == account_id)
    ).all():
        if gtin not in result[product_id]:
            result[product_id].append(gtin)
    return result


def load_codes(session: Session, account_id: int) -> tuple[dict[str, list[tuple[str, CodeState]]], dict[str, CodeState]]:
    by_gtin: dict[str, list[tuple[str, CodeState]]] = defaultdict(list)
    by_code: dict[str, CodeState] = {}
    for cis, gtin, status, changed_at, reintroduced_at in session.exec(
        select(Cis.cis, Cis.gtin, Cis.status, Cis.status_changed_at, Cis.reintroduced_at).where(
            Cis.account_id == account_id
        )
    ).all():
        state = CodeState(CisStatus(status), changed_at, reintroduced_at)
        by_gtin[gtin].append((cis, state))
        by_code[cis] = state
    return by_gtin, by_code


def codes_by_gtin(session: Session, account_id: int) -> dict[str, dict[str, list[Cis]]]:
    codes = session.exec(select(Cis).where(Cis.account_id == account_id)).all()
    grouped: dict[str, dict[str, list[Cis]]] = defaultdict(lambda: defaultdict(list))
    for code in codes:
        grouped[code.gtin][code.status].append(code)
    return grouped


def returns_by_product(session: Session, account_id: int, since: datetime) -> dict[int, tuple[set[str], int]]:
    product_of = dict(
        session.exec(
            select(PlatformItem.id, PlatformItem.product_id).where(
                PlatformItem.account_id == account_id,
                PlatformItem.product_id.is_not(None),
            )
        ).all()
    )
    rows = session.exec(
        select(OrderRow.platform_item_id, OrderRow.qty, OrderRow.cis).where(
            OrderRow.account_id == account_id,
            OrderRow.is_return == True,  # noqa: E712
            OrderRow.happened_at >= since,
        )
    ).all()
    result: dict[int, tuple[set[str], int]] = {}
    for item_id, qty, cis in rows:
        product_id = product_of.get(item_id)
        if product_id is None:
            continue
        codes, unknown = result.get(product_id, (set(), 0))
        if cis:
            codes.add(cis)
        else:
            unknown += qty
        result[product_id] = (codes, unknown)
    return result


def summarize_codes(gtins: list[str], by_gtin: dict, since: datetime) -> ProductCodes:
    summary = ProductCodes()
    for gtin in gtins:
        for cis, state in by_gtin.get(gtin, []):
            if state.status == CisStatus.introduced:
                summary.introduced += 1
                if state.reintroduced_at and state.reintroduced_at >= since:
                    summary.reintroduced_recent.add(cis)
            elif state.status in (CisStatus.emitted, CisStatus.applied):
                summary.frozen += 1
            elif state.status == CisStatus.retired and state.changed_at >= since:
                summary.retired_recent.add(cis)
    return summary


def returns_not_back(
    returned_codes: set[str], unknown_qty: int, codes: ProductCodes, by_code: dict[str, CodeState]
) -> tuple[int, int]:
    exact = 0
    unmatched_codes = 0
    for cis in returned_codes:
        state = by_code.get(cis)
        if state is None:
            unmatched_codes += 1
        elif state.status == CisStatus.retired:
            exact += 1
    retired = len(codes.retired_recent - returned_codes)
    reintroduced = len(codes.reintroduced_recent - returned_codes)
    estimate = max(min(unknown_qty + unmatched_codes, retired) - reintroduced, 0)
    return exact, estimate


def cost_note(product: Product) -> str:
    if product.cost_price <= 0:
        return " Себестоимость не указана, оценка 0 руб."
    if product.cost_source == "assumed":
        return " Себестоимость условная: 55 % цены карточки."
    return ""


def partial_code_products(session: Session, account_id: int, gtins_of: dict[int, list[str]]) -> set[int]:
    limited = set(session.exec(select(GtinLimit.gtin).where(GtinLimit.account_id == account_id)).all())
    if not limited:
        return set()
    if ALL_GTINS in limited:
        return set(gtins_of)
    return {product_id for product_id, gtins in gtins_of.items() if limited.intersection(gtins)}


def run_reconciliation(session: Session, account_id: int) -> dict:
    started = datetime.utcnow()
    settings = get_settings()
    since = started - timedelta(days=RETURN_WINDOW_DAYS)

    stock, incomplete = stock_state(session, account_id)
    by_gtin, by_code = load_codes(session, account_id)
    gtins_of = gtins_by_product(session, account_id)
    returns = returns_by_product(session, account_id, since)
    partial = partial_code_products(session, account_id, gtins_of)

    products = session.exec(select(Product).where(Product.account_id == account_id)).all()

    for old in session.exec(
        select(Discrepancy).where(
            Discrepancy.account_id == account_id,
            Discrepancy.status == DiscrepancyStatus.new,
        )
    ).all():
        session.delete(old)
    session.flush()

    in_progress = {
        (d.type, d.product_id): d
        for d in session.exec(
            select(Discrepancy).where(
                Discrepancy.account_id == account_id,
                Discrepancy.status == DiscrepancyStatus.in_progress,
            )
        ).all()
    }

    found: list[Discrepancy] = []
    closed: list[Discrepancy] = []

    def add(product: Product, dtype: DiscrepancyType, qty: int, price: float, comment: str) -> None:
        existing = in_progress.get((dtype, product.id))
        if qty <= 0:
            if existing is not None:
                existing.status = DiscrepancyStatus.resolved
                existing.qty = 0
                existing.amount = 0.0
                existing.comment = (
                    f"Причина устранена: сверка {started:%d.%m.%Y %H:%M} расхождения не нашла. " + existing.comment
                )[:1000]
                existing.detected_at = started
                session.add(existing)
                closed.append(existing)
            return
        amount = round(qty * price, 2)
        if existing is not None:
            existing.qty = qty
            existing.amount = amount
            existing.comment = comment
            existing.detected_at = started
            session.add(existing)
            return
        item = Discrepancy(
            account_id=account_id,
            product_id=product.id,
            type=dtype,
            qty=qty,
            amount=amount,
            comment=comment,
            detected_at=started,
        )
        session.add(item)
        found.append(item)

    for product in products:
        codes = summarize_codes(gtins_of.get(product.id, []), by_gtin, since)
        returned_codes, unknown_qty = returns.get(product.id, (set(), 0))
        exact, estimate = returns_not_back(returned_codes, unknown_qty, codes, by_code)
        not_back = exact + estimate
        note = cost_note(product)

        if product.id not in incomplete and product.id not in partial:
            on_stock = stock.get(product.id, 0)
            add(
                product,
                DiscrepancyType.code_without_stock,
                codes.introduced - on_stock,
                product.cost_price,
                f"В обороте {codes.introduced} кодов, на складах {on_stock} шт. "
                "Вероятно, товар продан, а код не выведен из оборота." + note,
            )
            surplus = on_stock - codes.introduced
            overlap = min(max(surplus, 0), not_back)
            add(
                product,
                DiscrepancyType.stock_without_code,
                surplus - overlap,
                product.cost_price,
                f"На складах {on_stock} шт., в обороте {codes.introduced} кодов"
                + (f"; ещё {overlap} шт. учтены как возвраты без повторного ввода" if overlap else "")
                + ". Часть товара нельзя отгрузить без кодов." + note,
            )

        add(
            product,
            DiscrepancyType.frozen_codes,
            codes.frozen,
            settings.code_price,
            f"{codes.frozen} кодов заказано, но не введено в оборот. "
            f"Оценка по цене кода {settings.code_price} руб.",
        )

        parts = []
        if exact:
            parts.append(f"по кодам возвратов – {exact} шт.")
        if estimate:
            parts.append(f"оценка по количеству возвратов без кодов – {estimate} шт.")
        add(
            product,
            DiscrepancyType.return_not_reintroduced,
            not_back,
            product.cost_price,
            f"За {RETURN_WINDOW_DAYS} дней возвращено {len(returned_codes) + unknown_qty} шт.; "
            f"не введены в оборот повторно: {'; '.join(parts) or '0 шт.'} "
            "Товар нельзя продать повторно, пока код не введён." + note,
        )

    duration_ms = int((datetime.utcnow() - started).total_seconds() * 1000)
    run = SyncRun(
        account_id=account_id,
        kind="reconcile",
        message=(
            f"товаров: {len(products)}, новых расхождений: {len(found)}, закрыто: {len(closed)}, "
            f"без данных об остатках: {len(incomplete)}"
            + (f", с неполной выгрузкой кодов: {len(partial)}" if partial else "")
        ),
        duration_ms=duration_ms,
    )
    session.add(run)
    session.commit()

    return {
        "products_checked": len(products),
        "discrepancies_found": len(found),
        "discrepancies_closed": len(closed),
        "products_without_stock_data": len(incomplete),
        "products_with_partial_codes": len(partial),
        "total_amount": round(sum(d.amount for d in found), 2),
        "as_of": started.isoformat(timespec="seconds"),
        "duration_ms": duration_ms,
    }
