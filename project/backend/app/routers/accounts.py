from fastapi import APIRouter, Depends, HTTPException
from sqlmodel import Session, select

from ..db import get_session
from ..models import Account
from ..schemas import AccountIn, AccountOut

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


@router.get("", response_model=list[AccountOut])
def list_accounts(session: Session = Depends(get_session)):
    return session.exec(select(Account)).all()


@router.post("", response_model=AccountOut, status_code=201)
def create_account(payload: AccountIn, session: Session = Depends(get_session)):
    if not payload.name.strip():
        raise HTTPException(400, "Укажите название кабинета")
    account = Account(name=payload.name.strip(), inn=payload.inn.strip())
    session.add(account)
    session.commit()
    session.refresh(account)
    return account
