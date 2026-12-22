from datetime import datetime, timedelta

from app.models import Cis, OrderRow, Platform, PlatformItem, Product, StockSnapshot


class Factory:
    def __init__(self, session, account_id):
        self.session = session
        self.account_id = account_id
        self.now = datetime.utcnow()
        self._counter = 0

    def _next(self):
        self._counter += 1
        return self._counter

    def product(self, gtin="04600000000015", name="Футболка", cost_price=100.0):
        item = Product(account_id=self.account_id, gtin=gtin, name=name, cost_price=cost_price)
        self.session.add(item)
        self.session.flush()
        return item

    def item(
        self,
        platform=Platform.wb,
        barcode="4600000000015",
        offer_code="TSH-1",
        name="Футболка",
        price=1000.0,
        product=None,
        extra_barcodes="",
    ):
        item = PlatformItem(
            account_id=self.account_id,
            platform=platform,
            external_id=f"ext-{self._next()}",
            offer_code=offer_code,
            barcode=barcode,
            extra_barcodes=extra_barcodes,
            name=name,
            price=price,
            product_id=product.id if product else None,
            match_source="barcode" if product else "",
        )
        self.session.add(item)
        self.session.flush()
        return item

    def stock(self, item, qty, taken_at=None, warehouse="Коледино"):
        snapshot = StockSnapshot(
            account_id=self.account_id,
            platform=item.platform,
            platform_item_id=item.id,
            warehouse=warehouse,
            qty=qty,
            taken_at=taken_at or self.now,
        )
        self.session.add(snapshot)
        self.session.flush()
        return snapshot

    def codes(self, gtin, status, count, days_ago=60, account_id=None, reintroduced=False):
        created = []
        for _ in range(count):
            changed = self.now - timedelta(days=days_ago)
            code = Cis(
                account_id=account_id or self.account_id,
                cis=f"01{gtin}21{self._next():08d}",
                gtin=gtin,
                status=status,
                status_changed_at=changed,
                reintroduced_at=changed if reintroduced else None,
            )
            self.session.add(code)
            created.append(code.cis)
        self.session.flush()
        return created

    def orders(self, item, count, is_return=False, days_ago=5, codes=None):
        codes = list(codes or [])
        for index in range(count):
            self.session.add(
                OrderRow(
                    account_id=self.account_id,
                    platform=item.platform,
                    platform_item_id=item.id,
                    external_order_id=f"order-{self._next()}",
                    is_return=is_return,
                    cis=codes[index] if index < len(codes) else "",
                    happened_at=self.now - timedelta(days=days_ago),
                )
            )
        self.session.flush()

    def commit(self):
        self.session.commit()
