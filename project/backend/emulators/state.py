import random
import string
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

GS = "\x1d"
CODE_PRICE = 0.61
WB_WAREHOUSES = ("Коледино", "Казань")
SCENARIOS = (
    "ok",
    "codes_extra",
    "stock_extra",
    "frozen",
    "wb_return_lost",
    "wb_return_back",
    "ozon_return_lost",
    "ozon_return_back",
)
TYPE_BY_SCENARIO = {
    "codes_extra": "CODE_WITHOUT_STOCK",
    "stock_extra": "STOCK_WITHOUT_CODE",
    "frozen": "FROZEN_CODES",
    "wb_return_lost": "RETURN_NOT_REINTRODUCED",
    "ozon_return_lost": "RETURN_NOT_REINTRODUCED",
}


def ean13(rnd: random.Random, prefix: str = "46") -> str:
    body = prefix + "".join(str(rnd.randint(0, 9)) for _ in range(12 - len(prefix)))
    total = sum(int(d) * (3 if i % 2 else 1) for i, d in enumerate(body))
    return body + str((10 - total % 10) % 10)


def broken(barcode: str) -> str:
    return barcode[:-1] + str((int(barcode[-1]) + 1) % 10)


@dataclass
class Code:
    cis: str
    gtin: str
    status: str
    emitted: datetime

    def tail(self, rnd: random.Random) -> str:
        crypto = "".join(rnd.choice(string.ascii_letters + string.digits) for _ in range(44))
        return f"{self.cis}{GS}91EE10{GS}92{crypto}"


@dataclass
class Size:
    index: int
    scenario: str
    barcode: str
    nm_id: int
    tech_size: str
    vendor_code: str
    title: str
    price: float
    cost: float
    ozon_id: int = 0
    offer_id: str = ""
    ozon_barcodes: list[str] = field(default_factory=list)
    wb_barcodes: list[str] = field(default_factory=list)
    wb_stock: dict[str, int] = field(default_factory=dict)
    ozon_stock: dict[str, int] = field(default_factory=dict)
    on_wb: bool = True
    on_ozon: bool = True
    retired_before: list[str] = field(default_factory=list)
    expected: dict[str, int] = field(default_factory=dict)

    @property
    def gtin(self) -> str:
        return self.barcode.rjust(14, "0")


class MarketState:
    def __init__(self, models: int = 20, seed: int = 7, stock_range: tuple[int, int] = (10, 40)):
        self.rnd = random.Random(seed)
        self.now = datetime.utcnow().replace(microsecond=0)
        self.sizes: list[Size] = []
        self.codes: dict[str, Code] = {}
        self.by_gtin: dict[str, list[Code]] = defaultdict(list)
        self.wb_returns: list[dict] = []
        self.ozon_returns: list[dict] = []
        self.advanced = False
        self.stock_range = stock_range
        self.build(models)

    def new_code(self, gtin: str, status: str) -> Code:
        serial = "".join(self.rnd.choice(string.ascii_letters + string.digits) for _ in range(13))
        code = Code(f"01{gtin}21{serial}", gtin, status, self.now - timedelta(days=self.rnd.randint(60, 120)))
        self.codes[code.cis] = code
        self.by_gtin[gtin].append(code)
        return code

    def codes_of(self, gtin: str, status: str) -> list[Code]:
        return [c for c in self.by_gtin[gtin] if c.status == status]

    def build(self, models: int) -> None:
        scenario_index = 0
        for model in range(models):
            nm_id = 300000 + model * 11
            vendor = f"LK-{model + 1:04d}"
            title = f"Футболка базовая, модель {model + 1}"
            two_gtins = model % 5 == 4
            sizes = ["0"] if two_gtins else ["M", "L"]
            for tech_size in sizes:
                scenario = "two_gtins" if two_gtins else SCENARIOS[scenario_index % len(SCENARIOS)]
                if not two_gtins:
                    scenario_index += 1
                price = float(self.rnd.randint(9, 40) * 100)
                size = Size(
                    index=len(self.sizes),
                    scenario=scenario,
                    barcode=ean13(self.rnd),
                    nm_id=nm_id,
                    tech_size=tech_size,
                    vendor_code=vendor,
                    title=title,
                    price=price,
                    cost=round(price * self.rnd.uniform(0.35, 0.6), 2),
                    ozon_id=700000 + len(self.sizes) * 3,
                )
                size.wb_barcodes = [size.barcode]
                if two_gtins:
                    size.offer_id = vendor
                    size.ozon_barcodes = [ean13(self.rnd)]
                else:
                    size.offer_id = f"{vendor}-{tech_size}"
                    size.ozon_barcodes = [size.barcode]
                self.sizes.append(size)
                self.fill(size)
        self.add_edge_items(models)

    def fill(self, size: Size) -> None:
        total = self.rnd.randint(*self.stock_range)
        wb_part = total // 2
        first = self.rnd.randint(0, wb_part)
        size.wb_stock = {WB_WAREHOUSES[0]: first, WB_WAREHOUSES[1]: wb_part - first}
        ozon_part = total - wb_part
        fbo = self.rnd.randint(0, ozon_part)
        size.ozon_stock = {"fbo": fbo, "fbs": ozon_part - fbo}
        gtins = [size.gtin]
        if size.scenario == "two_gtins":
            gtins.append(size.ozon_barcodes[0].rjust(14, "0"))
        for number in range(total):
            self.new_code(gtins[number % len(gtins)], "INTRODUCED")
        for _ in range(self.rnd.randint(3, 8)):
            size.retired_before.append(self.new_code(size.gtin, "RETIRED").cis)
        if size.scenario == "frozen":
            frozen = self.rnd.randint(20, 80)
            for _ in range(frozen):
                self.new_code(size.gtin, self.rnd.choice(["EMITTED", "APPLIED"]))
            size.expected["FROZEN_CODES"] = frozen

    def add_edge_items(self, models: int) -> None:
        extra = [
            ("wb_only", ean13(self.rnd), True, False),
            ("ozon_bad_barcode", broken(ean13(self.rnd)), False, True),
            ("wb_internal_barcode", ean13(self.rnd, prefix="20"), True, False),
        ]
        for offset, (scenario, barcode, on_wb, on_ozon) in enumerate(extra):
            model = models + offset
            size = Size(
                index=len(self.sizes),
                scenario=scenario,
                barcode=barcode,
                nm_id=300000 + model * 11,
                tech_size="0",
                vendor_code=f"LK-X{offset}",
                title=f"Товар вне сверки {offset + 1}",
                price=1000.0,
                cost=500.0,
                ozon_id=700000 + len(self.sizes) * 3,
                offer_id=f"LK-X{offset}-OZ",
                ozon_barcodes=[barcode],
                wb_barcodes=[barcode],
                on_wb=on_wb,
                on_ozon=on_ozon,
            )
            size.wb_stock = {WB_WAREHOUSES[0]: 5} if on_wb else {}
            size.ozon_stock = {"fbo": 5} if on_ozon else {}
            self.sizes.append(size)

    def sell(self, size: Size, platform: str, qty: int, retire: bool = True) -> list[Code]:
        sold = []
        stock = size.wb_stock if platform == "wb" else size.ozon_stock
        for _ in range(qty):
            place = max(stock, key=stock.get)
            if stock[place] <= 0:
                break
            stock[place] -= 1
            if retire:
                code = next(c for c in self.by_gtin[size.gtin] if c.status == "INTRODUCED")
                code.status = "RETIRED"
                sold.append(code)
        return sold

    def wb_return(self, size: Size, code: Code, back: bool) -> None:
        size.wb_stock[WB_WAREHOUSES[0]] += 1
        returned = self.now - timedelta(hours=self.rnd.randint(2, 20))
        self.wb_returns.append(
            {
                "srid": f"srid-{len(self.wb_returns) + 1:06d}",
                "shkId": 9000000 + len(self.wb_returns),
                "orderId": 5000000 + len(self.wb_returns),
                "nmId": size.nm_id,
                "techSize": size.tech_size,
                "sku": size.barcode,
                "kiz": code.tail(self.rnd),
                "returnType": "Возврат",
                "returnStatus": "Выдано",
                "orderDt": (returned - timedelta(days=12)).isoformat(),
                "completedDt": returned.isoformat(),
                "subjectName": "Футболки",
            }
        )
        if back:
            code.status = "INTRODUCED"

    def ozon_return(self, size: Size, kind: str) -> None:
        if kind == "ClientReturn":
            size.ozon_stock["fbo"] += 1
        moment = self.now - timedelta(hours=self.rnd.randint(2, 20))
        self.ozon_returns.append(
            {
                "id": 40000 + len(self.ozon_returns),
                "type": kind,
                "schema": "FBO",
                "order_id": 6000000 + len(self.ozon_returns),
                "posting_number": f"0{size.ozon_id}-0001-1",
                "product": {
                    "sku": size.ozon_id + 1,
                    "offer_id": size.offer_id,
                    "name": size.title,
                    "quantity": 1,
                },
                "logistic": {"return_date": moment.isoformat() + "Z"},
            }
        )

    def advance(self) -> None:
        if self.advanced:
            return
        self.advanced = True
        for size in self.sizes:
            if not (size.on_wb and size.on_ozon):
                continue
            self.sell(size, "wb", self.rnd.randint(1, 3))
            scenario = size.scenario
            if scenario == "codes_extra":
                qty = self.rnd.randint(1, 4)
                self.sell(size, "ozon", qty, retire=False)
                size.expected["CODE_WITHOUT_STOCK"] = qty
            elif scenario == "stock_extra":
                qty = self.rnd.randint(1, 4)
                size.wb_stock[WB_WAREHOUSES[1]] += qty
                size.expected["STOCK_WITHOUT_CODE"] = qty
            elif scenario in ("wb_return_lost", "wb_return_back"):
                old = [self.codes[cis] for cis in size.retired_before[: self.rnd.randint(1, 2)]]
                for code in old:
                    self.wb_return(size, code, back=scenario == "wb_return_back")
                if scenario == "wb_return_lost":
                    size.expected["RETURN_NOT_REINTRODUCED"] = len(old)
            elif scenario == "ozon_return_lost":
                sold = self.sell(size, "ozon", self.rnd.randint(2, 4))
                qty = self.rnd.randint(1, len(sold))
                for _ in range(qty):
                    self.ozon_return(size, "ClientReturn")
                self.ozon_return(size, "Cancellation")
                size.expected["RETURN_NOT_REINTRODUCED"] = qty
            elif scenario == "ozon_return_back":
                old = [self.codes[cis] for cis in size.retired_before[: self.rnd.randint(1, 2)]]
                for code in old:
                    code.status = "INTRODUCED"
                    self.ozon_return(size, "ClientReturn")

    def expected(self) -> dict:
        by_type: Counter = Counter()
        amount: dict[str, float] = defaultdict(float)
        rows = []
        for size in self.sizes:
            for dtype, qty in size.expected.items():
                price = CODE_PRICE if dtype == "FROZEN_CODES" else size.cost
                by_type[dtype] += 1
                amount[dtype] += round(qty * price, 2)
                rows.append({"gtin": size.gtin, "type": dtype, "qty": qty, "amount": round(qty * price, 2)})
        products = sum(1 for s in self.sizes if s.on_wb and s.on_ozon)
        return {
            "products": products,
            "codes": len(self.codes),
            "discrepancies": len(rows),
            "by_type": dict(by_type),
            "amount_by_type": {k: round(v, 2) for k, v in amount.items()},
            "total_amount": round(sum(amount.values()), 2),
            "rows": rows,
        }

    def costs_csv(self) -> str:
        lines = ["gtin;cost"]
        for size in self.sizes:
            if size.on_wb and size.on_ozon:
                lines.append(f"{size.barcode};{size.cost}")
        return "\n".join(lines) + "\n"
