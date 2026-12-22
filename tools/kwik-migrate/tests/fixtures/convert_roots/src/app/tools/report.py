from kwik.database import create_engine, create_session
from kwik.settings import BaseKwikSettings
from sqlalchemy.orm import Session

from app.common import count_users


def make_session():
    return create_session(create_engine(BaseKwikSettings()))


def report(session: Session):
    return count_users(session)


if __name__ == "__main__":
    report(make_session())
