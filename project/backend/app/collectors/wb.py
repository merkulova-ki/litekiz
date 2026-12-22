from datetime import date, datetime

from .http import ApiClient, ApiError
from .rows import ItemRow, ReturnRow, StockReport, StockRow, normalize_code, parse_time

CARDS = "/content/v2/get/cards/list"
STOCK_CREATE = "/api/v1/warehouse_remains"
STOCK_STATUS = "/api/v1/warehouse_remains/tasks/{task}/status"
STOCK_DOWNLOAD = "/api/v1/warehouse_remains/tasks/{task}/download"
RETURNS = "/api/analytics/v1/item-returns"

CARDS_PAGE = 100
RETURNS_PAGE = 1000
NOT_ON_SHELF = {"В пути до получателей", "В пути возвраты на склад WB", "Всего находится на складах"}


def item_id(nm_id, tech_size) -> str:
    return f"{nm_id}/{tech_size or '0'}"


class WbCollector:
    def __init__(
        self,
        content: ApiClient,
        analytics: ApiClient,
        poll_seconds: float = 5.0,
        poll_attempts: int = 60,
    ):
        self.content = content
        self.analytics = analytics
        self.poll_seconds = poll_seconds
        self.poll_attempts = poll_attempts

    def cards(self) -> list[ItemRow]:
        rows: list[ItemRow] = []
        cursor: dict = {"limit": CARDS_PAGE}
        while True:
            body = {"settings": {"sort": {"ascending": True}, "filter": {"withPhoto": -1}, "cursor": cursor}}
            data = self.content.post_json(CARDS, body, interval=0.75)
            cards = data.get("cards") or []
            for card in cards:
                rows.extend(self._card_rows(card))
            page = data.get("cursor") or {}
            if len(cards) < CARDS_PAGE or not page.get("nmID"):
                return rows
            cursor = {"limit": CARDS_PAGE, "updatedAt": page.get("updatedAt"), "nmID": page.get("nmID")}

    def _card_rows(self, card: dict) -> list[ItemRow]:
        result = []
        for size in card.get("sizes") or []:
            barcodes = [str(b).strip() for b in size.get("skus") or [] if str(b).strip()]
            tech_size = size.get("techSize") or "0"
            title = card.get("title") or card.get("vendorCode") or str(card.get("nmID"))
            result.append(
                ItemRow(
                    external_id=item_id(card.get("nmID"), tech_size),
                    offer_code=card.get("vendorCode") or "",
                    barcodes=barcodes,
                    name=title if tech_size == "0" else f"{title}, {tech_size}",
                )
            )
        return result

    def stocks(self) -> StockReport:
        params = {"locale": "ru", "groupByNm": "true", "groupByBarcode": "true", "groupBySize": "true"}
        created = self.analytics.get_json(STOCK_CREATE, params=params, interval=60)
        task = (created.get("data") or {}).get("taskId")
        if not task:
            raise ApiError("wb", 0, "отчёт об остатках не создан: в ответе нет taskId")
        status_path = STOCK_STATUS.format(task=task)
        for _ in range(self.poll_attempts):
            status = self.analytics.get_json(status_path, interval=self.poll_seconds, rate_key=STOCK_STATUS)
            state = (status.get("data") or {}).get("status")
            if state == "done":
                break
        else:
            raise ApiError("wb", 0, "отчёт об остатках не готов за отведённое время")
        response = self.analytics.request(
            "GET", STOCK_DOWNLOAD.format(task=task), interval=60, rate_key=STOCK_DOWNLOAD
        )
        rows = response.json() if response.status_code != 204 and response.content else []
        report = StockReport()
        for row in rows:
            external = item_id(row.get("nmId"), row.get("techSize"))
            for warehouse in row.get("warehouses") or []:
                name = warehouse.get("warehouseName") or ""
                if name in NOT_ON_SHELF:
                    continue
                report.rows.append(StockRow(external, name, "FBO", int(warehouse.get("quantity") or 0)))
        return report

    def returns(self, date_from: date, date_to: date) -> list[ReturnRow]:
        result: list[ReturnRow] = []
        offset = 0
        while True:
            params = {
                "dateFrom": date_from.isoformat(),
                "dateTo": date_to.isoformat(),
                "status": "archive",
                "limit": RETURNS_PAGE,
                "offset": offset,
            }
            data = self.analytics.get_json(RETURNS, params=params, interval=60)
            report = data.get("report") or []
            for row in report:
                happened = (
                    parse_time(row.get("completedDt"))
                    or parse_time(row.get("readyToReturnDt"))
                    or parse_time(row.get("orderDt"))
                    or datetime.utcnow()
                )
                result.append(
                    ReturnRow(
                        external_order_id=str(row.get("srid") or row.get("shkId") or row.get("orderId")),
                        external_id=item_id(row.get("nmId"), row.get("techSize")),
                        happened_at=happened,
                        cis=normalize_code(row.get("kiz") or ""),
                    )
                )
            if len(report) < RETURNS_PAGE:
                return result
            offset += RETURNS_PAGE
