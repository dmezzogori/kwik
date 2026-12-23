from kwik.crud import Context
from kwik.models import User
from sqlalchemy.orm import object_session

from app.crud_pkg import crud_grants


class Grants:
    def __init__(self, names: set[str]):
        self.names = names

    def allows(self, name: str) -> bool:
        return name in self.names


def grants_for(user: User) -> Grants:
    context = Context(session=object_session(user), user=user)
    _, found = crud_grants.get_multi(context=context, user_id=user.id)
    return Grants({grant.name for grant in found})


def allows_any(user: User, names: list[str]) -> bool:
    return any(grants_for(user).allows(name) for name in names)
