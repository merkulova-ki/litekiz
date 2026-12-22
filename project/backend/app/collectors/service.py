import time
from datetime import datetime, timedelta
from typing import Callable, Optional

import httpx
from sqlmodel import Session, func, select

from ..config import Settings, get_settings
from ..crypto import decrypt
from ..matching import item_gtins
from ..models import ALL_GTINS, Cis, Credential, CredentialKind, GtinLimit, Platform, PlatformItem, Product, ProductGtin, SyncRun
from .gismt import GisMtCollector
from .http import ApiClient, ApiError
from .ozon import OzonCollector
from .store import save_codes, save_items, save_returns, save_stocks
from .wb import WbCollector

SOURCES = ("wb", "ozon", "gismt")


class CollectError(Exception):
    pass


def latest_credential(session: Session, account_id: int, kind: CredentialKind) -> Optional[Credential]:
    return session.exec(
        select(Credential)
        .where(Credential.account_id == account_id, Credential.kind == kind)
        .order_by(Credential.created_at.desc())
    ).first()


def ozon_keys(secret: str) -> tuple[str, str]:
    client_id, _, api_key = secret.partition(":")
    if not client_id.strip() or not api_key.strip():
        raise CollectError("ключ Ozon нужно сохранить в виде «Client-Id:Api-Key»")
    return client_id.strip(), api_key.strip()


def gismt_token(credential: Credential, now: datetime) -> str:
    if not credential.token_encrypted:
        raise CollectError("агент подписи ещё не передал токен ГИС МТ")
    if credential.token_expires_at and credential.token_expires_at <= now:
        raise CollectError(
            f"токен ГИС МТ истёк {credential.token_expires_at:%d.%m.%Y %H:%M} UTC, агент подписи его не обновил"
        )
    return decrypt(credential.token_encrypted)


class Collector:
    def __init__(
        self,
        session: Session,
        account_id: int,
        settings: Optional[Settings] = None,
        client: Optional[httpx.Client] = None,
        sleep: Callable[[float], None] = time.sleep,
        interval_scale: Optional[float] = None,
    ):
        self.session = session
        self.account_id = account_id
        self.settings = settings or get_settings()
        self.client = client or httpx.Client(timeout=self.settings.collect_timeout_seconds)
        self.sleep = sleep
        self.interval_scale = self.settings.collect_interval_scale if interval_scale is None else interval_scale

    def api(self, source: str, base_url: str, headers: dict) -> ApiClient:
        return ApiClient(
            source,
            base_url,
            headers,
            client=self.client,
            max_retries=self.settings.collect_max_retries,
            interval_scale=self.interval_scale,
            sleep=self.sleep,
        )

    def credential(self, kind: CredentialKind) -> Credential:
        credential = latest_credential(self.session, self.account_id, kind)
        if credential is None:
            raise CollectError("ключ не добавлен")
        return credential

    def run(self, sources: Optional[list[str]] = None) -> dict:
        result = {}
        for source in sources or list(SOURCES):
            started = datetime.utcnow()
            clock = time.monotonic()
            try:
                stats = getattr(self, f"collect_{source}")()
                status, message = "ok", self.describe(stats)
            except (ApiError, CollectError) as error:
                self.session.rollback()
                stats = {"error": str(error)}
                status, message = "error", str(error)
            except Exception as error:
                self.session.rollback()
                text = f"непредвиденная ошибка {type(error).__name__}: {error}"
                stats = {"error": text}
                status, message = "error", text
            stats["duration_ms"] = int((time.monotonic() - clock) * 1000)
            self.session.add(
                SyncRun(
                    account_id=self.account_id,
                    kind=f"collect_{source}",
                    status=status,
                    message=message[:500],
                    duration_ms=stats["duration_ms"],
                    started_at=started,
                )
            )
            self.session.commit()
            result[source] = {"status": status, **stats}
        return result

    @staticmethod
    def describe(stats: dict) -> str:
        parts = []
        for key, value in stats.items():
            if isinstance(value, dict):
                inner = ", ".join(f"{k}: {v}" for k, v in value.items())
                parts.append(f"{key} ({inner})")
            else:
                parts.append(f"{key}: {value}")
        return "; ".join(parts)

    def collect_wb(self) -> dict:
        token = decrypt(self.credential(CredentialKind.wb).secret_encrypted)
        headers = {"Authorization": token}
        content = self.api("wb", self.settings.wb_content_url, headers)
        analytics = self.api("wb", self.settings.wb_analytics_url, headers)
        wb = WbCollector(
            content,
            analytics,
            poll_seconds=self.settings.wb_stock_poll_seconds,
            poll_attempts=self.settings.wb_stock_poll_attempts,
        )
        now = datetime.utcnow()
        cards = wb.cards()
        stats = {"cards": save_items(self.session, self.account_id, Platform.wb, cards)}
        stats["stocks"] = save_stocks(self.session, self.account_id, Platform.wb, wb.stocks(), now)
        date_from = (now - timedelta(days=self.settings.collect_returns_days)).date()
        returns = wb.returns(date_from, now.date())
        stats["returns"] = save_returns(self.session, self.account_id, Platform.wb, returns)
        stats["requests"] = content.requests + analytics.requests
        stats["retries"] = content.retries + analytics.retries
        return stats

    def collect_ozon(self) -> dict:
        client_id, api_key = ozon_keys(decrypt(self.credential(CredentialKind.ozon).secret_encrypted))
        api = self.api("ozon", self.settings.ozon_url, {"Client-Id": client_id, "Api-Key": api_key})
        ozon = OzonCollector(api)
        now = datetime.utcnow()
        products = ozon.products()
        stats = {"products": save_items(self.session, self.account_id, Platform.ozon, products)}
        stats["stocks"] = save_stocks(self.session, self.account_id, Platform.ozon, ozon.stocks(), now)
        offer_to_id = {
            offer: external
            for offer, external in self.session.exec(
                select(PlatformItem.offer_code, PlatformItem.external_id).where(
                    PlatformItem.account_id == self.account_id, PlatformItem.platform == Platform.ozon
                )
            ).all()
        }
        returns = ozon.returns(now - timedelta(days=self.settings.collect_returns_days), now, offer_to_id)
        stats["returns"] = save_returns(self.session, self.account_id, Platform.ozon, returns)
        stats["requests"] = api.requests
        stats["retries"] = api.retries
        return stats

    def collect_gismt(self) -> dict:
        now = datetime.utcnow()
        token = gismt_token(self.credential(CredentialKind.gismt), now)
        api = self.api("gismt", self.settings.gismt_url, {"Authorization": f"Bearer {token}"})
        collector = GisMtCollector(api, self.settings.gismt_product_groups_list)
        codes = collector.codes(self.known_gtins(), self.codes_per_gtin())
        stats = {"codes": save_codes(self.session, self.account_id, codes, now)}
        self.save_limits(collector.limited, now)
        stats["batches"] = collector.batches
        stats["limit_reached"] = len(collector.limited)
        stats["requests"] = api.requests
        stats["retries"] = api.retries
        return stats

    def save_limits(self, limited: list[str], now: datetime) -> None:
        for row in self.session.exec(select(GtinLimit).where(GtinLimit.account_id == self.account_id)).all():
            self.session.delete(row)
        for gtin in limited:
            value = gtin if gtin.isdigit() else ALL_GTINS
            self.session.add(GtinLimit(account_id=self.account_id, gtin=value, noted_at=now))
        self.session.commit()

    def known_gtins(self) -> list[str]:
        gtins: set[str] = set()
        for item in self.session.exec(select(PlatformItem).where(PlatformItem.account_id == self.account_id)).all():
            gtins.update(item_gtins(item))
        gtins.update(
            g for g in self.session.exec(select(Product.gtin).where(Product.account_id == self.account_id)).all() if g
        )
        gtins.update(self.session.exec(select(ProductGtin.gtin).where(ProductGtin.account_id == self.account_id)).all())
        return sorted(gtins)

    def codes_per_gtin(self) -> dict[str, int]:
        rows = self.session.exec(
            select(Cis.gtin, func.count()).where(Cis.account_id == self.account_id).group_by(Cis.gtin)
        ).all()
        return {gtin: count for gtin, count in rows}
