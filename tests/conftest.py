import pytest
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from monitor import db


@pytest.fixture(autouse=True)
def fresh_db():
    engine = create_engine("sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
    db.use_engine(engine)
    yield
    engine.dispose()
