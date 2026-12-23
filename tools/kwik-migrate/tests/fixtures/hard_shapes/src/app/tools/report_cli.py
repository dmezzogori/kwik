from kwik.database import create_engine, create_session
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Book
from app.settings import Settings


def titles(session: Session, size: int) -> list[str]:
    return list(session.scalars(select(Book.title).limit(size)))


def main() -> None:
    settings = Settings()
    with create_session(create_engine(settings)) as session:
        for title in titles(session, settings.REPORT_SIZE):
            print(title)


if __name__ == "__main__":
    main()
