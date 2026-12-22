import argparse
import os
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
AGENT_KEY = "demo-agent-key"


class Log:
    def __init__(self, path):
        self.lines = []
        self.path = path

    def __call__(self, text=""):
        line = f"{datetime.now():%H:%M:%S} {text}" if text else ""
        print(line, flush=True)
        self.lines.append(line)

    def save(self):
        if self.path:
            Path(self.path).write_text("\n".join(self.lines) + "\n", encoding="utf-8")


def wait(url, seconds=30):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if httpx.get(url, timeout=1).status_code < 500:
                return
        except httpx.HTTPError:
            time.sleep(0.3)
    raise RuntimeError(f"{url} не отвечает")


def describe(result, log):
    for source, stats in result["sources"].items():
        log(f"  {source}: {stats['status']}, {stats['duration_ms']} мс")
        for key, value in stats.items():
            if key not in ("status", "duration_ms"):
                log(f"    {key}: {value}")
    log(f"  сопоставление: {result['matching']}")
    log(f"  сверка: {result['reconcile']}")


def main():
    parser = argparse.ArgumentParser(description="Сбор данных из эмулятора API по сети и сверка")
    parser.add_argument("--models", type=int, default=10)
    parser.add_argument("--emulator-port", type=int, default=8090)
    parser.add_argument("--api-port", type=int, default=8000)
    parser.add_argument("--log", default="")
    args = parser.parse_args()
    log = Log(args.log)
    emulator = f"http://127.0.0.1:{args.emulator_port}"
    api = f"http://127.0.0.1:{args.api_port}"
    workdir = Path(tempfile.mkdtemp(prefix="litekiz-demo-"))
    env = {
        **os.environ,
        "DATABASE_URL": f"sqlite:///{workdir / 'demo.db'}",
        "APP_SECRET": "collect-demo-secret",
        "DEMO_SEED_ON_START": "false",
        "WB_CONTENT_URL": emulator,
        "WB_ANALYTICS_URL": emulator,
        "OZON_URL": emulator,
        "GISMT_URL": emulator,
        "PYTHONPATH": str(ROOT),
    }
    processes = [
        subprocess.Popen(
            [sys.executable, "-m", "emulators", "--port", str(args.emulator_port), "--models", str(args.models)],
            cwd=ROOT,
            env=env,
        ),
        subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(args.api_port), "--log-level", "warning"],
            cwd=ROOT,
            env=env,
        ),
    ]
    try:
        wait(f"{emulator}/_emulator/stats")
        wait(f"{api}/api/health")
        log(f"эмулятор: {emulator}, сервис: {api}, база: {workdir / 'demo.db'}")
        http = httpx.Client(base_url=api, timeout=120)
        account = http.post("/api/accounts", json={"name": "ИП Демо", "inn": "770912345678"}).json()
        ids = {}
        for kind, secret in (("wb", "wb-test-token"), ("ozon", "123456:ozon-test-key"), ("gismt", AGENT_KEY)):
            payload = {"account_id": account["id"], "kind": kind, "label": kind, "secret": secret}
            ids[kind] = http.post("/api/credentials", json=payload).json()["id"]
        log(f"кабинет {account['id']}, ключи: {ids}")

        agent = subprocess.run(
            [
                sys.executable, "-m", "agent.gismt_agent",
                "--platform", api, "--credential-id", str(ids["gismt"]), "--agent-key", AGENT_KEY,
                "--gismt", emulator, "--sign-command", "demo-base64", "--once",
            ],
            cwd=ROOT, env=env, capture_output=True, text=True,
        )
        log(f"агент подписи: код {agent.returncode}; {agent.stderr.strip().splitlines()[-1]}")

        log("выгрузка 1")
        describe(http.post("/api/collect", params={"account_id": account["id"]}).json(), log)

        costs = httpx.get(f"{emulator}/_emulator/costs.csv").text
        imported = http.post(
            "/api/catalog/costs/import",
            params={"account_id": account["id"]},
            content=costs.encode(),
            headers={"Content-Type": "text/csv"},
        ).json()
        log(f"себестоимость из файла: {imported}")

        httpx.post(f"{emulator}/_emulator/advance")
        log("в эмуляторе прошли продажи, возвраты и повторный ввод кодов")

        log("выгрузка 2")
        describe(http.post("/api/collect", params={"account_id": account["id"]}).json(), log)

        rows = http.get("/api/reconciliation/discrepancies", params={"account_id": account["id"]}).json()
        expected = httpx.get(f"{emulator}/_emulator/expected").json()
        found = sorted((r["gtin"], r["type"], r["qty"], r["amount"]) for r in rows)
        wanted = sorted((r["gtin"], r["type"], r["qty"], r["amount"]) for r in expected["rows"])
        summary = http.get("/api/dashboard/summary", params={"account_id": account["id"]}).json()
        stats = httpx.get(f"{emulator}/_emulator/stats").json()
        log(f"заложено в эмуляторе: {expected['by_type']}, сумма {expected['total_amount']} руб.")
        log(f"найдено сервисом: {len(rows)} расхождений, сумма под риском {summary['amount_at_risk']} руб.")
        log(f"запросов к эмулятору: {stats['requests']}, из них отклонено с кодом 429: {stats['rejected']}")
        log("результат совпадает с заложенным" if found == wanted else "РЕЗУЛЬТАТ НЕ СОВПАДАЕТ")
        return 0 if found == wanted else 1
    finally:
        for process in processes:
            process.terminate()
            process.wait(timeout=10)
        log.save()


if __name__ == "__main__":
    sys.exit(main())
