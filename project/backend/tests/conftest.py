import os
import time

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine

os.environ["DATABASE_URL"] = "sqlite://"
os.environ["APP_SECRET"] = "test-secret"
os.environ["DEMO_SEED_ON_START"] = "false"
os.environ["CODE_PRICE"] = "0.61"
os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()


@pytest.fixture
def engine():
    from app import models  # noqa: F401

    test_engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    SQLModel.metadata.create_all(test_engine)
    yield test_engine
    test_engine.dispose()


@pytest.fixture
def session(engine):
    with Session(engine) as db_session:
        yield db_session


@pytest.fixture
def client(engine):
    from fastapi.testclient import TestClient

    from app.db import get_session
    from app.main import app

    def override_session():
        with Session(engine) as db_session:
            yield db_session

    app.dependency_overrides[get_session] = override_session
    yield TestClient(app)
    app.dependency_overrides.clear()


@pytest.fixture
def account(session):
    from app.models import Account

    item = Account(name="ИП Тестова", inn="770000000001")
    session.add(item)
    session.commit()
    session.refresh(item)
    return item


@pytest.fixture
def factory(session, account):
    from tests.factories import Factory

    return Factory(session, account.id)
