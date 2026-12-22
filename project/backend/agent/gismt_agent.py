import argparse
import base64
import logging
import shlex
import subprocess
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

import httpx

from app.collectors.gismt import TOKEN_HOURS, GisMtAuth
from app.collectors.http import ApiClient

logger = logging.getLogger("gismt_agent")

DEMO_SIGNER = "demo-base64"


class CommandSigner:
    def __init__(self, command: str, runner: Callable = subprocess.run):
        self.command = command
        self.runner = runner

    def __call__(self, data: str) -> str:
        if self.command == DEMO_SIGNER:
            return base64.b64encode(data.encode()).decode()
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "data.txt"
            target = Path(folder) / "data.sig"
            source.write_text(data, encoding="utf-8")
            args = [part.format(input=source, output=target) for part in shlex.split(self.command)]
            completed = self.runner(args, capture_output=True, text=True, timeout=120)
            if completed.returncode != 0:
                raise RuntimeError(f"подпись не создана, код {completed.returncode}: {completed.stderr.strip()[:300]}")
            signature = target.read_text(encoding="utf-8")
        return "".join(signature.split())


class TokenAgent:
    def __init__(
        self,
        gismt: GisMtAuth,
        signer: Callable[[str], str],
        platform_url: str,
        credential_id: int,
        agent_key: str,
        inn: str = "",
        client: Optional[httpx.Client] = None,
    ):
        self.gismt = gismt
        self.signer = signer
        self.platform_url = platform_url.rstrip("/")
        self.credential_id = credential_id
        self.agent_key = agent_key
        self.inn = inn
        self.client = client or httpx.Client(timeout=30)

    def refresh(self) -> datetime:
        uuid, data = self.gismt.get_key()
        token = self.gismt.sign_in(uuid, self.signer(data), self.inn)
        expires = datetime.now(timezone.utc) + timedelta(hours=TOKEN_HOURS)
        response = self.client.post(
            f"{self.platform_url}/api/credentials/{self.credential_id}/token",
            json={"token": token, "expires_at": expires.isoformat()},
            headers={"X-Agent-Key": self.agent_key},
        )
        response.raise_for_status()
        logger.info("токен ГИС МТ обновлён, действует до %s", expires.strftime("%d.%m.%Y %H:%M UTC"))
        return expires

    def run_forever(self, refresh_hours: float, retry_minutes: float, sleep: Callable[[float], None] = time.sleep):
        while True:
            try:
                self.refresh()
                sleep(refresh_hours * 3600)
            except Exception as error:
                logger.warning("не удалось обновить токен: %s", error)
                sleep(retry_minutes * 60)


def main() -> None:
    parser = argparse.ArgumentParser(description="Агент получения токена ГИС МТ с подписью УКЭП")
    parser.add_argument("--platform", required=True, help="адрес сервиса, например http://127.0.0.1:8000")
    parser.add_argument("--credential-id", type=int, required=True)
    parser.add_argument("--agent-key", required=True)
    parser.add_argument("--gismt", default="https://markirovka.crpt.ru")
    parser.add_argument("--sign-command", required=True, help="команда подписи с {input} и {output}")
    parser.add_argument("--inn", default="")
    parser.add_argument("--refresh-hours", type=float, default=8.0)
    parser.add_argument("--retry-minutes", type=float, default=5.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    agent = TokenAgent(
        GisMtAuth(ApiClient("gismt", args.gismt, {})),
        CommandSigner(args.sign_command),
        args.platform,
        args.credential_id,
        args.agent_key,
        args.inn,
    )
    if args.once:
        agent.refresh()
    else:
        agent.run_forever(args.refresh_hours, args.retry_minutes)


if __name__ == "__main__":
    main()
