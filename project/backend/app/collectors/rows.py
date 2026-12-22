from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

GS = "\x1d"


@dataclass
class ItemRow:
    external_id: str
    offer_code: str
    barcodes: list[str]
    name: str
    price: float = 0.0


@dataclass
class StockRow:
    external_id: str
    warehouse: str
    scheme: str
    qty: int


@dataclass
class StockReport:
    rows: list[StockRow] = field(default_factory=list)
    unknown: int = 0
    complete: bool = True


@dataclass
class ReturnRow:
    external_order_id: str
    external_id: str
    happened_at: datetime
    qty: int = 1
    cis: str = ""


@dataclass
class CodeRow:
    cis: str
    gtin: str
    status: str
    changed_at: Optional[datetime] = None


def normalize_code(code: str) -> str:
    value = (code or "").strip()
    if GS in value:
        value = value.split(GS, 1)[0]
    if value.startswith("01") and len(value) > 31 and value[16:18] == "21":
        value = value[:31]
    return value


def parse_time(value) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10**11 else value
        return datetime.fromtimestamp(seconds, timezone.utc).replace(tzinfo=None)
    text = str(value).replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment
