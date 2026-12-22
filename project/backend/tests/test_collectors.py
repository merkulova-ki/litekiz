from datetime import datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import select

from agent.gismt_agent import DEMO_SIGNER, CommandSigner, TokenAgent
from app.collectors.gismt import GisMtAuth
from app.collectors.http import ApiClient, ApiError
from app.collectors.rows import normalize_code, parse_time
from app.collectors.service import Collector, ozon_keys
from app.config import Settings
from app.crypto import encrypt, hint
from app.matching import auto_match, import_costs
from app.models import (
    Credential,
    CredentialKind,
    Discrepancy,
    DiscrepancyType,
    PlatformItem,
    Product,
    StockSnapshot,
    SyncRun,
)
from app.reconcile import run_reconciliation
from emulators.app import create_app
from emulators.state import MarketState

AGENT_KEY = "agent-secret-key"
EMULATOR = "http://testserver"


def emulator_settings() -> Settings:
    return Settings(
        wb_content_url=EMULATOR,
        wb_analytics_url=EMULATOR,
        ozon_url=EMULATOR,
        gismt_url=EMULATOR,
        wb_stock_poll_seconds=0,
        collect_max_retries=3,
    )


def add_credentials(session, account_id, wb="wb-test-token", ozon="123456:ozon-test-key"):
    created = {}
    for kind, secret in ((CredentialKind.wb, wb), (CredentialKind.ozon, ozon), (CredentialKind.gismt, AGENT_KEY)):
        cred = Credential(account_id=account_id, kind=kind, secret_encrypted=encrypt(secret), hint=hint(secret))
        session.add(cred)
        session.flush()
        created[kind] = cred.id
    session.commit()
    return created


@pytest.fixture
def market():
    return MarketState(models=10, seed=7)


@pytest.fixture
def emulator(market):
    return TestClient(create_app(market, reject_every=7))


def make_agent(emulator, client, credential_id, key=AGENT_KEY):
    return TokenAgent(
        GisMtAuth(ApiClient("gismt", EMULATOR, {}, client=emulator)),
        CommandSigner(DEMO_SIGNER),
        EMULATOR,
        credential_id,
        key,
        client=client,
    )


def collector(session, account_id, emulator):
    return Collector(
        session, account_id, settings=emulator_settings(), client=emulator, sleep=lambda _: None, interval_scale=0
    )


def test_full_cycle_matches_emulator_ground_truth(session, client, account, market, emulator):
    ids = add_credentials(session, account.id)
    make_agent(emulator, client, ids[CredentialKind.gismt]).refresh()

    first = collector(session, account.id, emulator).run()
    assert {source: r["status"] for source, r in first.items()} == {"wb": "ok", "ozon": "ok", "gismt": "ok"}
    matched = auto_match(session, account.id)
    assert matched["invalid_barcode"] == 2
    assert matched["left_unmatched"] == 3
    costs = import_costs(session, account.id, emulator.get("/_emulator/costs.csv").text)
    assert costs["not_found"] == 0

    emulator.post("/_emulator/advance")
    second = collector(session, account.id, emulator).run()
    assert all(r["status"] == "ok" for r in second.values())
    assert second["gismt"]["codes"]["reintroduced"] > 0
    auto_match(session, account.id)
    result = run_reconciliation(session, account.id)

    expected = emulator.get("/_emulator/expected").json()
    gtin_of = {p.id: p.gtin for p in session.exec(select(Product)).all()}
    found = sorted(
        (gtin_of[d.product_id], d.type.value, d.qty, d.amount) for d in session.exec(select(Discrepancy)).all()
    )
    wanted = sorted((r["gtin"], r["type"], r["qty"], r["amount"]) for r in expected["rows"])
    assert found == wanted
    assert result["products_checked"] == expected["products"]
    assert result["total_amount"] == pytest.approx(expected["total_amount"])
    assert result["products_without_stock_data"] == 0
    assert emulator.get("/_emulator/stats").json()["rejected"] > 0
    assert first["wb"]["retries"] + first["ozon"]["retries"] + first["gismt"]["retries"] > 0


def test_pseudo_warehouses_are_not_counted(session, client, account, market, emulator):
    add_credentials(session, account.id)
    collector(session, account.id, emulator).run(["wb"])

    names = {s.warehouse for s in session.exec(select(StockSnapshot)).all()}
    assert names == {"Коледино", "Казань"}
    total = sum(s.qty for s in session.exec(select(StockSnapshot)).all())
    assert total == sum(sum(size.wb_stock.values()) for size in market.sizes if size.on_wb)


def test_items_keep_sizes_and_barcodes(session, account, market, emulator):
    add_credentials(session, account.id)
    collector(session, account.id, emulator).run(["wb", "ozon"])

    items = session.exec(select(PlatformItem)).all()
    wb = [i for i in items if i.platform.value == "wb"]
    assert len(wb) == sum(1 for s in market.sizes if s.on_wb)
    assert len({i.external_id for i in wb}) == len(wb)
    assert {i.offer_code for i in wb if i.external_id.endswith("/M")} == {
        s.vendor_code for s in market.sizes if s.tech_size == "M"
    }
    ozon = [i for i in items if i.platform.value == "ozon"]
    assert all(i.price > 0 for i in ozon)


def test_repeated_collection_does_not_duplicate(session, account, market, emulator):
    add_credentials(session, account.id)
    market.advance()
    collector(session, account.id, emulator).run(["wb", "ozon"])
    collector(session, account.id, emulator).run(["wb", "ozon"])

    from app.models import OrderRow

    returns = session.exec(select(OrderRow).where(OrderRow.is_return == True)).all()  # noqa: E712
    client_returns = sum(1 for r in market.ozon_returns if r["type"] == "ClientReturn")
    assert len(returns) == len(market.wb_returns) + client_returns
    assert all(r.cis and len(r.cis) == 31 for r in returns if r.platform.value == "wb")


def test_gismt_without_token_is_reported(session, account, emulator):
    add_credentials(session, account.id)

    result = collector(session, account.id, emulator).run(["gismt"])

    assert result["gismt"]["status"] == "error"
    assert "агент" in result["gismt"]["error"]
    run = session.exec(select(SyncRun).where(SyncRun.kind == "collect_gismt")).one()
    assert run.status == "error"


def test_gismt_expired_token_is_reported(session, account, emulator):
    ids = add_credentials(session, account.id)
    cred = session.get(Credential, ids[CredentialKind.gismt])
    cred.token_encrypted = encrypt("old")
    cred.token_expires_at = datetime.utcnow() - timedelta(minutes=1)
    session.add(cred)
    session.commit()

    result = collector(session, account.id, emulator).run(["gismt"])

    assert "истёк" in result["gismt"]["error"]


def test_wrong_marketplace_keys_are_reported(session, account, emulator):
    add_credentials(session, account.id, wb="wrong", ozon="123456:wrong")

    result = collector(session, account.id, emulator).run(["wb", "ozon"])

    assert result["wb"]["status"] == result["ozon"]["status"] == "error"
    assert "не принят" in result["wb"]["error"]


def test_missing_credential_is_reported(session, account, emulator):
    result = collector(session, account.id, emulator).run(["wb"])
    assert result["wb"] == {"status": "error", "error": "ключ не добавлен", "duration_ms": result["wb"]["duration_ms"]}


def test_ozon_key_format():
    assert ozon_keys(" 123 : abc ") == ("123", "abc")
    with pytest.raises(Exception, match="Client-Id:Api-Key"):
        ozon_keys("only-key")


def test_agent_pushes_token(session, client, account, emulator):
    ids = add_credentials(session, account.id)

    make_agent(emulator, client, ids[CredentialKind.gismt]).refresh()

    cred = session.get(Credential, ids[CredentialKind.gismt])
    session.refresh(cred)
    assert cred.token_encrypted
    assert timedelta(hours=9) < cred.token_expires_at - datetime.utcnow() <= timedelta(hours=10)


def test_agent_with_wrong_key_is_rejected(session, client, account, emulator):
    ids = add_credentials(session, account.id)

    with pytest.raises(httpx.HTTPStatusError):
        make_agent(emulator, client, ids[CredentialKind.gismt], key="wrong").refresh()


def test_bad_signature_is_rejected(emulator):
    auth = GisMtAuth(ApiClient("gismt", EMULATOR, {}, client=emulator))
    uuid, _ = auth.get_key()
    with pytest.raises(ApiError):
        auth.sign_in(uuid, "bm90LXNpZ25lZA==")


def test_token_endpoint_validates(client, session, account):
    ids = add_credentials(session, account.id)
    url = f"/api/credentials/{ids[CredentialKind.gismt]}/token"
    headers = {"X-Agent-Key": AGENT_KEY}

    assert client.post(url, json={"token": " "}, headers=headers).status_code == 400
    past = (datetime.utcnow() - timedelta(hours=1)).isoformat()
    assert client.post(url, json={"token": "t", "expires_at": past}, headers=headers).status_code == 400
    wb_url = f"/api/credentials/{ids[CredentialKind.wb]}/token"
    assert client.post(wb_url, json={"token": "t"}, headers=headers).status_code == 404
    response = client.post(url, json={"token": "t"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["token_expires_at"]


def test_command_signer_runs_external_tool(tmp_path):
    calls = []

    def runner(args, **kwargs):
        calls.append(args)
        output = args[args.index("-out") + 1]
        with open(output, "w", encoding="utf-8") as file:
            file.write("TUlJ\nQUJD\n")
        return type("Done", (), {"returncode": 0, "stderr": ""})()

    signer = CommandSigner("csptest -sfsign -sign -in {input} -out {output} -my ABC -base64 -add", runner)

    assert signer("data") == "TUlJQUJD"
    assert calls[0][0] == "csptest"
    assert calls[0][4].endswith("data.txt")


def test_command_signer_reports_failure():
    def runner(args, **kwargs):
        return type("Failed", (), {"returncode": 2, "stderr": "certificate not found"})()

    with pytest.raises(RuntimeError, match="certificate not found"):
        CommandSigner("cryptcp -sign {input} {output}", runner)("data")


def mock_client(responses):
    calls = []

    def handler(request):
        calls.append(request)
        return responses.pop(0)

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


def test_retry_uses_rate_limit_header():
    client, calls = mock_client(
        [
            httpx.Response(429, headers={"X-Ratelimit-Retry": "3"}),
            httpx.Response(503),
            httpx.Response(200, json={"ok": True}),
        ]
    )
    pauses = []
    api = ApiClient("wb", "https://example.test", {"Authorization": "t"}, client=client, sleep=pauses.append)

    assert api.get_json("/x") == {"ok": True}
    assert api.retries == 2
    assert pauses == [3.0, 2.0]
    assert calls[0].headers["Authorization"] == "t"


def test_retries_are_limited():
    client, _ = mock_client([httpx.Response(429, headers={"Retry-After": "1"}) for _ in range(3)])
    api = ApiClient("ozon", "https://example.test", {}, client=client, max_retries=2, sleep=lambda _: None)

    with pytest.raises(ApiError, match="после 3 попыток"):
        api.post_json("/v1/x", {})


def test_client_errors_are_not_retried():
    client, calls = mock_client([httpx.Response(400, text="bad filter")])
    api = ApiClient("gismt", "https://example.test", {}, client=client, sleep=lambda _: None)

    with pytest.raises(ApiError, match="bad filter"):
        api.post_json("/api/v4/true-api/cises/search", {})
    assert len(calls) == 1


def test_interval_between_calls_is_kept():
    client, _ = mock_client([httpx.Response(200, json={}) for _ in range(2)])
    moments = iter([0.0, 0.2, 0.75])
    pauses = []
    api = ApiClient("wb", "https://example.test", {}, client=client, sleep=pauses.append, clock=lambda: next(moments))

    api.get_json("/cards", interval=0.75)
    api.get_json("/cards", interval=0.75)

    assert pauses == [pytest.approx(0.55)]


def test_normalize_code_drops_crypto_tail():
    code = "0104600000000015215Lp2aB3cD4eF5"
    assert normalize_code(code + "\x1d91EE10\x1d92abc") == code
    assert normalize_code(code + "91EE1092abc") == code
    assert normalize_code(code) == code


def test_parse_time_formats():
    assert parse_time("2026-12-01T10:00:00Z") == datetime(2026, 12, 1, 10, 0)
    assert parse_time("2026-12-01T13:00:00+03:00") == datetime(2026, 12, 1, 10, 0)
    assert parse_time(1764583200000) == datetime(2025, 12, 1, 10, 0)
    assert parse_time("") is None
    assert parse_time("вчера") is None


def test_collect_endpoint_checks_input(client, session, account):
    assert client.post("/api/collect", params={"account_id": 999}).status_code == 404
    response = client.post("/api/collect", params={"account_id": account.id, "sources": "wb,avito"})
    assert response.status_code == 400


def test_check_shows_gismt_token_state(client, session, account):
    ids = add_credentials(session, account.id)
    cred = session.get(Credential, ids[CredentialKind.gismt])
    cred.token_encrypted = encrypt("t")
    cred.token_expires_at = datetime.utcnow() + timedelta(hours=5)
    session.add(cred)
    session.commit()

    checked = client.post(f"/api/credentials/{cred.id}/check").json()
    assert checked["last_check_ok"] is True
    assert "агента подписи" in checked["last_check_message"]

    cred.token_expires_at = datetime.utcnow() - timedelta(hours=1)
    session.add(cred)
    session.commit()
    checked = client.post(f"/api/credentials/{cred.id}/check").json()
    assert checked["last_check_ok"] is False


def test_create_account(client):
    created = client.post("/api/accounts", json={"name": " ИП Новый ", "inn": "7700"})
    assert created.status_code == 201
    assert created.json()["name"] == "ИП Новый"
    assert client.post("/api/accounts", json={"name": " "}).status_code == 400


def test_gtin_batches_follow_known_volumes():
    from app.collectors.gismt import pack

    gtins = [f"0460000000{n:04d}" for n in range(5)]
    assert pack(gtins, {}) == [gtins]
    known = {gtins[0]: 7_000, gtins[1]: 2_000, gtins[2]: 9_500}
    assert pack(gtins, known) == [[gtins[0]], [gtins[1]], [gtins[2]], gtins[3:]]
    assert len(pack([f"{n:014d}" for n in range(2500)], {})) == 32


def gismt_ready(session, account, emulator):
    ids = add_credentials(session, account.id)
    auth = GisMtAuth(ApiClient("gismt", EMULATOR, {}, client=emulator))
    uuid, data = auth.get_key()
    cred = session.get(Credential, ids[CredentialKind.gismt])
    import base64

    cred.token_encrypted = encrypt(auth.sign_in(uuid, base64.b64encode(data.encode()).decode()))
    cred.token_expires_at = datetime.utcnow() + timedelta(hours=10)
    session.add(cred)
    session.commit()


def test_gismt_batch_is_split_when_search_limit_is_reached(session, account):
    market = MarketState(models=45, seed=3, stock_range=(190, 200))
    emulator = TestClient(create_app(market))
    gismt_ready(session, account, emulator)

    result = collector(session, account.id, emulator).run(["wb", "ozon", "gismt"])

    stats = result["gismt"]
    assert stats["status"] == "ok"
    assert stats["limit_reached"] == 0
    assert stats["batches"] > 2
    assert stats["codes"]["created"] == len(market.codes)


def test_gtin_over_search_limit_is_reported(session, account):
    market = MarketState(models=1, seed=5, stock_range=(10_100, 10_200))
    emulator = TestClient(create_app(market))
    gismt_ready(session, account, emulator)

    result = collector(session, account.id, emulator).run(["wb", "ozon", "gismt"])

    stats = result["gismt"]
    assert stats["limit_reached"] == 2
    assert stats["codes"]["created"] == 20_000


def test_partial_code_list_gives_no_false_stock_discrepancy(session, account):
    market = MarketState(models=1, seed=5, stock_range=(10_100, 10_200))
    emulator = TestClient(create_app(market))
    gismt_ready(session, account, emulator)
    collected = collector(session, account.id, emulator).run(["wb", "ozon", "gismt"])
    auto_match(session, account.id)
    import_costs(session, account.id, market.costs_csv())

    result = run_reconciliation(session, account.id)

    assert result["products_with_partial_codes"] == collected["gismt"]["limit_reached"] == 2
    types = {d.type for d in session.exec(select(Discrepancy)).all()}
    assert not types & {DiscrepancyType.code_without_stock, DiscrepancyType.stock_without_code}


def test_unexpected_error_in_one_source_does_not_stop_others(session, account, market, emulator):
    add_credentials(session, account.id)
    worker = collector(session, account.id, emulator)

    def broken():
        raise ValueError("ответ не разобран")

    worker.collect_ozon = broken
    result = worker.run(["ozon", "wb"])

    assert result["ozon"]["status"] == "error"
    assert "непредвиденная ошибка ValueError" in result["ozon"]["error"]
    assert result["wb"]["status"] == "ok"
    runs = {r.kind: r.status for r in session.exec(select(SyncRun)).all()}
    assert runs == {"collect_ozon": "error", "collect_wb": "ok"}
