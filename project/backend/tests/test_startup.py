from sqlmodel import Session, select

from app import main
from app.models import Account, Discrepancy


def test_seed_if_empty_fills_base(engine, monkeypatch):
    monkeypatch.setattr(main, "engine", engine)

    main._seed_if_empty()

    with Session(engine) as session:
        assert len(session.exec(select(Account)).all()) == 1
        assert len(session.exec(select(Discrepancy)).all()) == 22


def test_seed_if_empty_keeps_existing_data(engine, monkeypatch):
    monkeypatch.setattr(main, "engine", engine)
    with Session(engine) as session:
        session.add(Account(name="ИП Своя", inn="770000000009"))
        session.commit()

    main._seed_if_empty()

    with Session(engine) as session:
        accounts = session.exec(select(Account)).all()
        assert [a.name for a in accounts] == ["ИП Своя"]
        assert session.exec(select(Discrepancy)).all() == []
