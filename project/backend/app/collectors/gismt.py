from .http import ApiClient
from .rows import CodeRow, normalize_code, parse_time

AUTH_KEY = "/api/v3/true-api/auth/key"
SIGN_IN = "/api/v3/true-api/auth/simpleSignIn"
CISES_SEARCH = "/api/v4/true-api/cises/search"

PAGE = 1000
INTERVAL = 0.1
TOKEN_HOURS = 10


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

    def codes(self) -> list[CodeRow]:
        rows: list[CodeRow] = []
        pagination: dict = {"perPage": PAGE}
        while True:
            body = {"filter": {"productGroups": self.product_groups}, "pagination": pagination}
            data = self.api.post_json(CISES_SEARCH, body, interval=INTERVAL)
            result = data.get("result") or []
            for row in result:
                code = normalize_code(row.get("sgtin") or row.get("cis") or "")
                if not code:
                    continue
                rows.append(
                    CodeRow(
                        cis=code,
                        gtin=str(row.get("gtin") or code[2:16]).rjust(14, "0"),
                        status=str(row.get("status") or ""),
                        changed_at=parse_time(row.get("applicationDate")) or parse_time(row.get("emissionDate")),
                    )
                )
            if data.get("isLastPage", True) or not result:
                return rows
            last = result[-1]
            pagination = {"perPage": PAGE, "lastEmissionDate": last.get("emissionDate"), "sgtin": last.get("sgtin")}
