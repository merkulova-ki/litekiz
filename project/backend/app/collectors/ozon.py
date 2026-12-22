from datetime import datetime

from .http import ApiClient
from .rows import ItemRow, ReturnRow, StockReport, StockRow, parse_time

PRODUCT_LIST = "/v3/product/list"
PRODUCT_INFO = "/v3/product/info/list"
STOCKS = "/v4/product/info/stocks"
RETURNS = "/v1/returns/list"

PAGE = 1000
RETURNS_PAGE = 500
CLIENT_RETURN = "ClientReturn"
INTERVAL = 0.02


def to_float(value) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def stamp(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


class OzonCollector:
    def __init__(self, api: ApiClient):
        self.api = api

    def product_ids(self) -> list[int]:
        ids: list[int] = []
        last_id = ""
        while True:
            body = {"filter": {"visibility": "ALL"}, "last_id": last_id, "limit": PAGE}
            result = self.api.post_json(PRODUCT_LIST, body, interval=INTERVAL).get("result") or {}
            items = result.get("items") or []
            ids.extend(int(item["product_id"]) for item in items if item.get("product_id"))
            last_id = result.get("last_id") or ""
            if len(items) < PAGE or not last_id:
                return ids

    def products(self) -> list[ItemRow]:
        ids = self.product_ids()
        rows: list[ItemRow] = []
        for start in range(0, len(ids), PAGE):
            chunk = ids[start : start + PAGE]
            data = self.api.post_json(PRODUCT_INFO, {"product_id": chunk}, interval=INTERVAL)
            for item in data.get("items") or []:
                barcodes = [str(b).strip() for b in item.get("barcodes") or [] if str(b).strip()]
                rows.append(
                    ItemRow(
                        external_id=str(item.get("id")),
                        offer_code=item.get("offer_id") or "",
                        barcodes=barcodes,
                        name=item.get("name") or item.get("offer_id") or str(item.get("id")),
                        price=to_float(item.get("price")),
                    )
                )
        return rows

    def stocks(self) -> StockReport:
        report = StockReport()
        cursor = ""
        while True:
            body = {"cursor": cursor, "filter": {"visibility": "ALL"}, "limit": PAGE}
            data = self.api.post_json(STOCKS, body, interval=INTERVAL)
            items = data.get("items") or []
            for item in items:
                by_scheme: dict[str, int] = {}
                for stock in item.get("stocks") or []:
                    scheme = (stock.get("type") or "").upper() or "FBO"
                    by_scheme[scheme] = by_scheme.get(scheme, 0) + int(stock.get("present") or 0)
                for scheme, qty in by_scheme.items():
                    report.rows.append(StockRow(str(item.get("product_id")), f"Ozon {scheme}", scheme, qty))
            cursor = data.get("cursor") or ""
            if len(items) < PAGE or not cursor:
                return report

    def returns(self, date_from: datetime, date_to: datetime, offer_to_id: dict[str, str]) -> list[ReturnRow]:
        result: list[ReturnRow] = []
        last_id = 0
        while True:
            body = {
                "filter": {"logistic_return_date": {"time_from": stamp(date_from), "time_to": stamp(date_to)}},
                "limit": RETURNS_PAGE,
                "last_id": last_id,
            }
            data = self.api.post_json(RETURNS, body, interval=INTERVAL)
            returns = data.get("returns") or []
            for row in returns:
                if row.get("type") != CLIENT_RETURN:
                    continue
                product = row.get("product") or {}
                logistic = row.get("logistic") or {}
                external = offer_to_id.get(product.get("offer_id") or "", "")
                result.append(
                    ReturnRow(
                        external_order_id=f"ozon-return-{row.get('id')}",
                        external_id=external,
                        happened_at=parse_time(logistic.get("return_date")) or date_to,
                        qty=int(product.get("quantity") or 1),
                    )
                )
            if returns:
                last_id = returns[-1].get("id") or last_id
            if not data.get("has_next") or not returns:
                return result
