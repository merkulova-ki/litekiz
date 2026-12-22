import argparse

import uvicorn

from .app import create_app
from .state import MarketState


def main() -> None:
    parser = argparse.ArgumentParser(description="Эмулятор API Wildberries, Ozon и ГИС МТ")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--models", type=int, default=20)
    parser.add_argument("--seed", type=int, default=7)
    parser.add_argument("--reject-every", type=int, default=7)
    args = parser.parse_args()
    app = create_app(MarketState(models=args.models, seed=args.seed), reject_every=args.reject_every)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
