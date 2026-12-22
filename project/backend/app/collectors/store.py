from datetime import datetime

from sqlmodel import Session, select

from ..matching import UNLINKED
from ..models import Cis, CisStatus, OrderRow, Platform, PlatformItem, StockSnapshot
from .rows import CodeRow, ItemRow, ReturnRow, StockReport

KNOWN_STATUSES = {status.value: status for status in CisStatus}


def save_items(session: Session, account_id: int, platform: Platform, rows: list[ItemRow]) -> dict:
    existing = {
        item.external_id: item
        for item in session.exec(
            select(PlatformItem).where(PlatformItem.account_id == account_id, PlatformItem.platform == platform)
        ).all()
    }
    stats = {"created": 0, "updated": 0}
    now = datetime.utcnow()
    for row in rows:
        barcode = row.barcodes[0] if row.barcodes else ""
        extra = ",".join(row.barcodes[1:])
        item = existing.get(row.external_id)
        if item is None:
            item = PlatformItem(
                account_id=account_id,
                platform=platform,
                external_id=row.external_id,
                offer_code=row.offer_code,
                barcode=barcode,
                extra_barcodes=extra,
                name=row.name,
                price=row.price,
            )
            existing[row.external_id] = item
            stats["created"] += 1
        else:
            if (item.barcode, item.extra_barcodes) != (barcode, extra):
                item.match_note = ""
                if item.match_source == UNLINKED:
                    item.match_source = ""
            item.offer_code = row.offer_code
            item.barcode = barcode
            item.extra_barcodes = extra
            item.name = row.name
            if row.price:
                item.price = row.price
            stats["updated"] += 1
        item.synced_at = now
        session.add(item)
    session.commit()
    return stats


def save_stocks(
    session: Session, account_id: int, platform: Platform, report: StockReport, taken_at: datetime
) -> dict:
    ids = dict(
        session.exec(
            select(PlatformItem.external_id, PlatformItem.id).where(
                PlatformItem.account_id == account_id, PlatformItem.platform == platform
            )
        ).all()
    )
    stats = {"rows": 0, "unknown_items": report.unknown, "zero_filled": 0}
    seen: set[int] = set()
    for row in report.rows:
        item_id = ids.get(row.external_id)
        if item_id is None:
            stats["unknown_items"] += 1
            continue
        session.add(
            StockSnapshot(
                account_id=account_id,
                platform=platform,
                platform_item_id=item_id,
                warehouse=row.warehouse,
                scheme=row.scheme,
                qty=row.qty,
                taken_at=taken_at,
            )
        )
        seen.add(item_id)
        stats["rows"] += 1
    if report.complete:
        for item_id in set(ids.values()) - seen:
            session.add(
                StockSnapshot(
                    account_id=account_id,
                    platform=platform,
                    platform_item_id=item_id,
                    warehouse="нет в отчёте",
                    qty=0,
                    taken_at=taken_at,
                )
            )
            stats["zero_filled"] += 1
    session.commit()
    return stats


def save_returns(session: Session, account_id: int, platform: Platform, rows: list[ReturnRow]) -> dict:
    ids = dict(
        session.exec(
            select(PlatformItem.external_id, PlatformItem.id).where(
                PlatformItem.account_id == account_id, PlatformItem.platform == platform
            )
        ).all()
    )
    known = {
        row.external_order_id: row
        for row in session.exec(
            select(OrderRow).where(
                OrderRow.account_id == account_id,
                OrderRow.platform == platform,
                OrderRow.is_return == True,  # noqa: E712
            )
        ).all()
    }
    stats = {"created": 0, "updated": 0, "unknown_items": 0, "with_codes": 0}
    for row in rows:
        item_id = ids.get(row.external_id)
        if item_id is None:
            stats["unknown_items"] += 1
            continue
        order = known.get(row.external_order_id)
        if order is None:
            order = OrderRow(
                account_id=account_id,
                platform=platform,
                platform_item_id=item_id,
                external_order_id=row.external_order_id,
                is_return=True,
            )
            known[row.external_order_id] = order
            stats["created"] += 1
        else:
            stats["updated"] += 1
        order.platform_item_id = item_id
        order.qty = row.qty
        order.cis = row.cis
        order.happened_at = row.happened_at
        if row.cis:
            stats["with_codes"] += 1
        session.add(order)
    session.commit()
    return stats


def save_codes(session: Session, account_id: int, rows: list[CodeRow], observed_at: datetime) -> dict:
    existing = {
        code.cis: code for code in session.exec(select(Cis).where(Cis.account_id == account_id)).all()
    }
    stats = {"created": 0, "changed": 0, "reintroduced": 0, "unknown_status": 0}
    for row in rows:
        status = KNOWN_STATUSES.get(row.status)
        if status is None:
            stats["unknown_status"] += 1
            continue
        code = existing.get(row.cis)
        if code is None:
            code = Cis(
                account_id=account_id,
                cis=row.cis,
                gtin=row.gtin,
                status=status,
                status_changed_at=row.changed_at or observed_at,
                synced_at=observed_at,
            )
            existing[row.cis] = code
            session.add(code)
            stats["created"] += 1
            continue
        if code.status == status:
            continue
        if code.status == CisStatus.retired and status == CisStatus.introduced:
            code.reintroduced_at = observed_at
            stats["reintroduced"] += 1
        code.status = status
        code.status_changed_at = observed_at
        code.synced_at = observed_at
        stats["changed"] += 1
        session.add(code)
    session.commit()
    return stats
