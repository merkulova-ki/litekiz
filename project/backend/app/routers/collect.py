from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session

from ..collectors.service import SOURCES, Collector
from ..db import get_session
from ..matching import auto_match
from ..models import Account
from ..reconcile import run_reconciliation

router = APIRouter(prefix="/api/collect", tags=["collect"])


@router.post("")
def collect(
    account_id: int,
    sources: Optional[str] = None,
    reconcile: bool = True,
    session: Session = Depends(get_session),
):
    if session.get(Account, account_id) is None:
        raise HTTPException(404, "Кабинет не найден")
    chosen = [s.strip() for s in (sources or ",".join(SOURCES)).split(",") if s.strip()]
    unknown = [s for s in chosen if s not in SOURCES]
    if unknown:
        raise HTTPException(400, f"Неизвестный источник: {', '.join(unknown)}")
    result = {"sources": Collector(session, account_id).run(chosen)}
    if reconcile:
        result["matching"] = auto_match(session, account_id)
        result["reconcile"] = run_reconciliation(session, account_id)
    return result
