from collections import deque

from .http import ApiClient
from .rows import CodeRow, normalize_code, parse_time

AUTH_KEY = "/api/v3/true-api/auth/key"
SIGN_IN = "/api/v3/true-api/auth/simpleSignIn"
CISES_SEARCH = "/api/v4/true-api/cises/search"

PAGE = 1000
INTERVAL = 0.1
TOKEN_HOURS = 10
SEARCH_LIMIT = 10_000
MAX_GTINS = 1000
BATCH_CODES = 8_000
UNKNOWN_GTIN_CODES = 100


class GisMtAuth:
    def __init__(self, api: ApiClient):
        self.api = api

    def get_key(self) -> tuple[str, str]:
        data = self.api.get_json(AUTH_KEY)
        return data["uuid"], data["data"]

    def sign_in(self, uuid: str, signature: str, inn: str = "") -> str:
        body = {"uuid": uuid, "data": signature}
        if inn:
            body["inn"] = inn
        data = self.api.post_json(SIGN_IN, body)
        token = data.get("token")
        if not token:
            raise ValueError(data.get("error_message") or "ГИС МТ не выдала токен")
        return token


class GisMtCollector:
    def __init__(self, api: ApiClient, product_groups: list[str]):
        self.api = api
        self.product_groups = product_groups
        self.limited: list[str] = []
        self.batches = 0

    def codes(self, gtins: list[str], known: dict[str, int] | None = None) -> list[CodeRow]:
        rows: list[CodeRow] = []
        queue = deque(pack(sorted(set(gtins)), known or {}))
        if not queue:
            queue.append([])
        while queue:
            batch = queue.popleft()
            found, full = self.search(batch)
            self.batches += 1
            if full and len(batch) > 1:
                middle = len(batch) // 2
                queue.appendleft(batch[middle:])
                queue.appendleft(batch[:middle])
                continue
            if full:
                self.limited.append(batch[0] if batch else "все GTIN")
            rows.extend(found)
        return rows

    def search(self, gtins: list[str]) -> tuple[list[CodeRow], bool]:
        rows: list[CodeRow] = []
        pagination: dict = {"perPage": PAGE}
        flt: dict = {"productGroups": self.product_groups}
        if gtins:
            flt["gtins"] = gtins
        while True:
            data = self.api.post_json(CISES_SEARCH, {"filter": flt, "pagination": pagination}, interval=INTERVAL)
            result = data.get("result") or []
            for row in result:
                code = normalize_code(row.get("sgtin") or row.get("cis") or "")
                if code:
                    rows.append(
                        CodeRow(
                            cis=code,
                            gtin=str(row.get("gtin") or code[2:16]).rjust(14, "0"),
                            status=str(row.get("status") or ""),
                            changed_at=parse_time(row.get("applicationDate")) or parse_time(row.get("emissionDate")),
                        )
                    )
            if len(rows) >= SEARCH_LIMIT:
                return rows, True
            if data.get("isLastPage", True) or not result:
                return rows, False
            last = result[-1]
            pagination = {"perPage": PAGE, "lastEmissionDate": last.get("emissionDate"), "sgtin": last.get("sgtin")}


def pack(gtins: list[str], known: dict[str, int]) -> list[list[str]]:
    batches: list[list[str]] = []
    current: list[str] = []
    volume = 0
    for gtin in gtins:
        expected = known.get(gtin, UNKNOWN_GTIN_CODES)
        if current and (len(current) >= MAX_GTINS or volume + expected > BATCH_CODES):
            batches.append(current)
            current, volume = [], 0
        current.append(gtin)
        volume += expected
    if current:
        batches.append(current)
    return batches
