from typing import Annotated

from fastapi import Depends

from app.cache import used


def page(skip: int = 0):
    return {"skip": skip}


def quota(request):
    return used(request)


Page = Annotated[dict, Depends(page)]
Quota = Annotated[str | None, Depends(quota)]
