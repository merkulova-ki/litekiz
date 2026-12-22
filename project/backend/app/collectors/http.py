import time
from typing import Callable, Optional

import httpx

RETRY_HEADERS = ("X-Ratelimit-Retry", "Retry-After")


class ApiError(Exception):
    def __init__(self, source: str, status: int, message: str):
        super().__init__(f"{source}: {message}")
        self.source = source
        self.status = status
        self.message = message


class ApiClient:
    def __init__(
        self,
        source: str,
        base_url: str,
        headers: dict[str, str],
        client: Optional[httpx.Client] = None,
        timeout: float = 30.0,
        max_retries: int = 5,
        interval_scale: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.source = source
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.http = client or httpx.Client(timeout=timeout)
        self.max_retries = max_retries
        self.interval_scale = interval_scale
        self.sleep = sleep
        self.clock = clock
        self.requests = 0
        self.retries = 0
        self._last_call: dict[str, float] = {}

    def _throttle(self, key: str, interval: float) -> None:
        interval *= self.interval_scale
        last = self._last_call.get(key)
        if last is not None and interval > 0:
            wait = interval - (self.clock() - last)
            if wait > 0:
                self.sleep(wait)
        self._last_call[key] = self.clock()

    def _retry_delay(self, response: httpx.Response, attempt: int) -> float:
        for header in RETRY_HEADERS:
            value = response.headers.get(header)
            if value:
                try:
                    return max(float(value), 0.0)
                except ValueError:
                    continue
        return min(2.0**attempt, 30.0) * self.interval_scale

    def request(
        self,
        method: str,
        path: str,
        interval: float = 0.0,
        rate_key: Optional[str] = None,
        params: Optional[dict] = None,
        json: Optional[dict] = None,
    ) -> httpx.Response:
        key = rate_key or path
        response: Optional[httpx.Response] = None
        for attempt in range(self.max_retries + 1):
            self._throttle(key, interval)
            try:
                response = self.http.request(
                    method, self.base_url + path, headers=self.headers, params=params, json=json
                )
            except httpx.TransportError as error:
                if attempt == self.max_retries:
                    raise ApiError(self.source, 0, f"нет соединения с {self.base_url}: {error}") from error
                self.retries += 1
                self.sleep(min(2.0**attempt, 30.0) * self.interval_scale)
                continue
            self.requests += 1
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == self.max_retries:
                    break
                self.retries += 1
                self.sleep(self._retry_delay(response, attempt))
                continue
            if response.status_code in (401, 403):
                raise ApiError(self.source, response.status_code, "ключ или токен не принят сервисом")
            if response.status_code >= 400:
                raise ApiError(self.source, response.status_code, f"ошибка запроса {path}: {response.text[:200]}")
            return response
        status = response.status_code if response is not None else 0
        raise ApiError(self.source, status, f"сервис не ответил после {self.max_retries + 1} попыток ({path})")

    def get_json(self, path: str, **kwargs) -> dict:
        response = self.request("GET", path, **kwargs)
        return response.json() if response.status_code != 204 and response.content else {}

    def post_json(self, path: str, body: dict, **kwargs) -> dict:
        response = self.request("POST", path, json=body, **kwargs)
        return response.json() if response.status_code != 204 and response.content else {}
