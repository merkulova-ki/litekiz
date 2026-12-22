import base64
import binascii
import bisect
import secrets
from datetime import date, datetime, timedelta

from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

from .state import WB_WAREHOUSES, MarketState

WB_PREFIXES = ("/content/", "/api/v1/warehouse_remains", "/api/analytics/")
SEARCH_LIMIT = 10_000


def iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


def parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).replace(tzinfo=None)


def create_app(
    state: MarketState,
    wb_token: str = "wb-test-token",
    ozon_client_id: str = "123456",
    ozon_api_key: str = "ozon-test-key",
    reject_every: int = 0,
    inn: str = "770912345678",
) -> FastAPI:
    app = FastAPI(title="Эмулятор API Wildberries, Ozon и ГИС МТ")
    app.state.market = state
    counters = {"requests": 0, "rejected": 0}
    keys: dict[str, str] = {}
    tokens: dict[str, datetime] = {}
    tasks: dict[str, int] = {}
    ordered: dict[str, list] = {}

    @app.middleware("http")
    async def throttle(request: Request, call_next):
        if request.url.path.startswith("/_emulator"):
            return await call_next(request)
        counters["requests"] += 1
        if reject_every and counters["requests"] % reject_every == 0:
            counters["rejected"] += 1
            header = "X-Ratelimit-Retry" if request.url.path.startswith(WB_PREFIXES) else "Retry-After"
            return JSONResponse({"title": "too many requests"}, status_code=429, headers={header: "0"})
        return await call_next(request)

    def market() -> MarketState:
        return app.state.market

    def check_wb(authorization: str) -> None:
        if authorization != wb_token:
            raise HTTPException(401, "unauthorized")

    def check_ozon(client_id: str, api_key: str) -> None:
        if client_id != ozon_client_id or api_key != ozon_api_key:
            raise HTTPException(403, "invalid Client-Id or Api-Key")

    def check_gismt(authorization: str) -> None:
        token = authorization.removeprefix("Bearer ").strip()
        if token not in tokens or tokens[token] <= datetime.utcnow():
            raise HTTPException(401, "token expired or invalid")

    @app.post("/content/v2/get/cards/list")
    def wb_cards(body: dict = Body(...), authorization: str = Header(default="")):
        check_wb(authorization)
        cursor = body.get("settings", {}).get("cursor", {})
        limit = min(int(cursor.get("limit") or 100), 100)
        after = int(cursor.get("nmID") or 0)
        cards: dict[int, dict] = {}
        for size in market().sizes:
            if not size.on_wb:
                continue
            card = cards.setdefault(
                size.nm_id,
                {
                    "nmID": size.nm_id,
                    "imtID": size.nm_id + 1,
                    "vendorCode": size.vendor_code,
                    "title": size.title,
                    "subjectName": "Футболки",
                    "kizMarked": True,
                    "sizes": [],
                    "updatedAt": "2026-12-01T10:00:00Z",
                },
            )
            card["sizes"].append(
                {"chrtID": size.nm_id * 10 + len(card["sizes"]), "techSize": size.tech_size, "skus": size.wb_barcodes}
            )
        page = [cards[nm] for nm in sorted(cards) if nm > after][:limit]
        last = page[-1]["nmID"] if page else after
        return {"cards": page, "cursor": {"updatedAt": "2026-12-01T10:00:00Z", "nmID": last, "total": len(page)}}

    @app.get("/api/v1/warehouse_remains")
    def wb_stock_create(authorization: str = Header(default="")):
        check_wb(authorization)
        task = secrets.token_hex(8)
        tasks[task] = 0
        return {"data": {"taskId": task}}

    @app.get("/api/v1/warehouse_remains/tasks/{task}/status")
    def wb_stock_status(task: str, authorization: str = Header(default="")):
        check_wb(authorization)
        if task not in tasks:
            raise HTTPException(404, "task not found")
        tasks[task] += 1
        return {"data": {"id": task, "status": "done" if tasks[task] > 1 else "processing"}}

    @app.get("/api/v1/warehouse_remains/tasks/{task}/download")
    def wb_stock_download(task: str, authorization: str = Header(default="")):
        check_wb(authorization)
        if tasks.get(task, 0) < 2:
            raise HTTPException(404, "report is not ready")
        rows = []
        for size in market().sizes:
            if not size.on_wb:
                continue
            real = [{"warehouseName": name, "quantity": qty} for name, qty in size.wb_stock.items()]
            total = sum(size.wb_stock.values())
            rows.append(
                {
                    "brand": "litekiz demo",
                    "subjectName": "Футболки",
                    "vendorCode": size.vendor_code,
                    "nmId": size.nm_id,
                    "barcode": size.barcode,
                    "techSize": size.tech_size,
                    "volume": 1.2,
                    "warehouses": [
                        {"warehouseName": "В пути до получателей", "quantity": 2},
                        {"warehouseName": "В пути возвраты на склад WB", "quantity": 1},
                        {"warehouseName": "Всего находится на складах", "quantity": total},
                        *real,
                    ],
                }
            )
        return rows

    @app.get("/api/analytics/v1/item-returns")
    def wb_returns(
        dateFrom: date,
        dateTo: date,
        status: str = "archive",
        limit: int = 1000,
        offset: int = 0,
        authorization: str = Header(default=""),
    ):
        check_wb(authorization)
        rows = [
            r
            for r in market().wb_returns
            if status == "archive" and dateFrom <= parse(r["completedDt"]).date() <= dateTo
        ]
        page = rows[offset : offset + min(limit, 1000)]
        if not page:
            return Response(status_code=204)
        return {"count": len(page), "report": page}

    @app.post("/v3/product/list")
    def ozon_list(body: dict = Body(...), client_id: str = Header(default=""), api_key: str = Header(default="")):
        check_ozon(client_id, api_key)
        limit = min(int(body.get("limit") or 1000), 1000)
        start = int(body.get("last_id") or 0)
        products = [s for s in market().sizes if s.on_ozon]
        page = products[start : start + limit]
        items = [{"product_id": s.ozon_id, "offer_id": s.offer_id, "archived": False} for s in page]
        last_id = str(start + len(page)) if page else ""
        return {"result": {"items": items, "last_id": last_id, "total_items": len(products)}}

    @app.post("/v3/product/info/list")
    def ozon_info(body: dict = Body(...), client_id: str = Header(default=""), api_key: str = Header(default="")):
        check_ozon(client_id, api_key)
        wanted = {int(x) for x in body.get("product_id") or []}
        if len(wanted) > 1000:
            raise HTTPException(400, "too many products")
        items = [
            {
                "id": s.ozon_id,
                "offer_id": s.offer_id,
                "name": s.title if s.tech_size == "0" else f"{s.title}, размер {s.tech_size}",
                "barcodes": s.ozon_barcodes,
                "price": f"{s.price:.2f}",
                "sku": s.ozon_id + 1,
            }
            for s in market().sizes
            if s.on_ozon and s.ozon_id in wanted
        ]
        return {"items": items}

    @app.post("/v4/product/info/stocks")
    def ozon_stocks(body: dict = Body(...), client_id: str = Header(default=""), api_key: str = Header(default="")):
        check_ozon(client_id, api_key)
        limit = min(int(body.get("limit") or 1000), 1000)
        start = int(body.get("cursor") or 0)
        products = [s for s in market().sizes if s.on_ozon]
        page = products[start : start + limit]
        items = [
            {
                "offer_id": s.offer_id,
                "product_id": s.ozon_id,
                "stocks": [
                    {"type": kind, "present": qty, "reserved": 0, "sku": s.ozon_id + 1}
                    for kind, qty in s.ozon_stock.items()
                ],
            }
            for s in page
        ]
        cursor = str(start + len(page)) if start + len(page) < len(products) else ""
        return {"cursor": cursor, "items": items, "total_items": len(products)}

    @app.post("/v1/returns/list")
    def ozon_returns(body: dict = Body(...), client_id: str = Header(default=""), api_key: str = Header(default="")):
        check_ozon(client_id, api_key)
        limit = min(int(body.get("limit") or 500), 500)
        last_id = int(body.get("last_id") or 0)
        period = (body.get("filter") or {}).get("logistic_return_date") or {}
        time_from = parse(period["time_from"]) if period.get("time_from") else datetime.min
        time_to = parse(period["time_to"]) if period.get("time_to") else datetime.max
        rows = [
            r
            for r in market().ozon_returns
            if r["id"] > last_id and time_from <= parse(r["logistic"]["return_date"]) <= time_to
        ]
        return {"returns": rows[:limit], "has_next": len(rows) > limit}

    @app.get("/api/v3/true-api/auth/key")
    def gismt_key():
        uuid = secrets.token_hex(16)
        keys[uuid] = secrets.token_urlsafe(24)
        return {"uuid": uuid, "data": keys[uuid]}

    @app.post("/api/v3/true-api/auth/simpleSignIn")
    def gismt_sign_in(body: dict = Body(...)):
        data = keys.pop(body.get("uuid", ""), None)
        if data is None:
            raise HTTPException(400, "unknown uuid")
        try:
            signed = base64.b64decode(body.get("data", ""), validate=True).decode()
        except (binascii.Error, UnicodeDecodeError):
            signed = ""
        if signed != data:
            return JSONResponse({"error_message": "signature is not valid"}, status_code=403)
        token = secrets.token_hex(24)
        tokens[token] = datetime.utcnow() + timedelta(hours=10)
        return {"token": token}

    @app.post("/api/v4/true-api/cises/search")
    def gismt_search(body: dict = Body(...), authorization: str = Header(default="")):
        check_gismt(authorization)
        pagination = body.get("pagination") or {}
        per_page = min(int(pagination.get("perPage") or 1000), 1000)
        flt = body.get("filter") or {}
        groups = set(flt.get("productGroups") or [])
        gtins = flt.get("gtins") or []
        if len(gtins) > 1000:
            raise HTTPException(400, "gtins: not more than 1000")
        version = f"{len(market().codes)}-{market().advanced}-{','.join(gtins)}"
        if ordered.get("version") != version:
            wanted = set(gtins)
            codes = sorted(
                (c for c in market().codes.values() if not wanted or c.gtin in wanted), key=lambda c: (c.emitted, c.cis)
            )
            ordered.update(version=version, codes=codes, keys=[(c.emitted, c.cis) for c in codes])
        codes, start = ordered["codes"], 0
        if pagination.get("lastEmissionDate"):
            key = (parse(pagination["lastEmissionDate"]), pagination.get("sgtin") or "")
            start = bisect.bisect_right(ordered["keys"], key)
        if groups and "lp" not in groups:
            codes = []
        codes = codes[:SEARCH_LIMIT]
        page = codes[start : start + per_page]
        result = [
            {
                "sgtin": c.cis,
                "gtin": c.gtin,
                "status": c.status,
                "emissionDate": iso(c.emitted),
                "applicationDate": iso(c.emitted + timedelta(days=1)),
                "productGroup": "lp",
                "ownerInn": inn,
            }
            for c in page
        ]
        return {"result": result, "isLastPage": start + per_page >= len(codes)}

    @app.post("/_emulator/advance")
    def advance():
        market().advance()
        return {"advanced": True}

    @app.get("/_emulator/expected")
    def expected():
        return market().expected()

    @app.get("/_emulator/costs.csv", response_class=PlainTextResponse)
    def costs():
        return market().costs_csv()

    @app.get("/_emulator/stats")
    def stats():
        return {**counters, "tokens": len(tokens), "warehouses": list(WB_WAREHOUSES)}

    return app
