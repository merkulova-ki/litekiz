import argparse
import base64
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("APP_SECRET", "profi-volume-check")
os.environ["DEMO_SEED_ON_START"] = "false"

from fastapi.testclient import TestClient  # noqa: E402
from sqlmodel import Session, SQLModel, create_engine, select  # noqa: E402

from app.collectors.gismt import GisMtAuth  # noqa: E402
from app.collectors.http import ApiClient  # noqa: E402
from app.collectors.service import Collector  # noqa: E402
from app.config import Settings  # noqa: E402
from app.crypto import encrypt  # noqa: E402
from app.matching import auto_match, import_costs  # noqa: E402
from app.models import Account, Credential, CredentialKind, Discrepancy, Product  # noqa: E402
from app.reconcile import run_reconciliation  # noqa: E402
from emulators.app import create_app  # noqa: E402
from emulators.state import MarketState  # noqa: E402

EMULATOR = "http://testserver"


def main() -> int:
    parser = argparse.ArgumentParser(description="Сбор и сверка на объёме тарифа «Профи»")
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--models", type=int, default=1000)
    args = parser.parse_args()

    market = MarketState(models=args.models, seed=11, stock_range=(100, 124))
    introduced = sum(1 for c in market.codes.values() if c.status == "INTRODUCED")
    print(f"база: {args.database_url.split('://')[0]}, кодов: {len(market.codes)}, в обороте: {introduced}")
    emulator = TestClient(create_app(market, reject_every=50))
    engine = create_engine(args.database_url)
    SQLModel.metadata.drop_all(engine)
    SQLModel.metadata.create_all(engine)
    settings = Settings(
        wb_content_url=EMULATOR, wb_analytics_url=EMULATOR, ozon_url=EMULATOR, gismt_url=EMULATOR,
        wb_stock_poll_seconds=0,
    )
    with Session(engine) as session:
        account = Account(name="Профи", inn="770000000000")
        session.add(account)
        session.commit()
        session.refresh(account)
        for kind, secret in (
            (CredentialKind.wb, "wb-test-token"),
            (CredentialKind.ozon, "123456:ozon-test-key"),
            (CredentialKind.gismt, "agent-key"),
        ):
            session.add(Credential(account_id=account.id, kind=kind, secret_encrypted=encrypt(secret)))
        session.commit()
        auth = GisMtAuth(ApiClient("gismt", EMULATOR, {}, client=emulator))
        uuid, data = auth.get_key()
        cred = session.exec(select(Credential).where(Credential.kind == CredentialKind.gismt)).one()
        cred.token_encrypted = encrypt(auth.sign_in(uuid, base64.b64encode(data.encode()).decode()))
        cred.token_expires_at = datetime.utcnow() + timedelta(hours=10)
        session.add(cred)
        session.commit()

        def collect(label):
            started = time.perf_counter()
            result = Collector(
                session, account.id, settings=settings, client=emulator, sleep=lambda _: None, interval_scale=0
            ).run()
            parts = ", ".join(f"{k} {v['status']} {v['duration_ms']} мс" for k, v in result.items())
            print(f"{label}: {time.perf_counter() - started:.1f} с ({parts}); пачек GTIN: {result['gismt']['batches']}")
            return result

        collect("сбор 1")
        started = time.perf_counter()
        matched = auto_match(session, account.id)
        print(f"сопоставление: {time.perf_counter() - started:.1f} с, {matched}")
        import_costs(session, account.id, emulator.get("/_emulator/costs.csv").text)
        emulator.post("/_emulator/advance")
        collect("сбор 2")
        auto_match(session, account.id)
        result = run_reconciliation(session, account.id)
        print(f"сверка: {result['duration_ms']} мс, товаров: {result['products_checked']}, "
              f"расхождений: {result['discrepancies_found']}, сумма: {result['total_amount']} руб.")
        expected = emulator.get("/_emulator/expected").json()
        gtin_of = {p.id: p.gtin for p in session.exec(select(Product)).all()}
        found = sorted((gtin_of[d.product_id], d.type.value, d.qty, d.amount)
                       for d in session.exec(select(Discrepancy)).all())
        wanted = sorted((r["gtin"], r["type"], r["qty"], r["amount"]) for r in expected["rows"])
        same = found == wanted
        print("результат совпадает с заложенным" if same else "РЕЗУЛЬТАТ НЕ СОВПАДАЕТ")
        return 0 if same else 1


if __name__ == "__main__":
    sys.exit(main())
