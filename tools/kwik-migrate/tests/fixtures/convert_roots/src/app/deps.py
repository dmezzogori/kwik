from typing import Annotated

from fastapi import Depends
from kwik.dependencies import UserContext

from app.common import load


def get_thing(ctx: UserContext):
    return load(ctx)


Thing = Annotated[object, Depends(get_thing)]
