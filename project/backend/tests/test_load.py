import base64
import time
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from app.collectors.gismt import GisMtAuth
from app.collectors.http import ApiClient
from app.collectors.service import Collector
from app.crypto import encrypt
from app.matching import auto_match, import_costs
from app.models import Credential, CredentialKind, Discrepancy, Product
from app.reconcile import run_reconciliation
from emulators.app import create_app
from emulators.state import MarketState
from tests.test_collectors import EMULATOR, add_credentials, emulator_settings

PROFI_CODES_IN_CIRCULATION = 200_000


@pytest.mark.slow
def test_profi_tariff_volume(session, account):
    market = MarketState(models=1000, seed=11, stock_range=(100, 124))
    introduced = sum(1 for c in market.codes.values() if c.status == "INTRODUCED")
    assert introduced >= PROFI_CODES_IN_CIRCULATION
    emulator = TestClient(create_app(market, reject_every=50))
    ids = add_credentials(session, account.id)
    auth = GisMtAuth(ApiClient("gismt", EMULATOR, {}, client=emulator))
    uuid, data = auth.get_key()
    cred = session.get(Credential, ids[CredentialKind.gismt])
    cred.token_encrypted = encrypt(auth.sign_in(uuid, base64.b64encode(data.encode()).decode()))
    cred.token_expires_at = datetime.utcnow() + timedelta(hours=10)
    session.add(cred)
    session.commit()

    def collect():
        return Collector(
            session, account.id, settings=emulator_settings(), client=emulator, sleep=lambda _: None, interval_scale=0
        ).run()

    started = time.perf_counter()
    first = collect()
    auto_match(session, account.id)
    import_costs(session, account.id, emulator.get("/_emulator/costs.csv").text)
    emulator.post("/_emulator/advance")
    second = collect()
    auto_match(session, account.id)
    result = run_reconciliation(session, account.id)
    elapsed = time.perf_counter() - started

    assert all(r["status"] == "ok" for r in [*first.values(), *second.values()])
    expected = emulator.get("/_emulator/expected").json()
    gtin_of = {p.id: p.gtin for p in session.exec(select(Product)).all()}
    found = sorted(
        (gtin_of[d.product_id], d.type.value, d.qty, d.amount) for d in session.exec(select(Discrepancy)).all()
    )
    assert found == sorted((r["gtin"], r["type"], r["qty"], r["amount"]) for r in expected["rows"])
    assert result["products_checked"] == expected["products"]
    assert first["gismt"]["limit_reached"] == second["gismt"]["limit_reached"] == 0
    print(
        f"\nкодов: {len(market.codes)}, в обороте: {introduced}, товаров: {result['products_checked']}, "
        f"расхождений: {result['discrepancies_found']}, сумма: {result['total_amount']} руб., "
        f"сбор 1: {sum(r['duration_ms'] for r in first.values())} мс, "
        f"сбор 2: {sum(r['duration_ms'] for r in second.values())} мс, "
        f"сверка: {result['duration_ms']} мс, весь цикл: {elapsed:.1f} с, "
        f"пачек GTIN в ГИС МТ: {first['gismt']['batches']} и {second['gismt']['batches']}"
    )
    assert result["duration_ms"] < 60_000
