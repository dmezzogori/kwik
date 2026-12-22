from kwik.models import Base


class Book(Base):
    __tablename__ = "books"


class User(Base):
    __tablename__ = "users"
